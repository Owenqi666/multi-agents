"""Only an intact prior opinion can survive a new public measurement."""

import json
from pathlib import Path

import pytest
import test_owner_retained_review as retained

from multi_agent.cli import project_owner

ledger = retained.ledger
project = retained.project
synthetic_codex_auth_and_fake_environment = (
    retained.synthetic_codex_auth_and_fake_environment
)


@pytest.mark.parametrize(
    "change", ["lost_check", "lost_receipt", "changed_seat", "old_key"]
)
def test_retention_boundaries(ledger, tmp_path, monkeypatch, change):
    if change == "lost_check":
        earlier = ledger.run("work")
        assert earlier["workflow_outcome"] == "checks_and_review_passed"
    else:
        ledger.run("run")
        with monkeypatch.context() as old:
            if change == "old_key":
                old.setattr(project_owner, "review_key", lambda *_: {})
            earlier = ledger.run("review")
    sha = earlier["candidate"]
    waiting = retained._support(
        ledger, tmp_path, earlier, changed_check=change != "lost_check"
    )
    options = ()
    if change == "lost_check":
        check = ledger.root / "checks" / (sha + ".json")
        check.rename(check.with_suffix(".missing"))
    elif change == "lost_receipt":
        path = Path(earlier["review"]["receipt"])
        path.rename(path.with_suffix(".missing"))
    elif change == "changed_seat":
        options = ("--seat", "codex", "gpt-6.3-astra", "high")
    count = len(ledger.turns)
    state = ledger.root / "state.json"
    before = state.read_bytes()
    shown = ledger.run("show")
    assert shown["workflow_outcome"] == "open"
    assert not shown["independently_reviewed"]
    assert state.read_bytes() == before
    result = ledger.run("review", "--candidate", sha, *options)
    assert result["workflow_outcome"] == "open"
    assert result["candidate"] == sha != result["checkpoint_candidate"]
    assert result["checkpoint_candidate"] == waiting["checkpoint_candidate"]
    if change == "old_key":
        assert result == shown
        assert state.read_bytes() == before
        assert len(ledger.turns) == count
    else:
        assert result["independently_reviewed"]
        assert result["review"]["review_id"] == "review-2"
        assert len(ledger.turns) == count + 1
    assert ledger.run("show") == result
    assert ledger.run("review", *options) == result


@pytest.mark.parametrize("bad_id", ["absent", "null"])
def test_missing_id_cannot_identify_a_retained_review(ledger, tmp_path, bad_id):
    ledger.run("run")
    ledger.run("review")
    next_delivery = ledger.run("run")
    assert next_delivery["attempts"][-1]["request"]["owner_review"] == "review-1"
    previous = ledger.run("review")
    assert previous["review"]["review_id"] == "review-2"
    pending = retained._support(ledger, tmp_path, previous)
    path = ledger.root / "state.json"
    index = json.loads(path.read_bytes())
    for item in (index["review"], index["reviews"][-1]):
        if bad_id == "null":
            item["review_id"] = None
        else:
            del item["review_id"]
    path.write_text(json.dumps(index))
    before = ledger.run("show")
    assert not before["independently_reviewed"]
    assert before["workflow_outcome"] == "open"
    count = len(ledger.turns)
    reviewed = ledger.run("review", "--candidate", pending["candidate"])
    assert reviewed["review"]["review_id"] == "review-3"
    assert reviewed["independently_reviewed"] and reviewed["workflow_outcome"] == "open"
    assert len(ledger.turns) == count + 1
    assert reviewed == ledger.run("show") == ledger.run("review")
