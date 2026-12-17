"""Coordinate lock-taking HTTP reads with the active CLI job."""

import fcntl
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Condition
from typing import BinaryIO


def open_journal(path: Path) -> BinaryIO | None:
    """Open only a local private journal. Older jobs may not have one."""
    if path.resolve() != path:
        raise ValueError("invalid activity journal path")
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise ValueError("invalid private activity journal")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def journal_owned(stream: BinaryIO) -> bool:
    try:
        fcntl.flock(stream.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    return False


class ReadGate:
    def __init__(self) -> None:
        self._changed = Condition()
        self._reading = False
        self._closed = False
        self._active_job_id: str | None = None
        self._previous: dict[str, BinaryIO] = {}

    def recover(self, identifier: str, path: Path) -> None:
        """Pin a surviving controller's descriptor without assuming ownership of its process."""
        journal = open_journal(path)
        if journal is not None:
            with self._changed:
                self._previous[identifier] = journal
                if not journal_owned(journal):
                    self._previous.pop(identifier).close()

    def _active(self) -> str | None:
        while self._previous:
            identifier = next(iter(self._previous))
            if journal_owned(self._previous[identifier]):
                return identifier
            self._previous.pop(identifier).close()
        return self._active_job_id

    @property
    def active_job_id(self) -> str | None:
        with self._changed:
            return self._active()

    @contextmanager
    def read(self, *, guarded: bool = True) -> Iterator[bool]:
        if not guarded:
            yield True
            return
        with self._changed:
            self._changed.wait_for(
                lambda: self._closed or self._active() is not None or not self._reading
            )
            allowed = not self._closed and self._active() is None
            if allowed:
                self._reading = True
        try:
            yield allowed
        finally:
            if allowed:
                with self._changed:
                    self._reading = False
                    self._changed.notify_all()

    def begin_job(self, identifier: str) -> None:
        with self._changed:
            self._active_job_id = identifier
            self._changed.notify_all()

    def wait_for_read(self) -> None:
        with self._changed:
            self._changed.wait_for(lambda: not self._reading)

    def stop_reads(self) -> None:
        with self._changed:
            self._closed = True
            for journal in self._previous.values():
                journal.close()
            self._previous.clear()
            self._changed.notify_all()

    def finish_job(self, identifier: str | None = None) -> None:
        with self._changed:
            if identifier is not None and self._active_job_id != identifier:
                return
            self._active_job_id = None
            self._changed.notify_all()
