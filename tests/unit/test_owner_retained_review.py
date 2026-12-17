"""A separate public check cannot turn history into an opinion on new evidence."""

import asyncio
import json

import pytest
import test_owner_correction_freshness as corrections

from multi_agent.cli import owner_evidence, owner_selected_review, project_owner

ledger = corrections.ledger
project = corrections.project
synthetic_codex_auth_and_fake_environment = (
    corrections.synthetic_codex_auth_and_fake_environment
)


def _support(ledger, tmp_path, earlier, *, changed_check=True):
    sha = earlier["candidate"]
    if changed_check:
        checks = ledger.root / "checks"
        checks.mkdir(exist_ok=True)
        (checks / (sha + ".json")).write_text(
            json.dumps(
                {
                    "candidate": sha,
                    "status": "failed",
                    "delivery_attempt": earlier["attempts"][-1]["attempt"],
                    "delivery_receipt_sha256": earlier["attempts"][-1][
                        "receipt_sha256"
                    ],
                }
            )
        )
    ledger.change = ledger.help = True
    feedback = tmp_path / "support"
    feedback.write_text("Consider another requirement.")
    waiting = ledger.run("run", "--feedback", str(feedback))
    assert waiting["status"] == "needs_support"
    assert waiting["candidate"] == sha != waiting["checkpoint_candidate"]
    assert waiting["review"] == earlier["review"]
    assert waiting["workflow_outcome"] == "open"
    if changed_check:
        assert waiting["public_verification"]["status"] == "failed"
        assert not waiting["independently_reviewed"]
    return waiting


def _opinion(response, outcome):
    response[0].update(
        outcome=outcome,
        findings=["Check the boundary."] if outcome == "needs_work" else [],
    )


@pytest.mark.parametrize("outcome", ["approved", "needs_work", "unverified"])
def test_a_later_host_check_keeps_the_opinion_historical(
    ledger, tmp_path, monkeypatch, outcome
):
    original = project_owner._turn

    def turn(role, args, cwd, folder, prompt, schema, workspace=None):
        response = original(role, args, cwd, folder, prompt, schema, workspace)
        if not workspace:
            _opinion(response, outcome)
        return response

    monkeypatch.setattr(project_owner, "_turn", turn)
    ledger.run("run")
    earlier = ledger.run("review")
    waiting = _support(ledger, tmp_path, earlier)
    count = len(ledger.turns)
    state = ledger.root / "state.json"
    raw = state.read_bytes()
    for options in [(), ("--candidate", earlier["candidate"])]:
        assert ledger.run("review", *options) == waiting == ledger.run("show")
        assert state.read_bytes() == raw and len(ledger.turns) == count
    # The user can still request a new opinion on a specific new input.
    evidence = tmp_path / "evidence"
    evidence.write_text("Check the latest failure.")
    fresh = ledger.run("review", "--feedback", str(evidence))
    assert fresh["reviews"] == [earlier["review"], fresh["review"]]
    assert fresh["independently_reviewed"] and fresh["workflow_outcome"] == "open"
    assert fresh["checkpoint_candidate"] == waiting["checkpoint_candidate"]
    assert len(ledger.turns) == count + 1


@pytest.mark.parametrize(
    "outcome, legacy, changed_check",
    [
        ("approved", True, True),
        ("needs_work", True, True),
        ("unverified", True, False),
        ("approved", False, True),
        ("needs_work", False, True),
    ],
)
def test_upgrade_checks_the_actual_correction_even_if_the_host_check_changed(
    ledger, tmp_path, monkeypatch, outcome, legacy, changed_check
):
    original = project_owner._turn
    ledger.change = False
    reports = []

    def turn(role, args, cwd, folder, prompt, schema, workspace=None):
        if workspace and folder.name in ("run-1", "run-2"):
            initial = folder.name == "run-1"
            if initial:
                (cwd / "feature.py").write_text("value = 1\n")
                (cwd / "test_status.py").write_text(corrections.TEST)
            observation = asyncio.run(
                args._public_test_bridge.selected_measure(
                    corrections.SELECT if initial else corrections.CORRECT, 20
                )
            )
            assert observation["status"] == "passed"
            archive = folder / "public-tests"
            archive.mkdir(exist_ok=True)
            observation["request_id"] = "first" if initial else "correction"
            (archive / "request.json").write_text(json.dumps(observation))
            if initial:
                (cwd / "feature.py").write_text("value = 2\n")
        response = original(role, args, cwd, folder, prompt, schema, workspace)
        if workspace is None:
            result = json.loads((cwd / "selected-public-tests.json").read_text())
            reports.append(result)
            assert result["status"] == ("unverified" if len(reports) == 1 else "passed")
            _opinion(response, "unverified" if len(reports) == 1 else outcome)
        return response

    monkeypatch.setattr(project_owner, "_turn", turn)
    current_plan = owner_selected_review.review_plan

    def old_plan(*args, **kwargs):
        planned = current_plan(*args, **kwargs)
        for decision in planned[-1]:
            decision.pop("prior_measurement", None)
        return planned

    ledger.run("run")
    ledger.run("review")
    ledger.run("run")
    with monkeypatch.context() as old:
        if legacy:
            old.setattr(owner_selected_review, "review_plan", old_plan)
            old.setattr(owner_evidence, "review_plan", old_plan)
        earlier = ledger.run("review")
        assert earlier["independently_reviewed"]
        assert ("prior_measurement" in reports[-1]["replacement_requests"][0]) != legacy
        waiting = _support(ledger, tmp_path, earlier, changed_check=changed_check)

    count = len(ledger.turns)
    saved = {p: p.read_bytes() for p in ledger.root.glob("review-*/*.json")}
    before = ledger.run("show")
    assert before["review"] == earlier["review"]
    assert not before["independently_reviewed"] and before["workflow_outcome"] == "open"
    refreshed = ledger.run("review", "--candidate", earlier["candidate"])
    assert refreshed["workflow_outcome"] == "open"
    assert refreshed["checkpoint_candidate"] == waiting["checkpoint_candidate"]
    if legacy:
        assert refreshed["independently_reviewed"]
        assert refreshed["reviews"] == earlier["reviews"] + [refreshed["review"]]
        assert refreshed["review"]["request"]["delivery_attempt"] == 2
        assert (
            reports[-1]["replacement_requests"][0]["prior_measurement"]["result"]
            == (reports[0]["runs"][0]["result"])
        )
    else:
        assert refreshed == before
    assert ledger.run("review") == refreshed == ledger.run("show")
    assert len(ledger.turns) == count + int(legacy)
    assert all(p.read_bytes() == raw for p, raw in saved.items())
