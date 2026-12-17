"""A recheck can fail before dispatch, with no reviewer copy of the prior result."""

import asyncio
import json
from pathlib import Path

import pytest
import test_suite_recheck_gap as suite

from multi_agent.cli import integration_tests, project_owner_work

project = suite.project
ledger = suite.ledger
expected_output = suite.expected_output
synthetic_codex_auth_and_fake_environment = (
    suite.synthetic_codex_auth_and_fake_environment
)


@pytest.mark.parametrize("failure", ["missing-runtime", "after-preparation"])
def test_failed_preparation_preserves_unreviewed_check(
    ledger, expected_output, monkeypatch, failure
):
    async def defer_review(execute):
        return await execute(asyncio.Event()), True

    options = ("--runtime-read-path", str(expected_output.parent))
    expected_output.write_text("revision = 2\n")
    with monkeypatch.context() as local:
        local.setattr(project_owner_work, "_interruptible", defer_review)
        first = ledger.run("work", *options)
    prior = first["public_verification"]
    assert prior["status"] == "failed" and prior["review_deferred"] is True
    assert [row["exit_code"] for row in prior["commands"]] == [0, 1]
    assert not first["reviews"] and first["workflow_outcome"] == "open"
    manifest = Path(prior["commands"][1]["manifest"])
    evidence = manifest.read_bytes()
    path = ledger.root / "checks" / (first["candidate"] + ".json")
    saved = json.dumps(prior, indent=2).encode()
    path.write_bytes(saved)
    assert ledger.run("show")["public_verification"] == prior
    prepare = integration_tests._prepare
    prepared = []

    def interrupt(*args, **kwargs):
        prepared.append(prepare(*args, **kwargs).root)
        raise OSError("preparation failed before the first command")

    with monkeypatch.context() as local:
        if failure == "after-preparation":
            local.setattr(integration_tests, "_prepare", interrupt)
            retry = options
        else:
            retry = ("--runtime-read-path", str(expected_output.parent / "missing"))
        stopped = ledger.run("work", *retry)
    current = ledger.run("show")
    assert current["workflow_outcome"] == stopped["workflow_outcome"] == "open"
    assert current["attempts"] == first["attempts"]
    check = current["public_verification"]
    assert check["status"] == "unverified" and check["check_id"] != prior["check_id"]
    assert not check.get("commands") and json.loads(path.read_bytes()) == check
    assert current.get("failure_category") != "cleanup_incomplete"
    data = ledger.root.parents[1]
    archives = list(data.glob("owner-tests-*/previous-check.json"))
    assert [p.read_bytes() for p in archives] == [saved]
    if failure == "after-preparation":
        assert prepared == [archives[0].parent]
    expected_output.write_text("revision = 1\n")
    resumed = ledger.run("work", *options)
    assert resumed == ledger.run("show")
    assert resumed["workflow_outcome"] == "checks_and_review_passed"
    assert resumed["attempts"] == first["attempts"]
    assert resumed["reviews"][:-1] == current["reviews"]
    assert resumed["public_verification"]["check_id"] not in {
        prior["check_id"],
        check["check_id"],
    }
    assert manifest.read_bytes() == evidence and archives[0].read_bytes() == saved
