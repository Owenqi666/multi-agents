"""A cumulative repair probe may justify dispatch only for the current source findings."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize(
    ("current_measurement", "another_finding", "expected_step"),
    [(None, False, "select"), (None, True, "select"), (False, False, "dispatch")],
    ids=[
        "old-red-current-unmeasured",
        "select-all-current-findings",
        "current-red-reused",
    ],
)
def test_repair_uses_current_source_finding(
    tmp_path, monkeypatch, current_measurement, another_finding, expected_step
):
    from multi_agent.core.review_input import repair_finding_hash
    from multi_agent.core.task_execution import task_execution_hash

    scripts = Path(__file__).resolve().parents[2] / "scripts/workflow_benchmark"
    monkeypatch.syspath_prepend(str(scripts))
    import workbench_acceptance_author as author
    import workbench_member as workflow
    from workbench_behavior import file_hash, merge_observations

    # Two verified reviews used the same local issue ID, path and title for different source.
    old = {
        "id": "F-001",
        "path": "service.py",
        "title": "Missing validation",
        "quote": "return width",
        "line_start": 5,
        "line_end": 5,
        "impact": "width is unchecked",
        "rationale": "positive width required",
    }
    current = {
        **old,
        "quote": "return height",
        "line_start": 9,
        "line_end": 9,
        "impact": "height is unchecked",
        "rationale": "positive height required",
    }
    facts = [current]
    if another_finding:
        facts.append(
            {**current, "id": "F-002", "title": "Wrong unit", "quote": "return units"}
        )
    candidate = "c" * 40
    results = {}
    probes = []
    history = []
    member = {"task_run_id": "member", "task_input": {"card": {"id": "T-0001"}}}
    for turn, (finding, target) in enumerate(
        ((old, False), (current, current_measurement)), 1
    ):
        binding = {"F-001": repair_finding_hash(finding)}
        spec = {
            "stage_id": "stage",
            "argv": ["python", f"observer-{turn}"],
            "finding_ids": ["F-001"],
            "finding_observations": {"F-001": ["target"]},
            "control_observations": ["control"],
            "finding_source_sha256": binding,
            "sha256": task_execution_hash(["neutral observer", turn]),
        }
        probes.append(spec)
        history.append(
            {
                "integration_id": f"old-iid-{turn}",
                "round_id": f"old-round-{turn}",
                "candidate": str(turn) * 40,
                "signature": f"old-signature-{turn}",
                "findings": [finding],
            }
        )
        # On this new candidate both frozen programs use identical local observation names.
        target_row = (
            {"name": "target", "kind": "unverified", "reason": "site not reached"}
            if target is None
            else {
                "name": "target",
                "kind": "behavior",
                "expected": True,
                "actual": False,
                "passed": False,
            }
        )
        checks = [
            target_row,
            {
                "name": "control",
                "kind": "behavior",
                "expected": True,
                "actual": True,
                "passed": True,
            },
        ]
        packet = {
            "candidate": candidate,
            "probe_sha256": spec["sha256"],
            "passed": target is None,
            "exit_code": 0 if target is None else 1,
            "checks": checks,
            "repair_obligations": {
                "findings": spec["finding_observations"],
                "controls": ["control"],
            },
            "finding_source_sha256": binding,
        }
        path = tmp_path / f"observation-{turn}.json"
        path.write_text(json.dumps(packet))
        results[spec["sha256"]] = {
            "candidate": candidate,
            "probe_sha256": spec["sha256"],
            "passed": packet["passed"],
            "path": str(path),
            "sha256": file_hash(path),
        }
    assert probes[0]["finding_source_sha256"] != probes[1]["finding_source_sha256"]
    entry = {
        "stage_id": "stage",
        "stage_run_id": "run",
        "baseline": "a" * 40,
        "current_repairs": history,
        "required_behavior_probe": {"stage_id": "stage", "probes": probes},
    }
    failure = SimpleNamespace(
        candidate=candidate,
        integration_id="current-iid",
        review={"round_id": "current-round"},
        test={"evidence_hash": "e" * 64},
    )
    actions = []

    class AtBoundary(Exception):
        pass

    def measure(_bench, stage, sha, probe):
        assert stage == "stage" and sha == candidate
        if "probes" in probe:
            return merge_observations(
                sha, [results[p["sha256"]] for p in probe["probes"]]
            )
        return results[probe["sha256"]]

    def select(_bench, _entry, _failure, _member, findings):
        assert findings == facts
        actions.append("select")
        raise AtBoundary

    def dispatch(label, *args, **options):
        assert label == "current-rework" and args[:3] == (
            "integration",
            "rework",
            failure.integration_id,
        )
        assert args[args.index("--review") + 1] == failure.review["round_id"]
        actions.append("dispatch")
        raise AtBoundary

    monkeypatch.setattr(workflow, "run_behavior", measure)
    monkeypatch.setattr(author, "authored_repair_probe", select)
    bench = SimpleNamespace(remaining=lambda: 60, registry=[], cli=dispatch)
    with pytest.raises(AtBoundary):
        workflow.repair_current(bench, "plan", entry, failure, {}, member, facts)
    assert actions == [expected_step]


def test_attribution_uses_the_current_source_and_its_own_unique_measured_rows():
    from multi_agent.core.review_input import (
        behavior_components,
        measured_repair_checks,
        repair_finding_hash,
    )

    source = {"id": "current", "path": "value.py", "quote": "return value"}
    candidate = "a" * 40
    target = {
        "name": "target",
        "kind": "behavior",
        "expected": 1,
        "actual": 0,
        "passed": False,
    }
    control = {
        "name": "control",
        "kind": "behavior",
        "expected": 1,
        "actual": 1,
        "passed": True,
    }
    unrelated = {"name": "stage-regression", "kind": "behavior", "passed": False}
    packet = {
        "candidate": candidate,
        "passed": False,
        "checks": [target, control, unrelated],
    }

    def binding(fid, digest):
        return {
            "repair_obligations": {
                "findings": {fid: ["target"]},
                "controls": ["control"],
            },
            "finding_source_sha256": {fid: digest},
        }

    source_hash = repair_finding_hash(source)
    linked = {**packet, **binding("current", source_hash)}
    assert not measured_repair_checks(packet, [source])
    assert not measured_repair_checks(
        {**linked, "checks": [{**target, "actual": 1}, control]}, [source]
    )
    assert not measured_repair_checks(
        {**linked, "checks": [target, {**control, "actual": True}]}, [source]
    )
    assert measured_repair_checks(linked, [source]) == [target, control]
    verdict_only = {k: v for k, v in target.items() if k != "actual"}
    assert not measured_repair_checks(
        {**linked, "checks": [verdict_only, control]}, [source]
    )
    assert not measured_repair_checks(
        {**packet, **binding("different", source_hash)}, [source]
    )
    assert not measured_repair_checks(linked, [{**source, "quote": "return other"}])
    assert not measured_repair_checks(
        {**linked, "checks": [target, target, control]}, [source]
    )
    assert not measured_repair_checks({**linked, "checks": [target]}, [source])

    component = {
        **binding("current", source_hash),
        "candidate": candidate,
        "passed": False,
        "repair_check_slice": [0, 2],
    }
    assert not measured_repair_checks(
        {**packet, "component_evidence": [{**component, "candidate": "b" * 40}]},
        [source],
    )
    # A legacy ordinary component has no saved row range. A shifted repair slice
    # cannot borrow its measurements by using the same local names.
    plain_component = {"candidate": candidate, "passed": False}
    green_target = {**target, "actual": 1, "passed": True}
    mixed = {
        **packet,
        "checks": [target, control, green_target, control],
        "component_evidence": [plain_component, component],
    }
    assert not measured_repair_checks(mixed, [source])
    mixed["checks"] = [unrelated, target, control]
    mixed["component_evidence"][1] = {**component, "repair_check_slice": [1, 3]}
    assert measured_repair_checks(mixed, [source]) == [target, control]
    overlapping = {**packet, "component_evidence": [component, component]}
    with pytest.raises(ValueError, match="cannot share"):
        measured_repair_checks(overlapping, [source])
    # Historical receipt decoding stays independent of eligibility for a new repair.
    assert len(list(behavior_components(overlapping))) == 2
