"""Interrupted public checks cannot restore a previous whole-task approval."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
import test_owner_recovery as recovery

from multi_agent.cli import (
    integration_tests,
    project_owner,
    project_owner_work,
    workspaces,
)

project = recovery.project
ledger = recovery.ledger
synthetic_codex_auth_and_fake_environment = (
    recovery.synthetic_codex_auth_and_fake_environment
)


class ControllerGone(BaseException):
    """No runtime result was delivered. Do not emulate a confirmed cancellation."""


def successful_first(ledger):
    first = ledger.run("work")
    assert first["workflow_outcome"] == "checks_and_review_passed"
    assert first["public_verification"]["status"] == "passed"
    assert first["independently_reviewed"]
    assert [turn for turn, _ in ledger.turns] == ["run-1", "review-1"]
    return first


def lose_second_suite(ledger, first, monkeypatch):
    execute = project_owner_work.execute_integration_tests
    suites, active, transfers = [], [], []

    async def observe(**kwargs):
        suites.append(kwargs)
        return await execute(**kwargs)

    async def no_response(self, command, *, sequence):
        (job,) = suites
        assert job["lease"].active
        assert job["candidate"].commit == first["candidate"]
        assert job["attempt"] == first["attempts"][-1]["attempt"]
        assert job["integration_id"] == first["owner_id"]
        preparation = job["root"] / "context/integration-test.json"
        assert preparation.is_file()
        assert (
            json.loads(preparation.read_bytes())["candidate"]["commit"]
            == first["candidate"]
        )
        transfers.append((command.name, sequence))
        # Independent readers can still open history while this lease is busy.
        with (
            pytest.raises(BlockingIOError),
            workspaces.existing_executor_lease(
                ledger.repo / ".git", source=ledger.repo
            ),
        ):
            pytest.fail("another writer entered while the suite was active")
        active.append(ledger.run("show"))
        raise ControllerGone

    with monkeypatch.context() as local:
        local.setattr(project_owner_work, "execute_integration_tests", observe)
        local.setattr(integration_tests.TaskTestRuntimeAdapter, "run", no_response)
        with pytest.raises(ControllerGone):
            ledger.run("work")
    assert transfers == [("smoke", 1)]
    (job,) = suites
    assert not job["lease"].active
    assert not (job["root"] / "logs/command-1/execution.json").exists()
    assert (
        job["root"]
        != Path(first["public_verification"]["commands"][0]["manifest"]).parents[2]
    )
    (live,) = active
    assert live["workflow_outcome"] == "open" and not live["independently_reviewed"]
    assert live.get("failure_category") != "cleanup_incomplete"
    assert len(ledger.turns) == 2
    # A new writer can acquire the OS lock. Whether the prior handoff is
    # unresolved must now be decided using durable state.
    with workspaces.existing_executor_lease(ledger.repo / ".git", source=ledger.repo):
        pass


@pytest.mark.parametrize("action", ["show", "run", "review", "work"])
def test_unsettled_public_recheck_cannot_resume_or_restore_approval(
    ledger, monkeypatch, action, tmp_path
):
    first = successful_first(ledger)
    history = [Path(e["receipt"]) for e in [*first["attempts"], *first["reviews"]]]
    saved = {p: p.read_bytes() for p in history}
    lose_second_suite(ledger, first, monkeypatch)
    state = ledger.root / "state.json"
    before = state.read_bytes()
    after = ledger.run("show")
    assert after["candidate"] == first["candidate"]
    assert (
        after["attempts"] == first["attempts"] and after["reviews"] == first["reviews"]
    )
    assert state.read_bytes() == before
    assert all(p.read_bytes() == raw for p, raw in saved.items())
    if action == "show":
        assert after["workflow_outcome"] == "open", (
            after["status"],
            after.get("failure_category"),
            first["public_verification"]["check_id"],
            (after.get("public_verification") or {}).get("check_id"),
        )
        assert not after["independently_reviewed"]
        assert after.get("failure_category") == "cleanup_incomplete"
        assert after.get("workflow_note")
        return

    async def no_suite(**kwargs):
        pytest.fail(
            "second suite handoff was left unresolved, but a third suite started"
        )

    def no_provider(*args, **kwargs):
        pytest.fail(f"unsettled public suite still allowed a new {action} turn")

    feedback = tmp_path / "fresh-feedback.txt"
    feedback.write_text("Revisit this exact candidate with fresh public feedback.")
    flags = ("--feedback", str(feedback)) if action in ("run", "review") else ()
    with monkeypatch.context() as local:
        local.setattr(project_owner_work, "execute_integration_tests", no_suite)
        local.setattr(project_owner, "_turn", no_provider)
        note = ledger.refuse(action, *flags)
    assert "stop" in note.lower() or "unconfirmed" in note.lower(), note
    assert len(ledger.turns) == 2 and state.read_bytes() == before
    assert all(p.read_bytes() == raw for p, raw in saved.items())


def test_completed_recheck_can_restart_before_compact_result_publication(
    ledger, monkeypatch
):
    first = successful_first(ledger)
    check = project_owner_work._public_check
    finished = []

    def settled(*args, **kwargs):
        row = check(*args, **kwargs)
        assert row["status"] == "passed" and row["candidate"] == first["candidate"]
        assert (
            row["commands"][0]["manifest"]
            != first["public_verification"]["commands"][0]["manifest"]
        )
        finished.append(row["commands"][0]["manifest"])
        raise ControllerGone

    with monkeypatch.context() as local:
        local.setattr(project_owner_work, "_public_check", settled)
        with pytest.raises(ControllerGone):
            ledger.run("work")
    assert len(finished) == 1 and Path(finished[0]).is_file()
    assert len(ledger.turns) == 2
    assert ledger.run("show").get("failure_category") != "cleanup_incomplete"
    resumed = ledger.run("work")
    assert resumed["workflow_outcome"] == "checks_and_review_passed"
    assert resumed["candidate"] == first["candidate"]
    assert (
        resumed["public_verification"]["check_id"]
        != first["public_verification"]["check_id"]
    )
    assert resumed["reviews"][0] == first["reviews"][0] and len(resumed["reviews"]) == 2
    assert [turn for turn, _ in ledger.turns] == ["run-1", "review-1", "review-2"]


def test_lost_runtime_snapshot_cannot_claim_a_clean_stop(ledger, monkeypatch):
    calls = []

    async def no_response(self, command, *, sequence):
        calls.append((command.name, sequence))
        raise OSError("lost response")

    def no_snapshot(self):
        calls.append("snapshot")
        raise OSError("lost runtime snapshot")

    with monkeypatch.context() as local:
        local.setattr(integration_tests.TaskTestRuntimeAdapter, "run", no_response)
        local.setattr(integration_tests.TaskTestRuntimeAdapter, "snapshot", no_snapshot)
        result = ledger.run("work", status=1)
    assert calls == [("smoke", 1), "snapshot"]
    assert result.get("failure_category") == "cleanup_incomplete"
    assert ledger.run("show").get("failure_category") == "cleanup_incomplete"
    assert len(ledger.turns) == 1


def test_interruption_during_preparation_does_not_claim_a_handoff(ledger, monkeypatch):
    def interrupted(*args, **kwargs):
        raise ControllerGone

    with monkeypatch.context() as local:
        local.setattr(integration_tests, "_prepare", interrupted)
        with pytest.raises(ControllerGone):
            ledger.run("work")
    assert len(ledger.turns) == 1
    assert ledger.run("show").get("failure_category") != "cleanup_incomplete"
    result = ledger.run("work")
    assert result["workflow_outcome"] == "checks_and_review_passed"
    assert [turn for turn, _ in ledger.turns] == ["run-1", "review-1"]
