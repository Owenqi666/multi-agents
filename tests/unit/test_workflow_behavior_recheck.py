"""The benchmark may only reuse a review that still substantiates its receipt."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture(autouse=True)
def path(monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[2] / "scripts/workflow_benchmark")
    )


def evidence(failed):
    checks = [{"kind": "behavior", "name": "good", "passed": True}]
    if failed:
        checks.append(
            {
                "kind": "unverified",
                "name": "other",
                "reason": "cleanup failed",
                "observation": {
                    "phase_results": [{"call": "failed", "teardown": "failed"}]
                },
            }
        )
    return {
        "passed": True,
        "exit_code": 0,
        "probe_sha256": "b" * 64,
        "checks": checks,
        "candidate": "a" * 40,
    }


@pytest.mark.parametrize("failed", [True, False])
def test_previously_accepted_probe_must_still_support_its_summary(tmp_path, failed):
    from workbench_behavior import bind_accepted_probe

    packet = evidence(failed)
    spec = {"sha256": packet["probe_sha256"]}
    path = tmp_path / "observation.json"
    path.write_text(json.dumps(packet))
    observation = {
        "path": str(path),
        "candidate": packet["candidate"],
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }
    entry = {
        "acceptance": {
            "review_round_id": "round",
            "candidate": {"commit": packet["candidate"]},
        }
    }
    if failed:
        with pytest.raises(ValueError, match="behavior gate"):
            bind_accepted_probe(entry, spec, observation)
        assert "accepted_behavior" not in entry
    else:
        bind_accepted_probe(entry, spec, observation)
        assert entry["accepted_behavior"]["observation"] == observation


@pytest.mark.parametrize("state", ["verified", "unverified", "conflict"])
def test_acceptance_readback_requires_its_specific_review(state):
    from workbench import Workbench

    receipt = {
        "review_round_id": "signed",
        "candidate": {"commit": "a" * 40},
        "target_baseline": "b" * 40,
    }
    entry = {"integration_id": "stage", "baseline": "b" * 40, "acceptance": receipt}
    stored = {
        "acceptance": receipt,
        "verification": "verified",
        "reviews": [
            {"round_id": "other", "verification": "verified"},
            {
                "round_id": "signed",
                "verification": "unverified" if state == "unverified" else "verified",
                "behavior_evidence": evidence(True) if state == "conflict" else None,
            },
        ],
    }
    bench = SimpleNamespace(
        cli=lambda *args: stored, db=[], verify_ancestor=lambda *args: None
    )
    if state == "verified":
        assert (
            Workbench.read_code_acceptance(bench, entry, entry["baseline"])
            == receipt["candidate"]["commit"]
        )
    else:
        with pytest.raises(ValueError, match="acceptance"):
            Workbench.read_code_acceptance(bench, entry, entry["baseline"])


def test_supplement_only_runs_when_the_registered_evidence_can_be_carried():
    from workbench_supplement import _gaps

    gap = {"status": "unverified"}
    review = {
        "source_current": True,
        "verification": "verified",
        "assessment": {"status": "ready"},
        "acceptance_evidence": {
            "independently_reviewed": True,
            "rows": [gap],
            "required_probes": [],
        },
    }
    for packet in (None, {"passed": None}, evidence(False)):
        assert _gaps({**review, "behavior_evidence": packet}) == [gap]
    assert _gaps({**review, "behavior_evidence": evidence(True)}) == []
    assert _gaps({**review, "behavior_evidence": {"passed": False}}) == []
