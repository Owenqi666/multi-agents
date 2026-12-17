"""An unreached public behavior has a diagnosis, never a pass or a failure."""

import hashlib
import json

import pytest

from multi_agent.cli import acceptance_evidence as coverage
from multi_agent.cli.behavior_evidence import (
    combined_verdict,
    decode_behavior_evidence,
    verdict_exit_code,
)
from multi_agent.core.task_execution import task_execution_hash

CANDIDATE = "a" * 40
PROBE = "f" * 64
UNREACHED = {"name": "format-result", "kind": "unverified", "reason": "NameError"}


def packet(verdict, checks):
    return {
        "candidate": CANDIDATE,
        "passed": verdict,
        "exit_code": verdict_exit_code(verdict),
        "probe_sha256": PROBE,
        "result_sha256": "b" * 64,
        "declarations_sha256": "c" * 64,
        "observer_execution_sha256": "d" * 64,
        "checks": checks,
    }


@pytest.mark.parametrize(
    "updates",
    [
        {"checks": []},
        {"checks": [{**UNREACHED, "reason": " "}]},
        {"checks": [{**UNREACHED, "actual": None}]},
        {"checks": [UNREACHED, {"passed": True}]},
        {"checks": [UNREACHED, {"passed": False}]},
        {"exit_code": 1},
        {"passed": False},
        {"observer_execution_sha256": "missing"},
    ],
)
def test_unreached_requires_only_identified_unmeasured_checks(updates):
    with pytest.raises(ValueError):
        decode_behavior_evidence({**packet(None, [UNREACHED]), **updates}, CANDIDATE)
    missing_verdict = packet(None, [UNREACHED])
    del missing_verdict["passed"]
    with pytest.raises(ValueError):
        decode_behavior_evidence(missing_verdict, CANDIDATE)


def test_joint_verdict_preserves_failed_and_unreached_components():
    green = packet(True, [{"name": "open", "passed": True}])
    missing = packet(None, [UNREACHED])
    red = packet(False, [{"name": "write", "passed": False}])
    for parts, expected in (([green, missing], None), ([green, missing, red], False)):
        verdict = combined_verdict(parts)
        assert verdict is expected
        checks = [check for part in parts for check in part["checks"]]
        joint = {**packet(verdict, checks), "component_evidence": parts}
        assert decode_behavior_evidence(joint, CANDIDATE)["passed"] is expected
        with pytest.raises(ValueError):
            decode_behavior_evidence(
                {**joint, "passed": True, "exit_code": 0}, CANDIDATE
            )


def test_required_unreached_receipt_remains_unverified_after_freeze(tmp_path):
    source = [
        {
            "task_run_id": "task",
            "task_hash": "b" * 64,
            "ordinal": 1,
            "text": "Format the result.",
        }
    ]
    plan = {
        "version": 1,
        "integration_id": "integration",
        "candidate": CANDIDATE,
        "scenarios": [{"id": "format-result", "probe_sha256": PROBE, "expected": "ok"}],
        "rows": [
            {
                **source[0],
                "coverage": "complete",
                "obligations": [
                    {
                        "id": "format",
                        "text": "Format the result.",
                        "scenarios": ["format-result"],
                    }
                ],
            }
        ],
        "required_probes": [PROBE],
    }
    result = tmp_path / "measured.json"
    raw = {"candidate": CANDIDATE, "passed": None, "checks": [UNREACHED]}
    result.write_text(json.dumps(raw))
    sha = hashlib.sha256(result.read_bytes()).hexdigest()
    evidence = {
        **packet(None, [UNREACHED]),
        "result_sha256": sha,
        "acceptance_coverage": {
            "version": 1,
            "integration_id": plan["integration_id"],
            "plan_sha256": task_execution_hash(plan),
            "executions": [{"path": str(result), "sha256": sha, "probe_sha256": PROBE}],
        },
    }
    repository = tmp_path / "repo"
    reg = {"probes": {PROBE: 0}}
    observations = coverage.observed(
        plan, reg, decode_behavior_evidence(evidence, CANDIDATE), repository
    )
    gate = coverage.ledger(plan, source, observations)
    assert gate["passed"] is False
    assert gate["rows"][0]["status"] == "unverified" and gate["rows"][0]["failed"] == []
    assert gate["required_probes"] == [
        {
            "probe_sha256": PROBE,
            "result_sha256": sha,
            "status": "unverified",
            "passed_checks": 0,
            "failed_checks": 0,
            "unverified": [{"name": "format-result", "reason": "NameError"}],
        }
    ]
    coverage.check_frozen_gate(
        gate, source, evidence, plan["integration_id"], CANDIDATE
    )
    assert "unverified" in coverage.refusal(
        gate, behavior_passed=False, review_status="ready"
    )
    result.write_text(json.dumps({**raw, "passed": True}))
    with pytest.raises(ValueError, match="candidate-bound"):
        coverage.observed(plan, reg, evidence, repository)


@pytest.mark.parametrize("layout", ["inline", "slice", "duplicate", "nested"])
def test_registered_probe_owns_its_exact_inputs(tmp_path, layout):
    # These observations even have identical names, outputs and verdicts.
    probes = [PROBE, "e" * 64]
    plan = {
        "candidate": CANDIDATE,
        "integration_id": "target",
        "required_probes": probes,
    }
    registration = {"probes": dict.fromkeys(probes, 0)}
    parts, executions, rows = [], [], []
    for i, probe in enumerate(probes):
        row = {"name": "length", "passed": True, "input": i, "actual": 5, "expected": 5}
        raw = tmp_path / probe
        raw.write_text(
            json.dumps({"candidate": CANDIDATE, "passed": True, "checks": [row]})
        )
        sha = hashlib.sha256(raw.read_bytes()).hexdigest()
        executions.append({"path": str(raw), "sha256": sha, "probe_sha256": probe})
        part = {**packet(True, [row]), "probe_sha256": probe, "result_sha256": sha}
        if layout == "slice":
            del part["checks"]
            part["repair_check_slice"] = [i, i + 1]
        if layout == "nested":
            part["component_evidence"] = [dict(part)]
        parts.append(part)
        rows.append(row)
    evidence = {
        **packet(True, rows),
        "component_evidence": parts,
        "acceptance_coverage": {
            "version": 1,
            "integration_id": plan["integration_id"],
            "plan_sha256": task_execution_hash(plan),
            "executions": executions[::-1],
        },
    }

    def measured():
        return coverage.observed(plan, registration, evidence, tmp_path / "repo")

    assert [v["probe_sha256"] for v in measured()] == probes[::-1]
    # Keep the total set of submitted rows fixed.
    if layout == "nested":
        for part, other in zip(parts, reversed(parts), strict=True):
            (leaf,) = part["component_evidence"]
            leaf.update({k: other[k] for k in ("probe_sha256", "result_sha256")})
    elif layout == "duplicate":
        parts.append({k: v for k, v in parts[0].items() if k != "checks"})
    elif layout == "slice":
        rows.reverse()
    else:
        parts[0]["checks"], parts[1]["checks"] = parts[1]["checks"], parts[0]["checks"]
    with pytest.raises(ValueError, match="component"):
        measured()
