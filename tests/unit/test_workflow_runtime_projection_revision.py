"""A before-repair measurement may correct one unreadable target on the same frozen finding."""

import copy
import hashlib
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_task_workflow_cli as cli
from test_workflow_projection_registration import (
    PRIVATE,
    PUBLIC,
    SCRIPTS,
    SERVICE,
    selection,
)

from multi_agent.adapters import project_planner

pytestmark = pytest.mark.skipif(
    sys.platform != "darwin", reason="uses the registered public Seatbelt"
)

BAD_PATH = ["post_arg:self", "attr:parent", "attr:unavailable"]
TARGET = "parent-after-error"
CONTROL = "successful-move"


@pytest.fixture
def case(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    from public_runtime import clean_python
    from workbench import Workbench

    repo = tmp_path / "repo"
    repo.mkdir()
    cli.git(repo, "init", "-q")
    (repo / "service.py").write_text(SERVICE)
    cli.git(repo, "add", ".")
    cli.git(repo, "commit", "-qm", "public move operation")
    commit = cli.git(repo, "rev-parse", "HEAD")
    runtime = clean_python(tmp_path)
    bench = Workbench(
        {
            "repo": repo,
            "state_dir": tmp_path,
            "baseline": commit,
            "deadline_epoch": time.time() + 120,
            "python": sys.executable,
            "visible_command": [str(runtime), "-ISB"],
            "runtime_read_paths": [str(runtime.parent.parent)],
            "forbidden_runtime_paths": [],
            "claude_bin": "offline-fixture",
            "codex_bin": "offline-fixture",
        }
    )
    bench.data.mkdir()
    entry = {"stage_id": "attachment"}
    failure = SimpleNamespace(
        candidate=commit,
        integration_id="same-integration",
        review={"round_id": "same-review"},
    )
    member = {
        "task_input": {
            "card": {
                "id": "T-1000",
                "goal": "Keep the original parent after a rejected move.",
            }
        }
    }
    facts = [
        {
            "id": "attachment",
            "path": "service.py",
            "quote": "self._parent = parent",
            "title": "A declined move changes the parent.",
        }
    ]
    return bench, entry, failure, member, facts


def transport(monkeypatch, proposals):
    calls = []

    async def offline(request, **settings):
        index = len(calls)
        assert index < len(proposals), "unexpected repeat selector dispatch"
        calls.append(
            {
                "input": json.loads(
                    (settings["cwd"] / "planning-input.json").read_bytes()
                ),
                "dir": settings["cwd"].parent,
                "timeout": settings["timeout"],
                "end": time.time() + settings["timeout"],
            }
        )
        try:
            return settings["parse_output"](copy.deepcopy(proposals[index])), None, {}
        except ValueError as error:
            return None, {"raw_type": "project.validation", "detail": str(error)}, {}

    monkeypatch.setattr(project_planner, "_run_project_turn", offline)
    return calls


def read(path):
    return json.loads(Path(path).read_bytes())


def reopened(case):
    from workbench import Workbench

    bench, *rest = case
    return (Workbench(bench.job, reopen=True), *rest)


@pytest.mark.parametrize(
    ("path", "reason"),
    [
        (BAD_PATH, "AttributeError at attr:unavailable (receiver: Node)"),
        (
            ["post_arg:self", "attr:parent", "attr:parent", "attr:name"],
            "AttributeError at attr:name (receiver: None)",
        ),
    ],
)
def test_hit_target_projection_revised_with_frozen_controls_clock_and_findings(
    case, monkeypatch, path, reason
):
    from workbench_member import measure_targeted_repair, reproduces_findings

    original, corrected = selection(path), selection(PUBLIC)
    calls = transport(monkeypatch, [original, corrected])
    bench, _, failure, member, facts = case
    spec, observed = measure_targeted_repair(*case)
    assert reproduces_findings(observed, facts)
    assert len(calls) == 2
    first, again = (c["input"] for c in calls)
    assert (
        first["candidate"] == failure.candidate and first["current_findings"] == facts
    )
    assert first["original_card"] == member["task_input"]["card"]
    assert all(again[k] == v for k, v in first.items())
    assert again["rejected_selection"] == original
    feedback = again["projection_feedback"]
    first_evidence = calls[0]["dir"] / "measurement" / "review-evidence.json"
    first_packet = read(first_evidence)
    initial_target, initial_control = first_packet["checks"]
    assert initial_target["name"] == TARGET and initial_target["kind"] == "unverified"
    assert initial_target["observation"]["boundary"] == "projection"
    assert (
        initial_target["observation"]["observations"] == 1
        and initial_control["passed"] is True
    )
    assert feedback["candidate"] == failure.candidate
    assert feedback["probe_sha256"] == first_packet["probe_sha256"]
    assert (
        feedback["evidence_sha256"]
        == hashlib.sha256(first_evidence.read_bytes()).hexdigest()
    )
    assert again["selection_rejection"]
    assert [r["id"] for r in feedback["targets"]] == [TARGET]
    assert feedback["targets"][0]["path"] == path
    assert feedback["targets"][0]["reason"] == reason
    assert calls[0]["timeout"] > calls[1]["timeout"] > 0
    assert all(abs(c["end"] - bench.deadline) < 0.2 for c in calls)
    packet = read(observed["path"])
    measured = {r["name"]: r for r in packet["checks"]}
    assert measured[TARGET]["actual"] == {"raises": "ValueError", "after": "invalid"}
    assert measured[TARGET]["passed"] is False
    assert (
        measured[CONTROL]["actual"] == {"returns": "allowed"}
        and measured[CONTROL]["passed"] is True
    )
    assert packet["repair_obligations"] == {
        "findings": {"attachment": [TARGET]},
        "controls": [CONTROL],
    }
    assert read(calls[1]["dir"] / "selection.json") == corrected
    # Starting a new Workbench over the same directory cannot consume another model turn or measurement.
    proc_times = {
        p: p.stat().st_mtime_ns for p in bench.data.rglob("measurement/process.json")
    }
    assert len(proc_times) == 2
    cached, again_measured = measure_targeted_repair(*reopened(case))
    assert cached == spec and read(again_measured["path"]) == packet
    assert len(calls) == 2 and all(
        p.stat().st_mtime_ns == stamp for p, stamp in proc_times.items()
    )


@pytest.mark.parametrize("why", ["not-reached", "failed-control", "no-control"])
def test_no_revision_for_unreached_target_or_unqualified_controls(
    case, monkeypatch, why
):
    from workbench_member import measure_targeted_repair, reproduces_findings

    initial = selection(BAD_PATH)
    if why == "not-reached":
        initial["observations"][0]["function"] = "Node.not_called"
    elif why == "failed-control":
        initial["observations"][1]["expected_json"] = json.dumps(
            {"returns": "different"}
        )
    else:
        initial["observations"].pop()
        initial["control_observations"] = []
    calls = transport(monkeypatch, [initial])
    _, receipt = measure_targeted_repair(*case)
    assert not reproduces_findings(receipt, case[-1])
    checks = {r["name"]: r for r in read(receipt["path"])["checks"]}
    assert checks[TARGET]["kind"] == "unverified"
    assert checks[TARGET]["observation"]["observations"] == (
        0 if why == "not-reached" else 1
    )
    if why == "failed-control":
        assert checks[CONTROL]["passed"] is False
    measure_targeted_repair(*reopened(case))
    assert len(calls) == 1


def test_registration_and_runtime_share_the_same_single_revision(case, monkeypatch):
    from workbench_member import measure_targeted_repair, reproduces_findings

    calls = transport(monkeypatch, [selection(PRIVATE), selection(BAD_PATH)])
    _, seen = measure_targeted_repair(*case)
    assert (
        len(calls) == 2 and "attr:_parent" in calls[1]["input"]["selection_rejection"]
    )
    assert not reproduces_findings(seen, case[-1])
    rows = {r["name"]: r for r in read(seen["path"])["checks"]}
    assert (
        rows[TARGET]["kind"] == "unverified"
        and rows[TARGET]["observation"]["observations"] == 1
    )
    assert rows[CONTROL]["passed"] is True
    measure_targeted_repair(*reopened(case))
    assert len(calls) == 2


@pytest.mark.parametrize("tamper", ["control", "expectation-only", "fixture"])
def test_revision_cannot_change_a_passing_control_or_evade_target_remeasurement(
    case, monkeypatch, tamper
):
    from workbench_member import measure_targeted_repair

    original = selection(BAD_PATH)
    new = selection(PUBLIC)
    if tamper == "control":
        new["observations"][1]["expected_json"] = '{"returns": "different"}'
    elif tamper == "expectation-only":
        new["observations"][0]["path"] = BAD_PATH
        new["observations"][0]["expected_json"] = "null"
    else:
        new["python"] += "\n# changed fixture\n"
    calls = transport(monkeypatch, [original, new])
    for inputs in (case, reopened(case)):
        with pytest.raises(ValueError):
            measure_targeted_repair(*inputs)
    assert len(calls) == 2
    assert not (calls[1]["dir"] / "selection.json").is_file()
    assert not (calls[1]["dir"] / "measurement/process.json").is_file()
