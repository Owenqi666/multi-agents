"""A replay can reformat JSON, but cannot substitute an equal-looking typed value."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture(autouse=True)
def benchmark(monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[2] / "scripts/workflow_benchmark")
    )


def measured(value):
    return {
        "candidate": "a" * 40,
        "passed": True,
        "exit_code": 0,
        "probe_sha256": "e" * 64,
        "checks": [
            {"name": "first", "expected": [value], "actual": [value], "passed": True}
        ],
    }


def receipt(tmp_path, name, packet):
    body = json.dumps(packet, sort_keys=True, indent=2).encode()
    path = tmp_path / name
    path.write_bytes(body)
    return {
        "candidate": packet["candidate"],
        "passed": True,
        "path": str(path),
        "sha256": hashlib.sha256(body).hexdigest(),
    }


@pytest.mark.parametrize("signed,local", [(True, 1), (1, 1.0), (0, False)])
def test_only_the_reviewed_measurement_can_be_reused(tmp_path, signed, local):
    from workbench import Workbench
    from workbench_behavior import bind_accepted_probe

    packet = measured(signed)
    good = receipt(tmp_path, "original", packet)
    other = receipt(tmp_path, "other", measured(local))
    review = {"round_id": "r", "behavior_evidence": packet, "verification": "verified"}
    accepted = {
        "target_baseline": "b" * 40,
        "test_attempt": 1,
        "candidate": {"commit": packet["candidate"]},
        "review_round_id": "r",
    }
    stored = {"acceptance": accepted, "verification": "verified", "reviews": [review]}
    bench = SimpleNamespace(
        cli=lambda *a: stored, db=[], verify_ancestor=lambda *a: None
    )
    base = accepted["target_baseline"]
    entry = {
        "integration_id": "i",
        "baseline": base,
        "acceptance": dict(accepted),
        "behavior_checks": [other],
    }
    with pytest.raises(ValueError, match="observation"):
        Workbench.read_code_acceptance(bench, entry, base)
    assert "reviewed_behavior" not in entry
    entry["behavior_checks"].insert(0, good)
    assert Workbench.read_code_acceptance(bench, entry, base) == packet["candidate"]
    assert entry["reviewed_behavior"] == good
    spec = {"sha256": packet["probe_sha256"]}
    with pytest.raises(ValueError, match="did not bind"):
        bind_accepted_probe(entry, spec, other, reviewed=review)
    assert "accepted_behavior" not in entry
    bind_accepted_probe(entry, spec, good, reviewed=review)
    assert entry["accepted_behavior"]["observation"] == good
    entry["acceptance"]["test_attempt"] = True
    with pytest.raises(ValueError, match="ledger mismatch"):
        Workbench.read_code_acceptance(bench, entry, base)


@pytest.mark.parametrize(
    "change", ["null", "candidate", "probe", "verdict", "ancestry"]
)
def test_rejected_readback_does_not_publish_an_observation(tmp_path, change):
    from workbench import Workbench

    packet = measured(1)
    observed = receipt(tmp_path, "record", packet)
    if change == "null":
        packet = None
        Path(observed["path"]).write_bytes(b"null")
        observed["sha256"] = hashlib.sha256(b"null").hexdigest()
    elif change == "candidate":
        packet["candidate"] = "f" * 40
        observed = {**receipt(tmp_path, "record", packet), "candidate": "a" * 40}
    elif change == "probe":
        observed["probe_sha256"] = "b" * 64
    elif change == "verdict":
        observed["passed"] = 1

    def verify(*args):
        assert change == "ancestry"
        raise ValueError("changed ancestry")

    accepted = {
        "candidate": {"commit": "a" * 40},
        "target_baseline": "b",
        "review_round_id": "r",
    }
    review = {"round_id": "r", "verification": "verified", "behavior_evidence": packet}
    stored = {"acceptance": accepted, "verification": "verified", "reviews": [review]}
    entry = {
        "baseline": "b",
        "integration_id": "i",
        "acceptance": dict(accepted),
        "behavior_checks": [observed],
    }
    bench = SimpleNamespace(cli=lambda *args: stored, db=[], verify_ancestor=verify)
    with pytest.raises(ValueError, match="observation|ancestry"):
        Workbench.read_code_acceptance(bench, entry, "b")
    assert "reviewed_behavior" not in entry


def test_scratch_readback_preserves_the_verified_flag(monkeypatch):
    import workbench as w

    signed = {"baseline": "b", "verified": True}
    plan = {
        "document": {
            "stages": [
                {"stage_id": "read", "depends_on": []},
                {"stage_id": "build", "depends_on": ["read"]},
            ]
        }
    }
    entry = {
        "stage_id": "read",
        "stage_run_id": "s",
        "scratch": True,
        "baseline": "b",
        "scratch_acceptance": dict(signed),
    }
    bench = SimpleNamespace(
        stages=[entry, {"stage_id": "build"}],
        repo=None,
        cli=lambda action, *args: {"read-plan": plan, "read-scratch": signed}[action],
        read_code_acceptance=lambda *args: "end",
        remaining=lambda: 30,
    )
    monkeypatch.setattr(w, "git", lambda *args: b"file")
    assert w.Workbench.final_candidate(bench, "p", "b") == "end"
    entry["scratch_acceptance"]["verified"] = 1
    with pytest.raises(ValueError, match="scratch acceptance changed"):
        w.Workbench.final_candidate(bench, "p", "b")
    signed["verified"] = 1
    with pytest.raises(ValueError, match="scratch acceptance changed"):
        w.Workbench.final_candidate(bench, "p", "b")


def test_recovery_checks_typed_failure_and_upstream_receipts_before_attribution(
    monkeypatch,
):
    import workbench_recovery as r
    from workbench import StageFailure

    up = {
        "integration_id": "i",
        "stage_id": "up",
        "acceptance": {"candidate": {"commit": "before"}, "test_attempt": 1},
    }
    down = {"stage_id": "down"}
    failed = StageFailure("down", "after", "j", {"attempt": 1}, {"round_id": "r"})
    current = {
        "integration_id": "j",
        "target_is_current": True,
        "verification": "verified",
        "acceptance": None,
        "superseded_by": None,
        "candidate": {"commit": "after"},
        "test": dict(failed.test),
        "reviews": [failed.review],
    }
    prior = {
        **up,
        "verification": "verified",
        "acceptance": dict(up["acceptance"]),
        "candidate": up["acceptance"]["candidate"],
    }
    bench = SimpleNamespace(
        stages=[up, down],
        repo=None,
        db=[],
        verify_ancestor=lambda *args: None,
        cli=lambda action, *args: {
            "inspect-upstream": prior,
            "inspect-failure": current,
        }[action],
    )
    monkeypatch.setattr(r, "review_evidence", lambda *args: [{"path": "example"}])
    monkeypatch.setattr(r, "git", lambda *args: b"example")

    class Attribution(Exception):
        pass

    def attribute(*args, **kwargs):
        raise Attribution

    monkeypatch.setattr(r, "unique_owner", attribute)
    with pytest.raises(Attribution):
        r.recover_stage(bench, "p", down, failed)
    failed.test["attempt"] = True
    with pytest.raises(ValueError, match="no longer current"):
        r.recover_stage(bench, "p", down, failed)
    failed.test["attempt"] = 1
    up["acceptance"]["test_attempt"] = True
    with pytest.raises(ValueError, match="upstream acceptance differs"):
        r.recover_stage(bench, "p", down, failed)
