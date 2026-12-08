"""Exercise the registered observation and ordinary console transports in the real public sandbox."""

import json
import sys
import time
from pathlib import Path

import pytest
import test_task_workflow_cli as cli

from multi_agent.cli.behavior_evidence import MAX_BEHAVIOR_BYTES

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin", reason="uses the public Seatbelt"
)


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(cli.REPOSITORY / "scripts/workflow_benchmark"))
    from public_runtime import clean_python

    return clean_python(tmp_path)


@pytest.fixture
def registered(tmp_path, runtime):
    from workbench import Workbench
    from workbench_acceptance_author import materialize_probe

    repo = tmp_path / "repo"
    repo.mkdir()
    cli.git(repo, "init", "-q")
    (repo / "service.py").write_text("def payload(size): return 'x' * size\n")
    cli.git(repo, "add", ".")
    cli.git(repo, "commit", "-qm", "public service")
    candidate = cli.git(repo, "rev-parse", "HEAD")
    bench = Workbench(
        {
            "repo": repo,
            "state_dir": tmp_path,
            "baseline": candidate,
            "deadline_epoch": time.time() + 60,
            "python": sys.executable,
            "visible_command": [str(runtime), "-ISB"],
            "runtime_read_paths": [str(runtime.parent.parent)],
            "forbidden_runtime_paths": [],
            "codex_bin": "unused",
            "claude_bin": "unused",
        }
    )

    def register(size, expected):
        source = (
            "def example():\n"
            "    import os\n"
            "    from service import payload\n"
            "    os.write(1, b'log.' * 10000)\n"
            "    os.write(2, b'ordinary stderr\\n')\n"
            "    print('PUBLIC_OBSERVATIONS=ordinary log line', flush=True)\n"
            f"    payload({size})\n"
        )
        design = {
            "python": source,
            "observations": [
                {
                    "id": "payload",
                    "action": "example",
                    "file": "service.py",
                    "function": "payload",
                    "path": [],
                    "select": "first",
                    "expected_json": json.dumps(expected),
                }
            ],
        }
        registration = tmp_path / "registered"
        registration.mkdir()
        probe = materialize_probe(bench, {"stage_id": "stage"}, registration, design)
        return bench, candidate, probe

    return register


def test_large_observation_survives_noisy_fixture_and_replays_once(
    tmp_path, registered
):
    from direct import CONSOLE_OUTPUT_BYTES
    from workbench_behavior import run_behavior

    value = "x" * 17_450
    bench, candidate, probe = registered(len(value), value)
    folder = tmp_path / "measurement"
    result = run_behavior(bench, "stage", candidate, probe, receipt_dir=folder)
    execution = json.loads((folder / "execution.json").read_bytes())
    assert execution["exit_code"] == 0 and execution["truncated"] is False
    assert 35_000 < execution["output_bytes"] < 36_000
    assert execution["output_bytes"] == len(execution["output"].encode())
    (line,) = execution["output"].splitlines()
    (observed,) = json.loads(line.removeprefix("PUBLIC_OBSERVATIONS="))
    assert observed["name"] == "payload" and observed["actual"] == value
    assert observed["passed"] and result["passed"]
    diagnostics = execution["diagnostics"]
    assert (
        diagnostics["truncated"]
        and len(diagnostics["output"].encode()) == CONSOLE_OUTPUT_BYTES
    )
    assert diagnostics["output"].endswith(
        "ordinary stderr\nPUBLIC_OBSERVATIONS=ordinary log line\n"
    )
    assert json.loads(Path(result["path"]).read_bytes())["checks"] == [observed]

    original_receipt = (folder / "process.json").read_bytes()
    replayed = run_behavior(
        bench, "stage", candidate, probe, receipt_dir=folder, replay_only=True
    )
    assert replayed == result and len(bench.calls) == 1
    assert (folder / "process.json").read_bytes() == original_receipt


def test_truncated_observation_cannot_yield_a_review_receipt(tmp_path, registered):
    from workbench_behavior import run_behavior

    bench, candidate, probe = registered(MAX_BEHAVIOR_BYTES, None)
    folder = tmp_path / "measurement"
    with pytest.raises(ValueError, match="failed to return evidence"):
        run_behavior(bench, "stage", candidate, probe, receipt_dir=folder)

    execution = json.loads((folder / "execution.json").read_bytes())
    assert execution["exit_code"] == 0 and execution["truncated"] is True
    assert execution["output_bytes"] > MAX_BEHAVIOR_BYTES
    assert len(execution["output"].encode()) == MAX_BEHAVIOR_BYTES
    reason = (folder / "stderr").read_text()
    assert (
        str(execution["output_bytes"]) in reason and str(MAX_BEHAVIOR_BYTES) in reason
    )
    assert (
        not (folder / "probe.json").exists()
        and not (folder / "review-evidence.json").exists()
    )


@pytest.mark.parametrize("extra", [0, 1], ids=["exact-limit", "one-over"])
def test_observation_byte_boundary(tmp_path, runtime, extra):
    from direct import public_test

    count = MAX_BEHAVIOR_BYTES + extra
    result = public_test(
        {
            "visible_command": [
                str(runtime),
                "-ISB",
                "-c",
                f"import os; os.write(1, b'a' * {count})",
            ]
        },
        tmp_path,
        10,
        observation_limit=MAX_BEHAVIOR_BYTES,
    )
    assert result["exit_code"] == 0 and result["output_bytes"] == count
    assert (
        result["truncated"] is bool(extra)
        and result["output"] == "a" * MAX_BEHAVIOR_BYTES
    )


def test_ordinary_console_still_retains_only_combined_tail(tmp_path, runtime):
    from direct import public_test

    count = 24 * 1024
    program = f"import os; os.write(1, b'x' * {count}); os.write(2, b'end')"
    result = public_test(
        {"visible_command": [str(runtime), "-ISB", "-c", program]}, tmp_path, 10
    )
    assert result == {
        "exit_code": 0,
        "output_bytes": count + 3,
        "output": "x" * (count - 3) + "end",
        "truncated": True,
    }
