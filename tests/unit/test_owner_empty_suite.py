"""An unverified check without public commands has no suite to archive it in."""

import json

import pytest
import test_owner_recovery as recovery

from multi_agent.cli import project_owner_work

project = recovery.project
ledger = recovery.ledger
synthetic_codex_auth_and_fake_environment = (
    recovery.synthetic_codex_auth_and_fake_environment
)


@pytest.fixture(autouse=True, params=["empty", "missing"])
def no_commands(monkeypatch, request):
    def register(project):
        if request.param == "missing":
            return project
        repo, _, data, goals, capture = project
        rules = repo / ".multi-agent/rules.yaml"
        rules.parent.mkdir()
        rules.write_text(
            "version: 1\ncommands: {}\nimplementation: []\nprotected_paths: []\n"
        )
        git = recovery.projects._git
        git(repo, "add", ".multi-agent")
        git(
            repo,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@localhost",
            "commit",
            "-qm",
            "No registered commands",
        )
        return repo, git(repo, "rev-parse", "HEAD"), data, goals, capture

    monkeypatch.setattr(recovery.owners, "_register_smoke", register)


def test_unverified_retries_keep_history_without_starting_a_suite(ledger, monkeypatch):
    async def unexpected_suite(*args, **kwargs):
        pytest.fail("no public commands were registered")

    monkeypatch.setattr(project_owner_work, "_run_public_suite", unexpected_suite)
    checks = ledger.root / "checks"
    history = {}
    previous = None
    seen = set()
    for number in range(1, 4):
        result = ledger.run("work")
        current = ledger.run("show")
        check = current["public_verification"]
        assert result["workflow_outcome"] == current["workflow_outcome"] == "open"
        assert not current.get("failure_category")
        assert check["status"] == "unverified" and not check.get("commands")
        assert check["check_id"] not in seen
        seen.add(check["check_id"])
        assert len(current["attempts"]) == 1 and len(current["reviews"]) == number
        assert ledger.turns[-1][1]["public_verification"] == check
        assert not list(ledger.root.parents[1].glob("owner-tests-*"))
        if previous is not None:
            history[f"before-{check['check_id']}.json"] = previous
        assert {
            p.name: p.read_bytes() for p in (checks / "history").glob("*")
        } == history
        if number < 3:
            # Preserve the exact compact record, including an older writer's formatting.
            previous = json.dumps(check, indent=number).encode()
            (checks / (current["candidate"] + ".json")).write_bytes(previous)
