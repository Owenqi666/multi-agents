"""Persist loopback jobs and own their controller processes for one service."""

import asyncio
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import stat
import subprocess
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import Any, BinaryIO
from uuid import uuid4

from multi_agent.adapters.probe.process import ProcessCleanupIncomplete
from multi_agent.adapters.runtime import RuntimeAdapter
from multi_agent.adapters.runtime_decode import RuntimeFailure, strict_json_loads
from multi_agent.cli.runner import _environment_value
from multi_agent.job_activity import FD_ENV

from .gate import ReadGate
from .resources import references
from .workspace import private_directory

PROVIDERS = ("codex", "claude")
ACTION = "environment.refresh"
_ACTIVE_STATES = {"queued", "running", "cancelling"}
_FIELDS = ("cli_version", "logged_in", "models", "model_efforts")
_ARTIFACT = re.compile(r"([0-9a-f]{32})\.(stdout|stderr)")
_CLI_ERROR_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_PREVIEW_BYTES = 64 * 1024
_STDERR_TAIL_BYTES = 8 * 1024
_RECENT_JOBS = 50
_RUNS_VERSION = 1
_RECORD_FIELDS = (
    "args",
    "created_at",
    "started_at",
    "finished_at",
    "cancel_requested_at",
    "stderr_tail",
)


class BusyJob(ValueError):
    pass


class BusyEnvironment(BusyJob):
    pass


class IdempotencyConflict(BusyJob):
    def __init__(self) -> None:
        super().__init__("This submission key already belongs to a different request.")


class BusyCLI(BusyJob):
    def __init__(self, active_job_id: str) -> None:
        super().__init__("A CLI job is already active.")
        self.active_job_id = active_job_id


def _private_file(path: str, flags: int) -> int:
    return os.open(path, flags | os.O_NOFOLLOW, 0o600)


def _private_append(path: str, flags: int) -> int:
    return _private_file(path, flags | os.O_APPEND)


def _intent(
    key: str | None, action: str, args: dict[str, Any] | None
) -> tuple[str, str] | None:
    if key is None:
        return None
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", key):
        raise ValueError("Invalid Idempotency-Key.")
    raw = key.encode("ascii")
    # Hash before redaction. Equal-length goals are distinct and the random
    # client key prevents the saved digest from acting as a plain goal hash.
    body = json.dumps(
        [action, args], sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode()
    return hashlib.sha256(raw).hexdigest(), hashlib.sha256(
        raw + b"\0" + body
    ).hexdigest()


def _record_args(args: dict[str, Any] | None) -> dict[str, Any] | None:
    if args is None:
        return None
    stored = args.copy()
    for field in (
        "original_goal",
        "confirmed_goal",
        "feedback",
        "requirements",
        "diff",
        "question",
    ):
        if field in args:
            stored[field] = {"length": len(args[field])}
    if "declarations" in args:
        stored["declarations"] = {
            name: len(args["declarations"][name])
            for name in ("dependencies", "decisions")
        }
    for field in ("document", "tests", "acceptance"):
        if field in args:
            compact = json.dumps(args[field], ensure_ascii=False, separators=(",", ":"))
            stored[field] = {"length": len(compact)}
    return stored


def _public_job(job: dict[str, Any]) -> dict[str, Any]:
    public = dict.fromkeys(_RECORD_FIELDS) | job
    error = job.get("error")
    public["error_kind"] = _job_error_kind(error["code"]) if error else None
    if job["state"] != "interrupted":
        public.pop("recovery_consultation_id", None)
    return public


def _executable_identity(executable: str | None) -> str | None:
    """Identify the local program for catalog freshness without reading its contents."""
    try:
        if not executable or not (binary := shutil.which(executable)):
            return None
        path = Path(binary).resolve(strict=True)
        info = path.stat()
    except (OSError, RuntimeError, ValueError):
        return None
    stamp = (
        str(path),
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )
    return hashlib.sha256(json.dumps(stamp).encode()).hexdigest()


def _job_error_kind(code: str) -> str:
    if code in {
        "cli_refused",
        "integration_accept_refused",
        "repository_busy",
        "consultation_owner_unknown",
        "consultation_id_in_use",
        "consultation_live",
    }:
        return "refused"
    if code in {"service_interrupted", "job_interrupted"}:
        return "interrupted"
    if code in {"cli_cancelled", "cancelled"}:
        return "cancelled"
    if code == "cli_timeout":
        return "timeout"
    return "failed"


def _cli_result(
    path: Path, exit_code: int, action: str | None = None
) -> tuple[dict[str, Any] | None, dict[str, str] | None]:
    raw = path.read_bytes()
    if not raw.strip() and exit_code:
        if exit_code in (130, -signal.SIGINT):
            return None, {
                "code": "cli_cancelled",
                "message": "The CLI was interrupted.",
            }
        return None, {"code": "cli_failed", "message": "The CLI exited unsuccessfully."}
    try:
        value = strict_json_loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise TypeError("CLI output must be an object")
        if value.get("kind") == "cli_error":
            error = value.get("error")
            if (
                exit_code == 0
                or value.keys() != {"kind", "error"}
                or not isinstance(error, dict)
                or error.keys() != {"code", "message"}
                or not isinstance(code := error["code"], str)
                or not _CLI_ERROR_CODE.fullmatch(code)
                or not isinstance(message := error["message"], str)
                or not message.strip()
            ):
                raise ValueError("CLI error envelope is malformed")
            return None, {"code": code, "message": message}
    except (TypeError, ValueError):
        return None, {
            "code": "invalid_cli_output",
            "message": "The CLI did not return a valid JSON object.",
        }
    # A stopped whole-task operation may still have a useful candidate. Retain
    # that result, but require agreement between the process and this invocation.
    if (
        action in {"project.owner.run", "project.owner.review", "project.owner.work"}
        and value.get("kind") == "project_owner"
        and value.get("scope") == "whole_task"
    ):
        match exit_code, value.get("failure_category"):
            case 130, "cancelled":
                return value, {
                    "code": "cli_cancelled",
                    "message": "The whole-task operation was cancelled.",
                }
            case 1, "timeout":
                return value, {
                    "code": "cli_timeout",
                    "message": "The whole-task operation timed out.",
                }
            case 1, "cleanup_incomplete":
                return value, {
                    "code": "cli_cleanup_incomplete",
                    "message": "The whole-task operation could not confirm cleanup. Check the retained workspace before retrying.",
                }
    return value, None


def _stderr_tail(path: Path) -> str:
    with path.open("rb") as stderr:
        size = os.fstat(stderr.fileno()).st_size
        stderr.seek(max(0, size - _STDERR_TAIL_BYTES))
        return stderr.read(_STDERR_TAIL_BYTES).decode("utf-8", errors="replace")


def _seal_artifact(path: Path, artifact_id: str, stream: str) -> dict[str, Any]:
    with path.open("rb") as artifact:
        return {
            "artifact_id": artifact_id,
            "stream": stream,
            "byte_count": os.fstat(artifact.fileno()).st_size,
            "sha256": hashlib.file_digest(artifact, "sha256").hexdigest(),
        }


def _page(query: dict[str, list[str]]) -> tuple[int, int]:
    options = {"offset": 0, "limit": _PREVIEW_BYTES}
    for name, values in query.items():
        if (
            name not in options
            or len(values) != 1
            or not (values[0].isascii() and values[0].isdecimal())
        ):
            raise ValueError("Expected a single byte offset and page limit.")
        options[name] = int(values[0])
    if not 1 <= options["limit"] <= _PREVIEW_BYTES:
        raise ValueError("Artifact page limit must be between 1 and 65536 bytes.")
    return options["offset"], options["limit"]


def _preview_artifact(
    artifact: BinaryIO, registered: dict[str, Any], offset: int, limit: int
) -> dict[str, Any]:
    digest = hashlib.sha256()
    preview = bytearray()
    size = 0
    for chunk in iter(lambda: artifact.read(_PREVIEW_BYTES), b""):
        digest.update(chunk)
        end = size + len(chunk)
        if size < offset + limit and end > offset:
            preview.extend(chunk[max(0, offset - size) : offset + limit - size])
        size = end
    if registered["byte_count"] != size or registered["sha256"] != digest.hexdigest():
        raise KeyError(registered["artifact_id"])
    next_offset = offset + len(preview)
    return {
        "stream": registered["stream"],
        "text": preview.decode("utf-8", errors="replace"),
        "offset": offset,
        "next_offset": next_offset if next_offset < size else None,
        "byte_count": size,
        "sha256": registered["sha256"],
        "truncated": next_offset < size,
    }


class EnvironmentJobs:
    def __init__(
        self, data_dir: Path, repository: Path, executables: dict[str, str]
    ) -> None:
        self.repository = str(repository)
        self.executables = executables
        self.directory = data_dir / "web-environment"
        private_directory(self.directory)
        self.log_dir = self.directory / "logs"
        private_directory(self.log_dir)
        self.job_root = data_dir / "web-jobs"
        self.state_path = self.directory / "state.json"
        self.lock = Lock()
        self._submission = Lock()
        self.read_gate = ReadGate()
        self.closed = False
        self.active: set[str] = set()
        self.controllers: dict[str, subprocess.Popen[bytes]] = {}
        self.jobs: dict[str, dict[str, Any]] = {}
        self.receipts: dict[str, dict[str, str]] = {}
        self.navigation: dict[tuple[str, str], dict[str, Any]] = {}
        self.environments: dict[str, Any] = dict.fromkeys(PROVIDERS)
        self.environment_sources: dict[str, dict[str, str]] = {}
        owner = self._lock_directory()
        self.owner: int | None = owner
        try:
            self._restore()
            self.pool = ThreadPoolExecutor(max_workers=len(PROVIDERS))
        except BaseException:
            self.read_gate.stop_reads()
            os.close(owner)
            raise

    def _lock_directory(self) -> int:
        lock_fd = os.open(
            self.directory / "owner.lock",
            os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK,
            0o600,
        )
        try:
            if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
                raise ValueError("environment owner lock must be a regular file")
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError(
                    "environment data directory already has a service owner"
                ) from None
        except BaseException:
            os.close(lock_fd)
            raise
        return lock_fd

    def _restore(self) -> None:
        if self.state_path.is_symlink() or (
            self.state_path.exists() and not self.state_path.is_file()
        ):
            raise ValueError("environment state must be a regular file")
        if not self.state_path.exists():
            self._save()
            return
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
            if state["version"] != 1 or state["repository"] != self.repository:
                raise ValueError(
                    "environment data belongs to a different repository or format"
                )
            self.jobs = state["jobs"]
            self.receipts = state.get("receipts", {})
            if not isinstance(self.receipts, dict) or any(
                not re.fullmatch(r"[a-f0-9]{64}", key)
                or not isinstance(entry, dict)
                or entry.keys() != {"job_id", "request_sha256"}
                or not re.fullmatch(r"[a-f0-9]{64}", entry["request_sha256"])
                or self.jobs[entry["job_id"]]["job_id"] != entry["job_id"]
                for key, entry in self.receipts.items()
            ):
                raise ValueError("Invalid job submission receipts.")
            self.environments = state["environments"]
            self.environment_sources = state.get("environment_sources", {})
            if not isinstance(self.environment_sources, dict):
                raise TypeError("Invalid environment check sources.")
            self.navigation = {
                (item["kind"], item["id"]): item for item in state.get("runs", [])
            }
            upgrade_runs = state.get("runs_version", 0) < _RUNS_VERSION
            if upgrade_runs:
                self._upgrade_runs()
        except (KeyError, TypeError, UnicodeError, json.JSONDecodeError):
            raise ValueError("environment state is unreadable") from None
        interrupted = False
        for identifier, job in self.jobs.items():
            if job["state"] in _ACTIVE_STATES:
                interrupted = True
                job.update(
                    state="interrupted",
                    error={
                        "code": "service_interrupted",
                        "message": "The previous service stopped before observing a result.",
                    },
                )
            if (
                job["state"] == "interrupted"
                and job["action"] != ACTION
                and re.fullmatch(r"[a-f0-9]{32}", identifier)
            ):
                self.read_gate.recover(
                    identifier, self.job_root / identifier / "activity.jsonl"
                )
        if interrupted or upgrade_runs:
            self._save()

    def _upgrade_runs(self) -> None:
        timestamps = {key: row["updated_at"] for key, row in self.navigation.items()}
        for key, timestamp in timestamps.items():
            self._register_run(self.navigation[key], timestamp)

        for job in sorted(
            self.jobs.values(), key=lambda job: job.get("finished_at") or ""
        ):
            if job["result"] is None:
                continue
            finished_at = job.get("finished_at")
            if finished_at is None:
                # Older job records only kept their time on registered runs.
                related = (
                    timestamps.get((item["kind"], item["id"]))
                    for item in job.get("resources", ())
                )
                finished_at = min(
                    (timestamp for timestamp in related if timestamp is not None),
                    default=None,
                )
            for item in references(job["action"], job["result"]):
                timestamp = timestamps.get((item["kind"], item["id"]), finished_at)
                if timestamp is not None:
                    self._register_run(item, timestamp)

    def _save(self) -> None:
        state = {
            "version": 1,
            "repository": self.repository,
            "jobs": self.jobs,
            "environments": self.environments,
            "runs": list(self.navigation.values()),
            "runs_version": _RUNS_VERSION,
        }
        if self.receipts:
            state["receipts"] = self.receipts
        if self.environment_sources:
            state["environment_sources"] = self.environment_sources
        with NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=self.directory, delete=False
        ) as output:
            temporary = Path(output.name)
            try:
                json.dump(state, output, allow_nan=False)
                output.flush()
                os.fsync(output.fileno())
                os.replace(temporary, self.state_path)
            finally:
                temporary.unlink(missing_ok=True)

    def close(self) -> None:
        with self.lock:
            self.closed = True
            self.read_gate.stop_reads()
            for identifier, controller in self.controllers.items():
                if (
                    self.jobs[identifier]["state"] == "running"
                    and controller.poll() is None
                ):
                    self._signal_cancel(identifier, controller)
        # Retain ownership until workers and admitted reads finish and any
        # submission can clean up its private inputs, even if close is retried.
        self.pool.shutdown(wait=True)
        self.read_gate.wait_for_read()
        with self._submission, self.lock:
            if self.active or self.controllers:
                raise RuntimeError("job workers are still active")
            owner, self.owner = self.owner, None
            if owner is not None:
                os.close(owner)

    def view(self) -> dict[str, Any]:
        with self.lock:
            return self.environments.copy()

    def environment_checks(self) -> dict[str, Any]:
        """Latest check per provider, including unsuccessful or unfinished checks."""
        return self.workspace_environments()[1]

    def workspace_environments(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """Read the last successes and the latest checks from one job snapshot."""
        with self.lock:
            environments = self.environments.copy()
            checks = environments.copy()
            sources = self.environment_sources.copy()
            pending = set(PROVIDERS)
            for job in reversed(self.jobs.values()):
                if job["action"] != ACTION or not job.get("args"):
                    continue
                provider = job["args"]["provider"]
                if provider not in pending:
                    continue
                if job.get("result") != environments.get(provider):
                    sources.pop(provider, None)
                checks[provider] = {
                    **(job.get("result") or {}),
                    "job_id": job["job_id"],
                    "state": job["state"],
                    "error": job["error"],
                }
                pending.remove(provider)
                if not pending:
                    break
        # Keep old successes visible as history. Resolve paths outside the job
        # lock. A check without a matching program cannot supply current options.
        for provider, check in checks.items():
            if (
                check
                and check.get("state", "finished") == "finished"
                and not check.get("error")
            ):
                identity = _executable_identity(self.executables.get(provider))
                if identity is None or sources.get(provider) != {
                    "job_id": check.get("job_id"),
                    "identity": identity,
                }:
                    checks[provider] = {"state": "unknown"}
        return environments, checks

    def get(self, identifier: str) -> dict[str, Any] | None:
        with self.lock:
            job = self.jobs.get(identifier)
            return _public_job(job) if job is not None else None

    def list_jobs(self) -> dict[str, Any]:
        with self.lock:
            # The persisted insertion order breaks ties and orders legacy jobs.
            ordered = sorted(
                self.jobs.values(),
                key=lambda job: job.get("created_at") or "",
            )
            return {
                "items": [
                    _public_job(job)
                    for index, job in enumerate(reversed(ordered))
                    if index < _RECENT_JOBS or job["state"] in _ACTIVE_STATES
                ]
            }

    def runs(self, kind: str | None) -> dict[str, Any]:
        with self.lock:
            items = [
                item.copy()
                for (record_kind, _), item in self.navigation.items()
                if kind is None or record_kind == kind
            ]
        return {
            "items": sorted(items, key=lambda item: item["updated_at"], reverse=True)
        }

    def _register_run(self, item: dict[str, str], updated_at: str) -> None:
        key = item["kind"], item["id"]
        previous = self.navigation.get(key, {})
        fallback_label = key[0].replace("-", " ").capitalize()
        label = previous.get("label")
        if not label or label in (key[1], fallback_label):
            label = item.get("label")
        if not label or label == key[1]:
            label = fallback_label
        self.navigation[key] = {
            "kind": key[0],
            "id": key[1],
            "label": label,
            "parent_id": item.get("parent_id", previous.get("parent_id")),
            "updated_at": updated_at,
        }
        scope = item.get("scope", previous.get("scope"))
        if scope:
            self.navigation[key]["scope"] = scope

    def _replay(self, intent: tuple[str, str] | None) -> dict[str, str] | None:
        # Called under the service lock. A 202 is the original submission
        # receipt. GET /api/jobs/{id} always supplies its current state.
        if intent is None or (entry := self.receipts.get(intent[0])) is None:
            return None
        if entry["request_sha256"] != intent[1]:
            raise IdempotencyConflict
        return {"job_id": entry["job_id"], "state": "queued"}

    def _accept(
        self,
        identifier: str,
        action: str,
        args: dict[str, Any] | None,
        intent: tuple[str, str] | None = None,
    ) -> None:
        job: dict[str, Any] = {
            **dict.fromkeys(_RECORD_FIELDS),
            "job_id": identifier,
            "action": action,
            "args": _record_args(args),
            "state": "queued",
            "created_at": datetime.now(UTC).isoformat(),
            "exit_code": None,
            "result": None,
            "error": None,
            "resources": [],
        }
        if action == "project.consult":
            job["recovery_consultation_id"] = f"consultation-{identifier}"
        if intent is not None:
            # A provider check may have claimed the same key during CLI preparation.
            key, digest = intent
            if key in self.receipts:
                raise IdempotencyConflict
            self.receipts[key] = {"job_id": identifier, "request_sha256": digest}
        self.jobs[identifier] = job
        try:
            self._save()
        except BaseException:
            del self.jobs[identifier]
            if intent is not None:
                del self.receipts[intent[0]]
            raise

    def _schedule(
        self, identifier: str, worker: Callable[..., None], *args: Any
    ) -> None:
        # The service lock covers submission. A queued callback cannot start until
        # we know whether submit returned or raised after enqueueing it.
        try:
            self.pool.submit(worker, *args)
        except BaseException as exc:
            job = self.jobs[identifier]
            if job["action"] == ACTION:
                self.active.discard(job["args"]["provider"])
            else:
                self.read_gate.finish_job(identifier)
            message = "The job could not be scheduled. No controller was launched."
            self._interrupt(identifier, "job_interrupted", message)
            self._save()
            if isinstance(exc, RuntimeError):
                raise BusyJob(message) from exc
            raise

    def start(self, provider: str, *, key: str | None = None) -> dict[str, str]:
        args = {"provider": provider}
        intent = _intent(key, ACTION, args)
        with self.lock:
            if replay := self._replay(intent):
                return replay
            if self.closed or provider in self.active:
                raise BusyEnvironment(
                    "An environment check cannot start for this provider now."
                )
            identifier = uuid4().hex
            self._accept(identifier, ACTION, args, intent)
            self.active.add(provider)
            self._schedule(identifier, self._run, provider, identifier)
        return {"job_id": identifier, "state": "queued"}

    def start_cli(
        self,
        action: str,
        prepare: Callable[[Path], list[str]],
        *,
        args: dict[str, Any] | None = None,
        key: str | None = None,
    ) -> dict[str, str]:
        intent = _intent(key, action, args)
        with self._submission:
            with self.lock:
                if replay := self._replay(intent):
                    return replay
                if self.closed:
                    raise BusyJob("The service is closing.")
            active = self.read_gate.active_job_id
            if active is not None:
                raise BusyCLI(active)
            private_directory(self.job_root)
            identifier = uuid4().hex
            directory = self.job_root / identifier
            directory.mkdir(mode=0o700)
            try:
                input_dir = directory / "input"
                input_dir.mkdir(mode=0o700)
                with self.read_gate.read(
                    guarded=action in {"project.stage.integrate", "plan.retry"}
                ) as allowed:
                    if not allowed:
                        raise BusyJob("The service is closing.")
                    argv = prepare(input_dir)
                with self.lock:
                    if self.closed:
                        raise BusyJob("The service is closing.")
                    self._accept(identifier, action, args, intent)
                    self.read_gate.begin_job(identifier)
                    self._schedule(
                        identifier, self._run_cli, identifier, argv, directory
                    )
            except BaseException:
                shutil.rmtree(directory)
                raise
        return {"job_id": identifier, "state": "queued"}

    def _signal_cancel(
        self, identifier: str, controller: subprocess.Popen[bytes]
    ) -> None:
        job = self.jobs[identifier]
        job.update(
            state="cancelling", cancel_requested_at=datetime.now(UTC).isoformat()
        )
        try:
            self._save()
        except OSError:
            job.update(state="running", cancel_requested_at=None)
            raise
        controller.send_signal(signal.SIGINT)

    def cancel(self, identifier: str) -> dict[str, str]:
        with self.lock:
            job = self.jobs[identifier]
            controller = self.controllers.get(identifier)
            if (
                job["state"] != "running"
                or controller is None
                or controller.poll() is not None
            ):
                raise BusyJob(
                    "The service does not control a cancellable process for this job."
                )
            self._signal_cancel(identifier, controller)
        return {"job_id": identifier, "state": "cancelling"}

    def _run_cli(self, identifier: str, argv: list[str], directory: Path) -> None:
        claimed = False
        controller = None
        exit_code = None
        result = None
        error = None
        stderr_tail = None
        artifacts: list[dict[str, Any]] = []
        try:
            self.read_gate.wait_for_read()
            with self.lock:
                if self.jobs[identifier]["state"] != "queued":
                    return
                claimed = True
                action = self.jobs[identifier]["action"]
                if self.closed:
                    self._interrupt(
                        identifier,
                        "service_interrupted",
                        "The service stopped before launching the job.",
                    )
                    self._save()
                    return
                self.jobs[identifier].update(
                    state="running", started_at=datetime.now(UTC).isoformat()
                )
                self._save()
                with (
                    open(directory / "stdout", "xb", opener=_private_file) as stdout,
                    open(directory / "stderr", "xb", opener=_private_file) as stderr,
                    open(
                        directory / "activity.jsonl", "xb", opener=_private_append
                    ) as activity,
                ):
                    descriptor = activity.fileno()
                    fcntl.flock(descriptor, fcntl.LOCK_EX)
                    controller = subprocess.Popen(
                        argv,
                        cwd=directory / "input",
                        env=os.environ | {FD_ENV: str(descriptor)},
                        pass_fds=(descriptor,),
                        stdin=subprocess.DEVNULL,
                        stdout=stdout,
                        stderr=stderr,
                        start_new_session=True,
                    )
                self.controllers[identifier] = controller
            exit_code = controller.wait()
            stderr_tail = _stderr_tail(directory / "stderr")
            result, error = _cli_result(directory / "stdout", exit_code, action)
            artifacts = [
                _seal_artifact(directory / stream, f"{identifier}.{stream}", stream)
                for stream in ("stdout", "stderr")
            ]
        except (OSError, ValueError, subprocess.SubprocessError):
            error = (
                {"code": "cli_launch_failed", "message": "The CLI did not start."}
                if controller is None
                else {
                    "code": "cli_io_failed",
                    "message": "The CLI output could not be saved.",
                }
            )
        finally:
            if controller is not None and exit_code is None:
                exit_code = controller.wait()
            if claimed:
                with self.lock:
                    self.controllers.pop(identifier, None)
                    try:
                        if self.jobs[identifier]["state"] != "interrupted":
                            self._finish_cli(
                                identifier,
                                exit_code,
                                result,
                                error,
                                artifacts,
                                stderr_tail,
                            )
                    finally:
                        self.read_gate.finish_job(identifier)

    def _finish_cli(
        self,
        identifier: str,
        exit_code: int | None,
        result: dict[str, Any] | None,
        error: dict[str, str] | None,
        artifacts: list[dict[str, Any]],
        stderr_tail: str | None,
    ) -> None:
        job = self.jobs[identifier]
        now = datetime.now(UTC).isoformat()
        job.update(
            finished_at=now,
            exit_code=exit_code,
            artifacts=artifacts,
            stderr_tail=stderr_tail,
        )
        before = self.navigation.copy()
        try:
            records = references(job["action"], result) if result is not None else []
            resources = [{"kind": item["kind"], "id": item["id"]} for item in records]
            for item in records:
                self._register_run(item, now)
        except (
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            IndexError,
            RuntimeError,
        ):
            self.navigation = before
            self._interrupt(
                identifier,
                "job_interrupted",
                "The CLI returned an inconsistent resource receipt.",
            )
        else:
            job.update(
                state="finished", result=result, error=error, resources=resources
            )
        try:
            self._save()
        except OSError:
            self.navigation = before
            job["artifacts"] = []
            job["resources"] = []
            self._interrupt(
                identifier, "state_write_failed", "The CLI result could not be saved."
            )

    def read_artifact(
        self, artifact_id: str, query: dict[str, list[str]]
    ) -> dict[str, Any] | None:
        match = _ARTIFACT.fullmatch(artifact_id)
        if match is None:
            return None
        identifier, stream = match.groups()
        with self.lock:
            job = self.jobs.get(identifier)
            registered = next(
                (
                    item
                    for item in (job or {}).get("artifacts", [])
                    if item["artifact_id"] == artifact_id
                ),
                None,
            )
        if registered is None:
            raise KeyError(artifact_id)
        offset, limit = _page(query)
        path = self.job_root / identifier / stream
        try:
            if path.resolve(strict=True) != path:
                raise KeyError(artifact_id)
            fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, "rb") as artifact:
                if not stat.S_ISREG(os.fstat(artifact.fileno()).st_mode):
                    raise KeyError(artifact_id)
                preview = _preview_artifact(artifact, registered, offset, limit)
        except OSError:
            raise KeyError(artifact_id) from None
        return preview

    def _interrupt(self, identifier: str, code: str, message: str) -> None:
        self.jobs[identifier].update(
            state="interrupted", result=None, error={"code": code, "message": message}
        )

    def _run(self, provider: str, identifier: str) -> None:
        with self.lock:
            if self.jobs[identifier]["state"] != "queued":
                return
            self.jobs[identifier].update(
                state="running", started_at=datetime.now(UTC).isoformat()
            )
        result = None
        try:
            with self.lock:
                self._save()
            identity = _executable_identity(self.executables.get(provider))
            fields, error = self._observe(provider, identifier)
            if identity != _executable_identity(self.executables.get(provider)):
                identity = None
            result = {
                "provider": provider,
                "observed_at": datetime.now(UTC).isoformat(),
                "source": "runtime_environment_check",
                **fields,
                "error": error,
            }
        finally:
            with self.lock:
                previous = self.environments[provider]
                sources = self.environment_sources.copy()
                try:
                    if result is None:
                        self._interrupt(
                            identifier,
                            "job_interrupted",
                            "The environment job stopped without a result.",
                        )
                    else:
                        self.jobs[identifier].update(
                            state="finished",
                            finished_at=datetime.now(UTC).isoformat(),
                            result=result,
                            error=error,
                        )
                        if error is None:
                            if identity is None:
                                self.environment_sources.pop(provider, None)
                            else:
                                self.environment_sources[provider] = {
                                    "job_id": identifier,
                                    "identity": identity,
                                }
                            self.environments[provider] = result
                    self._save()
                except OSError:
                    self.environments[provider] = previous
                    self.environment_sources = sources
                    self._interrupt(
                        identifier,
                        "state_write_failed",
                        "The environment job could not be saved.",
                    )
                finally:
                    self.active.remove(provider)

    def _observe(
        self, provider: str, identifier: str
    ) -> tuple[dict[str, Any], dict[str, str] | None]:
        try:
            adapter = RuntimeAdapter(
                provider,
                executable=self.executables[provider],
                timeout=30,
                log_dir=self.log_dir / identifier,
            )
            fields = _environment_value(asyncio.run(adapter.check_environment()))
        except RuntimeFailure as failure:
            return dict.fromkeys(_FIELDS), {
                "code": failure.event.failure_category or "environment_check_failed",
                "message": "Runtime environment check failed.",
            }
        except ProcessCleanupIncomplete:
            return dict.fromkeys(_FIELDS), {
                "code": "environment_cleanup_incomplete",
                "message": "Runtime environment check did not confirm process cleanup.",
            }
        except (
            RuntimeError,
            OSError,
            ValueError,
            TypeError,
            KeyError,
            asyncio.CancelledError,
        ):
            # This is the runtime boundary of a submitted HTTP job. Even an
            # unexpected adapter failure must produce a result the client can read.
            return dict.fromkeys(_FIELDS), {
                "code": "environment_check_failed",
                "message": "Runtime environment check failed.",
            }
        return fields, None
