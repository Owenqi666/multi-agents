"""Native stream integrity, denial of unregistered programs, deadlines and runtime identity."""

import hashlib
import shutil
import sys
from pathlib import Path

import pytest

from multi_agent.cli.scratch_checks import capture_scratch_runtime, run_scratch_checks
from multi_agent.core.tasks import NamedCommand


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Seatbelt runner")
def test_raw_bytes_remain_separate_and_truncated_output_is_never_complete(tmp_path):
    root = tmp_path.resolve()
    # Exercise the real 8 MiB publication cap and the independent 256 KiB preview.
    argv = (
        "-ISB",
        "-c",
        (
            "import sys; sys.stdout.buffer.write(b'z' * (8*1024*1024+1)); "
            "sys.stdout.flush(); sys.stderr.buffer.write(b'bad utf8: \\xff')"
        ),
    )
    raw = []
    (check,) = run_scratch_checks(
        [NamedCommand("oversized", sys.executable, argv)],
        [],
        source=root,
        files=root,
        timeout=15,
        raw_results=raw,
    )
    assert check["run_status"] == "exited" and check["exit_code"] == 0
    assert (
        check["stdout_truncated"]
        and check["truncated"]
        and not check["output_complete"]
    )
    assert len(check["output"]) == 256 * 1024
    assert check["stdout_bytes"] == 8 * 1024 * 1024 + 1
    assert raw[0]["stdout"] == b"z" * (8 * 1024 * 1024)
    assert check["stdout_sha256"] == hashlib.sha256(raw[0]["stdout"] + b"z").hexdigest()
    assert raw[0]["stderr"] == b"bad utf8: \xff"
    assert check["stderr_sha256"] == hashlib.sha256(raw[0]["stderr"]).hexdigest()


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS Seatbelt runner")
def test_later_launch_failure_and_spent_deadline_preserve_earlier_receipts(tmp_path):
    root = tmp_path.resolve() / "source"
    root.mkdir()
    unapproved = tmp_path / "host_program"
    unapproved.write_text("#!/bin/sh\necho should-not-run\n")
    unapproved.chmod(0o700)
    commands = [
        NamedCommand("earlier", "/bin/echo", ("first",)),
        NamedCommand("unapproved", str(unapproved), ()),
        NamedCommand(
            "wait", sys.executable, ("-ISB", "-c", "import time;time.sleep(60)")
        ),
        NamedCommand("after-deadline", "/bin/echo", ("never",)),
    ]
    raw = []
    first, refused, waited, skipped = run_scratch_checks(
        commands,
        [],
        source=root,
        files=root,
        timeout=2,
        raw_results=raw,
    )
    assert (
        first["output_complete"]
        and first["exit_code"] == 0
        and raw[0]["stdout"] == b"first\n"
    )
    assert (
        refused["run_status"] == "launcher_error"
        and "outside" in refused["launcher_error"]
    )
    assert waited["run_status"] == "timed_out" and waited["exit_code"] != 0
    assert skipped["run_status"] == "not_started" and skipped["executed_argv"] is None
    for index, result in ((1, refused), (3, skipped)):
        assert result["exit_code"] is None and not result["output_complete"]
        assert result["stdout_bytes"] is None and result["stdout_sha256"] is None
        assert raw[index] == {"stdout": b"", "stderr": b"", "combined": b""}


def test_grant_rechecks_approved_files_and_rejects_library_redirects(tmp_path):
    root = tmp_path.resolve()
    binary = root / "public" / "bin" / f"python3.{sys.version_info.minor}"
    binary.parent.mkdir(parents=True)
    shutil.copy2(Path(sys.executable).resolve(), binary)
    libraries = root / "public-libraries"
    libraries.mkdir()
    dep = libraries / "dependency.py"
    dep.write_text("number=1\n")
    paths = (str(binary.parent.parent), str(libraries))
    frozen = capture_scratch_runtime(str(binary), paths)
    assert frozen["python_sha256"] == hashlib.sha256(binary.read_bytes()).hexdigest()
    assert frozen["runtime_read_paths"] == list(paths)
    dep.write_text("number=2\n")
    with pytest.raises(ValueError, match="differs"):
        run_scratch_checks([], [], source=root, files=root, timeout=10, runtime=frozen)
    dep.unlink()
    dep.symlink_to(Path(__file__).resolve())
    with pytest.raises(ValueError, match="only real"):
        capture_scratch_runtime(str(binary), paths)
    with pytest.raises(ValueError, match="belong"):
        capture_scratch_runtime(str(binary), (str(libraries),))
