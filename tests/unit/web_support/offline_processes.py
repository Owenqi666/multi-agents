"""Cleanup shared by the offline sample recorder and its test launchers."""

import os
import signal
import subprocess
from contextlib import ExitStack


def _signal(pid, number):
    try:
        os.kill(pid, number)
    except ProcessLookupError:
        pass


def hard_stop(process):
    if process.poll() is not None:
        return
    # The service, jobs and model runtimes start separate process groups.
    # Stop parents before enumerating children so they cannot dispatch more
    # work or publish a terminal record during a simulated crash.
    known = {process.pid}
    # Register each release before stopping its target. Unwind children first
    # and keep releasing the others even if a listing or signal fails.
    with ExitStack() as cleanup:
        cleanup.callback(process.wait, timeout=10)
        cleanup.callback(_signal, process.pid, signal.SIGKILL)
        _signal(process.pid, signal.SIGSTOP)
        while True:
            rows = subprocess.check_output(
                ["/bin/ps", "-axo", "pid=,ppid="],
                text=True,
                stdin=subprocess.DEVNULL,
                timeout=10,
            )
            parents = [tuple(map(int, row.split())) for row in rows.splitlines()]
            # Register the entire visible tree in parent-first order. A
            # failure pausing one child must not strand its siblings or children.
            pending = []
            while new := {pid for pid, parent in parents if parent in known} - known:
                known.update(new)
                pending.extend(new)
            if not pending:
                break
            for pid in pending:
                cleanup.callback(_signal, pid, signal.SIGKILL)
            for pid in pending:
                _signal(pid, signal.SIGSTOP)


def stop_after_failure(process, failure):
    try:
        hard_stop(process)
    except (OSError, ValueError, subprocess.SubprocessError) as cleanup:
        failure.add_note(f"Offline process cleanup also failed: {cleanup!r}")
