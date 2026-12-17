"""Only an attributed, unsettled legacy execution should hold a whole task."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
import test_suite_recheck_gap as suite

from multi_agent.cli import integration_tests, project_owner_work
from multi_agent.cli.owner_records import SUITE_STOP_RECORD

project = suite.project
ledger = suite.ledger
expected_output = suite.expected_output
synthetic_codex_auth_and_fake_environment = (
    suite.synthetic_codex_auth_and_fake_environment
)


@pytest.mark.parametrize("previous,stopped", [(False, False), (True, None)])
def test_unconfirmed_legacy_command_blocks_reentry_without_a_new_index(
    ledger, expected_output, monkeypatch, previous, stopped
):
    options = ("--runtime-read-path", str(expected_output.parent))
    first = ledger.run("work" if previous else "run", *options)
    expected_output.write_text("revision = 2\n")
    adapter = integration_tests.TaskTestRuntimeAdapter
    original = adapter.run
    run = project_owner_work._run_public_suite
    check = project_owner_work._public_check
    records = []

    async def lost_stop(self, command, *, sequence):
        result = await original(self, command, sequence=sequence)
        if sequence == 1:
            return result
        receipt = result.receipt
        assert receipt.resources_released and receipt.processes_stopped
        if stopped is None:
            last = replace(receipt.operations[-1], active=True)
            legacy = replace(receipt, operations=(*receipt.operations[:-1], last))
        else:
            item = replace(receipt.processes[-1], watcher_settled=False)
            legacy = replace(receipt, processes=(*receipt.processes[:-1], item))
        return replace(result, receipt=legacy)

    async def legacy_suite(*args, **kwargs):
        kwargs.pop("before_handoff", None)
        return await run(*args, **kwargs)

    def lost_controller(*args, **kwargs):
        row = check(*args, **kwargs)
        assert row["process_stopped"] is stopped
        # Legacy writers only left the raw command, without a stop marker.
        marker = ledger.root / SUITE_STOP_RECORD
        root = Path(json.loads(marker.read_bytes())["suite"])
        records.append(root / "logs/command-2/execution.json")
        marker.unlink()
        raise suite.ControllerGone

    with monkeypatch.context() as old:
        old.setattr(adapter, "run", lost_stop)
        old.setattr(project_owner_work, "_run_public_suite", legacy_suite)
        old.setattr(project_owner_work, "_public_check", lost_controller)
        with pytest.raises(suite.ControllerGone):
            ledger.run("work", *options)
    (path,) = records
    raw = path.read_bytes()
    assert json.loads(raw)["process_stopped"] is stopped
    count = len(ledger.turns)
    state = ledger.run("show")
    assert state["workflow_outcome"] == "open"
    assert state["failure_category"] == "cleanup_incomplete"
    assert state["candidate"] == first["candidate"]
    assert not state["independently_reviewed"]
    for action in ("review", "run", "work"):
        arguments = () if action == "review" else options
        assert "stop" in ledger.refuse(action, *arguments).lower()
    assert path.read_bytes() == raw
    assert ledger.run("show") == state
    assert len(ledger.turns) == count
