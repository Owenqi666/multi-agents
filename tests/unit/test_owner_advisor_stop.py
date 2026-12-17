"""Referral cannot transfer responsibility for stopping an advisor."""

import json
import shutil

import pytest
import test_owner_support_reentry as support

from multi_agent.cli import project_consult, project_owner_work

ledger = support.ledger
project = support.project
synthetic_codex_auth_and_fake_environment = (
    support.synthetic_codex_auth_and_fake_environment
)


@pytest.fixture
def advisor(ledger, monkeypatch, request):
    ledger.help = True
    calls = []

    async def answer(role, **options):
        cwd = options["cwd"]
        packet = json.loads((cwd / "consultation-input.json").read_bytes())
        calls.append((cwd, packet["consultation_id"]))
        ledger.help = False
        if len(calls) > 1:
            return {"draft_goal": "Try again."}, None, {"processes_stopped": True}
        if request.param == "interrupted":
            raise KeyboardInterrupt
        detail = {"detail": "Release not verified"}
        failure = {**detail, "raw_type": "adapter.cleanup_incomplete"}
        if request.param == "expired":
            failure = {**detail, "failure_category": "auth_expired"}
        if request.param == "stopped":
            return (
                None,
                {**detail, "failure_category": "timeout"},
                {"processes_stopped": True, "resources_released": True},
            )
        if request.param == "output":
            return (
                None,
                failure,
                {
                    "processes_stopped": True,
                    "resources_released": True,
                    "outputs_complete": False,
                },
            )
        if request.param == "success":
            return {"draft_goal": "Do not use."}, None, {"processes_stopped": False}
        if request.param == "resource":
            return (
                None,
                detail,
                {"processes_stopped": True, "resources_released": False},
            )
        return None, failure, {"processes_stopped": False, "resources_released": False}

    monkeypatch.setattr(project_consult, "run_project_advisor", answer)
    try:
        yield calls
    finally:
        for cwd, _ in calls:
            if cwd.exists():
                assert cwd.name.startswith("multi-agent-consultation-")
                for path in (cwd, *cwd.rglob("*")):
                    if path.is_dir() and not path.is_symlink():
                        path.chmod(0o700)
                shutil.rmtree(cwd)


def _check_pending(ledger, calls):
    folder, identifier = calls[0]
    index = ledger.root / "state.json"
    before = index.read_bytes()
    current = ledger.run("show")
    assert current.get("failure_category") == "cleanup_incomplete"
    assert identifier in current["workflow_note"]
    (reservation,) = (ledger.root / "run-1").glob("support-*.json")
    assert json.loads(reservation.read_bytes())["workspace"] == str(folder)
    assert not current["independently_reviewed"]
    assert current["workflow_outcome"] == "open"
    assert (folder / "consultation-input.json").exists()
    checkpoint = current["checkpoint_candidate"]
    for command in (
        support.ADVISOR,
        (*support.ADVISOR[:-1], "high"),
        ("run", "--candidate", checkpoint),
        ("review",),
    ):
        message = ledger.refuse(*command)
        assert "stop" in message.lower() and identifier in message
    assert index.read_bytes() == before
    assert len(ledger.turns) == len(calls) == 1


@pytest.mark.parametrize(
    "advisor", ["cleanup", "expired", "resource", "success"], indirect=True
)
def test_unconfirmed_advisor_stop_holds_the_checkpoint(ledger, advisor):
    outcome = ledger.run(*support.ADVISOR, status=1)
    assert outcome["failure_category"] == "cleanup_incomplete"
    assert outcome["workflow_outcome"] == "open"
    _check_pending(ledger, advisor)


@pytest.mark.parametrize("advisor", ["cleanup", "interrupted"], indirect=True)
def test_owner_loss_cannot_hide_an_unsettled_advisor(ledger, advisor, monkeypatch):
    consult = project_owner_work.consult

    def lose_controller(args, data):
        consult(args, data)
        raise KeyboardInterrupt

    with monkeypatch.context() as local:
        local.setattr(project_owner_work, "consult", lose_controller)
        with pytest.raises(KeyboardInterrupt):
            ledger.run(*support.ADVISOR)
    _check_pending(ledger, advisor)


@pytest.mark.parametrize(
    "advisor,stopped", [("stopped", True), ("output", False)], indirect=["advisor"]
)
def test_stopped_advisor_can_retry_even_when_no_answer_was_saved(
    ledger, advisor, stopped
):
    first = ledger.run(*support.ADVISOR, status=int(stopped))
    assert first.get("failure_category") == ("timeout" if stopped else None)
    assert first["workflow_outcome"] == "open"
    assert not advisor[0][0].exists()
    assert ledger.run(*support.ADVISOR)["workflow_outcome"] == support.PASSED
    assert len(advisor) == 2 and advisor[0][1] != advisor[1][1]
    assert all(not path.exists() for path, _ in advisor)


@pytest.mark.parametrize("advisor", ["cleanup", "stopped"], indirect=True)
def test_incomplete_reservation_is_readable_but_cannot_release_advice(ledger, advisor):
    failed = ledger.run(*support.ADVISOR, status=1)
    (reservation,) = (ledger.root / "run-1").glob("support-*.json")
    original = reservation.read_bytes()
    reservation.write_bytes(b"{")
    try:
        shown = ledger.run("show")
        assert shown["attempts"] == failed["attempts"]
        assert shown["failure_category"] == "cleanup_incomplete"
        assert str(reservation) in shown["workflow_note"]
        message = ledger.refuse(*support.ADVISOR)
        assert "advisor stop" in message.lower() and str(reservation) in message
        assert len(advisor) == len(ledger.turns) == 1
    finally:
        reservation.write_bytes(original)
    if failed["failure_category"] == "timeout":
        assert ledger.run(*support.ADVISOR)["workflow_outcome"] == support.PASSED
        assert len(advisor) == 2
    else:
        _check_pending(ledger, advisor)


def test_active_advisor_has_the_lease_but_is_not_reported_lost(ledger, monkeypatch):
    ledger.help = True
    seen = []

    async def read_while_running(role, **options):
        current = ledger.run("show")
        assert not current.get("failure_category")
        before = len(ledger.turns)
        message = ledger.refuse("run", "--candidate", current["checkpoint_candidate"])
        assert "already has an implementation executor" in message
        assert len(ledger.turns) == before
        seen.append(options["cwd"])
        ledger.help = False
        return {"draft_goal": "Use this result."}, None, {"processes_stopped": True}

    monkeypatch.setattr(project_consult, "run_project_advisor", read_while_running)
    result = ledger.run(*support.ADVISOR)
    assert result["workflow_outcome"] == support.PASSED
    assert len(seen) == 1 and not seen[0].exists()
