"""A previous writer could record a helper input but retain the old checkpoint."""

import json
from pathlib import Path

import pytest
import test_owner_support_reentry as support

from multi_agent.cli.owner_records import write_record

ledger = support.ledger
project = support.project
calls = support.calls
synthetic_codex_auth_and_fake_environment = (
    support.synthetic_codex_auth_and_fake_environment
)


@pytest.fixture
def history(ledger):
    first = ledger.run("work")
    prior = first["candidate"]
    helper = ledger.git(
        "-c",
        "user.name=Helper",
        "-c",
        "user.email=test@example.org",
        "commit-tree",
        ledger.git("rev-parse", prior + "^{tree}"),
        "-p",
        prior,
        "-m",
        "Same files on another commit",
    )
    ledger.help, ledger.change = True, False
    pending = ledger.run("run", "--candidate", prior)
    assert pending["status"] == "needs_support"
    assert pending["checkpoint_candidate"] == prior
    ledger.help, ledger.change = False, True
    return first, helper


def _old_input(ledger, helper):
    # Reproduce just the older writer's unpinned input. The files are the
    # same, but the requested commit and observed starting point differ.
    state = ledger.root / "state.json"
    data = json.loads(state.read_bytes())
    entry = data["attempts"][1]
    path = Path(entry["receipt"])
    receipt = json.loads(path.read_bytes())
    assert not receipt.get("delivery") and entry["checkpoint_candidate"] is None
    prior = entry["start_candidate"]
    receipt["candidate_before"] = receipt["inputs"]["candidate"] = helper
    for row in (entry, receipt["transition"]["entry"]):
        row["start_candidate"] = helper
        row["request"].update(candidate=helper, from_checkpoint=prior)
    entry["receipt_sha256"] = write_record(path, receipt)
    write_record(state, data)
    return state, path


def test_read_and_resume_the_exact_legacy_input(ledger, history, calls):
    first, helper = history
    state, path = _old_input(ledger, helper)
    before = state.read_bytes(), path.read_bytes()
    view = ledger.run("show")
    assert view["checkpoint_candidate"] == helper
    assert view["candidate"] == first["candidate"]
    assert view["review"] == first["review"]
    assert view["workflow_outcome"] == "open"
    assert view["attempts"][-1]["checkpoint_candidate"] is None
    count = len(ledger.turns)
    assert (
        ledger.run(
            "run", "--candidate", first["candidate"], "--support-candidate", helper
        )
        == view
    )
    assert len(ledger.turns) == count
    assert (state.read_bytes(), path.read_bytes()) == before
    latest = ledger.run(*support.ADVISOR)
    assert latest["workflow_outcome"] == support.PASSED
    assert ledger.git("rev-parse", latest["candidate"] + "^") == helper
    assert len(calls) == 1
    assert (
        json.loads(ledger.turns[-2][1]["public_feedback"]["text"])["candidate"]
        == helper
    )
    assert path.read_bytes() == before[1]
    assert ledger.run("show") == latest


@pytest.mark.parametrize("gap", ["receipt", "object", "lineage", "inputs"])
def test_an_unverifiable_legacy_helper_never_falls_back_to_the_old_tip(
    ledger, history, calls, gap
):
    first, helper = history
    if gap == "object":
        helper = "1" * len(helper)
    if gap == "lineage":
        helper = ledger.base
    state, path = _old_input(ledger, helper)
    if gap == "receipt":
        path.write_bytes(path.read_bytes() + b" ")
    if gap == "inputs":
        data = json.loads(state.read_bytes())
        receipt = json.loads(path.read_bytes())
        receipt["inputs"]["candidate"] = first["candidate"]
        data["attempts"][1]["receipt_sha256"] = write_record(path, receipt)
        write_record(state, data)
    before, turns = state.read_bytes(), len(ledger.turns)
    current = ledger.run("show")
    assert current["workflow_outcome"] == "open"
    assert not current["delivery_verified"] and current["workflow_note"]
    if gap in ("object", "lineage"):
        assert helper in current["workflow_note"]
    for command in (support.ADVISOR, ("run", "--candidate", first["candidate"])):
        assert current["workflow_note"] in ledger.refuse(*command)
    assert not calls and len(ledger.turns) == turns
    assert state.read_bytes() == before


def test_a_later_approval_cannot_hide_a_discarded_support_branch(
    ledger, history, calls
):
    first, helper = history
    revised = ledger.run("run", "--candidate", first["candidate"])
    later = ledger.run("work")
    assert later["candidate"] == revised["candidate"]
    assert later["workflow_outcome"] == support.PASSED
    assert ledger.git("rev-parse", later["candidate"] + "^") == first["candidate"]
    state, _ = _old_input(ledger, helper)
    prior = state.read_bytes()
    current = ledger.run("show")
    assert current["candidate"] == later["candidate"]
    assert current["review"] == later["review"]
    assert current["workflow_outcome"] == "open"
    assert not current["independently_reviewed"]
    assert not current["delivery_verified"]
    assert "support checkpoint" in current["workflow_note"].lower()
    assert current["workflow_note"] in ledger.refuse(*support.ADVISOR)
    assert state.read_bytes() == prior and not calls
