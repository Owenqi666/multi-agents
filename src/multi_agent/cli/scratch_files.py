"""Write only exact, reviewed names below a host-owned scratch directory."""

import hashlib
import os
import stat
import unicodedata
from collections.abc import Iterator
from contextlib import contextmanager
from itertools import pairwise
from pathlib import Path, PurePosixPath
from typing import Any

_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_LIMIT = 8 * 1024 * 1024


def concrete_parts(name: str) -> tuple[str, ...]:
    parts = tuple(name.split("/"))
    if (
        PurePosixPath(name).is_absolute()
        or any(part in ("", ".", "..") or part.casefold() == ".git" for part in parts)
        or any(ord(ch) < 32 or ch in "\\*?[]" for ch in name)
    ):
        raise ValueError("scratch artifacts require exact relative file paths")
    return parts


def check_scope(names: tuple[str, ...]) -> None:
    paths = []
    for name in names:
        parts = concrete_parts(name)
        paths.append(tuple(unicodedata.normalize("NFC", p).casefold() for p in parts))
    ordered = sorted(paths)
    if not ordered or any(b[: len(a)] == a for a, b in pairwise(ordered)):
        raise ValueError("scratch scope is empty or contains colliding files")


@contextmanager
def directory_fd(path: Path, identity: tuple[int, int] | None = None) -> Iterator[int]:
    """Walk from / without following any link. Optionally require the recorded inode."""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("invalid scratch directory")
    fd = os.open("/", _DIR)
    try:
        for part in path.parts[1:]:
            child = os.open(part, _DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        info = os.fstat(fd)
        if identity is not None and (info.st_dev, info.st_ino) != identity:
            raise ValueError("scratch directory identity changed")
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _file_parent(
    root: Path, name: str, create: bool, identity: tuple[int, int] | None
) -> Iterator[tuple[int, str]]:
    *dirs, leaf = concrete_parts(name)
    with directory_fd(root, identity) as owned:
        fd = os.dup(owned)
        try:
            for part in dirs:
                if create:
                    try:
                        os.mkdir(part, 0o700, dir_fd=fd)
                    except FileExistsError:
                        pass
                child = os.open(part, _DIR, dir_fd=fd)
                os.close(fd)
                fd = child
            yield fd, leaf
        finally:
            os.close(fd)


def publish_file(
    root: Path, name: str, content: bytes, identity: tuple[int, int] | None = None
) -> None:
    if len(content) > _LIMIT:
        raise ValueError("scratch artifact exceeds the delivery size limit")
    with _file_parent(root, name, True, identity) as (directory, leaf):
        fd = os.open(
            leaf,
            os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY,
            0o400,
            dir_fd=directory,
        )
        with os.fdopen(fd, "wb") as out:
            out.write(content)
            out.flush()
            os.fsync(out.fileno())
        os.fsync(directory)


def read_artifact(
    root: Path,
    name: str,
    identity: tuple[int, int] | None = None,
    *,
    readonly: bool = False,
) -> bytes:
    with _file_parent(root, name, False, identity) as (directory, leaf):
        fd = os.open(
            leaf, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory
        )
        with os.fdopen(fd, "rb") as f:
            current = os.fstat(f.fileno())
            if (
                not stat.S_ISREG(current.st_mode)
                or current.st_nlink != 1
                or current.st_size > _LIMIT
            ):
                raise ValueError("scratch artifact is not one bounded regular file")
            if readonly and (
                stat.S_IMODE(current.st_mode) != 0o400 or current.st_uid != os.getuid()
            ):
                raise ValueError("scratch artifact ownership or read-only mode changed")
            data = f.read(_LIMIT + 1)
            after = os.stat(leaf, dir_fd=directory, follow_symlinks=False)

            def unchanged(info: os.stat_result) -> tuple[int, ...]:
                return (
                    info.st_dev,
                    info.st_ino,
                    info.st_mode,
                    info.st_nlink,
                    info.st_size,
                    info.st_mtime_ns,
                    info.st_ctime_ns,
                )

            if unchanged(current) != unchanged(after) or len(data) != after.st_size:
                raise ValueError("scratch artifact changed during verification")
    return data


def inspect_file(
    root: Path,
    name: str,
    identity: tuple[int, int] | None = None,
    *,
    readonly: bool = False,
) -> dict[str, Any]:
    data = read_artifact(root, name, identity, readonly=readonly)
    return {
        "path": name,
        "bytes": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def inspect_files(
    root: Path,
    scope: tuple[str, ...],
    identity: tuple[int, int] | None = None,
    *,
    readonly: bool = False,
) -> list[dict[str, Any]]:
    check_scope(scope)
    expected_dirs = {str(p) for name in scope for p in PurePosixPath(name).parents}
    for directory, dirs, files in os.walk(root, followlinks=False):
        here = Path(directory)
        for child in dirs:
            path = here / child
            if path.is_symlink() or str(path.relative_to(root)) not in expected_dirs:
                raise ValueError("undeclared scratch artifact directory")
        if any(str((here / p).relative_to(root)) not in scope for p in files):
            raise ValueError("undeclared scratch artifact file")
    return [
        inspect_file(root, name, identity, readonly=readonly) for name in sorted(scope)
    ]
