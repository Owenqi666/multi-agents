"""Review the current full delivery while a different support tip is pending."""

import pytest
import test_owner_recovery as recovery

from multi_agent.cli import project_owner

ledger = recovery.ledger
project = recovery.project
synthetic_codex_auth_and_fake_environment = (
    recovery.synthetic_codex_auth_and_fake_environment
)


@pytest.mark.parametrize("earlier", ["same_delivery", "same_commit", "none"])
def test_waiting_for_help_only_reuses_the_current_delivery_review(
    ledger, tmp_path, earlier
):
    first = ledger.run("run")["candidate"]
    previous = None
    if earlier != "none":
        previous = ledger.run("review", "--candidate", first)["review"]
        assert previous["request"]["delivery_attempt"] == 1

    feedback = tmp_path / "more"
    if earlier != "same_delivery":
        feedback.write_text("Reconfirm this exact delivery.")
        ledger.change = False
        repeated = ledger.run("run", "--feedback", str(feedback))
        assert repeated["candidate"] == first and repeated["review"] is None

    feedback.write_text("Ask for help on the new checkpoint.")
    ledger.change = ledger.help = True
    waiting = ledger.run("run", "--feedback", str(feedback))
    tip = waiting["checkpoint_candidate"]
    assert waiting["status"] == "needs_support"
    assert tip != first == waiting["candidate"]
    before = len(ledger.turns)
    result = ledger.run("review", "--candidate", first)
    assert result["workflow_outcome"] == "open"
    assert result["checkpoint_candidate"] == tip
    assert result["review"] is not None
    if earlier == "same_delivery":
        assert result["review"] == previous and len(ledger.turns) == before
    else:
        assert len(ledger.turns) == before + 1
        assert result["review"]["request"]["delivery_attempt"] == 2
        assert result["review"] != previous
    count = len(ledger.turns)
    assert ledger.run("review", "--candidate", first)["review"] == result["review"]
    assert len(ledger.turns) == count


def test_review_consumed_before_redelivery_cannot_answer_a_new_request(
    ledger, tmp_path, monkeypatch
):
    sha = ledger.run("run")["candidate"]
    prior = ledger.run("review")["review"]
    apply = project_owner._apply_attempt

    def legacy_delivery(root, state, receipt, *, run):
        # Earlier writers retained the old opinion on an unchanged commit.
        assert run and state["review"] == prior
        transition = apply(root, state, receipt, run=run)
        assert transition["entry"]["candidate"] == sha
        assert transition["entry"]["request"]["owner_review"] == prior["review_id"]
        retained = {
            "status": prior["outcome"],
            "review": prior,
            "independently_reviewed": True,
        }
        state.update(retained)
        transition["view"].update(retained)
        return transition

    feedback = tmp_path / "reason"
    ledger.change = False
    feedback.write_text("Deliver the same commit.")
    with monkeypatch.context() as old:
        old.setattr(project_owner, "_apply_attempt", legacy_delivery)
        second = ledger.run("run", "--feedback", str(feedback))
    assert second["review"] == prior and not second["independently_reviewed"]
    ledger.change = ledger.help = True
    feedback.write_text("Ask for help with the next change.")
    pending = ledger.run("run", "--feedback", str(feedback))
    tip = pending["checkpoint_candidate"]
    assert pending["review"] == prior and pending["status"] == "needs_support"
    assert tip != sha == pending["candidate"]
    count = len(ledger.turns)
    current = ledger.run("review", "--candidate", sha)
    assert len(ledger.turns) == count + 1
    assert current["reviews"] == [prior, current["review"]]
    assert current["review"]["request"]["delivery_attempt"] == 2
    assert current["checkpoint_candidate"] == tip
    assert current["workflow_outcome"] == "open"
    assert current["independently_reviewed"]
    assert ledger.run("review", "--candidate", sha)["review"] == current["review"]
    assert len(ledger.turns) == count + 1
