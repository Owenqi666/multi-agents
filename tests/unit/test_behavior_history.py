"""Timeline cases that would be difficult to recreate with the current writer."""

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from types import SimpleNamespace

import pytest

from multi_agent.core.behavior_history import (
    BehaviorReview,
    remeasured,
    unresolved_behavior,
)
from multi_agent.core.task_execution import task_execution_hash
from multi_agent.store.integration_store import read_unresolved_behavior


def _history(label, passed, *, plan="base", attempt=1, **fields):
    packet = {
        "passed": passed,
        "checks": [label],
        "exit_code": 0 if passed else 1,
        **fields,
    }
    data = {
        "test_attempt": attempt,
        "test_evidence_hash": str(attempt),
        "behavior_evidence": packet,
        "acceptance_evidence": {"plan_sha256": plan},
    }
    return BehaviorReview.from_snapshot((label,), task_execution_hash(data), data)


def _correct(prior, **fields):
    ref = {
        "prior_round": prior.round_id,
        "prior_snapshot": prior.snapshot_id,
        "reason": "Wrong expectation",
        "sources": [{"label": "card", "quote": "build", "sha256": "c" * 64}],
    }
    return _history(f"fix-{prior.round_id}", True, amendment=ref, **fields)


def _pending(*rows, incomplete=()):
    return unresolved_behavior(rows, lambda identifier: identifier not in incomplete)


@pytest.mark.parametrize("verdict", [False, None])
def test_each_independent_failure_needs_its_own_correction(verdict):
    first = _history("one", verdict)
    omitted = _history("build", True, plan="changed")
    unrelated = _correct(omitted)
    assert _pending(first, omitted, unrelated) == first
    second = _history("two", False, plan="changed")
    corrected = _correct(second, plan="changed")
    assert _pending(first, second, corrected) == first
    restored = replace(first, rounds=("restored",))
    assert _pending(first, second, corrected, restored, _correct(restored)) is None


def test_amendment_needs_a_reviewed_source_and_a_completed_replacement():
    red = _history("failed", False)
    green = _correct(red, plan="extended")
    assert _pending(red, green) is None
    assert _pending(red, green, incomplete=red.rounds) == red
    assert _pending(red, green, _history("other", True), incomplete=green.rounds) == red
    retry = replace(green, rounds=(*green.rounds, "retry"))
    assert _pending(red, retry, incomplete=green.rounds) is None
    repeated = replace(red, rounds=(*red.rounds, "second"))
    assert _pending(repeated, green) == repeated
    assert _pending(repeated, _correct(repeated)) is None
    assert _pending(red, _correct(red, attempt=2)) == red


def test_only_an_adjacent_unfinished_amendment_can_be_repeated():
    red = _history("failed", False)
    green = _correct(red, plan="extended")
    interrupted = _pending(red, green, incomplete=green.rounds)
    assert interrupted.round_id == red.round_id
    assert interrupted.repeat_snapshot_id == green.snapshot_id
    assert not green.replaces(red, lambda identifier: identifier == red.round_id)
    retry = replace(green, rounds=(*green.rounds, "complete"))
    assert retry.replaces(red, lambda identifier: identifier not in green.rounds)
    assert _pending(red, retry, incomplete=green.rounds) is None
    intervening = _history("other", True)
    assert _pending(red, green, intervening, green, incomplete=green.rounds) == red
    changed = _correct(red, attempt=2)
    assert _pending(red, changed, incomplete=changed.rounds) == red
    assert _pending(red, green, incomplete=(*red.rounds, *green.rounds)) == red
    green.packet["amendment"]["reason"] = ""
    assert _pending(red, green, incomplete=green.rounds) == red


def test_amendment_never_dismisses_an_empty_prior_packet():
    empty = replace(_history("failed", None), packet={})
    assert _pending(empty, _correct(empty)) == empty


def test_interrupted_amendment_uses_one_execution_read_per_round():
    red = _history("failed", False)
    green = _correct(red)
    observed = []

    def completed(identifier):
        observed.append(identifier)
        return identifier == red.round_id

    assert (
        unresolved_behavior([red, green], completed).repeat_snapshot_id
        == green.snapshot_id
    )
    assert observed == [red.round_id, green.round_id]


@pytest.mark.parametrize("field", ["prior_snapshot", "reason", "sources"])
def test_invalid_amendment_does_not_clear_prior_measurements(field):
    red = _history("failed", False)
    green = _correct(red)
    green.packet["amendment"][field] = ""
    assert _pending(red, green) == red


def test_history_checks_the_review_id_over_canonical_utf8_json():
    # The storage codec escapes non-ASCII text. Only the reviewed UTF-8
    # identity counts, including for a round whose receipt is missing.
    raw = {
        "integration_id": "example",
        "kind": "executed_integration_review",
        "test_attempt": 1,
        "user_declarations": [{"text": "实际要求"}],
    }
    text = json.dumps(raw, ensure_ascii=True, separators=(",", ":"), sort_keys=True)
    correct = task_execution_hash(raw)
    wrong = hashlib.sha256(text.encode()).hexdigest()
    assert correct != wrong
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE integration_review_links (round_id, integration_id, test_attempt);
            CREATE TABLE round_inputs (round_id, snapshot_id);
            CREATE TABLE snapshots (snapshot_id, payload);
            INSERT INTO integration_review_links VALUES ('one', 'example', 1);
        """)
        db.execute("INSERT INTO snapshots VALUES (?, ?)", (correct, text))
        db.execute("INSERT INTO round_inputs VALUES ('one', ?)", (correct,))
        store = SimpleNamespace(_connection=db)
        assert read_unresolved_behavior(store, "example", "one") is None
        db.execute("UPDATE snapshots SET snapshot_id = ?", (wrong,))
        db.execute("UPDATE round_inputs SET snapshot_id = ?", (wrong,))
        with pytest.raises(ValueError, match="history differs"):
            read_unresolved_behavior(store, "example", "one")


def test_supplement_must_retain_checks_and_can_never_erase_a_failure():
    red = _history("failed", False)
    link = {
        "round_id": red.round_id,
        "snapshot_id": red.snapshot_id,
        "plan_sha256": red.plan_hash,
    }
    extra = _history(
        "supplement",
        False,
        checks=["failed", "other"],
        prior_criterion_review=link,
        plan="extended",
    )
    assert _pending(red, extra) == extra
    assert _pending(red, extra, _correct(extra)) is None
    omitted = _history("supplement", False, prior_criterion_review=link)
    assert _pending(red, omitted, _correct(omitted)) == red
    green = _history(
        "supplement", True, checks=["failed", "other"], prior_criterion_review=link
    )
    assert _pending(red, green) == red


def _probe(rows, verdict, **fields):
    return _history(
        "fresh" if verdict else "prior",
        verdict,
        candidate=("b" if verdict else "a") * 40,
        probe_sha256="f" * 64,
        checks=rows,
        **fields,
    )


@pytest.mark.parametrize("same", [True, False])
def test_same_tree_matches_the_pytest_selection_but_not_the_outcome(same):
    def result(node, passed):
        state = "passed" if passed else "failed"
        return _probe(
            [
                {
                    "name": "status",
                    "expected": "passed",
                    "actual": state,
                    "passed": passed,
                    "observation": {
                        "public_test": node,
                        "pytest_exit": int(not passed),
                        "phase_results": [
                            {
                                "nodeid": node,
                                "setup": "passed",
                                "call": state,
                                "teardown": "passed",
                            }
                        ],
                    },
                }
            ],
            passed,
        )

    status = "test_api.py::test_status"
    child = result(status if same else "test_api.py::test_banner", True)
    assert remeasured(result(status, False), child, "b" * 40) is same


def test_same_tree_unverified_check_requires_a_measurement_of_that_case():
    original = _probe(
        [{"kind": "unverified", "name": "status", "reason": "missing fixture"}], None
    )
    check = {
        "kind": "behavior",
        "name": "status",
        "expected": "ready",
        "actual": "ready",
        "passed": True,
    }
    assert remeasured(original, _probe([check], True), "b" * 40)
    assert not remeasured(
        original, _probe([{**check, "name": "banner"}], True), "b" * 40
    )
    assert not remeasured(original, _probe([{"name": "status"}], True), "b" * 40)


@pytest.mark.parametrize("same", [True, False])
def test_same_tree_components_may_not_exchange_observations(same):
    def combined(passed, probes):
        rows = [
            {"name": "status", "passed": passed},
            {"name": "banner", "passed": True},
        ]
        parts = [
            {
                "candidate": ("b" if passed else "a") * 40,
                "passed": row["passed"],
                "probe_sha256": probe * 64,
                "exit_code": int(not row["passed"]),
                "checks": [row],
            }
            for probe, row in zip(probes, rows, strict=True)
        ]
        return _probe(rows, passed, component_evidence=parts)

    assert (
        remeasured(
            combined(False, "cd"), combined(True, "cd" if same else "dc"), "b" * 40
        )
        is same
    )


@pytest.mark.parametrize("selector", ["first", "last"])
def test_same_tree_fixture_can_recover_but_must_measure_the_same_call(selector):
    call = {
        "candidate_file": "public.py",
        "function": "status",
        "action": "scenario",
        "select": "first",
        "path": [],
    }
    old = {
        "kind": "unverified",
        "name": "status",
        "reason": "LookupError",
        "observation": {**call, "boundary": "fixture", "observations": 0},
    }
    fresh = {
        "kind": "behavior",
        "name": "status",
        "expected": "ready",
        "actual": "ready",
        "passed": True,
        "observation": {
            **call,
            "boundary": "return",
            "observations": 1,
            "select": selector,
        },
    }
    assert remeasured(_probe([old], None), _probe([fresh], True), "b" * 40) is (
        selector == "first"
    )


def test_same_tree_pytest_collection_can_recover_a_missing_public_case():
    check = {
        "public_test": "tests/test_status.py::test_status",
        "file_sha256": "d" * 64,
    }
    pending = {
        "name": "api",
        "kind": "unverified",
        "reason": "public node did not complete",
        "diagnostic": "no result",
        "observation": {
            **check,
            "pytest_exit": 2,
            "phase_results": [],
            "collected": [],
            "collection_errors": ["fixture"],
        },
    }
    active = {
        "kind": "behavior",
        "name": "api",
        "expected": "passed",
        "actual": "passed",
        "passed": True,
        "observation": {
            **check,
            "pytest_exit": 0,
            "phase_results": [
                {
                    "nodeid": check["public_test"],
                    "call": "passed",
                    "setup": "passed",
                    "teardown": "passed",
                }
            ],
            "collected": [check["public_test"]],
            "collection_errors": [],
        },
    }
    assert remeasured(_probe([pending], None), _probe([active], True), "b" * 40)
    active["observation"]["public_test"] = "tests/test_status.py::test_banner"
    assert not remeasured(_probe([pending], None), _probe([active], True), "b" * 40)


@pytest.mark.parametrize("scope", ["optional", "required", "named"])
def test_same_tree_gap_belongs_to_its_own_probe_even_after_a_failure(scope):
    def combined(current, *, include_failed=True):
        candidate = ("b" if current else "a") * 40
        checks = (
            [{"name": "fee", "passed": current}]
            if include_failed
            else [{"name": "other", "passed": True}]
        )
        steps = []
        for key, rows, passed in [
            ("price", checks, current),
            (
                "time",
                [
                    {"name": "standard", "passed": True},
                    {
                        "kind": "unverified",
                        "name": "remote",
                        "reason": "No island fixture",
                    },
                ],
                True,
            ),
        ]:
            steps.append(
                {
                    "candidate": candidate,
                    "probe_sha256": key,
                    "checks": rows,
                    "passed": passed,
                    "exit_code": int(not passed),
                }
            )
        return _probe(
            [c for step in steps for c in step["checks"]],
            current,
            component_evidence=steps,
        )

    plan = {
        "required_probes": ["price"] + (["time"] if scope == "required" else []),
        "scenarios": [{"id": "standard", "probe_sha256": "time"}],
    }
    if scope == "named":
        plan["scenarios"].append({"id": "remote", "probe_sha256": "time"})
    original = replace(combined(False), gate={"plan": plan})
    assert remeasured(original, combined(True), "b" * 40) is (scope == "optional")
    assert not remeasured(original, combined(True, include_failed=False), "b" * 40)


@pytest.mark.parametrize(
    "known", [{"input": 48}, {"expected": 25}, {"input": 48, "expected": 25}]
)
def test_unmeasured_fixture_can_supply_first_observation_on_same_tree(known):
    previous = {
        "kind": "unverified",
        "name": "cancel",
        "reason": "calendar not yet available",
        **known,
    }
    checked = {
        "kind": "behavior",
        "name": "cancel",
        "input": 48,
        "expected": 25,
        "actual": 25,
        "passed": True,
        "observation": {
            "candidate_file": "deposit.py",
            "function": "refund",
            "observations": 1,
        },
    }

    def matches(**fields):
        return remeasured(
            _probe([previous], None), _probe([{**checked, **fields}], True), "b" * 40
        )

    assert matches()
    assert not matches(name="late")
    if "input" in known:
        assert not matches(input=72)
    if "expected" in known:
        assert not matches(expected=0, actual=0)


def _registered_case(label, registered, expected, value, *, criterion=1, **fields):
    passed = expected == 25
    status = "passed" if passed else "failed"
    commit = ("a" if label == "parent" else "b") * 40
    probe = "f" * 64
    check = {
        "name": "refund",
        "input": value,
        "kind": "behavior",
        "expected": expected,
        "actual": 25,
        "passed": passed,
        "observation": {"candidate_file": "price.py", "function": "deposit"},
    }
    gate = {
        "plan": {
            "scenarios": [
                {"id": "refund", "expected": registered, "probe_sha256": probe}
            ]
        },
        "rows": [
            {
                "task_run_id": "booking",
                "ordinal": criterion,
                "obligations": [
                    {
                        "scenarios": [
                            {
                                "id": "refund",
                                "status": status
                                if registered == expected
                                else "unverified",
                            }
                        ]
                    }
                ],
            }
        ],
    }
    evidence = _history(
        label,
        passed,
        candidate=commit,
        probe_sha256=probe,
        checks=[check],
        **fields,
    )
    return replace(evidence, gate=gate)


@pytest.mark.parametrize(
    "correction", ["same", "different-input", "different-criterion"]
)
def test_registered_expectation_can_be_corrected_only_after_local_reproduction(
    monkeypatch, correction
):
    from multi_agent.store import integration_store

    criterion = 2 if correction == "different-criterion" else 1
    parent = _registered_case("parent", 0, 0, 48)
    repeated = _registered_case("repeated", 25, 0, 48, criterion=criterion)
    fixed = _registered_case(
        "fixed",
        25,
        25,
        72 if correction == "different-input" else 48,
        criterion=criterion,
        amendment=_correct(repeated).packet["amendment"],
    )
    store = SimpleNamespace(_require_task_review_executions=lambda _: None)
    monkeypatch.setattr(
        integration_store, "_same_tree_rebases", lambda *_: iter([("parent", "b" * 40)])
    )
    local = [fixed]
    monkeypatch.setattr(
        integration_store,
        "_behavior_history",
        lambda _, name, *args: iter([parent] if name == "parent" else local),
    )
    assert read_unresolved_behavior(store, "child", "fixed") is not None
    local.insert(0, repeated)
    assert _pending(*local) is None
    result = read_unresolved_behavior(store, "child", "fixed")
    assert (result is None) is (correction == "same")


@pytest.mark.parametrize("prior_review", [False, True])
def test_same_tree_can_correct_a_registration_added_after_the_last_review(
    monkeypatch, prior_review
):
    from multi_agent.store import integration_store

    plan = {
        "scenarios": [{"id": "refund", "expected": 0, "probe_sha256": "f" * 64}],
        "rows": [
            {
                "task_run_id": "booking",
                "ordinal": 1,
                "obligations": [{"scenarios": ["refund"]}],
            }
        ],
    }
    previous = (
        [replace(_history("before-registration", True), gate=None)]
        if prior_review
        else []
    )
    repeated = _registered_case("red", 25, 0, 48)
    fixed = _registered_case(
        "fix", 25, 25, 48, amendment=_correct(repeated).packet["amendment"]
    )
    local = [fixed]
    monkeypatch.setattr(
        integration_store, "_same_tree_rebases", lambda *_: iter([("parent", "b" * 40)])
    )
    monkeypatch.setattr(
        integration_store,
        "_behavior_history",
        lambda _, name, *args: iter(previous if name == "parent" else local),
    )
    with closing(sqlite3.connect(":memory:")) as db:
        store = SimpleNamespace(
            _connection=db, _require_task_review_executions=lambda _: None
        )

        def decide():
            return read_unresolved_behavior(
                store, "child", "fix", lookup_plan=lambda _: {"plan": plan}
            )

        with pytest.raises(ValueError, match="refund"):
            decide()
        for wrong in (
            replace(repeated, packet={**repeated.packet, "candidate": "a" * 40}),
            _registered_case("red", 25, 1, 48),
            _registered_case("red", 25, 0, 72),
        ):
            local[:] = [
                wrong,
                _registered_case(
                    "fix", 25, 25, 48, amendment=_correct(wrong).packet["amendment"]
                ),
            ]
            assert _pending(*local) is None
            with pytest.raises(ValueError, match="refund"):
                decide()
        local[:] = [repeated, fixed]
        assert _pending(*local) is None
        assert decide() is None


def test_unmeasured_review_allows_only_a_cited_local_correction():
    prior = _registered_case("parent", 0, 0, 48)
    scenario = prior.gate["rows"][0]["obligations"][0]["scenarios"][0]
    scenario["status"] = "unverified"
    prior = replace(prior, packet=None, verdict=True)
    repeated = _registered_case("red", 25, 0, 48)
    fixed = _registered_case(
        "fix", 25, 25, 48, amendment=_correct(repeated).packet["amendment"]
    )
    candidate = fixed.packet["candidate"]

    def covers(*history, complete=True):
        return fixed.covers_scenarios(prior, history, lambda _: complete, candidate)

    assert not covers(fixed)
    assert not covers(repeated, fixed, complete=False)
    assert covers(repeated, fixed)
