"""An explicit helper commit can itself become a work-in-progress checkpoint."""

import json
from pathlib import Path

import pytest
import test_owner_support_reentry as support
import test_project_cli as projects

ledger = support.ledger
project = support.project
calls = support.calls
synthetic_codex_auth_and_fake_environment = (
    support.synthetic_codex_auth_and_fake_environment
)


@pytest.fixture
def adoption(ledger, tmp_path):
    first = ledger.run("work")
    assert first["workflow_outcome"] == support.PASSED
    current = first["candidate"]
    helper = tmp_path / "helper"
    ledger.git("clone", "--quiet", "--local", str(ledger.repo), str(helper))
    projects._git(helper, "fetch", str(ledger.repo), current)
    projects._git(helper, "checkout", "-q", "--detach", current)
    (helper / "codec.py").write_text("def decode(): return 7\n")
    projects._git(helper, "add", "codec.py")
    projects._git(
        helper,
        "-c",
        "user.name=Helper",
        "-c",
        "user.email=test@example.org",
        "commit",
        "-qm",
        "Progress on the checkpoint",
    )
    checkpoint = projects._git(helper, "rev-parse", "HEAD")
    ledger.git("fetch", str(helper), checkpoint)
    assert ledger.git("rev-parse", checkpoint + "^") == current
    ledger.help = True
    ledger.change = False
    return (
        first,
        checkpoint,
        ("run", "--candidate", current, "--support-candidate", checkpoint),
    )


@pytest.mark.parametrize("edit", [False, True])
def test_help_and_continuation_use_the_adopted_commit(ledger, adoption, calls, edit):
    first, supplied, command = adoption
    ledger.change = edit
    waiting = ledger.run(*command)
    latest = waiting["attempts"][-1]
    assert latest["start_candidate"] == supplied
    assert waiting["status"] == "needs_support"
    assert waiting["candidate"] == first["candidate"]
    assert waiting["review"] == first["review"]
    assert waiting["workflow_outcome"] == "open"
    checkpoint = waiting["checkpoint_candidate"]
    if edit:
        assert ledger.git("rev-parse", checkpoint + "^") == supplied
    else:
        assert checkpoint == supplied
    assert latest["checkpoint_candidate"] == checkpoint
    receipt = json.loads(Path(latest["receipt"]).read_bytes())
    assert receipt["delivery"]["candidate"] == checkpoint
    assert ledger.git("rev-parse", receipt["delivery"]["ref"]) == checkpoint
    assert "codec.py" in latest["changed_paths"]
    n = len(ledger.turns)
    assert ledger.run("show") == waiting
    assert ledger.run(*command) == waiting and len(ledger.turns) == n
    ledger.help, ledger.change = False, True
    final = ledger.run(*support.ADVISOR)
    assert final["workflow_outcome"] == support.PASSED
    assert len(calls) == 1
    inputs = ledger.turns[-2][1]
    feedback = json.loads(inputs["public_feedback"]["text"])
    assert feedback["consultation_id"] == calls[0]["consultation_id"]
    assert feedback["candidate"] == inputs["candidate"] == checkpoint
    assert ledger.git("rev-parse", final["candidate"] + "^") == checkpoint
    assert (
        ledger.git("show", final["candidate"] + ":codec.py") == "def decode(): return 7"
    )
    assert final["review"]["candidate"] == final["candidate"]
    assert final["review"]["review_id"] != first["review"]["review_id"]
    assert ledger.git("rev-parse", "HEAD") == ledger.base


def test_changed_support_ref_cannot_supply_advice_or_a_retry(ledger, adoption, calls):
    first, supplied, command = adoption
    waiting = ledger.run(*command)
    receipt = json.loads(Path(waiting["attempts"][-1]["receipt"]).read_bytes())
    assert receipt.get("delivery", {}).get("candidate") == supplied
    ref = receipt["delivery"]["ref"]
    prior = (ledger.root / "state.json").read_bytes()
    turns = len(ledger.turns)
    ledger.git("update-ref", ref, first["candidate"], supplied)
    shown = ledger.run("show")
    assert not shown["delivery_verified"]
    assert shown["workflow_outcome"] == "open"
    for retry in (support.ADVISOR, command):
        assert "private reference no longer matches" in ledger.refuse(*retry)
    assert len(ledger.turns) == turns and not calls
    assert (ledger.root / "state.json").read_bytes() == prior
    ledger.git("update-ref", ref, supplied, first["candidate"])
    assert ledger.run(*command) == waiting
    assert len(ledger.turns) == turns and not calls


def test_support_alone_never_promotes_a_failed_turn(ledger, adoption):
    first, _, command = adoption
    ledger.error = {"detail": "Controller declined to start."}
    failed = ledger.run(*command, status=1)
    assert failed["status"] == "failed"
    assert failed["checkpoint_candidate"] == first["candidate"]
    assert failed["candidate"] == first["candidate"]
    assert not failed["attempts"][-1]["checkpoint_candidate"]
    assert failed["workflow_outcome"] == "open"


def test_resuming_at_a_new_support_checkpoint_needs_no_advisor(ledger, adoption):
    _, supplied, command = adoption
    ledger.run(*command)
    ledger.help, ledger.change = False, True
    resumed = ledger.run("run", "--candidate", supplied)
    assert resumed["status"] == "candidate_ready"
    assert ledger.git("rev-parse", resumed["candidate"] + "^") == supplied
    assert not resumed["independently_reviewed"]


@pytest.mark.parametrize("when", ["before_ref", "after_ref", "before_receipt"])
def test_interrupted_adoption_reuses_the_supplied_commit(
    ledger, adoption, monkeypatch, when
):
    first, supplied, command = adoption
    support.recovery.interrupt_publication(monkeypatch, ledger, when, *command)
    count = len(ledger.turns)
    index = ledger.root / "state.json"
    before = index.read_bytes()
    assert ledger.run("show")["workflow_outcome"] == "open"
    assert index.read_bytes() == before
    resumed = ledger.run(*command)
    assert resumed["checkpoint_candidate"] == supplied
    assert resumed["candidate"] == first["candidate"]
    assert resumed["workflow_outcome"] == "open"
    entry = resumed["attempts"][-1]
    assert entry["status"] == "needs_support"
    assert entry["attempt"] == 2 and len(resumed["attempts"]) == 2
    assert ledger.run(*command) == resumed and len(ledger.turns) == count


def test_help_on_the_unmodified_baseline_does_not_publish_an_empty_change(ledger):
    ledger.help, ledger.change = True, False
    pending = ledger.run(
        "run", "--candidate", ledger.base, "--support-candidate", ledger.base
    )
    assert pending["status"] == "needs_support"
    assert pending["checkpoint_candidate"] is None
    assert pending["candidate"] is None
    receipt = json.loads(Path(pending["attempts"][-1]["receipt"]).read_bytes())
    assert not receipt.get("delivery")
    assert not ledger.git("for-each-ref", "refs/multi-agent/candidates")


def _adopt_original_tree(ledger, prior):
    descendant = ledger.git(
        "-c",
        "user.name=Helper",
        "-c",
        "user.email=test@example.org",
        "commit-tree",
        ledger.git("rev-parse", ledger.base + "^{tree}"),
        "-p",
        prior,
        "-m",
        "Continue from the original files",
    )
    assert descendant != prior and ledger.git("rev-parse", descendant + "^") == prior
    ledger.help, ledger.change = True, False
    return descendant, ("run", "--candidate", prior, "--support-candidate", descendant)


@pytest.mark.parametrize("when", [None, "before_ref", "after_ref", "before_receipt"])
def test_checkpoint_may_return_to_the_original_tree(ledger, monkeypatch, when):
    first = ledger.run("work") if when else None
    previous = first["candidate"] if first else None
    supplied, command = _adopt_original_tree(ledger, previous or ledger.base)
    if when:
        support.recovery.interrupt_publication(monkeypatch, ledger, when, *command)
        assert ledger.run("show")["workflow_outcome"] == "open"
    expected_turns = len(ledger.turns) + (0 if when else 1)
    pending = ledger.run(*command)
    assert pending["status"] == "needs_support"
    assert pending["workflow_outcome"] == "open"
    assert pending["candidate"] == previous
    latest = pending["attempts"][-1]
    assert pending["checkpoint_candidate"] == latest["checkpoint_candidate"] == supplied
    receipt = json.loads(Path(latest["receipt"]).read_bytes())
    assert not receipt["delivery"]["changed_paths"]
    assert ledger.git("rev-parse", receipt["delivery"]["ref"]) == supplied
    assert ledger.run(*command) == ledger.run("show") == pending
    assert len(ledger.turns) == expected_turns
    ledger.help, ledger.change = False, True
    finished = ledger.run("run", "--candidate", supplied)
    assert ledger.git("rev-parse", finished["candidate"] + "^") == supplied


def test_adopting_a_descendant_cannot_deliver_an_empty_change(ledger):
    previous = ledger.run("work")["candidate"]
    _, command = _adopt_original_tree(ledger, previous)
    ledger.help = False
    failed = ledger.run(*command, status=1)
    latest = failed["attempts"][-1]
    assert "no change relative to the project baseline" in latest["summary"]
    assert not json.loads(Path(latest["receipt"]).read_bytes()).get("delivery")
    assert failed["candidate"] == failed["checkpoint_candidate"] == previous
    assert failed["workflow_outcome"] == "open"
