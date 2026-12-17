"""A public selection follows its frozen inputs through replacement and re-registration."""

import copy
import hashlib
import json
import sys

import pytest
import test_owner_public_tree as public

from multi_agent.cli.owner_selected_review import (
    review_selected_tests,
    selected_requests,
)
from multi_agent.cli.owner_selected_tests import run_selected_tests, selected_runtime
from multi_agent.core.planning import planning_json
from multi_agent.core.whole_task_flow import (
    selected_evidence_key,
    selected_verification_passed,
)

repository = public.repository
SELECT = {"pytest": ["test_status.py::test_status"]}
CONTROL = {"pytest": ["test_status.py::test_control"]}


def replace(request):
    return {
        "replaces_unverified": {
            "attempt": 1,
            "request_id": request,
            "reason": "Fix collection",
        }
    }


@pytest.fixture
def history(tmp_path, repository):
    runtime = selected_runtime([[sys.executable]], [])
    base = public.commit(repository, **{"feature.py": "value = 0\n"})
    attempts = []

    def register(attempt, token, sha, selection):
        folder = tmp_path / f"run-{attempt}"
        receipt = folder / "public-tests" / f"{token}.json"
        receipt.parent.mkdir(parents=True, exist_ok=True)
        result = run_selected_tests(
            repo=repository,
            baseline=base.commit,
            candidate=sha,
            selection=selection,
            runtime=runtime,
            seconds=15,
        )
        receipt.write_text(json.dumps({**result, "request_id": token}))
        if len(attempts) < attempt:
            attempts.append({"attempt": attempt})
        attempts[-1]["selected_requests"] = selected_requests(folder)
        return result

    def review(sha, reviews=None):
        return review_selected_tests(
            tmp_path, attempts, reviews or [], repository, base.commit, sha, 30
        )

    return attempts, register, review


@pytest.mark.parametrize("legacy", [False, True])
def test_same_selector_keeps_each_frozen_version_once(repository, history, legacy):
    attempts, register, review = history
    weak = "from feature import value\ndef test_status(): assert value > 0\n"
    strong = weak.replace("> 0", "== 2")
    first = public.commit(
        repository, **{"feature.py": "value = 1\n", "test_status.py": weak}
    )
    assert register(1, "a", first, SELECT)["status"] == "passed"
    second = public.commit(repository, **{"test_status.py": strong})
    observed = register(1, "b", second, SELECT)
    assert observed["status"] == "failed"
    third = public.commit(repository, **{"README.md": "Implementation notes\n"})
    assert register(2, "c", third, SELECT)["status"] == "failed"
    if legacy:
        old_plan = hashlib.sha256(
            planning_json([SELECT, observed["runtime"]]).encode()
        ).hexdigest()
        for turn in attempts:
            for ref in turn["selected_requests"]:
                ref["plan"] = old_plan
    before = copy.deepcopy(attempts)
    measured = review(third)
    assert measured["status"] == "failed"
    assert [r["result"]["status"] for r in measured["runs"]] == ["passed", "failed"]
    assert attempts == before
    fixed = public.commit(repository, **{"feature.py": "value = 2\n"})
    assert [r["result"]["status"] for r in review(fixed)["runs"]] == [
        "passed",
        "passed",
    ]


def test_fixing_uncollectable_test_and_reselecting_it(repository, history):
    _, register, review = history
    broken = public.commit(
        repository,
        **{
            "test_status.py": "from feature import typo\ndef test_status(): assert typo == 2\n"
        },
    )
    assert register(1, "typo", broken, SELECT)["status"] == "unverified"
    fixed = public.commit(
        repository,
        **{
            "feature.py": "value = 2\n",
            "test_status.py": "from feature import value\ndef test_status(): assert value == 2\n",
        },
    )
    assert register(2, "correct", fixed, SELECT | replace("typo"))["status"] == "passed"
    report = review(fixed)
    assert report["status"] == "passed"
    assert report["replacement_requests"][0]["applied"]
    assert report["superseded"][0]["registered_request"]["request_id"] == "typo"
    assert len(report["runs"]) == 1


def test_supersession_cannot_hide_a_later_registration_or_loop(repository, history):
    attempts, register, review = history
    source = """import pytest
from feature import value
def test_status():
    if not value:
        pytest.skip()
    assert value == 2
def test_control():
    assert value >= 0
"""
    first = public.commit(repository, **{"test_status.py": source})
    assert register(1, "original", first, SELECT)["status"] == "unverified"
    assert (
        register(2, "control", first, CONTROL | replace("original"))["status"]
        == "passed"
    )
    assert review(first)["status"] == "passed"
    prior = selected_evidence_key(attempts)
    second = public.commit(repository, **{"feature.py": "value = 2\n"})
    assert register(3, "fresh", second, SELECT)["status"] == "passed"
    current = selected_evidence_key(attempts)
    assert current != prior
    assert register(4, "duplicate", second, SELECT)["status"] == "passed"
    assert selected_evidence_key(attempts) == current
    assert (
        register(5, "stale", second, CONTROL | replace("original"))["status"]
        == "passed"
    )
    assert selected_evidence_key(attempts) == current
    last = public.commit(repository, **{"feature.py": "value = 1\n"})
    result = review(last)
    assert result["status"] == "failed"
    assert {r["registered_request"]["request_id"] for r in result["runs"]} == {
        "control",
        "fresh",
    }
    assert result["superseded"][0]["registered_request"]["request_id"] == "original"
    assert [r["applied"] for r in result["replacement_requests"]] == [True, False]
    # A review of the reactivated generation must not rewrite that decision.
    plan = attempts[2]["selected_requests"][0]["plan"]
    after = review(
        last,
        [
            {
                "request": {"delivery_attempt": 3},
                "selected_public_tests": {"plan_statuses": {plan: "passed"}},
            }
        ],
    )
    assert after["replacement_requests"] == result["replacement_requests"]
    assert after["superseded"] == result["superseded"]


def test_duplicate_receipt_cannot_change_silently(repository, history, tmp_path):
    _, register, review = history
    sha = public.commit(repository, **{"test_status.py": "def test_status(): pass\n"})
    for token in ("a", "b"):
        assert register(1, token, sha, SELECT)["status"] == "passed"
    receipt = tmp_path / "run-1/public-tests/b.json"
    receipt.write_bytes(receipt.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="differs from its registration"):
        review(sha)


def test_selected_status_needs_matching_measured_plans():
    def verdict(status, plans):
        return selected_verification_passed(
            {"selected_public_tests": {"status": status, "plan_statuses": plans}}
        )

    assert selected_verification_passed({})
    assert verdict("unverified", {})  # only rejected proposals
    assert verdict("passed", {"measured": "passed"})
    assert not verdict("failed", {})
    assert not verdict("passed", {"measured": "failed"})
    assert not verdict("unverified", {"measured": "passed"})
