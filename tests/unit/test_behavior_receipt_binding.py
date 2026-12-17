"""Check positive verdicts and the exact observations that can authorize a repair."""

import json
from copy import deepcopy

import pytest

from multi_agent.cli.acceptance_evidence import permits_extension
from multi_agent.cli.acceptance_supplement import supplement
from multi_agent.cli.behavior_evidence import (
    decode_behavior_evidence,
    read_behavior_evidence,
    repair_component_summaries,
)
from multi_agent.core.review_input import (
    IntegrationReviewInput,
    measured_repair_checks,
    repair_finding_hash,
)
from multi_agent.core.snapshot import FrozenSnapshot
from multi_agent.core.task_execution import task_execution_hash

CANDIDATE = "a" * 40
FINDING = {"id": "issue", "quote": "return value", "path": "status.py"}
TARGET = {
    "name": "target",
    "kind": "behavior",
    "expected": True,
    "actual": True,
    "passed": True,
}
CONTROL = {**TARGET, "name": "control"}
PENDING = {"kind": "unverified", "name": "pending", "reason": "not reached"}
BINDING = {
    "repair_obligations": {"findings": {"issue": ["target"]}, "controls": ["control"]},
    "finding_source_sha256": {"issue": repair_finding_hash(FINDING)},
}


def _packet(checks, *, passed=True, probe="b", **fields):
    return {
        "candidate": CANDIDATE,
        "probe_sha256": probe * 64,
        "passed": passed,
        "exit_code": 0 if passed else 1,
        "checks": checks,
        **fields,
    }


def _frozen(packet):
    return IntegrationReviewInput(
        source=FrozenSnapshot(None, None, CANDIDATE, "", "", (), (), ()),
        integration_id="integration",
        test_attempt=1,
        test_evidence_hash="c" * 64,
        commands=(),
        members=(),
        version=2,
        behavior_evidence=decode_behavior_evidence(packet, CANDIDATE),
    )


@pytest.mark.parametrize(
    "checks",
    [
        ["legacy review"],
        [{"case": "legacy smoke"}],
        [{"case": "old check", "passed": True}],
        [{"case": "free text", "observation": "reviewer note"}],
        [{"case": "free form", "observation": {"observations": [], "note": "ready"}}],
        [{"case": "rollout", "observation": {"phase_results": ["deploy"]}}],
        [{"case": "old", "observation": {"phase_results": {"build": "ok"}}}],
        [
            {
                "case": "old",
                "observation": {"phase_results": [{"setup": "ci", "call": "build"}]},
            }
        ],
        [{"case": "old", "observation": {"public_test": "smoke"}}],
        [{"kind": "behavior", "name": "old", "passed": True}],
        [
            {
                "case": "legacy note",
                "observation": {"boundary": "dashboard", "observations": 0},
            }
        ],
        [{**TARGET, "observation": {"boundary": "return", "observations": 1}}],
        [
            TARGET,
            {**PENDING, "observation": {"boundary": "not_reached", "observations": 0}},
        ],
        [TARGET, PENDING],
        [{**TARGET, "expected": None, "actual": None}],
        [{**TARGET, "observation": {"boundary": "raise", "select": "outcome"}}],
    ],
)
def test_measured_success_allows_legacy_checks_and_optional_gaps(checks):
    assert _frozen(_packet(checks)).behavior_passed is True


def test_pytest_phases_cannot_be_downgraded_to_a_legacy_pass():
    phases = {"setup": "passed", "call": "passed", "teardown": "passed"}
    observation = {
        "public_test": "test_value.py::test_case",
        "phase_results": [phases],
        "pytest_exit": 0,
    }
    old = {"name": "case", "kind": "behavior", "passed": True}
    full = {**old, "expected": "passed", "actual": "passed"}
    assert _frozen(_packet([old])).behavior_passed is True
    incomplete = {**old, "observation": observation}
    assert _frozen(_packet([incomplete])).behavior_passed is None
    assert _frozen(_packet([{**full, "observation": observation}])).behavior_passed
    # One invocation may also have measured a failing sibling.
    other = {**full, "observation": {**observation, "pytest_exit": 1}}
    assert _frozen(_packet([other])).behavior_passed is True
    for detail in (
        {**observation, "phase_results": [{**phases, "call": "failed"}]},
        {**observation, "phase_results": [{"setup": "passed"}]},
        {**observation, "phase_results": []},
        {"public_test": observation["public_test"], "pytest_exit": 2},
        {"pytest_exit": 1, "phase_results": [{**phases, "call": "failed"}]},
        {"phase_results": [{**phases, "call": "failed"}]},
        {"phase_results": [{"call": "failed"}]},
    ):
        for row in (old, full):
            packet = _packet([{**row, "observation": detail}])
            frozen = _frozen(packet)
            assert frozen.behavior_passed is None, (row, detail)
            assert frozen.to_dict()["behavior_evidence"] == packet
            nested = _packet(packet["checks"], probe="d", component_evidence=[packet])
            assert _frozen(nested).behavior_passed is None


@pytest.mark.parametrize(
    "selection",
    [
        {"deselected": True},
        {"deselected_nodes": ["test_value.py::test_case"]},
        {"collected": []},
        {"collection_errors": ["collection interrupted"]},
    ],
)
def test_pytest_selection_without_results_cannot_claim_success(selection):
    observation = {"public_test": "test_value.py", **selection}
    old = {"kind": "behavior", "name": "case", "passed": True}
    for row in (old, {**old, "expected": "passed", "actual": "passed"}):
        packet = _packet([{**row, "observation": observation}])
        frozen = _frozen(packet)
        assert frozen.behavior_passed is None
        assert frozen.to_dict()["behavior_evidence"] == packet
    # An unmeasured optional selection is still a gap, not a failed call.
    gap = {**PENDING, "observation": observation}
    assert _frozen(_packet([gap])).behavior_passed is None
    assert _frozen(_packet([TARGET, gap])).behavior_passed is True


@pytest.mark.parametrize(
    "phase, verdict",
    [
        ({"call": "failed", "teardown": "passed"}, None),
        ({"call": "failed", "teardown": "failed"}, None),
        ({"call": "failed"}, None),
        ({"call": "failed", "wasxfail": ""}, True),
        ({"call": "unverified"}, True),
        ({"call": "skipped"}, True),
        ({"setup": "failed", "teardown": "passed"}, True),
        ({"call": "passed", "teardown": "failed"}, True),
    ],
)
def test_optional_pytest_gap_cannot_hide_a_measured_failure(phase, verdict):
    observation = {
        "public_test": "test_value.py::test_case",
        "pytest_exit": 1,
        "phase_results": [
            {"setup": "passed", "call": "passed", "teardown": "passed"},
            {"setup": "passed", **phase},
        ],
    }
    packet = _packet([CONTROL, {**PENDING, "observation": observation}])
    frozen = _frozen(packet)
    assert frozen.behavior_passed is verdict
    assert frozen.to_dict()["behavior_evidence"] == packet


@pytest.mark.parametrize(
    "checks",
    [
        [PENDING],
        [{**PENDING, "passed": True}],
        [{**TARGET, "actual": 1}],
        [{**TARGET, "actual": {"values": [1]}, "expected": {"values": [True]}}],
        [{**TARGET, "observation": {"boundary": "raise", "select": "first"}}],
        [{**TARGET, "observation": {"boundary": "not_reached", "select": "outcome"}}],
        [{**TARGET, "observation": {"boundary": "return", "observations": 0}}],
        *[
            [
                {
                    "kind": "behavior",
                    "name": "old",
                    "passed": True,
                    "observation": {"boundary": boundary},
                }
            ]
            for boundary in ("not_reached", "fixture", "projection", "unwind")
        ],
    ],
)
def test_unsupported_positive_assertions_remain_readable_but_cannot_qualify(checks):
    packet = _packet(checks)
    source = _frozen(packet)
    assert source.to_dict()["behavior_evidence"] == packet
    assert source.behavior_passed is not True


@pytest.mark.parametrize(
    "changed",
    [
        {"candidate": "d" * 40},
        {"exit_code": False},
        {"passed": False, "exit_code": 1},
        {
            "component_evidence": [
                {"candidate": CANDIDATE, "passed": False, "exit_code": 1}
            ]
        },
    ],
)
def test_combined_success_must_agree_with_each_component(changed):
    part = _packet([TARGET], **changed)
    source = _frozen(_packet([TARGET], component_evidence=[part]))
    assert source.behavior_passed is not True


@pytest.mark.parametrize(
    "case", ["missing", "blank", "duplicate", "overlap", "no-controls"]
)
def test_bad_repair_ids_refused_locally_and_safe_to_read_in_history(tmp_path, case):
    packet = deepcopy(_packet([TARGET, CONTROL], **BINDING))
    if case == "missing":
        del packet["checks"][0]["name"]
    elif case == "blank":
        packet["checks"][0]["name"] = " "
    elif case == "duplicate":
        packet["checks"].append(TARGET)
    elif case == "overlap":
        packet["repair_obligations"]["controls"] = ["target"]
    else:
        packet["repair_obligations"]["controls"] = []
    path = tmp_path / "packet.json"
    path.write_text(json.dumps(packet))
    historical = _frozen(packet)
    assert historical.behavior_passed is not True
    assert historical.to_dict()["behavior_evidence"] == packet
    with pytest.raises(ValueError, match="repair"):
        read_behavior_evidence(path, CANDIDATE)


def test_repair_requires_its_own_complete_target_and_control():
    target = {**TARGET, "actual": 1}
    assert _frozen(_packet([TARGET, CONTROL], **BINDING)).behavior_passed
    assert _frozen(_packet([target, CONTROL], **BINDING)).behavior_passed is not True
    assert _frozen(_packet([TARGET, PENDING], **BINDING)).behavior_passed is not True


@pytest.mark.parametrize(
    "change",
    [
        "absent",
        "different",
        "type",
        "too-many",
        "nested",
        "wrong-exit",
        "not-reached",
        "zero-hits",
    ],
)
def test_hidden_or_replaced_rows_do_not_authorize_rework(change):
    failure = {**TARGET, "actual": False, "passed": False}
    stage = {**failure, "name": "baseline"}
    repair = _packet([failure, CONTROL], passed=False, **BINDING)
    components = [repair]
    checks = [stage, failure, CONTROL]
    if change == "absent":
        checks = [stage]
    elif change == "different":
        checks[1] = {**failure, "actual": "draft"}
    elif change == "type":
        checks[1] = {**failure, "actual": 0}
    elif change == "too-many":
        components.append({**repair, "probe_sha256": "e" * 64})
    elif change == "wrong-exit":
        repair["exit_code"] = 0
    elif change == "not-reached":
        failure["observation"] = {"boundary": "fixture", "select": "first"}
    elif change == "zero-hits":
        failure["observation"] = {"boundary": "return", "observations": 0}
    else:
        components = [_packet([stage], passed=False, component_evidence=[repair])]
    packet = _packet(checks, passed=False, component_evidence=components)
    assert not measured_repair_checks(packet, [FINDING])


@pytest.mark.parametrize("inline", [True, False])
@pytest.mark.parametrize("nested", [True, False])
def test_different_probes_may_repeat_individually_owned_observation_ids(inline, nested):
    failed = {**TARGET, "actual": False, "passed": False}
    pending = {
        **BINDING,
        "repair_obligations": {
            "findings": {"issue": ["target", "pending"]},
            "controls": ["control"],
        },
    }
    red = _packet([failed, CONTROL, PENDING], passed=False, **pending)
    green = _packet([TARGET, CONTROL], probe="e", **BINDING)
    packets = [green, red]
    combined = _packet(
        [*green["checks"], *red["checks"]],
        passed=False,
        component_evidence=packets if inline else repair_component_summaries(packets),
    )
    assert measured_repair_checks(combined, [FINDING]) == [failed, CONTROL]

    # A supplemental receipt can itself carry two individually bound probes.
    if nested:
        combined = _packet(
            combined["checks"], passed=False, component_evidence=[combined]
        )
    extra = _packet([{**TARGET, "name": "extra"}], probe="f")
    merged = _packet(
        [*extra["checks"], *combined["checks"]],
        passed=False,
        component_evidence=repair_component_summaries([extra, combined]),
    )
    assert measured_repair_checks(merged, [FINDING]) == [failed, CONTROL]


def test_supplement_keeps_explicit_ordinary_probe_ownership_for_shared_names():
    failed = {**TARGET, "actual": False, "passed": False}
    ordinary = _packet([TARGET, CONTROL], probe="a")
    repair = _packet([failed, CONTROL], passed=False, **BINDING)
    components = repair_component_summaries([ordinary, repair])
    # A previously stored explicit slice resolves the ownership ambiguity
    # that would otherwise exist in old summaries without ordinary probe rows.
    components[0]["repair_check_slice"] = [0, 2]
    parent = _packet(
        [TARGET, CONTROL, failed, CONTROL],
        passed=False,
        component_evidence=components,
    )
    assert measured_repair_checks(parent, [FINDING]) == [failed, CONTROL]
    extra = _packet([{**TARGET, "name": "extra"}], probe="c")
    merged = _packet(
        [*extra["checks"], *parent["checks"]],
        passed=False,
        component_evidence=repair_component_summaries([extra, parent]),
    )
    assert measured_repair_checks(merged, [FINDING]) == [failed, CONTROL]


def test_supplement_cannot_launder_hidden_repair_rows_into_a_parent_slice():
    failed = {**TARGET, "actual": False, "passed": False}
    claimed = _packet([failed, CONTROL], passed=False, **BINDING)
    parent = _packet(
        [{**failed, "actual": 0}, CONTROL],
        passed=False,
        component_evidence=[claimed],
    )
    assert not measured_repair_checks(parent, [FINDING])
    with pytest.raises(ValueError, match="absent from its parent"):
        repair_component_summaries(
            [parent, _packet([{**TARGET, "name": "extra"}], probe="c")]
        )


@pytest.mark.parametrize(
    "old,new", [(True, 1), (1, 1.0), (False, 0), ({"x": [True]}, {"x": [1]})]
)
def test_additions_and_prior_judgments_preserve_typed_expectations(old, new):
    scenario = {"id": "check", "expected": old, "probe_sha256": "a" * 64}
    plan = {
        "integration_id": "example",
        "candidate": CANDIDATE,
        "scenarios": [scenario],
        "rows": [],
    }
    copied = {**plan, "scenarios": [dict(reversed(scenario.items()))]}
    assert permits_extension(plan, copied)
    assert permits_extension(
        plan, {**plan, "scenarios": [scenario, {**scenario, "id": "extra"}]}
    )
    changed = {**plan, "scenarios": [{**scenario, "expected": new}]}
    assert not permits_extension(plan, changed)
    prior = {"plan": plan, "plan_sha256": task_execution_hash(plan), "observations": []}
    with pytest.raises(ValueError, match="independent judgments"):
        supplement(
            prior,
            None,
            {**prior, "plan": changed, "independently_reviewed": True},
            plan,
            None,
            [],
            round_id="prior",
            snapshot_id="prior-snapshot",
        )


@pytest.mark.parametrize(
    "case",
    ["unchanged", "new-output", "already-mismatched", "independent", "plan-changed"],
)
def test_replay_qualifies_only_current_command_witnesses(monkeypatch, case):
    from dataclasses import replace
    from types import SimpleNamespace

    from multi_agent.cli import acceptance_evidence as coverage
    from multi_agent.cli import integration_verification as verification
    from multi_agent.core.review_input import ExecutedCommand, ExecutedLog

    def command(passed):
        row = {"name": "target", "expected": True, "actual": passed, "passed": passed}
        log = ExecutedLog(
            content=b"PUBLIC_BEHAVIOR=" + json.dumps(row).encode() + b"\n"
        )
        return ExecutedCommand(manifest={}, stdout=log, stderr=ExecutedLog(content=b""))

    test = command(True)
    old = {"command_stdout_sha256": test.stdout.sha256}
    if case == "independent":
        old = {
            "candidate_file": "lib.py",
            "action": "call",
            "function": "status",
            "observations": 1,
        }
    packet = _packet([{**TARGET, "observation": old}])
    card = SimpleNamespace(
        task_hash="d" * 64, acceptance_criteria=["Return a boolean."]
    )
    member = SimpleNamespace(
        task_run_id="member", task_input=SimpleNamespace(card=card)
    )
    record = SimpleNamespace(integration_id="demo", members=(member,))
    criteria = coverage.criteria(record.members)
    plan = {
        "integration_id": "demo",
        "candidate": CANDIDATE,
        "version": 1,
        "scenarios": [
            {"id": "target", "probe_sha256": packet["probe_sha256"], "expected": True}
        ],
        "rows": [
            {
                **criteria[0],
                "coverage": "complete",
                "obligations": [
                    {
                        "id": "status",
                        "text": "Return a boolean.",
                        "scenarios": ["target"],
                    }
                ],
            }
        ],
    }
    value = {
        "id": "target",
        "expected": True,
        "actual": True,
        "passed": True,
        "observation": old,
        "probe_sha256": packet["probe_sha256"],
        "result_sha256": "a" * 64,
    }
    gate = coverage.ledger(plan, criteria, [value])
    saved = replace(
        _frozen(packet),
        integration_id="demo",
        version=3,
        acceptance_evidence=gate,
        commands=(test,),
    )
    active = deepcopy(plan)
    if case == "plan-changed":
        active["scenarios"][0]["expected"] = 1
    if case == "already-mismatched":
        saved = replace(saved, commands=(command(False),))
    fresh = replace(saved, version=1, behavior_evidence=None, acceptance_evidence=None)
    if case in ("new-output", "independent"):
        fresh = replace(
            fresh,
            test_attempt=2,
            test_evidence_hash="e" * 64,
            commands=(command(False),),
        )
    store = SimpleNamespace(
        integration_reviews=lambda _: (
            SimpleNamespace(snapshot_id=saved.snapshot_id, test_attempt=1),
        ),
        acceptance_plan=lambda _: {"plan": active},
    )
    monkeypatch.setattr(verification.runner, "snapshot_for", lambda *_: saved)
    current = verification._with_linked_behavior(store, record, fresh)
    assert current.behavior_passed is (case in ("unchanged", "independent"))
    if case == "unchanged":
        assert current.snapshot_id == saved.snapshot_id
    if case == "plan-changed":
        assert not current.to_dict()["acceptance_evidence"]["observations"]
