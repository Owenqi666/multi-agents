"""A downlevel writer can preserve a prior failure field through a later result."""

import json
from pathlib import Path

import pytest
import test_owner_recovery as recovery

from multi_agent.cli import project_owner
from multi_agent.cli.owner_records import write_record

ledger = recovery.ledger
project = recovery.project
synthetic_codex_auth_and_fake_environment = (
    recovery.synthetic_codex_auth_and_fake_environment
)


def _keep_old_field(ledger, category):
    # Reproduce the older writer's treatment of unknown top-level fields,
    # without changing any receipt or the measurements for this delivery.
    index = ledger.root / "state.json"
    raw = json.loads(index.read_bytes())
    raw["failure_category"] = category
    index.write_text(json.dumps(raw))
    return index


@pytest.mark.parametrize(
    "category, code",
    [
        ("timeout", 1),
        ("cancelled", 130),
        ("auth_expired", 1),
        ("rate_limited", 1),
        ("model_unavailable", 1),
    ],
)
@pytest.mark.parametrize("action", ["run", "review"])
def test_new_verified_result_supersedes_retained_failure(
    ledger, tmp_path, action, category, code
):
    if action == "review":
        ledger.run("run")
    ledger.error = {"failure_category": category, "detail": "Previous stop"}
    failed = ledger.run(action, status=code)
    assert failed["failure_category"] == category
    ledger.error = None
    latest = ledger.run("work")
    assert latest["workflow_outcome"] == "checks_and_review_passed"
    index = _keep_old_field(ledger, category)
    history = latest["attempts"] if action == "run" else latest["reviews"]
    assert history[0]["failure_category"] == category
    receipts = [Path(item["receipt"]) for item in history]
    before = {path: path.read_bytes() for path in [index, *receipts]}
    turns = len(ledger.turns)
    current = ledger.run("show")
    assert current["workflow_outcome"] == "checks_and_review_passed"
    assert not current.get("failure_category") and not current["workflow_note"]
    feedback = tmp_path / "original"
    feedback.write_text(latest["public_evidence"]["text"])
    replay = ledger.run("review", "--feedback", str(feedback))
    assert replay == current
    assert len(ledger.turns) == turns
    assert {path: path.read_bytes() for path in before} == before


def test_delivery_after_retained_timeout_still_needs_review(ledger):
    ledger.error = {"failure_category": "timeout"}
    ledger.run("run", status=1)
    ledger.error = None
    candidate = ledger.run("run")
    _keep_old_field(ledger, "timeout")
    current = ledger.run("show")
    assert current == candidate
    assert not current["independently_reviewed"]
    assert current["workflow_outcome"] == "open"


def test_failure_without_a_matching_receipt_cannot_be_dismissed(ledger):
    ledger.error = {"failure_category": "timeout"}
    failed = ledger.run("run", status=1)
    ledger.error = None
    latest = ledger.run("work")
    assert latest["workflow_outcome"] == "checks_and_review_passed"
    for category in ("cancelled", "timeout"):
        if category == "timeout":
            Path(failed["attempts"][0]["receipt"]).unlink()
        _keep_old_field(ledger, category)
        current = ledger.run("show")
        assert current["workflow_outcome"] == "open"
        assert current["failure_category"] == category
        assert not current["independently_reviewed"]
        assert current["review"] == latest["review"]


@pytest.mark.parametrize("status", ["needs_support", "no_delivery"])
@pytest.mark.parametrize("category, code", [("cancelled", 130), ("auth_expired", 1)])
def test_later_non_delivery_is_open_without_the_prior_failure(
    ledger, monkeypatch, status, category, code
):
    ledger.error = {"failure_category": category}
    ledger.run("run", status=code)
    ledger.error = None
    if status == "needs_support":
        ledger.help = True
    else:
        result = {"status": status, "summary": "No change.", "support_requests": []}
        monkeypatch.setattr(
            project_owner,
            "_turn",
            lambda *args: (result, None, {"processes_stopped": True}),
        )
    latest = ledger.run("run")
    assert latest["status"] == status and latest["workflow_outcome"] == "open"
    _keep_old_field(ledger, category)
    assert ledger.run("show") == latest
    Path(latest["attempts"][-1]["receipt"]).unlink()
    unproven = ledger.run("show")
    assert unproven["workflow_outcome"] == "open"
    assert unproven["failure_category"] == category


def test_latest_failed_turn_keeps_its_own_diagnosis(ledger):
    ledger.error = {"failure_category": "cancelled"}
    ledger.run("run", status=130)
    ledger.error = {"raw_type": "project.validation", "detail": "Invalid report"}
    failed = ledger.run("run", status=1)
    index = _keep_old_field(ledger, "cancelled")
    before = index.read_bytes()
    current = ledger.run("show")
    assert current == failed
    assert current["status"] == "failed" and current["workflow_outcome"] == "open"
    assert current["attempts"][-1]["summary"] == "Invalid report"
    assert index.read_bytes() == before


def _legacy_failure(ledger, history, retained, *, omit_stop=False):
    # The older writer persisted the actual category only in receipt.error.
    index = _keep_old_field(ledger, retained)
    raw = json.loads(index.read_bytes())
    entry = raw[history][-1]
    path = Path(entry["receipt"])
    receipt = json.loads(path.read_bytes())
    recorded = entry.pop("failure_category")
    assert recorded == receipt["error"]["failure_category"]
    for key in ("entry", "view"):
        receipt["transition"][key].pop("failure_category")
    if omit_stop:
        receipt["runtime"].pop("processes_stopped")
    entry["receipt_sha256"] = write_record(path, receipt)
    write_record(index, raw)
    return index, path


@pytest.mark.parametrize(
    "action, history", [("run", "attempts"), ("review", "reviews")]
)
@pytest.mark.parametrize(
    "prior, latest",
    [
        ("cancelled", "timeout"),
        ("timeout", "cancelled"),
        ("auth_expired", "rate_limited"),
        ("rate_limited", "model_unavailable"),
        ("model_unavailable", "auth_expired"),
    ],
)
def test_legacy_failure_uses_the_latest_confirmed_error(
    ledger, action, history, prior, latest
):
    if action == "review":
        ledger.run("run")
    for category in (prior, latest):
        ledger.error = {"failure_category": category, "detail": category}
        failed = ledger.run(action, status=130 if category == "cancelled" else 1)
        assert failed["failure_category"] == category
    paths = _legacy_failure(ledger, history, prior)
    before = {path: path.read_bytes() for path in paths}
    turns = len(ledger.turns)
    current = ledger.run("show")
    assert current["failure_category"] == current["workflow_note"] == latest
    assert current["status"] == "failed" and current["workflow_outcome"] == "open"
    assert current[history] == json.loads(before[paths[0]])[history]
    assert len(ledger.turns) == turns
    assert {path: path.read_bytes() for path in paths} == before


def test_failed_implementation_and_review_have_no_shared_attempt_order(
    ledger, tmp_path
):
    ledger.run("run")
    ledger.error = {"failure_category": "cancelled"}
    ledger.run("review", status=130)
    feedback = tmp_path / "feedback"
    feedback.write_text("Try another implementation.")
    ledger.error = {"failure_category": "timeout"}
    ledger.run("run", "--feedback", str(feedback), status=1)
    _legacy_failure(ledger, "attempts", "cancelled")
    current = ledger.run("show")
    assert current["attempts"][-1]["attempt"] > current["reviews"][-1]["attempt"]
    assert current["failure_category"] == "cancelled"
    assert current["workflow_outcome"] == "open"
    assert (
        current["workflow_note"]
        == "Cannot verify which owner or review failure was last"
    )


@pytest.mark.parametrize("latest", ["future_failure", "cancelled"])
def test_unknown_error_or_missing_stop_cannot_replace_a_confirmed_failure(
    ledger, latest
):
    ledger.error = {"failure_category": "timeout"}
    ledger.run("run", status=1)
    ledger.error = {"failure_category": latest}
    ledger.run("run", status=130 if latest == "cancelled" else 1)
    _legacy_failure(ledger, "attempts", "timeout", omit_stop=latest == "cancelled")
    current = ledger.run("show")
    assert current["failure_category"] == "timeout"
    assert current["workflow_outcome"] == "open"
    assert current["workflow_note"] == "Cannot verify the latest owner failure"


def test_later_classified_failure_still_requires_the_retained_receipt(ledger):
    ledger.error = {"failure_category": "cancelled"}
    prior = ledger.run("run", status=130)
    ledger.error = {"failure_category": "timeout"}
    ledger.run("run", status=1)
    _legacy_failure(ledger, "attempts", "cancelled")
    Path(prior["attempts"][-1]["receipt"]).unlink()
    current = ledger.run("show")
    assert current["failure_category"] == "cancelled"
    assert current["workflow_outcome"] == "open"
    assert "verif" in current["workflow_note"].lower()
    assert prior["attempts"][-1]["receipt"] in current["workflow_note"]


def test_unknown_retained_failure_cannot_be_dismissed_by_a_later_approval(ledger):
    ledger.error = {"failure_category": "future_failure"}
    ledger.run("run", status=1)
    ledger.error = None
    approved = ledger.run("work")
    assert approved["workflow_outcome"] == "checks_and_review_passed"
    _keep_old_field(ledger, "future_failure")
    current = ledger.run("show")
    assert current["failure_category"] == "future_failure"
    assert current["workflow_outcome"] == "open"
    assert not current["independently_reviewed"]
    assert current["review"] == approved["review"]
