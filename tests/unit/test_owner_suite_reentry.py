"""A controller must revalidate its delivery after acquiring the test lease."""

import argparse

import pytest
import test_owner_recovery as recovery

from multi_agent.cli import project_owner, project_owner_work
from multi_agent.core.integration_testing import IntegrationTestResult
from multi_agent.store.project_store import ProjectStore

ledger = recovery.ledger
project = recovery.project
synthetic_codex_auth_and_fake_environment = (
    recovery.synthetic_codex_auth_and_fake_environment
)


@pytest.mark.parametrize("other", ["unconfirmed", "delivered", "reviewed"])
def test_another_controller_wins_before_suite_start(
    ledger, monkeypatch, tmp_path, other
):
    first = ledger.run("run")
    check = project_owner_work._public_check
    execute = project_owner_work.execute_integration_tests
    calls = []
    winner = []

    async def observe(**kwargs):
        calls.append(kwargs["attempt"])
        if other != "unconfirmed":
            return await execute(**kwargs)
        return IntegrationTestResult(
            status="cancelled",
            process_stopped=False,
            commands=(),
            reason="The runner is still active",
            preparation_path=None,
            preparation_sha256=None,
        )

    def interleave(args, view, repo, database, seconds):
        with monkeypatch.context() as local, ProjectStore(database) as store:
            local.setattr(project_owner_work, "_public_check", check)
            if other == "delivered":
                feedback = tmp_path / "change"
                feedback.write_text("Update the implementation")
                options = argparse.Namespace(
                    **(
                        vars(args)
                        | {"owner_action": "run", "feedback": feedback, "review": None}
                    )
                )
            else:
                options = args
            winner.append(project_owner.dispatch_owner(options, store, database))
        return check(args, view, repo, database, seconds)

    monkeypatch.setattr(project_owner_work, "execute_integration_tests", observe)
    monkeypatch.setattr(project_owner_work, "_public_check", interleave)
    result = ledger.run("work", status=1 if other == "unconfirmed" else 0)
    assert calls == ([] if other == "delivered" else [1])
    assert result["workflow_outcome"] == "open"
    assert result["candidate"] == first["candidate"]
    assert not result["reviews"]
    if other == "unconfirmed":
        assert result["failure_category"] == "cleanup_incomplete"
        assert "stop" in result["workflow_note"].lower()
        assert (
            ledger.run("show")["public_verification"]
            == winner[0]["public_verification"]
        )
    else:
        assert "changed" in result["workflow_note"].lower()
        assert ledger.run("show") == winner[0]
