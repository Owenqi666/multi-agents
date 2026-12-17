"""A supplement may add a regression test without replacing a frozen job probe."""

import json
import sys
from pathlib import Path

import pytest
import test_task_workflow_cli as cli
from test_workflow_acceptance_closeout import FIXED, setup_case

workflow = cli.workflow
pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="uses Seatbelt")


@pytest.mark.parametrize("regress", [False, True], ids=["preserved", "regressed"])
def test_supplement_repair_retains_frozen_job_probe(workflow, monkeypatch, regress):
    bench, plan, entry, choices = setup_case(
        workflow, monkeypatch, "supplement-found-defect"
    )
    from workbench import StageFailure
    from workbench_acceptance_author import materialize_probe
    from workbench_behavior import _leaf_probes, file_hash

    # Register a real host observation before any candidate or selection exists.
    # It is mandatory independently of the two criterion examples chosen later.
    root = bench.root / "preregistered-ann"
    root.mkdir()
    design = {
        "python": (
            "def exercise():\n    from frontend.names import upper\n    upper('ann')\n"
        ),
        "observations": [
            {
                "id": "ann-value",
                "action": "exercise",
                "file": "frontend/names.py",
                "function": "upper",
                "path": [],
                "select": "first",
                "expected_json": json.dumps("ANN"),
            }
        ],
    }
    probe = materialize_probe(bench, entry, root, design)
    bench.job["behavior_probe"] = probe
    digest = probe["sha256"]

    def required(review):
        gate = review["acceptance_evidence"]
        assert gate["plan"]["required_probes"].count(digest) == 1
        (run,) = [r for r in gate["required_probes"] if r["probe_sha256"] == digest]
        return run

    with pytest.raises(StageFailure) as rejected:
        bench.stage(plan, entry)
    failure = rejected.value
    assert failure.review["acceptance_evidence"]["rows"][0]["status"] == "failed"
    original = required(failure.review)
    assert original["status"] == "passed"
    assert entry["acceptance_evaluations"][0]["required_probes"].count(digest) == 1
    (supplement,) = entry["supplemental_probes"]
    assert supplement["sha256"] != digest

    # Both fixes pass the visible command and the bob/empty examples.
    changed = (
        b'def upper(name):\n    return name if name == "ann" else name.upper()\n'
        if regress
        else FIXED
    )
    cli.configure(
        Path(bench.job["codex_bin"]), writes={"frontend/names.py": changed.hex()}
    )
    try:
        effective, candidate = bench.resume_rejected(plan, entry, failure)
    except ValueError as error:
        if not regress or "mandatory cumulative evidence is not passing" not in str(
            error
        ):
            raise
    else:
        assert effective == plan
        assert bench.read_code_acceptance(entry, entry["baseline"]) == candidate
        assert not regress, f"Accepted {candidate} despite breaking the original check"
        assert probe in list(_leaf_probes(entry["accepted_behavior"]["probe"]))

    assert [choice["case"] for choice in choices] == [
        "upper-value",
        "empty-value",
        "targeted-repair",
    ]
    (repair,) = entry["current_repairs"]
    shown = bench.cli(
        "inspect-child", "integration", "show", repair["child_integration"], *bench.db
    )
    child = shown["candidate"]["commit"]
    assert child != failure.candidate
    assert shown["test"]["status"] == "succeeded"
    (review,) = shown["reviews"]
    assert review["verification"] == "verified"
    gate = review["acceptance_evidence"]
    assert gate["rows"][0]["status"] == "passed"
    assert gate["plan"]["required_probes"].count(supplement["sha256"]) == 1
    run = required(review)
    assert run["status"] == ("failed" if regress else "passed")
    assert run["result_sha256"] != original["result_sha256"]
    recorded = Path(repair["after"]["path"])
    assert file_hash(recorded) == repair["after"]["sha256"]
    packet = json.loads(recorded.read_bytes())
    assert packet == review["behavior_evidence"] and packet["candidate"] == child
    assert packet["passed"] is (not regress)
    (execution,) = [
        r
        for r in packet["acceptance_coverage"]["executions"]
        if r["probe_sha256"] == digest
    ]
    raw = Path(execution["path"])
    assert file_hash(raw) == execution["sha256"] == run["result_sha256"]
    result = json.loads(raw.read_bytes())
    assert result["candidate"] == child
    (check,) = result["checks"]
    assert check["name"] == "ann-value" and check["expected"] == "ANN"
    assert check["actual"] == ("ann" if regress else "ANN")
    assert check["passed"] is (not regress)
    if regress:
        assert not shown["acceptance"] and not entry.get("acceptance")
        assert all(c["label"] != "accept-current" for c in bench.calls)
    else:
        assert shown["acceptance"]["review_round_id"] == review["round_id"]
        assert (
            shown["acceptance"]["test_evidence_hash"] == shown["test"]["evidence_hash"]
        )
        assert shown["acceptance"]["candidate"]["commit"] == child == candidate
