"""Failures recorded by earlier pytest observers survive explicit corrections."""

import json

import pytest
import test_owner_selected_history as plans

from multi_agent.cli import owner_selected_review
from multi_agent.cli.owner_evidence import _selected
from multi_agent.cli.owner_records import write_record
from multi_agent.cli.owner_selected_review import (
    registered_attempts,
    selected_requests,
)
from multi_agent.core.whole_task_flow import selected_evidence_key

repository = plans.repository
history = plans.history
commit = plans.public.commit
SOURCE = """import pytest
from feature import value
@pytest.fixture
def sample():
    yield value
    if value == 1: raise RuntimeError('cleanup failed')
def test_status(sample):
    if not sample: pytest.skip()
    assert sample == 2
def test_control(): assert value >= 0
"""


def earlier_result(record):
    """Retain the old observer's unverified summary and both failed phases."""
    (check,) = record["checks"]
    observation = check["observation"]
    (phase,) = observation["phase_results"]
    assert phase["setup"] == "passed"
    assert phase["call"] == phase["teardown"] == "failed"
    check.clear()
    check.update(
        name="test-1",
        kind="unverified",
        reason="public node did not complete",
        observation=observation,
    )
    record.update(status="unverified", exit_code=2)


@pytest.mark.parametrize("failure", ["registration", "review", "none"])
def test_an_unverified_summary_cannot_erase_a_recorded_failure(
    tmp_path, repository, history, failure, monkeypatch
):
    attempts, register, review = history
    files = {"test_status.py": SOURCE}
    if failure == "registration":
        files["feature.py"] = "value = 1\n"
    first = commit(repository, **files)
    initial = register(1, "first", first, plans.SELECT)
    folder = tmp_path / "run-1"
    original = folder / "public-tests/first.json"
    if failure == "registration":
        row = json.loads(original.read_bytes())
        earlier_result(row)
        original.write_text(json.dumps(row))
        attempts[0]["selected_requests"] = selected_requests(folder)
    else:
        assert initial["status"] == "unverified"
    key = selected_evidence_key(attempts)
    registered = registered_attempts(tmp_path, attempts, repository)
    assert (selected_evidence_key(registered) != key) is (failure == "registration")
    delivery = first
    if failure == "review":
        delivery = commit(repository, **{"feature.py": "value = 1\n"})
    measured = review(delivery)
    (run,) = measured["runs"]
    if failure == "review":
        earlier_result(run["result"])
        measured["status"] = "unverified"
    path = tmp_path / "review-1/selected-public-tests.json"
    path.parent.mkdir()
    digest = write_record(path, measured)
    saved = {p: p.read_bytes() for p in (original, path)}
    previous = {
        "attempt": 1,
        "request": {"delivery_attempt": 1},
        "selected_public_tests": {
            "candidate": delivery.commit,
            "tree": delivery.tree,
            "file": path.name,
            "sha256": digest,
            "status": measured["status"],
            "plan_statuses": {
                run["registered_request"]["plan"]: run["result"]["status"]
            },
        },
    }
    reads = []
    read = owner_selected_review.read_record

    def count_read(file, expected):
        reads.append((file, expected))
        return read(file, expected)

    monkeypatch.setattr(owner_selected_review, "read_record", count_read)
    _, active, retired, decisions = owner_selected_review.review_plan(
        tmp_path, attempts, [previous], repository
    )
    assert len(active) == 1 and not retired and not decisions
    assert not reads
    correction = plans.CONTROL | plans.replace("first")
    assert register(2, "other", delivery, correction)["status"] == "passed"
    result = review(delivery, [previous])
    # A failed summary already rules out any correction. An unverified
    # summary requires the original phase results to reach a decision.
    assert measured["status"] == (
        "failed" if failure == "registration" else "unverified"
    )
    assert reads == ([] if failure == "registration" else [(path, digest)])
    assert [row["applied"] for row in result["replacement_requests"]] == [
        failure == "none"
    ]
    assert result["status"] == ("passed" if failure == "none" else "failed")
    if failure != "none":
        assert [r["result"]["status"] for r in result["runs"]] == ["failed", "passed"]
        assert not result["superseded"]
        repaired = commit(repository, **{"feature.py": "value = 2\n"})
        checked = review(repaired, [previous])
        assert [r["result"]["status"] for r in checked["runs"]] == ["passed", "passed"]
        assert checked["status"] == "passed"
    assert all(p.read_bytes() == raw for p, raw in saved.items())


def test_readback_rechecks_which_plan_was_retired(tmp_path, repository, history):
    attempts, register, review = history
    first = commit(repository, **{"test_status.py": SOURCE})
    assert register(1, "first", first, plans.SELECT)["status"] == "unverified"
    delivery = commit(repository, **{"feature.py": "value = 1\n"})
    prior = review(delivery)
    earlier_result(prior["runs"][0]["result"])
    prior["status"] = "unverified"

    def archive(number, measured):
        path = tmp_path / f"review-{number}/selected-public-tests.json"
        path.parent.mkdir()
        return {
            "attempt": number,
            "request": {
                "delivery_attempt": len(attempts),
                "selected_public_plans": selected_evidence_key(
                    registered_attempts(tmp_path, attempts, repository)
                ),
            },
            "selected_public_tests": {
                "candidate": delivery.commit,
                "tree": delivery.tree,
                "file": path.name,
                "sha256": write_record(path, measured),
                "status": measured["status"],
                "plan_statuses": {
                    r["registered_request"]["plan"]: r["result"]["status"]
                    for r in measured["runs"]
                },
            },
        }

    failed = archive(1, prior)
    assert (
        register(2, "control", delivery, plans.CONTROL | plans.replace("first"))[
            "status"
        ]
        == "passed"
    )
    # Capture what an observer ignoring the first measurement would have approved.
    stale = review(delivery)
    assert stale["status"] == "passed"
    entry = archive(2, stale)
    delivered = {"candidate": delivery.commit, "tree": delivery.tree}

    def validate(receipt, previous):
        _selected(
            tmp_path,
            repository,
            attempts,
            receipt,
            receipt,
            delivered,
            previous=previous,
        )

    validate(entry, [])
    with pytest.raises(ValueError, match="active selections"):
        validate(entry, [failed])
    current = review(delivery, [failed])
    assert current["status"] == "failed"
    validate(archive(3, current), [failed])
