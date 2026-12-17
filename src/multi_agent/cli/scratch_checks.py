"""Run frozen named checks, import probes and delivered scanners in a host-owned sandbox."""

from __future__ import annotations

import hashlib
import json
import os
import re
import selectors
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from multi_agent.core.tasks import NamedCommand

from .scratch_files import concrete_parts

_PREVIEW_LIMIT = 256 * 1024
_RAW_LIMIT = 8 * 1024 * 1024


def _sha(path: Path) -> str:
    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("scratch runtime hash requires a regular file")
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        after = os.fstat(stream.fileno())
        if before.st_size != after.st_size or before.st_ctime_ns != after.st_ctime_ns:
            raise ValueError("scratch runtime file changed while hashing")
        return digest


def capture_scratch_runtime(
    python: str, runtime_read_paths: tuple[str, ...]
) -> dict[str, Any]:
    """Freeze the operator-supplied public interpreter and its approved library trees."""
    executable = Path(python)
    if not executable.is_absolute() or executable != executable.resolve(strict=True):
        raise ValueError("public Python must be a canonical absolute executable")
    if (
        not executable.is_file()
        or not os.access(executable, os.X_OK)
        or not re.fullmatch(r"python(?:3(?:\.\d+)?)?", executable.name)
    ):
        raise ValueError("invalid public Python executable")
    paths = tuple(Path(p) for p in runtime_read_paths)
    if (
        not paths
        or len(set(paths)) != len(paths)
        or not any(executable.is_relative_to(p) for p in paths)
    ):
        raise ValueError("public Python must belong to the granted runtime")
    home = Path.home().resolve()
    secrets = [home / n for n in (".codex", ".claude", ".ssh", ".aws", ".config")]
    trees = []
    for path in paths:
        if (
            not path.is_absolute()
            or path != path.resolve(strict=True)
            or not path.is_dir()
            or home.is_relative_to(path)
            or any(s.is_relative_to(path) or path.is_relative_to(s) for s in secrets)
        ):
            raise ValueError("invalid public runtime read root")
        index = hashlib.sha256()
        info = path.stat()
        for item in sorted(path.rglob("*")):
            mode = item.lstat().st_mode
            if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                raise ValueError(
                    "public runtime trees must contain only real directories and files"
                )
            record = [
                item.relative_to(path).as_posix(),
                mode,
                _sha(item) if stat.S_ISREG(mode) else None,
            ]
            index.update(json.dumps(record, separators=(",", ":")).encode() + b"\n")
        trees.append(
            {
                "path": str(path),
                "identity": [info.st_dev, info.st_ino],
                "sha256": index.hexdigest(),
            }
        )
    info = executable.stat()
    return {
        "python": str(executable),
        "python_sha256": _sha(executable),
        "python_identity": [info.st_dev, info.st_ino],
        "runtime_read_paths": list(runtime_read_paths),
        "trees": trees,
    }


def _program(argv0: str, source: Path, python: Path) -> Path:
    raw = Path(argv0)
    if raw.is_absolute():
        path = raw.resolve(strict=True)
    elif "/" in argv0:
        path = (source / raw).resolve(strict=True)
        if not path.is_relative_to(source):
            raise ValueError("relative scratch check executable escapes its source")
    else:
        candidates = [
            d / raw for d in (Path("/usr/bin"), Path("/bin")) if (d / raw).is_file()
        ]
        if not candidates:
            raise ValueError(f"frozen check executable is unavailable: {argv0}")
        path = candidates[0].resolve(strict=True)
    if not path.is_file() or not (
        path == python
        or any(
            path.is_relative_to(root)
            for root in (source, Path("/usr/bin"), Path("/bin"))
        )
    ):
        raise ValueError(
            "scratch check executable is outside the source and authorized runtime"
        )
    return path


def _collect(
    proc: subprocess.Popen[bytes], deadline: float
) -> tuple[dict[str, bytes], dict[str, Any]]:
    buffers = {name: bytearray() for name in ("stdout", "stderr", "combined")}
    counts = dict.fromkeys(buffers, 0)
    hashes = {name: hashlib.sha256() for name in buffers}
    timed_out = False
    assert proc.stdout is not None and proc.stderr is not None
    with proc.stdout, proc.stderr, selectors.DefaultSelector() as poll:
        poll.register(proc.stdout, selectors.EVENT_READ, "stdout")
        poll.register(proc.stderr, selectors.EVENT_READ, "stderr")
        try:
            while poll.get_map():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                ready = poll.select(min(remaining, 0.1))
                if not ready and proc.poll() is not None:  # An orphan retained a pipe.
                    break
                for key, _ in ready:
                    block = os.read(key.fd, 65536)
                    if not block:
                        poll.unregister(key.fd)
                        continue
                    for name in (key.data, "combined"):
                        counts[name] += len(block)
                        hashes[name].update(block)
                        buffers[name].extend(
                            block[: max(0, _RAW_LIMIT - len(buffers[name]))]
                        )
            eof = not poll.get_map()
            if eof:
                try:
                    proc.wait(timeout=max(0.0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    timed_out = True
        finally:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
    raw = {name: bytes(value) for name, value in buffers.items()}
    code = proc.returncode
    status = "exited"
    if timed_out:
        status = "timed_out"
    elif (
        not eof
        or code < 0
        or code in (126, 127)
        or (code and raw["stderr"].startswith(b"sandbox-exec:"))
    ):
        status = "execution_error"
    facts: dict[str, Any] = {}
    for name in buffers:
        facts[name + "_bytes"] = counts[name]
        facts[name + "_sha256"] = hashes[name].hexdigest()
        facts[name + "_truncated"] = counts[name] > _RAW_LIMIT
    return raw, {
        **facts,
        "exit_code": code,
        "run_status": status,
        "raw_byte_limit": _RAW_LIMIT,
        "output_complete": status == "exited" and counts["combined"] <= _RAW_LIMIT,
        "output": raw["combined"][:_PREVIEW_LIMIT].decode("utf-8", errors="replace"),
        "truncated": counts["combined"] > _PREVIEW_LIMIT,
        "combined_order": "host_observed_chunks",
    }


def _run(
    argv: list[str],
    *,
    source: Path,
    files: Path,
    dependencies: Path | None,
    python: Path,
    runtime_paths: tuple[Path, ...],
    deadline: float,
    registered: bool,
    raw_results: list[dict[str, bytes]] | None,
) -> dict[str, Any]:
    executable = _program(argv[0], source, python)
    if not Path("/usr/bin/sandbox-exec").is_file():
        raise ValueError("scratch checks require an isolated executable on macOS")
    roots = [source, files, *runtime_paths, Path("/usr/bin"), Path("/bin")]
    if dependencies is not None and dependencies.is_dir():
        if dependencies.resolve(strict=True) != dependencies:
            raise ValueError("scratch dependency input path changed")
        roots.append(dependencies)
    quoted = json.dumps
    parents = {parent for root in (*roots, executable) for parent in root.parents}
    profile = (
        '(version 1)(deny default)(import "system.sb")(allow process-exec sysctl-read)'
        + ("(allow process-fork)" if registered else "")
        + "(allow file-read* file-map-executable "
        + " ".join("(subpath " + quoted(str(p)) + ")" for p in roots)
        + " (literal "
        + quoted(str(executable))
        + "))"
        + "(allow file-read-metadata file-test-existence "
        + " ".join("(literal " + quoted(str(p)) + ")" for p in sorted(parents))
        + ")"
        + "(deny network*)(deny file-write*)"
    )
    start = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="ma-scratch-check-") as temporary:
        temp = Path(temporary).resolve(strict=True)
        if registered:
            profile += (
                "(allow file-read* file-write* (subpath " + quoted(str(temp)) + "))"
            )
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(temp) if registered else "/var/empty",
            "TMPDIR": str(temp) if registered else "/var/empty",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "LC_ALL": "C",
            "LANG": "C",
        }
        if dependencies is not None and dependencies.is_dir():
            env["SCRATCH_INPUTS"] = str(dependencies)
        actual = [str(executable), *argv[1:]]
        sha = _sha(executable)
        proc = subprocess.Popen(
            ["/usr/bin/sandbox-exec", "-p", profile, *actual],
            cwd=source,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        )
        raw, result = _collect(proc, deadline)
    if raw_results is not None:
        raw_results.append(raw)
    return {
        "argv": argv,
        "executed_argv": actual,
        "executable": str(executable),
        "executable_sha256": sha,
        "elapsed_seconds": time.monotonic() - start,
        **result,
    }


def run_scratch_checks(
    commands: list[NamedCommand],
    scripts: list[str],
    *,
    source: Path,
    files: Path,
    timeout: float,
    dependencies: Path | None = None,
    runtime: dict[str, Any] | None = None,
    probes: tuple[tuple[str, str], ...] | list[tuple[str, str]] = (),
    raw_results: list[dict[str, bytes]] | None = None,
) -> list[dict[str, Any]]:
    deadline = time.monotonic() + timeout
    runtime_paths: tuple[Path, ...]
    if runtime is None:
        python = Path(sys.executable).resolve(strict=True)
        # Older, ordinary scratch cards use the trusted host interpreter.
        runtime_paths = (Path(sys.base_prefix) / "lib",)
    else:
        if (
            capture_scratch_runtime(
                runtime["python"], tuple(runtime["runtime_read_paths"])
            )
            != runtime
        ):
            raise ValueError("frozen public runtime differs from its host grant")
        python = Path(runtime["python"])
        runtime_paths = tuple(Path(p) for p in runtime["runtime_read_paths"])
    checks = [("registered", cmd.name, list(cmd.argv)) for cmd in commands]
    for name in scripts:
        script = files.joinpath(*concrete_parts(name))
        if script.resolve() != script or not name.endswith(".py"):
            raise ValueError(
                "scanner must be a concrete Python script in its scratch leaf"
            )
        checks.append(
            ("artifact", name, [str(python), "-ISB", str(script), str(source)])
        )
    checks.extend(
        ("probe", name, [str(python), "-ISB", "-c", code, str(source)])
        for name, code in probes
    )
    results = []
    for kind, name, argv in checks:
        start = time.monotonic()
        try:
            if start >= deadline:
                raise TimeoutError("scratch check deadline exhausted before launch")
            outcome = _run(
                argv,
                source=source,
                files=files,
                dependencies=dependencies,
                python=python,
                runtime_paths=runtime_paths,
                deadline=deadline,
                registered=kind == "registered",
                raw_results=raw_results,
            )
        except (OSError, ValueError) as error:
            # A later launcher failure must not discard an earlier native receipt.
            if raw_results is not None:
                raw_results.append({"stdout": b"", "stderr": b"", "combined": b""})
            outcome = {
                "argv": argv,
                "executed_argv": None,
                "executable": None,
                "executable_sha256": None,
                "exit_code": None,
                "run_status": "not_started"
                if isinstance(error, TimeoutError)
                else "launcher_error",
                "launcher_error": str(error),
                "elapsed_seconds": time.monotonic() - start,
                "output": "",
                "output_complete": False,
                "truncated": False,
                "raw_byte_limit": _RAW_LIMIT,
                "combined_order": None,
            }
            for stream in ("stdout", "stderr", "combined"):
                outcome[stream + "_bytes"] = None
                outcome[stream + "_sha256"] = None
                outcome[stream + "_truncated"] = False
        results.append(dict(kind=kind, name=name, **outcome))
    return results
