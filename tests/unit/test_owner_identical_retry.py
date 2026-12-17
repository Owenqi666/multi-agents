"""Unpinned owner retries must not apply the same feedback twice."""

import json
import time

import pytest
import test_owner_recovery as recovery

from multi_agent.cli import project_owner, project_owner_work

ledger = recovery.ledger
project = recovery.project
synthetic_codex_auth_and_fake_environment = (
    recovery.synthetic_codex_auth_and_fake_environment
)


@pytest.mark.parametrize(
    "when, bound, previous_review, support",
    [
        ("before_ref", False, False, False),
        ("after_ref", True, False, False),
        ("before_receipt", False, True, False),
        ("after_ref", False, False, True),
        ("before_index", False, False, False),
    ],
)
def test_unpinned_feedback_resumes_only_the_original_turn(
    ledger, tmp_path, monkeypatch, when, bound, previous_review, support
):
    start = ledger.base
    if previous_review:
        start = ledger.run("run")["candidate"]
        ledger.run("review")
    feedback = tmp_path / "feedback"
    note = "Increment the counter once."
    feedback.write_text(
        json.dumps({"candidate": start, "note": note}) if bound else note
    )
    command = ("run", "--feedback", str(feedback))
    ledger.help = support
    if when == "before_index":
        write = project_owner._write

        def interrupt(path, value):
            if path.name == "state.json" and value["status"] == "candidate_ready":
                raise KeyboardInterrupt
            return write(path, value)

        with monkeypatch.context() as local:
            local.setattr(project_owner, "_write", interrupt)
            with pytest.raises(KeyboardInterrupt):
                ledger.run(*command)
    else:
        recovery.interrupt_publication(monkeypatch, ledger, when, *command)
    turns = ledger.turns.copy()
    attempt = 2 if previous_review else 1
    record = ledger.root / f"run-{attempt}" / "publication.json"
    delivery = json.loads(record.read_bytes())["delivery"]
    ledger.run("show")  # A read cannot consume a pending recovery.
    resumed = ledger.run(*command)
    assert ledger.turns == turns
    assert len(resumed["attempts"]) == attempt
    assert resumed["checkpoint_candidate"] == delivery["candidate"]
    assert resumed["status"] == ("needs_support" if support else "candidate_ready")
    assert ledger.git("rev-parse", delivery["ref"]) == delivery["candidate"]
    assert ledger.run("show") == resumed
    assert ledger.git("worktree", "list", "--porcelain").count("worktree ") == 1
    if not bound and not support:
        # On a later invocation, the same words refer to the new tip.
        new = ledger.run(*command)
        assert new["attempts"][-1]["start_candidate"] == delivery["candidate"]
        assert len(ledger.turns) == len(turns) + 1


def _pending(ledger, tmp_path, monkeypatch, *extra):
    feedback = tmp_path / "feedback"
    feedback.write_text("Increment.")
    command = ("run", "--feedback", str(feedback), *extra)
    recovery.interrupt_publication(monkeypatch, ledger, "after_ref", *command)
    sha = ledger.git(
        "for-each-ref", "--format=%(objectname)", "refs/multi-agent/candidates/"
    )
    return feedback, command, sha


@pytest.mark.parametrize(
    "change", ["words", "bound", "tip", "config", "budget", "tools", "manual"]
)
def test_new_request_after_publication_starts_from_the_recovered_tip(
    ledger, tmp_path, monkeypatch, change
):
    feedback, command, sha = _pending(ledger, tmp_path, monkeypatch)
    if change == "words":
        feedback.write_text("Decrement.")
    elif change == "bound":
        feedback.write_text(json.dumps({"candidate": sha, "note": "Add one."}))
    elif change == "tip":
        command += ("--candidate", sha)
    elif change == "config":
        policy = tmp_path / "policy.json"
        policy.write_text(
            json.dumps(
                {
                    "repo": str(ledger.repo),
                    "baseline": ledger.base,
                    "deadline_epoch": time.time() + 90,
                    "visible_command": ["check"],
                    "protected_paths": [],
                }
            )
        )
        command += ("--public-test-config", str(policy))
    elif change == "budget":
        command += ("--timeout", "90")
    elif change == "tools":
        tools = tmp_path / "tools"
        tools.mkdir()
        command += ("--tool-directory", str(tools))
    else:
        assert ledger.run("run")["candidate"] == sha
    delivered = ledger.run(*command)
    assert [name for name, _ in ledger.turns] == ["run-1", "run-2"]
    assert ledger.turns[-1][1]["public_feedback"]["text"] == feedback.read_text()
    assert delivered["attempts"][-1]["start_candidate"] == sha
    assert delivered["candidate"] != sha


@pytest.mark.parametrize(
    "action,support,pin",
    [
        ("work", False, False),
        ("work", True, False),
        ("run", False, False),
        ("work", False, True),
    ],
)
def test_new_work_feedback_belongs_to_the_recovered_checkpoint(
    ledger, tmp_path, monkeypatch, action, support, pin
):
    feedback = tmp_path / "feedback"
    feedback.write_text(json.dumps({"candidate": ledger.base, "note": "Increment."}))
    ledger.help = support
    recovery.interrupt_publication(
        monkeypatch, ledger, "after_ref", action, "--feedback", str(feedback)
    )
    sha = ledger.git(
        "for-each-ref", "--format=%(objectname)", "refs/multi-agent/candidates/"
    )
    ledger.help = False
    feedback.write_text(json.dumps({"candidate": sha, "note": "Now decrement."}))
    options = ("--candidate", sha) if pin else ()
    done = ledger.run("work", "--feedback", str(feedback), *options)
    assert [name for name, _ in ledger.turns] == ["run-1", "run-2", "review-1"]
    first, second = done["attempts"]
    assert first["candidate"] == (None if support else sha)
    assert first["checkpoint_candidate"] == second["start_candidate"] == sha
    received = ledger.turns[1][1]["public_feedback"]
    assert received["candidate"] == sha and received["text"] == feedback.read_text()
    assert done["candidate"] == second["candidate"] != sha
    assert done["workflow_outcome"] == "checks_and_review_passed"
    assert done["public_verification"]["delivery_attempt"] == second["attempt"]
    assert done["independently_reviewed"]


@pytest.mark.parametrize("invalid", ["previous", "unrelated", "stale_pin"])
def test_new_work_request_cannot_reuse_old_or_unrelated_feedback(
    ledger, tmp_path, monkeypatch, invalid
):
    feedback, _, sha = _pending(ledger, tmp_path, monkeypatch)
    candidate = {"previous": ledger.base, "unrelated": "b" * 40, "stale_pin": sha}
    feedback.write_text(json.dumps({"candidate": candidate[invalid], "note": "New."}))
    options = ("--candidate", ledger.base) if invalid == "stale_pin" else ()
    reason = ledger.refuse("work", "--feedback", str(feedback), *options)
    assert "public feedback belongs to a different candidate" in reason
    assert ledger.run("show")["checkpoint_candidate"] == sha
    assert len(ledger.turns) == 1


@pytest.mark.parametrize("replacement", ["Increment.", "Make another change."])
def test_work_recovery_rechecks_feedback_before_dispatch(
    ledger, tmp_path, monkeypatch, replacement
):
    feedback, _, sha = _pending(ledger, tmp_path, monkeypatch)
    feedback.write_text("Decrement.")
    dispatch = project_owner_work.dispatch_owner

    def replace_input(args, store, database):
        if args.owner_action == "run":
            assert args.candidate == sha
            feedback.write_text(replacement)
        return dispatch(args, store, database)

    command = ("work", "--feedback", str(feedback))
    with monkeypatch.context() as local:
        local.setattr(project_owner_work, "dispatch_owner", replace_input)
        assert "public feedback changed" in ledger.refuse(*command)
    current = ledger.run("show")
    assert current["checkpoint_candidate"] == sha
    assert len(current["attempts"]) == len(ledger.turns) == 1
    assert not current["reviews"] and not (ledger.root / "run-2").exists()

    feedback.write_text("Decrement.")
    done = ledger.run(*command)
    assert [name for name, _ in ledger.turns] == ["run-1", "run-2", "review-1"]
    assert ledger.turns[1][1]["public_feedback"]["text"] == "Decrement."
    assert done["attempts"][-1]["start_candidate"] == sha
    assert done["workflow_outcome"] == "checks_and_review_passed"


@pytest.mark.parametrize("invalid", ["role", "review", "wrong_candidate"])
def test_recovery_cannot_hide_an_invalid_request(
    ledger, tmp_path, monkeypatch, invalid
):
    feedback, command, sha = _pending(ledger, tmp_path, monkeypatch)
    if invalid == "role":
        command += ("--implementation", "codex", "model-1", "high")
    elif invalid == "review":
        command += ("--review", "missing-review")
    else:
        feedback.write_text(json.dumps({"candidate": ledger.base, "note": "New."}))
    assert ledger.refuse(*command, "--timeout", "60")
    assert ledger.run("show")["candidate"] == sha
    assert len(ledger.turns) == 1


@pytest.mark.parametrize("change", ["budget", "tools", "equivalent"])
def test_pinned_feedback_retry_checks_effective_options_without_a_prior_review(
    ledger, tmp_path, monkeypatch, change
):
    _, command, sha = _pending(
        ledger, tmp_path, monkeypatch, "--candidate", ledger.base
    )
    if change == "equivalent":
        resumed = ledger.run(*command, "--timeout", "60.0")
        assert resumed["candidate"] == sha
    else:
        options = ("--timeout", "90")
        if change == "tools":
            tools = tmp_path / "tools"
            tools.mkdir()
            options = ("--timeout", "60", "--tool-directory", str(tools))
        assert "checkpoint has changed" in ledger.refuse(*command, *options)
        # Finishing the pending publication must not make the next retry
        # match the narrower cached request either.
        assert "checkpoint has changed" in ledger.refuse(*command, *options)
        assert ledger.run(*command)["candidate"] == sha
    current = ledger.run("show")
    assert current["checkpoint_candidate"] == current["candidate"] == sha
    assert len(current["attempts"]) == len(ledger.turns) == 1


def test_pinned_retry_after_prior_review_uses_the_original_request(
    ledger, tmp_path, monkeypatch
):
    sha = ledger.run("run")["candidate"]
    previous = ledger.run("review")["review"]
    _, command, _ = _pending(ledger, tmp_path, monkeypatch, "--candidate", sha)
    resumed = ledger.run(*command)
    assert resumed["attempts"][-1]["request"]["owner_review"] == previous["review_id"]
    assert resumed["candidate"] != sha and resumed["review"] is None
    assert [name for name, _ in ledger.turns] == ["run-1", "review-1", "run-2"]


def test_retry_recognizes_the_same_feedback_and_effective_options(
    ledger, tmp_path, monkeypatch
):
    monkeypatch.delenv("MULTI_AGENT_PROFILE", raising=False)
    feedback, _, sha = _pending(ledger, tmp_path, monkeypatch)
    moved = feedback.rename(tmp_path / "same-input")
    resumed = ledger.run("run", "--feedback", str(moved), "--grace", "2.0")
    assert resumed["candidate"] == sha and len(ledger.turns) == 1


@pytest.mark.parametrize("pin", [False, True])
def test_integration_feedback_retry_uses_the_original_reviewed_input(
    ledger, monkeypatch, pin
):
    original = ledger.run("run")["candidate"]
    if pin:
        ledger.run("review")
    calls = []

    def reviewed(store, round_id, goal, candidate):
        calls.append((round_id, candidate))
        if round_id != "round" or candidate != original:
            raise ValueError("integration review belongs to another project candidate")
        return {"round_id": round_id, "candidate": candidate}

    monkeypatch.setattr(project_owner, "_integration_feedback", reviewed)
    command = ("run", "--review", "round")
    if pin:
        command += ("--candidate", original)
    recovery.interrupt_publication(monkeypatch, ledger, "after_ref", *command)
    prior = ledger.turns.copy()
    result = ledger.run(*command)
    assert len(result["attempts"]) == 2 and result["candidate"] != original
    assert ledger.turns == prior
    assert calls == [("round", original)]
    assert ledger.run("show") == result
    # A later invocation must validate the review against the new checkpoint.
    assert "another project candidate" in ledger.refuse("run", "--review", "round")
    assert calls[-1] == ("round", result["candidate"])
