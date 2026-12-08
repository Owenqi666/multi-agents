"""Host-run, workspace-local public test requests for a native implementation turn."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import select
import signal
import stat
import subprocess
import tempfile
import time
from collections.abc import Awaitable, Callable
from contextlib import nullcontext, suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any, BinaryIO
from uuid import uuid4

from multi_agent.cli.snapshot import _git
from multi_agent.core.planning import planning_json

if TYPE_CHECKING:
    from .base import TurnHandle
    from .runtime import RuntimeAdapter

REQUEST = ".workflow-public-test-request-"
RESPONSE = ".workflow-public-test-result-"
SELECTION = ".workflow-public-test-selection-"
CONSOLE_OUTPUT_BYTES = 24 * 1024
TEST_INSTRUCTIONS = f"""To run the registered public test, choose a new ID such as check1. In one tool call create the file {REQUEST}check1 containing check1. Then read its own {RESPONSE}check1 for the exit code and output. Use a different ID for each test (up to 64 letters, digits, underscores or hyphens). The host runs the registered public test during this session, pauses the native process while testing and publishes the result before resuming. You may edit and test again. The host excludes these test interface files from the candidate."""


SELECTION_FORMAT = """For existing pytest nodes use {"pytest":["path/to/test_module.py::TestClass::test_method"]} (or a test function, or an entire file). Original public test files are pinned to the goal baseline. A new test file belongs to the candidate. When selecting a candidate addition or modification within an existing test file, explicitly include "candidate_tests":["path/to/test_module.py"] to pin that version and identify its origin. Select concrete public behavior relevant to the task or reviewer; a collection error, skip or unrelated green suite leaves that behavior open.
For public behaviors without suitable tests, submit {"python":"<fixture defining a zero-argument action>", "observations":[{"id":"case1","action":"exercise","file":"package/module.py","function":"Class.method","path":[],"select":"first","expected_json":"<JSON literal from the public contract>"}]}. The fixture may use imports, plain functions and fresh literal input data at module scope. Put runtime setup in the action, call the real public entry point, and let the host observe its result. Set file and Python function qualname to the actual candidate implementation. Use first, last, all or outcome; paths can project item:key, index:number, attr:public_name, view:len/text/type. An outcome expectation is {"returns":value} or {"raises":"ExceptionClass"} serialized as JSON text. For a mixed selection include pytest rows with select="pytest", a relative file, function name after ::, action="", path=[], expected_json='"passed"'. Use at most 80 observations. No custom commands or shell flags."""

SELECTION_INSTRUCTIONS = f"""For task-specific checks, first read the public source and current review. Choose the smallest meaningful public behaviors and controls. First write a JSON object in {SELECTION}check1; after it is complete, create the usual {REQUEST}check1 marker. Read {RESPONSE}check1 before deciding on edits. Use fresh IDs for follow-up checks.
{SELECTION_FORMAT} To replace an earlier unverified selection, include "replaces_unverified":{{"attempt":<owner_attempt integer>,"request_id":"<earlier ID>","reason":"<why the earlier observation could not verify this behavior and how the replacement addresses it>"}}. Keep concrete measured failures for repair. Review each check's actual value, per-node results, skips or errors. If verification alone is requested, keep the supplied candidate intact unless an actual behavior failure warrants repair."""


def quoted(path: str | Path) -> str:
    return json.dumps(os.fspath(path))


def _read_output(log: BinaryIO, limit: int) -> dict[str, Any]:
    length = log.seek(0, os.SEEK_END)
    log.seek(max(0, length - limit))
    return {
        "output": log.read(min(length, limit)).decode(errors="replace"),
        "output_bytes": length,
        "truncated": length > limit,
    }


def run_public_test(
    job: dict[str, Any],
    root: Path,
    seconds: float,
    *,
    observation_limit: int | None = None,
) -> dict[str, Any]:
    command = job["visible_command"]
    if not command or not all(isinstance(v, str) for v in command):
        raise ValueError("registered visible_command must be a nonempty argv")
    with tempfile.TemporaryDirectory(prefix="direct-public-") as scratch_name:
        scratch = Path(scratch_name).resolve()
        tools = [
            Path(command[0]).resolve().parent.parent,
            *map(Path, job.get("runtime_read_paths", [])),
        ]
        read = [root, *tools, Path("/usr/bin"), Path("/bin")]
        fs = " ".join(f"(subpath {quoted(p)})" for p in read)
        policy = (
            '(version 1)(deny default)(import "system.sb")'
            "(allow process-exec process-fork sysctl-read)"
            f"(allow file-read* file-map-executable {fs})"
            f"(allow file-read* file-write* (subpath {quoted(scratch)}))"
            f"(deny file-read-data (subpath {quoted(root / '.git')}))(deny network*)"
        )
        parents = {p for base in read for p in Path(base).parents}
        policy += (
            "(allow file-read-metadata "
            + " ".join(f"(literal {quoted(p)})" for p in parents)
            + ")"
        )
        # System imports may grant narrow runtime reads independent of model config.
        for denied in job["forbidden_runtime_paths"]:
            policy += (
                f"(deny file-read-data file-map-executable (subpath {quoted(denied)}))"
            )
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(scratch),
            "TMPDIR": str(scratch),
            "LANG": "C.UTF-8",
            "LC_ALL": "C",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        }
        with (
            tempfile.TemporaryFile() as log,
            (
                tempfile.TemporaryFile()
                if observation_limit is not None
                else nullcontext(log)
            ) as diagnostics,
        ):
            proc = subprocess.Popen(
                ["/usr/bin/sandbox-exec", "-p", policy, *command],
                cwd=root,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=diagnostics,
                start_new_session=True,
            )
            try:
                code = proc.wait(timeout=max(0.01, seconds))
            except subprocess.TimeoutExpired:
                code = 124
            finally:
                with suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                proc.wait()
            result = {
                "exit_code": code,
                **_read_output(log, observation_limit or CONSOLE_OUTPUT_BYTES),
            }
            if observation_limit is not None:
                result["diagnostics"] = _read_output(diagnostics, CONSOLE_OUTPUT_BYTES)
            return result


class TestBridge:
    def __init__(
        self,
        root: Path,
        archive: Path,
        deadline_epoch: float,
        measure: Callable[[str, float], Awaitable[dict[str, Any]]],
        *,
        reviewer_private_paths: tuple[Path, ...] = (),
    ):
        self.fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        self.root = root
        self.reviewer_private_paths = reviewer_private_paths
        self.measure = measure
        self.selected_measure: (
            Callable[[dict[str, Any], float], Awaitable[dict[str, Any]]] | None
        ) = None
        self.deadline_epoch = deadline_epoch
        self.archive = archive
        self.before_receipt_publish: Callable[[Path, str], None] | None = None
        self.measurements_closed = False
        self.ids: set[str] = set()
        if self.interface_files():
            os.close(self.fd)
            raise ValueError(
                "test interface path collides with the supplied repository"
            )
        self.watch = select.kqueue() if hasattr(select, "kqueue") else None
        if self.watch is None:
            return
        self.watch.control(
            [
                select.kevent(
                    self.fd,
                    filter=select.KQ_FILTER_VNODE,
                    flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                    fflags=select.KQ_NOTE_WRITE,
                )
            ],
            0,
            0,
        )

    def interface_files(self) -> list[str]:
        return [
            n
            for n in os.listdir(self.fd)
            if n.startswith((REQUEST, RESPONSE, SELECTION))
        ]

    def close(self) -> None:
        try:
            for name in self.interface_files():
                with suppress(FileNotFoundError):
                    os.unlink(name, dir_fd=self.fd)
        finally:
            if self.watch is not None:
                self.watch.close()
            os.close(self.fd)

    def read_request(self) -> str | None:
        # The ID is in the fresh filename. Native atomic file creation wakes
        # kqueue even before a fast provider can issue its next Read.
        for name in sorted(self.interface_files()):
            if not name.startswith(REQUEST):
                continue
            token = name.removeprefix(REQUEST)
            if token in self.ids:
                continue
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", token):
                continue
            info = os.stat(name, dir_fd=self.fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError("invalid public-test request file")
            return token
        return None

    def selected_request(self, token: str) -> tuple[Any, str] | None:
        try:
            fd = os.open(
                SELECTION + token,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=self.fd,
            )
        except FileNotFoundError:
            return None
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_size > 90000
            ):
                raise ValueError("invalid public test selection file")
            raw = stream.read()
        selection = json.loads(raw)
        # Only safe JSON can be carried into the host receipt and the read-only reviewer input.
        planning_json(selection).encode("utf-8")
        return selection, hashlib.sha256(raw).hexdigest()

    def publish(self, value: dict[str, Any]) -> None:
        name = ".workflow-result-" + uuid4().hex
        fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=self.fd)
        with os.fdopen(fd, "w") as f:
            # The full runtime grants are sealed in the host archive for replay.
            visible = (
                {k: v for k, v in value.items() if k != "runtime"}
                if self.reviewer_private_paths
                else value
            )
            json.dump(visible, f, ensure_ascii=False)
        os.replace(
            name, RESPONSE + value["request_id"], src_dir_fd=self.fd, dst_dir_fd=self.fd
        )

    async def serve(
        self, adapter: RuntimeAdapter, turn: TurnHandle, done: asyncio.Event
    ) -> None:
        while not done.is_set() and not self.measurements_closed:
            token = self.read_request()
            if token and token not in self.ids:
                self.ids.add(token)
                group = adapter.turn_process_group(turn)
                if group is None:
                    raise ValueError(
                        "no active native process for the public-test request"
                    )
                # The child performs native inference and tools. Suspend its group
                # while the independent host runs the test and posts its result.
                os.killpg(group, signal.SIGSTOP)
                try:
                    left = self.deadline_epoch - time.time()
                    if left <= 0:
                        raise TimeoutError("arm deadline reached")
                    started = time.time()
                    parsed = None
                    try:
                        parsed = self.selected_request(token)
                        if parsed is not None and not isinstance(parsed[0], dict):
                            raise ValueError("expected a structured public selection")
                    except (ValueError, TypeError, OSError, RecursionError) as error:
                        result = {
                            "kind": "rejected_public_selection",
                            "status": "unverified",
                            "exit_code": None,
                            "output": str(error),
                        }
                    else:
                        if parsed is None:
                            result = await self.measure(token, left)
                        elif self.selected_measure:
                            result = await self.selected_measure(parsed[0], left)
                        else:
                            result = {
                                "kind": "rejected_public_selection",
                                "status": "unverified",
                                "exit_code": None,
                                "output": "No registered public Python test runtime",
                            }

                    if (
                        parsed is not None
                        and result.get("kind") == "rejected_public_selection"
                    ):
                        result.update(
                            selection=parsed[0],
                            request_file_sha256=parsed[1],
                            selection_sha256=hashlib.sha256(
                                planning_json(parsed[0]).encode()
                            ).hexdigest(),
                        )
                    record = {
                        "request_id": token,
                        "started_epoch": started,
                        "finished_epoch": time.time(),
                        **result,
                    }
                    self.archive.mkdir(parents=True, exist_ok=True)
                    path = self.archive / f"{len(self.ids):03d}.json"
                    temp = path.with_suffix(".tmp")
                    data = (
                        json.dumps(record, ensure_ascii=False, indent=2) + "\n"
                    ).encode()
                    temp.write_bytes(data)
                    if self.before_receipt_publish:
                        self.before_receipt_publish(
                            path, hashlib.sha256(data).hexdigest()
                        )
                    temp.replace(path)
                    self.publish(record)
                finally:
                    with suppress(ProcessLookupError):
                        os.killpg(group, signal.SIGCONT)
            elif self.watch is None:
                await asyncio.sleep(0.05)
            else:
                await asyncio.to_thread(self.watch.control, None, 1, 0.25)

    async def during[T](
        self, adapter: RuntimeAdapter, turn: TurnHandle, task: asyncio.Task[T]
    ) -> T:
        """Keep the same implementation turn alive while it requests host checks."""
        done = asyncio.Event()
        service = asyncio.create_task(self.serve(adapter, turn, done))
        try:
            finished, _ = await asyncio.wait(
                (task, service), return_when=asyncio.FIRST_COMPLETED
            )
            if service in finished:
                await service
            return await task
        finally:
            done.set()
            if not task.done():
                await adapter.cancel(turn)
                await task
            await service


def registered_command_bridge(
    root: Path, job: dict[str, Any], archive: Path, deadline_epoch: float
) -> TestBridge:
    protected = [p for p in job["protected_paths"] if p != ".git"]

    async def measure(token: str, left: float) -> dict[str, Any]:
        dirty = _git(
            root,
            "status",
            "--porcelain",
            "--untracked-files=all",
            "--ignored=matching",
            "--",
            *protected,
        )
        if dirty:
            return {
                "exit_code": 125,
                "output": "Registered public test inputs differ from the frozen source.",
            }
        result = await asyncio.to_thread(run_public_test, job, root, left)
        return {"command": job["visible_command"], **result}

    return TestBridge(root, archive, deadline_epoch, measure)
