"""Keep help attached to its own attempt, outside the independent review."""

import fcntl
import json
import os

import pytest
import test_owner_recovery as recovery

from multi_agent.cli import project_consult, project_owner, project_owner_work
from multi_agent.store.project_store import ProjectStore

project = recovery.project
ledger = recovery.ledger
synthetic_codex_auth_and_fake_environment = (
    recovery.synthetic_codex_auth_and_fake_environment
)
ADVISOR = ("work", "--advisor", "codex", "gpt-6.3-astra", "ultra")
PASSED = "checks_and_review_passed"


@pytest.fixture
def calls(monkeypatch):
    sent = []

    async def answer(request, **kwargs):
        sent.append(json.loads((kwargs["cwd"] / "consultation-input.json").read_text()))
        return {"draft_goal": "Private suggestion."}, None, {"processes_stopped": True}

    monkeypatch.setattr(project_consult, "run_project_advisor", answer)
    return sent


def _stop(*args, **kwargs):
    raise KeyboardInterrupt


@pytest.fixture
def unstarted(ledger, calls, monkeypatch):
    ledger.help = True
    with monkeypatch.context() as local:
        local.setattr(ProjectStore, "start_consultation", _stop)
        with pytest.raises(KeyboardInterrupt):
            ledger.run(*ADVISOR)
    ledger.help = False
    assert not calls
    (reservation,) = (ledger.root / "run-1").glob("support-*.json")
    identifier = json.loads(reservation.read_text())["consultation_id"]
    path = ledger.root.parents[1] / "consultation-owners" / identifier
    assert path.read_bytes() == b""
    return path


def test_resume_unstarted_consultation_only_after_controller_exits(
    ledger, unstarted, calls
):
    identity = unstarted.stat()
    with unstarted.open("rb") as active:
        fcntl.flock(active, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert ledger.refuse(*ADVISOR)
        assert not calls
    assert ledger.run(*ADVISOR)["workflow_outcome"] == PASSED
    assert os.path.samestat(unstarted.stat(), identity)
    assert [call["consultation_id"] for call in calls] == [unstarted.name]


@pytest.mark.parametrize("invalid", ["link", "hardlink", "data", "mode"])
def test_unstarted_does_not_authorize_arbitrary_controller_files(
    ledger, unstarted, calls, invalid
):
    other = unstarted.with_suffix(".other")
    if invalid == "link":
        unstarted.rename(other)
        unstarted.symlink_to(other)
    elif invalid == "hardlink":
        other.hardlink_to(unstarted)
    elif invalid == "data":
        unstarted.write_text("unknown owner")
    else:
        unstarted.chmod(0o644)
    original = unstarted.read_bytes()
    assert ledger.refuse(*ADVISOR)
    assert not calls and len(ledger.turns) == 1
    assert unstarted.read_bytes() == original


@pytest.mark.parametrize("resume", ["automatic", "override", "other_advisor"])
def test_advice_survives_an_interrupt_between_review_and_owner_reservation(
    ledger, calls, monkeypatch, tmp_path, resume
):
    turn = project_owner._turn
    dispatch = project_owner_work.dispatch_owner

    def selected_turn(role, args, cwd, folder, prompt, schema, workspace=None):
        value, error, runtime = turn(role, args, cwd, folder, prompt, schema, workspace)
        if folder.name == "run-1":
            value["support_requests"] = [" Check zero. ", "", "Check zero."]
        if folder.name == "review-1":
            value.update(outcome="needs_work", findings=["Check negative values."])
        return value, error, runtime

    def stop_after_review(args, store, database):
        view = dispatch(args, store, database)
        if args.owner_action == "review":
            raise KeyboardInterrupt
        return view

    with monkeypatch.context() as local:
        local.setattr(project_owner, "_turn", selected_turn)
        local.setattr(project_owner_work, "dispatch_owner", stop_after_review)
        with pytest.raises(KeyboardInterrupt):
            ledger.run(*ADVISOR)
    initial = ledger.run("show")
    command = ADVISOR
    if resume == "override":
        note = tmp_path / "feedback"
        note.write_text("Explicit operator request.")
        command += ("--feedback", str(note))
    elif resume == "other_advisor":
        command = (*ADVISOR[:-1], "high")
    assert ledger.run(*command)["workflow_outcome"] == PASSED
    assert len(calls) == 1
    assert [name for name, _ in ledger.turns] == [
        "run-1",
        "review-1",
        "run-2",
        "review-2",
    ]
    for name, packet in ledger.turns:
        if name.startswith("review-"):
            assert "Private suggestion." not in json.dumps(packet)
    repair = ledger.turns[2][1]
    assert "Check negative values." in json.dumps(repair["last_independent_review"])
    if resume == "automatic":
        feedback = json.loads(repair["public_feedback"]["text"])
        assert feedback["specialist"] == {
            "candidate": initial["candidate"],
            "consultation_id": calls[0]["consultation_id"],
            "answer": {"draft_goal": "Private suggestion."},
        }
        assert feedback["public_test"] == initial["public_verification"]
        assert feedback["review"]["findings"] == ["Check negative values."]
    else:
        assert "Private suggestion." not in json.dumps(repair)
        if resume == "override":
            assert repair["public_feedback"]["text"] == "Explicit operator request."


def test_review_of_prior_delivery_does_not_consume_new_support_request(
    ledger, calls, tmp_path
):
    first = ledger.run("work")
    note = tmp_path / "feedback"
    note.write_text("Consider another requirement.")
    ledger.help = True
    pending = ledger.run("run", "--feedback", str(note))
    assert pending["checkpoint_candidate"] != first["candidate"]
    review = ledger.run(
        "review", "--candidate", first["candidate"], "--feedback", str(note)
    )
    assert review["workflow_outcome"] == "open"
    ledger.help = False
    assert ledger.run(*ADVISOR)["workflow_outcome"] == PASSED
    assert len(calls) == 1
    feedback = json.loads(ledger.turns[-2][1]["public_feedback"]["text"])
    assert feedback["consultation_id"] == calls[0]["consultation_id"]
    assert feedback["candidate"] == pending["checkpoint_candidate"]


@pytest.mark.parametrize("pause", ["none", "advice", "review", "concurrent"])
def test_resume_the_questions_actually_sent_for_this_attempt(
    ledger, calls, monkeypatch, pause
):
    turn = project_owner._turn
    consult = project_owner_work.consult
    dispatch = project_owner_work.dispatch_owner
    first, second = "Clarify the type.", "Clarify the range."

    def selected_turn(role, args, cwd, folder, prompt, schema, workspace=None):
        ledger.change = folder.name != "run-2"
        ledger.help = folder.name == "run-1" or (
            folder.name == "run-2" and pause != "review"
        )
        value, error, runtime = turn(role, args, cwd, folder, prompt, schema, workspace)
        if folder.name == "run-1":
            value["support_requests"] = [first]
        if folder.name == "run-2":
            value["support_requests"] = [first, second]
        if pause == "review" and folder.name == "review-1":
            value.update(outcome="needs_work", findings=["Check negative values."])
        return value, error, runtime

    def after_answer(args, data):
        response = consult(args, data)
        assert response["status"] == "succeeded"
        if pause in ("advice", "concurrent") and len(calls) == 2:
            raise KeyboardInterrupt
        return response

    def after_dispatch(args, store, database):
        view = dispatch(args, store, database)
        if pause == "concurrent" and len(ledger.turns) == 2:
            # A second controller resumes the same receipt before this one
            # asks its remaining question. Only the new controller asks both.
            with pytest.raises(KeyboardInterrupt):
                ledger.run(*ADVISOR)
        if pause == "review" and args.owner_action == "review":
            raise KeyboardInterrupt
        return view

    monkeypatch.setattr(project_owner, "_turn", selected_turn)
    if pause != "none":
        with monkeypatch.context() as local:
            local.setattr(project_owner_work, "consult", after_answer)
            local.setattr(project_owner_work, "dispatch_owner", after_dispatch)
            if pause == "concurrent":
                assert "support questions changed" in ledger.refuse(*ADVISOR)
            else:
                with pytest.raises(KeyboardInterrupt):
                    ledger.run(*ADVISOR)
        assert len(calls) == 2

    view = ledger.run(*ADVISOR)
    assert view["workflow_outcome"] == PASSED
    goal = ledger.turns[0][1]["confirmed_goal"]
    assert [c["original_goal"] for c in calls] == [
        goal + "\n\n" + first,
        goal + "\n\n" + (first + "\n" if pause == "concurrent" else "") + second,
    ]
    checkpoint = view["attempts"][0]["checkpoint_candidate"]
    assert all(c["baseline_commit"] == checkpoint for c in calls)
    turns = dict(ledger.turns)
    assert turns["run-3"]["public_feedback"] is not None
    feedback = json.loads(turns["run-3"]["public_feedback"]["text"])
    advice = feedback["specialist"] if pause == "review" else feedback
    assert advice == {
        "consultation_id": calls[1]["consultation_id"],
        "candidate": checkpoint,
        "answer": {"draft_goal": "Private suggestion."},
    }
    for name, packet in ledger.turns:
        if name.startswith("review-"):
            assert "Private suggestion." not in json.dumps(packet)
            assert second not in json.dumps(packet)


def test_conflicting_support_reservations_are_not_resolved_by_filename(tmp_path):
    # Older controllers could reserve both a subset and the complete list
    # for the same attempt if restarted before the next owner turn.
    from multi_agent.core.planning import planning_hash

    binding = {"attempt": 2, "questions": ["one", "two"]}
    for questions in (["two"], binding["questions"]):
        saved = {**binding, "questions": questions}
        path = tmp_path / f"support-{planning_hash(saved)}.json"
        path.write_text(json.dumps({"binding": saved, "consultation_id": path.stem}))
    with pytest.raises(ValueError, match="multiple support reservations"):
        project_owner_work._support_reservation(tmp_path, binding)
