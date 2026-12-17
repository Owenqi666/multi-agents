"""Both timeouts must keep failing and release the disposable service tree."""

import os
import signal
import subprocess
from pathlib import Path

import pytest
import test_web_offline_samples as samples


class _Recorder:
    pid = 81
    stdout = None
    returncode = None
    waited = False

    def __init__(self):
        self.signals = []
        self.timeout = subprocess.TimeoutExpired("fixture", 0)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass

    def poll(self):
        return self.returncode

    def send_signal(self, number):
        self.signal(self.pid, number)

    def kill(self):
        self.send_signal(signal.SIGKILL)

    def signal(self, pid, number):
        self.signals.append((pid, number))
        if pid == self.pid and number == signal.SIGKILL:
            self.returncode = -number

    def wait(self, timeout=None):
        if self.returncode is None:
            self.timeout.timeout = timeout
            raise self.timeout
        self.waited = True
        return self.returncode

    def communicate(self, input=None, timeout=None):
        self.wait(timeout)
        return "", ""


@pytest.fixture
def recorder(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(samples.RECORDER).parent))
    import offline_env
    import record_samples

    process = _Recorder()
    process.recorder = record_samples
    process.environment = offline_env
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: process)
    monkeypatch.setattr(os, "kill", process.signal)
    monkeypatch.setattr(
        subprocess, "check_output", lambda *a, **kw: "81 50\n82 81\n83 82\n84 50\n"
    )
    monkeypatch.setattr(record_samples, "read_origin", lambda p: "http://127.0.0.1:99")
    return process


@pytest.mark.parametrize("limit", [10, 240])
def test_sample_timeout_reaps_only_its_own_process_tree(recorder, tmp_path, limit):
    with pytest.raises(subprocess.TimeoutExpired) as failure:
        if limit == 10:
            with recorder.recorder.offline_session("accept"):
                pass
        else:
            samples._record_and_compare(tmp_path, "accept")
    assert failure.value is recorder.timeout and failure.value.timeout == limit
    assert {p for p, sig in recorder.signals if sig == signal.SIGKILL} == {81, 82, 83}
    assert all(p != 84 for p, _ in recorder.signals)
    assert recorder.waited


def test_lost_process_listing_still_reaps_the_known_children(recorder, monkeypatch):
    rows = iter(["81 50\n82 81\n84 50\n"])

    def listing(*args, **kwargs):
        if line := next(rows, None):
            return line
        raise OSError("process listing unavailable")

    monkeypatch.setattr(subprocess, "check_output", listing)
    with pytest.raises(OSError, match="process listing unavailable"):
        recorder.environment._hard_stop(recorder)
    assert {p for p, sig in recorder.signals if sig == signal.SIGKILL} == {81, 82}
    assert recorder.waited


def test_already_finished_fixture_is_never_signalled_again(recorder):
    recorder.returncode = 0
    recorder.environment._hard_stop(recorder)
    assert recorder.signals == []


def test_cleanup_error_does_not_replace_the_recording_timeout(
    recorder, tmp_path, monkeypatch
):
    def unavailable(*args, **kwargs):
        raise OSError("no listing")

    monkeypatch.setattr(subprocess, "check_output", unavailable)
    with pytest.raises(subprocess.TimeoutExpired) as failure:
        samples._record_and_compare(tmp_path, "accept")
    assert failure.value is recorder.timeout and failure.value.timeout == 240
    assert recorder.waited
    assert "no listing" in str(getattr(failure.value, "__notes__", ()))


def test_cleanup_listing_has_a_deadline(recorder, monkeypatch):
    def listing(*args, timeout=None, **kwargs):
        assert timeout == 10
        raise subprocess.TimeoutExpired("ps", timeout)

    monkeypatch.setattr(subprocess, "check_output", listing)
    with pytest.raises(subprocess.TimeoutExpired, match="ps"):
        recorder.environment._hard_stop(recorder)
    assert recorder.waited


def test_one_cleanup_error_does_not_abandon_other_children(recorder, monkeypatch):
    attempted = []

    def signal_target(pid, number):
        if number == signal.SIGKILL:
            attempted.append(pid)
            if len(attempted) == 1:
                raise OSError("first child failed")
        recorder.signal(pid, number)

    monkeypatch.setattr(os, "kill", signal_target)
    with pytest.raises(OSError, match="first child failed"):
        recorder.environment._hard_stop(recorder)
    assert set(attempted) == {81, 82, 83}
    assert attempted[-1] == recorder.pid and recorder.waited


def test_stop_error_still_reaps_all_listed_descendants(recorder, monkeypatch):
    def listing(*args, **kwargs):
        return "85 82\n84 50\n82 81\n81 50\n83 81\n"

    def interrupt(pid, number):
        if number == signal.SIGSTOP and pid != recorder.pid:
            raise OSError("cannot pause child")
        recorder.signal(pid, number)

    monkeypatch.setattr(subprocess, "check_output", listing)
    monkeypatch.setattr(os, "kill", interrupt)
    with pytest.raises(OSError, match="cannot pause child"):
        recorder.environment._hard_stop(recorder)
    attempted = [pid for pid, sig in recorder.signals if sig == signal.SIGKILL]
    assert sorted(attempted) == [81, 82, 83, 85]
    assert attempted.index(85) < attempted.index(82)
    assert attempted[-1] == recorder.pid and recorder.waited
    assert all(pid != 84 for pid, _ in recorder.signals)


def test_new_child_in_next_listing_is_reaped(recorder, monkeypatch):
    snapshots = iter(
        ["82 81\n84 50\n", "85 82\n82 81\n84 50\n", "85 82\n82 81\n84 50\n"]
    )
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: next(snapshots))
    recorder.environment._hard_stop(recorder)
    assert [p for p, sig in recorder.signals if sig == signal.SIGSTOP] == [81, 82, 85]
    assert [p for p, sig in recorder.signals if sig == signal.SIGKILL] == [85, 82, 81]
    assert recorder.waited
