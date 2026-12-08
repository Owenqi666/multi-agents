"""Persist and reap a macOS attempt's processes by PID and kernel birth timestamp."""

import ctypes
import os
import signal
import subprocess
import time

from cohort import read, save

_PROC = ctypes.CDLL("/usr/lib/libproc.dylib")


class BsdInfo(ctypes.Structure):
    _fields_ = [
        ("header", ctypes.c_uint32 * 12),
        ("comm", ctypes.c_char * 16),
        ("name", ctypes.c_char * 32),
        ("tail", ctypes.c_uint32 * 6),
        ("seconds", ctypes.c_uint64),
        ("micros", ctypes.c_uint64),
    ]


def identity(pid):
    info = BsdInfo()
    size = ctypes.sizeof(info)
    returned = _PROC.proc_pidinfo(pid, 3, 0, ctypes.byref(info), size)
    if returned != size or info.header[3] != pid or info.header[1] == 5:  # SZOMB
        return None
    if info.header[5] != os.getuid():
        return None
    return [pid, info.seconds, info.micros]


def discover(known):
    listing = subprocess.check_output(["/bin/ps", "-axo", "pid=,ppid="], text=True)
    children = {}
    for line in listing.splitlines():
        pid, parent = map(int, line.split())
        children.setdefault(parent, []).append(pid)
    active = {item[0]: item for item in known if identity(item[0]) == item}
    pending = list(active)
    for pid in pending:
        for child in children.get(pid, ()):
            if child not in active and (item := identity(child)):
                active[child] = item
                pending.append(child)
    return list(active.values())


def track(folder, owner):
    path = folder / "owned-processes.json"
    previous = read(path) if path.is_file() else []
    current = discover([owner, *previous])
    if current != previous:
        save(path, current)
    return current


def reap(folder, owner):
    # The root may exit immediately on TERM. Retain every sampled descendant's
    # birth identity and re-scan surviving children before each signal.
    active = track(folder, owner)
    for mode, allowance in ((signal.SIGTERM, 2.0), (signal.SIGKILL, 5.0)):
        if not active:
            return
        for pid, sec, usec in reversed(active):
            if identity(pid) == [pid, sec, usec]:
                try:
                    os.kill(pid, mode)
                except ProcessLookupError:
                    pass
        until = time.monotonic() + allowance
        while active and time.monotonic() < until:
            time.sleep(0.05)
            active = track(folder, owner)
    if active:
        raise RuntimeError(f"Owned processes still live in {folder}: {active}")
