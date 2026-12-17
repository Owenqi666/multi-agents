"""Check measurement identity before recording coverage or spending another attempt."""

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_workflow_workbench_recovery import arm, delivered, finish_stage, split  # noqa: F401

from multi_agent.core.review_input import repair_finding_hash
from multi_agent.core.task_execution import task_execution_hash

CANDIDATE = "c" * 40
PROBE = "a" * 64


@pytest.fixture(autouse=True)
def benchmark(monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[2] / "scripts/workflow_benchmark")
    )


def write(path, value):
    body = json.dumps(value).encode()
    path.write_bytes(body)
    return hashlib.sha256(body).hexdigest()


@pytest.mark.parametrize("changed", [False, True])
def test_stage_verifies_the_local_packet_before_accepting(arm, monkeypatch, changed):  # noqa: F811
    import workbench_acceptance as a

    bench, entry, replies = arm
    replies.extend(
        [
            ("split", 0, split("A")),
            ("leaf", 0, delivered("A")),
            *finish_stage(bench, "A"),
        ]
    )
    finish = a.finish_stage_review

    def review(*args):
        gate, signed = finish(*args)
        packet = signed["behavior_evidence"]
        assert packet["passed"] is True
        if changed:
            packet["passed"] = 1
        return gate, signed

    monkeypatch.setattr(a, "finish_stage_review", review)
    if changed:
        with pytest.raises(ValueError, match="did not bind"):
            bench.stage("plan", entry)
        assert [r[0] for r in replies] == ["accept"]
        assert not any(c["label"] == "accept" for c in bench.calls)
        assert "acceptance" not in entry and "accepted_behavior" not in entry
    else:
        assert bench.stage("plan", entry) == bench.job["baseline"]
        assert not replies
        assert (
            entry["accepted_behavior"]["review_round_id"]
            == entry["acceptance"]["review_round_id"]
        )


class Dispatch(Exception):
    pass


@pytest.mark.parametrize("changed_first", [False, True])
def test_resumed_supplement_uses_the_checked_parent(
    tmp_path, monkeypatch, changed_first
):
    import workbench_supplement as s

    folder = tmp_path / "acceptance-supplements" / "one"
    folder.mkdir(parents=True)
    path = folder / "attempt.json"
    parent = folder / "anchor.json"
    signed = {
        "review": {"round_id": "original"},
        "evaluation": {"plan_sha256": PROBE},
        "combined": None,
    }
    other = {**signed, "review": {"round_id": "another"}}
    state = {
        "anchor_sha256": write(parent, signed),
        "stage_id": "s",
        "integration_id": "i",
        "deadline_epoch": 20,
    }
    write(path, state)
    if changed_first:
        write(parent, other)
    read = Path.read_bytes

    def swap(self):
        body = read(self)
        if self == parent:
            write(parent, other)
        return body

    monkeypatch.setattr(Path, "read_bytes", swap)
    calls = []

    def cli(label, *args):
        calls.append(label)
        return {"test": {}}

    monkeypatch.setattr(
        s, "complete", lambda bench, entry, integrated, test, review, combined: review
    )
    bench = SimpleNamespace(root=tmp_path, deadline=50, db=[], cli=cli)
    entry = {"stage_id": "s"}
    if changed_first:
        with pytest.raises(ValueError, match="changed"):
            s.resume_stage_review(bench, entry, path)
        assert not calls and "acceptance_evaluations" not in entry
    else:
        assert s.resume_stage_review(bench, entry, path) == signed["review"]
        assert calls == ["resume-supplement"] and bench.deadline == 20
    assert json.loads(read(path)) == state


@pytest.mark.parametrize("supplement", [False, True])
@pytest.mark.parametrize(
    "change", ["none", "other", "raw", "candidate", "probe", "manifest", "registration"]
)
def test_enrollment_preserves_the_original_measurement(
    tmp_path, monkeypatch, supplement, change
):
    import workbench_acceptance as a
    import workbench_supplement as s

    stage = {"stage_id": "s"}
    source = [
        {"task_run_id": "member", "task_hash": "d" * 64, "ordinal": 1, "text": "ready"}
    ]
    integrated = {
        "candidate": {"commit": CANDIDATE},
        "integration_id": "i",
        "acceptance_criteria": source,
    }
    row = {
        **source[0],
        "coverage": "complete",
        "obligations": [{"id": "o", "text": "ready", "scenarios": ["good"]}],
    }
    scenario = {"id": "good", "probe_sha256": PROBE, "expected": True}
    spec = {
        "stage_id": "s",
        "sha256": PROBE,
        "argv": ["python", "probe.py"],
        "acceptance_contract": {"rows": [row], "scenarios": [scenario]},
    }
    test = {
        "candidate": integrated["candidate"],
        "status": "succeeded",
        "evidence_hash": "e" * 64,
        "attempt": 1,
        "required_commands": [{"executable": "visible", "args": []}],
        "unconfirmed_commands": [],
        "unexecuted_commands": [],
    }
    packet_path, raw_path = tmp_path / "evidence", tmp_path / "raw"
    check = {"name": "good", "expected": True, "actual": True, "passed": True}
    candidate = "b" * 40 if change == "candidate" else CANDIDATE
    probe = "e" * 64 if change == "probe" else PROBE
    manifest = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
    data = {"candidate": candidate, "passed": True, "checks": [check]}
    packet = {
        **data,
        "exit_code": 0,
        "probe_sha256": probe,
        "result_sha256": write(raw_path, data),
        "probe_manifest_sha256": "c" * 64 if change == "manifest" else manifest,
    }
    observation = {
        "candidate": candidate,
        "passed": True,
        "path": str(packet_path),
        "raw": str(raw_path),
        "sha256": write(packet_path, packet),
        "probe_sha256": probe,
    }
    if change == "other":
        write(
            packet_path, {**packet, "checks": [{**check, "actual": 1, "expected": 1}]}
        )
    elif change == "raw":
        write(raw_path, {**data, "checks": [{**check, "actual": 1, "expected": 1}]})
    original = packet_path.read_bytes(), raw_path.read_bytes()
    read = Path.read_bytes
    calls = []

    def restore(self):
        body = read(self)
        if change == "other" and self == packet_path:
            write(packet_path, packet)
        return body

    def cli(label, *args, **kwargs):
        calls.append(label)
        if label == "supplement-acceptance":
            raise Dispatch
        assert label in ("register-acceptance", "register-supplement")
        plan = json.loads(Path(args[args.index("--plan") + 1]).read_bytes())
        return {
            "acceptance_criteria": source,
            "plan_sha256": "f" * 64
            if change == "registration"
            else task_execution_hash(plan),
        }

    bench = SimpleNamespace(
        root=tmp_path,
        calls=[],
        registry=[],
        bins=[],
        job={"visible_command": ["visible"]},
        cli=cli,
        limits=list,
    )
    monkeypatch.setattr(Path, "read_bytes", restore)
    monkeypatch.setattr(a, "run_behavior", lambda *args: observation)
    monkeypatch.setattr(a, "command_probe", lambda *args: None)
    state = {
        "candidate": CANDIDATE,
        "stage_id": "s",
        "phase": "measured",
        "spec": spec,
        "observation": observation,
        "review_directory": "unused",
    }

    def seal():
        if supplement:
            prior = {
                "round_id": "r",
                "acceptance_evidence": {"plan": a.enroll([], source, integrated)},
            }
            return s._add(
                bench,
                stage,
                integrated,
                source,
                test,
                prior,
                None,
                [],
                state,
                tmp_path,
                "test",
            )
        return a.prepare_stage_acceptance(
            bench, stage, integrated, test, spec, generate=False
        )

    if change != "none":
        with pytest.raises(ValueError, match="changed"):
            seal()
        assert "supplement-acceptance" not in calls
        assert not stage.get("acceptance_evaluations")
        assert state["phase"] == "measured"
        if supplement and change != "registration":
            assert not calls and "plan_sha256" not in state
            assert not (tmp_path / "attempt.json").exists()
            assert not (tmp_path / "plan.json").exists()
    elif supplement:
        with pytest.raises(Dispatch):
            seal()
        assert calls == ["register-supplement", "supplement-acceptance"]
    else:
        _, result = seal()
        assert calls == ["register-acceptance"]
        sealed = Path(result["path"]).read_bytes()
        assert hashlib.sha256(sealed).hexdigest() == result["sha256"]
        assert json.loads(sealed)["checks"][0]["actual"] is True
    if change != "other":
        assert (read(packet_path), read(raw_path)) == original


@pytest.mark.parametrize("mode", ["duplicate", "direct", "archive"])
def test_repair_uses_the_proven_failure_to_recognize_a_duplicate(
    tmp_path, monkeypatch, mode
):
    import workbench_member as m

    fact = {
        "id": "F",
        "path": "source.py",
        "title": "return ready",
        "quote": "return item",
    }
    spec = {
        "stage_id": "s",
        "argv": ["python", "check.py"],
        "sha256": PROBE,
        "finding_source_sha256": {"F": repair_finding_hash(fact)},
        "finding_observations": {"F": ["target"]},
        "control_observations": ["control"],
    }
    control = {
        "kind": "behavior",
        "name": "control",
        "expected": True,
        "actual": True,
        "passed": True,
    }
    target = {**control, "name": "target", "passed": False, "actual": False}
    packet = {
        "candidate": CANDIDATE,
        "probe_sha256": PROBE,
        "passed": False,
        "exit_code": 1,
        "checks": [target, control],
        "finding_source_sha256": spec["finding_source_sha256"],
        "repair_obligations": {
            "findings": spec["finding_observations"],
            "controls": ["control"],
        },
    }
    path = tmp_path / "before"
    before = {
        "candidate": CANDIDATE,
        "passed": False,
        "path": str(path),
        "sha256": write(path, packet),
        "probe_sha256": PROBE,
    }
    failed = SimpleNamespace(
        candidate=CANDIDATE,
        integration_id="i",
        review={"round_id": "r"},
        test={"evidence_hash": "e" * 64},
    )
    stage = {
        "stage_id": "s",
        "stage_run_id": "run",
        "baseline": "a" * 40,
        "required_behavior_probe": spec,
    }
    member = {"task_run_id": "n", "task_input": {"card": {"id": "T"}}}
    calls = []

    original = Path.read_bytes

    def dispatch(label, *args, **kwargs):
        if label == "read-continuation-plan":
            return {
                "goal": {"repository": str(tmp_path)},
                "document": {"stages": [{"stage_id": "s", "approach": "continue"}]},
            }
        if label == "revise-current-stage":
            document = json.loads(Path(args[args.index("--document") + 1]).read_bytes())
            return {"source_plan_id": "p", "plan_id": "p2", "document": document}
        submitted = Path(args[args.index("--behavior-evidence") + 1])
        assert json.loads(original(submitted))["checks"][0]["actual"] is False
        calls.append(label)
        raise Dispatch

    current = {}
    bench = SimpleNamespace(
        registry=[], remaining=lambda: 60, cli=dispatch, root=tmp_path, repo=tmp_path
    )
    if mode == "archive":
        actor = dict(zip(("provider", "model", "effort"), m.FLAGSHIP, strict=True))
        stage["source_database"] = str(tmp_path / "archived-reference")
        bench.db = ["--database", tmp_path / "active-reference"]
        current["rework"] = {
            "child_id": "i",
            "result": {"status": "succeeded"},
            "request": {
                "member": member,
                "requested_actor": {"decision": {"choice": actor}},
            },
        }

        def resume(plan_id, entry):
            assert plan_id == "p2"
            source = json.loads(Path(entry["continued_source"]).read_bytes())
            assert source["source_database"] == str(tmp_path / "archived-reference")
            return dispatch(
                "continued", "--behavior-evidence", source["behavior_evidence"]
            )

        bench.stage = resume
    monkeypatch.setattr(m, "run_behavior", lambda *args: dict(before))

    def attempt():
        m.repair_current(bench, "p", stage, failed, current, member, [fact])

    def switch(self):
        data = original(self)
        if self == path:
            write(path, {**packet, "checks": [{**target, "actual": 0}, control]})
        return data

    if mode != "duplicate":
        monkeypatch.setattr(Path, "read_bytes", switch)
    with pytest.raises(Dispatch):
        attempt()
    if mode == "duplicate":
        monkeypatch.setattr(Path, "read_bytes", switch)
        with pytest.raises(ValueError, match="already handled|changed"):
            attempt()
    assert len(stage["current_repairs"]) == 1
    assert calls == ["continued" if mode == "archive" else "current-rework"]
    actual = json.loads(original(path))["checks"][0]["actual"]
    assert type(actual) is int and actual == 0
