"""Exercise W's real stage/test path with local transports and a failing public command."""

import hashlib
import json
import sys
from pathlib import Path

import pytest
import test_task_workflow_cli as cli
from test_project_stage import _model_card, _planned_project
from test_workflow_acceptance_closeout import FIXED, setup_case

workflow = cli.workflow
pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="uses Seatbelt")


@pytest.mark.parametrize("transport", ["bad-config", "wrong-process", "success"])
def test_w_distinguishes_unqualified_runtime_from_failing_public_command(
    workflow, monkeypatch, transport
):
    bench, _, entry, choices = setup_case(workflow, monkeypatch, "first")
    import workbench
    from workbench_recovery import failed_command_evidence

    # All three cases use the same real failing candidate and registered command.
    (bench.repo / "checks/test.py").write_text(
        "import runpy\nrunpy.run_path('frontend/names.py')['upper']('bob')\n"
    )
    cli.git(bench.repo, "add", "checks/test.py")
    cli.git(bench.repo, "commit", "-qm", "freeze the executable public case")
    baseline = cli.git(bench.repo, "rev-parse", "HEAD")
    workflow.baseline = entry["baseline"] = bench.job["baseline"] = baseline
    plan = _planned_project(
        workflow, [_model_card("names", [])], planner_model="claude-fable-5-2"
    )["plan_id"]
    cli.configure(
        Path(bench.job["claude_bin"]),
        writes={
            "frontend/names.py": b"def upper(name):\n    raise AssertionError('name contract failed')\n".hex()
        },
    )
    runtime = workflow.base / "bin" / "public-command-transport"
    runtime.write_text(
        f"#!{sys.executable}\n" + (cli.FAKES / "test_cli.py").read_text()
    )
    runtime.chmod(0o755)
    runtime.with_suffix(".json").write_text(json.dumps({"mode": transport}))
    bench.job["codex_bin"] = str(runtime)
    error_type = (
        workbench.StageFailure
        if transport == "success"
        else workbench.PublicTestInfrastructureError
    )
    with pytest.raises(error_type) as stopped:
        bench.stage(plan, entry)
    assert not choices and not entry.get("acceptance")
    assert bench.calls[-1]["label"] == "test"
    raw = json.loads(Path(bench.calls[-1]["stdout"]).read_bytes())
    test = raw["test"]
    iid = raw["integration_id"]
    assert test["status"] == "failed"
    (command,) = test["result"]["commands"]
    assert (
        hashlib.sha256(Path(command["manifest_path"]).read_bytes()).hexdigest()
        == command["manifest_sha256"]
    )
    if transport == "success":
        assert (
            command["qualified"]
            and command["exit_code"] == command["reported_exit_code"] == 1
        )
        assert stopped.value.test == test and stopped.value.integration_id == iid
        evidence = failed_command_evidence(bench, stopped.value)
        assert any(
            r["path"] == "frontend/names.py"
            and "name contract failed" in r["output_tail"]
            for r in evidence
        )
        assert "test_infrastructure" not in entry
        return

    assert command["qualified"] is False
    assert command["request_attempted"] is (transport == "wrong-process")
    diagnosis = entry["test_infrastructure"]
    assert (
        diagnosis["integration_id"],
        diagnosis["candidate"],
        diagnosis["evidence_hash"],
    ) == (iid, test["candidate"]["commit"], test["evidence_hash"])
    assert diagnosis["commands"][0]["manifest_sha256"] == command["manifest_sha256"]
    assert diagnosis["reason"] == test["result"]["reason"]
    # Historical callers supplying an old StageFailure re-read the same proof and stop before repair.
    old = workbench.StageFailure(entry["stage_id"], diagnosis["candidate"], iid, test)
    with pytest.raises(workbench.PublicTestInfrastructureError):
        bench.resume_rejected(plan, entry, old)
    assert bench.calls[-1]["label"] == "inspect-failure"
    assert all(call["label"] != "current-rework" for call in bench.calls)

    # Exercise W's terminal receipt writer with the exact failure from the normal stage above.
    def terminal_failure():
        raise stopped.value

    monkeypatch.setattr(bench, "execute", terminal_failure)
    monkeypatch.setattr(workbench, "Workbench", lambda _job: bench)
    receipt = workflow.base / "delivery.json"
    job = workflow.base / "job.json"
    job.write_text(json.dumps({**bench.job, "receipt": str(receipt)}))
    monkeypatch.setattr(sys, "argv", ["workbench", str(job)])
    workbench.main()
    terminal = json.loads(receipt.read_bytes())
    assert terminal["status"] == "no_delivery" and terminal["candidate"] is None
    assert terminal["failure_category"] == "infrastructure"
    assert terminal["stages"][0]["test_infrastructure"] == diagnosis


def test_existing_owner_rework_stops_on_unqualified_child_retest(workflow, monkeypatch):
    bench, plan, entry, _ = setup_case(workflow, monkeypatch, "after-repair")
    from workbench import PublicTestInfrastructureError, StageFailure

    with pytest.raises(StageFailure) as initial:
        bench.stage(plan, entry)
    cli.configure(
        Path(bench.job["claude_bin"]), writes={"frontend/names.py": FIXED.hex()}
    )
    cli.configure(Path(bench.job["codex_bin"]), mode="bad-config")
    with pytest.raises(PublicTestInfrastructureError):
        bench.resume_rejected(plan, entry, initial.value)
    assert bench.calls[-1]["label"] == "current-rework"
    full = json.loads(Path(bench.calls[-1]["stdout"]).read_bytes())
    assert (
        entry["test_infrastructure"]["candidate"]
        == full["revision"]["candidate"]["commit"]
    )
    assert (
        entry["test_infrastructure"]["integration_id"]
        == full["revision"]["integration_id"]
    )
    assert not full["retest"]["test"]["result"]["commands"][0]["qualified"]
    assert len(entry["current_repairs"]) == 1 and not entry.get("acceptance")
    wire = workflow.base / "acceptance-control-wire.jsonl"
    assert sum(event["kind"] == "implementation" for event in cli.records(wire)) == 2
