"""Fingerprint used public reference files inside the one-shot test interpreter."""

import hashlib
import os
import sys
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryFile
from typing import Any


def _read_path(args: "tuple[object, ...]", suffixes: "tuple[str, ...]") -> "str | None":
    """Decode an absolute name without collapsing parents across directory links."""
    name, mode, flags = args
    if not isinstance(name, (bytes, str)):
        return None
    if mode is None and isinstance(flags, int) and flags & os.O_WRONLY:
        return None
    if isinstance(mode, str) and "r" not in mode and "+" not in mode:
        return None
    value = os.fsdecode(name)
    if not value.lower().endswith(suffixes):
        return None
    return value if os.path.isabs(value) else os.path.join(os.getcwd(), value)


def observe_runtime_inputs(
    roots: "list[str]", measure: "Callable[[], list[dict[str, Any]]]"
) -> "tuple[list[dict[str, Any]], str | None]":
    """Include the mixed selection's forked pytest worker in the same receipt."""
    if not roots:
        return measure(), None
    prefixes = tuple(os.path.realpath(root).rstrip("/") + "/" for root in roots)

    @lru_cache(maxsize=256)
    def directory_prefix(directory: str) -> "str | None":
        # A registered /private/tmp directory can be read through /tmp on macOS.
        # Resolve the directory before interpreting '..' after a link. Keep
        # the original filename for the checks on the leaf below.
        resolved = os.path.realpath(directory).rstrip("/") + "/"
        return resolved if resolved.startswith(prefixes) else None

    suffixes = (
        ".py",
        ".pyc",
        ".json",
        ".jsonl",
        ".txt",
        ".csv",
        ".tsv",
        ".yaml",
        ".yml",
        ".snap",
    )
    seen: set[str] = set()
    remaining = 32 * 1024 * 1024
    closed = False

    def incomplete() -> None:
        nonlocal closed
        closed = True
        records.write(b"!")

    def opened(event: str, args: "tuple[object, ...]") -> None:
        nonlocal remaining
        if closed or event != "open":
            return
        full = _read_path(args, suffixes)
        if full is None:
            return
        if not full.startswith(prefixes) or "/../" in full:
            directory, filename = os.path.split(full)
            prefix = directory_prefix(directory)
            if prefix is None:
                return
            full = prefix + filename
        else:
            full = os.path.normpath(full)
        if full in seen:
            return
        path = Path(full)
        # Import machinery also tries cache entries which do not exist.
        if not path.is_file():
            return
        seen.add(full)
        try:
            if (
                len(seen) > 1024
                or path.resolve() != path
                or path.stat().st_size > remaining
            ):
                incomplete()
                return
            with path.open("rb") as stream:
                data = stream.read(remaining + 1)
            if len(data) > remaining:
                incomplete()
                return
            remaining -= len(data)
            digest = hashlib.sha256(os.fsencode(full) + b"\0")
            digest.update(data)
            records.write(digest.digest())
        except (OSError, RuntimeError):
            incomplete()

    # The mixed observer forks one worker. A temporary file shares its offset
    # across fork. Neither file names nor file data enter the result packet.
    with TemporaryFile(buffering=0) as records:
        sys.addaudithook(opened)
        try:
            result = measure()
        finally:
            closed = True
        records.seek(0)
        data = records.read(1024 * 32 + 1)
    if len(data) % 32:
        return result, "incomplete"
    if not data:
        return result, None
    parts = {data[i : i + 32] for i in range(0, len(data), 32)}
    return result, hashlib.sha256(b"v1" + b"".join(sorted(parts))).hexdigest()


def observe_data_reads(
    root: "Path",
    tests: "list[str]",
    implementation: "dict[str, list[str]]",
    suffixes: "list[str]",
    measure: "Callable[[], Any]",
) -> "list[Any]":
    """Group reads by the nearest known caller in the one-shot interpreter."""
    selected = {str(root / path) for path in tests}
    targets = {
        str(root / path): set(names) | {"<module>"}
        for path, names in implementation.items()
    }
    prefix = str(root) + os.sep
    endings = tuple(suffixes)
    active = True
    seen: set[bytes] = set()
    limit = 1024
    # Use a shared flag for a partial read even if the test handles an I/O error.
    import mmap

    def opened(event: str, args: "tuple[object, ...]") -> None:
        if not active or event != "open" or incomplete[0]:
            return
        path = _read_path(args, endings)
        if path is None:
            return
        path = os.path.normpath(path)
        if not path.startswith(prefix):
            return
        relative = path[len(prefix) :]
        if not {"tests", "test"}.intersection(relative.split(os.sep)[:-1]):
            return
        try:
            frame = sys._getframe(0).f_back
            while frame is not None:
                caller = frame.f_code
                functions = targets.get(caller.co_filename)
                if (
                    functions and ("*" in functions or caller.co_name in functions)
                ) or caller.co_filename in selected:
                    role = b"T" if caller.co_filename in selected else b"A"
                    key = role + hashlib.sha256(os.fsencode(relative)).digest()
                    if key not in seen:
                        if len(seen) >= limit or records.write(key) != len(key):
                            incomplete[0] = 1
                            return
                        seen.add(key)
                    break
                frame = frame.f_back
        except (OSError, RuntimeError, ValueError):
            incomplete[0] = 1

    # The mixed pytest worker and its parent share the stream offset.
    with TemporaryFile(buffering=0) as records, mmap.mmap(-1, 1) as incomplete:
        sys.addaudithook(opened)
        try:
            checks, digest = measure()
        finally:
            active = False
        records.seek(0)
        data = records.read(limit * 33 + 1)
        if incomplete[0] or len(data) % 33:
            return [checks, digest, None]
    keys = {data[i : i + 33].hex() for i in range(0, len(data), 33)}
    return [checks, digest, sorted(keys)]
