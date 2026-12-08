"""Duplicate labels qualify only when they name the very same registered measurement."""

from copy import deepcopy

import pytest

from multi_agent.cli.acceptance_evidence import ledger
from multi_agent.core.acceptance_assessment import adjudicate
from multi_agent.core.task_execution import task_execution_hash


def evaluate(
    *,
    change=None,
    new_value=None,
    second_probe=False,
    different_obligation=False,
    signed="complete",
    failed=False,
    missing=False,
    foreign=False,
):
    source = {
        "task_run_id": "run",
        "task_hash": "c" * 64,
        "ordinal": 1,
        "text": "Verify both required forms.",
    }
    probe = "a" * 64
    result = "b" * 64
    tests = [
        {"id": i, "expected": True, "probe_sha256": probe}
        for i in ("implemented", "duplicate")
    ]
    obs = {
        "candidate_file": "app.py",
        "action": "exercise",
        "function": "entry",
        "path": ["item:found"],
        "select": "last",
        "observations": 2,
    }
    values = [
        {
            **s,
            "observation": deepcopy(obs),
            "result_sha256": result,
            "passed": True,
            "actual": True,
        }
        for s in tests
    ]
    if second_probe:
        tests[1]["probe_sha256"] = values[1]["probe_sha256"] = "d" * 64
    if change:
        values[1]["observation"].update(change)
    if new_value is not None:
        tests[1]["expected"] = values[1]["actual"] = values[1]["expected"] = new_value
    if failed:
        values[1].update(actual=False, passed=False)
    if missing:
        values.pop()
    obligations = [
        {
            "id": "lookup",
            "text": "Check this input",
            "scenarios": [s["id"] for s in tests],
        }
    ]
    if different_obligation:
        obligations[0]["scenarios"].pop()
        obligations.append(
            {"id": "other", "text": "Verify another input", "scenarios": ["duplicate"]}
        )
    plan = {
        "version": 1,
        "candidate": "e" * 40,
        "integration_id": "iid",
        "scenarios": tests,
        "rows": [{**source, "coverage": "complete", "obligations": obligations}],
    }
    packet = {
        "candidate": plan["candidate"],
        "acceptance_coverage": {
            "integration_id": "iid",
            "plan_sha256": task_execution_hash(plan),
            "executions": [
                {"probe_sha256": h, "sha256": result}
                for h in sorted({s["probe_sha256"] for s in tests})
            ],
        },
    }
    signature = {
        **source,
        "coverage": signed,
        "covered": "Observed this lookup.",
        "missing": [],
        "scenarios": ["foreign" if foreign else "implemented"],
    }
    return adjudicate(
        ledger(plan, [source], values),
        {"reviewer": {"criterion_assessments": [signature]}},
        ("reviewer",),
        behavior_evidence=packet,
    )


def test_one_runtime_observation_registered_twice():
    gate = evaluate()
    assert gate["passed"]
    assert (
        gate["rows"][0]["scenario_substitutions"]["reviewer"]["duplicate"][
            "represented_by"
        ]
        == "implemented"
    )


@pytest.mark.parametrize(
    "changes",
    [
        {"change": {"action": "other invocation"}},
        {"change": {"function": "other_api"}},
        {"change": {"select": "first"}},
        {"change": {"path": ["item:other"]}},
        {"change": {"observations": 1}},
        {"change": {"arguments": ["different"]}},
        {"new_value": 1},
        {"second_probe": True},
        {"different_obligation": True},
        {"signed": "partial"},
        {"missing": True},
        {"failed": True},
        {"foreign": True},
    ],
)
def test_other_inputs_assertions_or_insufficient_coverage_remain_blocked(changes):
    gate = evaluate(**changes)
    assert not gate["passed"]
    assert gate["rows"][0]["status"] == (
        "failed" if changes.get("failed") else "unverified"
    )
