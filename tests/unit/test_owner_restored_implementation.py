"""A normal project running public commands with immutable project rules."""

import json
import sys

import pytest
import test_owner_replacement_inputs as env

from multi_agent.cli.owner_evidence import _selected
from multi_agent.cli.owner_records import review_handoff_binding, write_record
from multi_agent.cli.owner_selected_review import (
    registered_attempts,
    restore_selected_measurements,
)
from multi_agent.cli.workspaces import load_owner_scope
from multi_agent.core.whole_task_flow import (
    selected_evidence_key,
    selected_verification_passed,
)

history = env.history
raw_repo = env.repository
RULES = ".multi-agent/rules.yaml"


@pytest.fixture
def repository(raw_repo, request):
    kind = request.param
    if kind == "registered":
        rules = {
            "version": 1,
            "commands": {
                "pytest": {
                    "executable": sys.executable,
                    "args": ["-m", "pytest", "tests/test_scale.py"],
                }
            },
            "implementation": [],
            "protected_paths": [".multi-agent/**"],
        }
        env.commit(raw_repo, **{RULES: json.dumps(rules)})
    if kind == "ignore":
        env.commit(raw_repo, **{".gitignore": ".pytest_cache/\n"})
    if kind == "unused":
        env.commit(raw_repo, **{"unused.py": "import math\n"})
    return raw_repo


def interrupt(root, attempts, row, report, first):
    path = root / "run-1" / "receipt.json"
    attempt = attempts[0]
    attempt.update(
        status="delivered",
        start_candidate=row["baseline"],
        candidate=first.commit,
        request={"role": None},
        receipt=str(path),
    )
    delivery = {
        "scope": "whole_task",
        "owner_id": "sample",
        "candidate_before": row["baseline"],
        "role": None,
        "delivery": {"candidate": first.commit, "tree": first.tree},
        "transition": {"entry": dict(attempt)},
    }
    attempt["receipt_sha256"] = write_record(path, delivery)
    prior = {
        "attempt": 1,
        "status": "interrupted",
        "start_candidate": first.commit,
        "request": {
            "candidate": first.commit,
            "delivery_attempt": 1,
            "delivery_receipt_sha256": attempt["receipt_sha256"],
            "selected_public_plans": [report["runs"][0]["registered_request"]["plan"]],
        },
    }
    view = {"owner_id": "sample", "attempts": attempts, "reviews": [prior]}
    report["review_binding"] = review_handoff_binding(view, prior)
    review_file = root / "review-1" / "selected-public-tests.json"
    review_file.parent.mkdir()
    digest = write_record(review_file, report)
    saved = {
        f: f.read_bytes()
        for f in (path, review_file, root / "run-1/public-tests/orig.json")
    }
    restore_selected_measurements(root, view)
    assert prior["selected_public_tests"]["sha256"] == digest
    assert prior["selected_public_tests"]["status"] == report["status"]
    assert prior["status"] == "interrupted"
    return prior, saved


@pytest.mark.parametrize(
    "repository", ["registered", "synthetic", "ignore", "unused"], indirect=True
)
@pytest.mark.parametrize("original", ["failed", "passed"])
def test_verified_project(repository, history, tmp_path, original, request):
    attempts, register, review = history
    first = env.commit(
        repository,
        **{
            "tests/__init__.py": "",
            "feature.py": "from tests.fixture import actual\ndef scale(n): return actual(n)\n",
            env.HELPER: env.BROKEN.replace("-8", "-9")
            if original == "failed"
            else env.FIRST,
            env.ORACLE: "from .fixture import target\ndef expected(): return target()\n",
            env.TEST: env.CALL,
            env.OTHER: env.INDEPENDENT,
        },
    )
    row = register(1, "orig", first, env.plan(env.TEST))
    assert row["status"] == original
    checked = review(first)
    assert checked["status"] == original
    mode = request.node.callspec.params["repository"]
    if mode == "registered":
        assert load_owner_scope(repository, row["baseline"], None).frozen is not None
    prior, saved = interrupt(tmp_path, attempts, row, checked, first)
    fixed = env.commit(repository, **{env.HELPER: env.FIXED})
    before = review(fixed, [prior])
    control = before["runs"][0]["result"]["input_control"]
    literal = register(2, "independent", fixed, env.plan(env.OTHER, "orig"))
    assert literal["status"] == "passed"
    redone = review(fixed, [prior])
    assert not redone["replacement_requests"][0]["applied"]
    assert not redone["superseded"]
    assert all(path.read_bytes() == raw for path, raw in saved.items())
    assert control["retained_implementation"]["module"] == env.HELPER
    assert before["status"] == redone["status"] == "passed"


WRAPPED = "from tests.fixture import actual\ndef scale(n): return actual(n)\n"
FORWARDED = "from tests.fixture import actual as scale\n"
REFERENCE = "from .fixture import target\ndef expected(): return target()\n"
COPY = "tests/test_copy.py"
THIRD = "tests/test_repeat.py"


def source(app):
    return {
        "tests/__init__.py": "",
        "feature.py": app,
        env.HELPER: env.FIRST,
        env.ORACLE: REFERENCE,
        env.TEST: env.CALL,
        env.OTHER: env.INDEPENDENT,
        COPY: env.CALL,
        THIRD: env.CALL,
    }


@pytest.mark.parametrize("repository", ["registered"], indirect=True)
@pytest.mark.parametrize(
    "route", ["pure", "wrapped", "repeat-alias", "repeat-wrapper", "repeat-repaired"]
)
def test_original_input_still_matters_after_reexport(
    repository, history, tmp_path, route
):
    attempts, register, review = history
    first = env.commit(repository, **source(FORWARDED if route == "pure" else WRAPPED))
    orig = register(1, "orig", first, env.plan(env.TEST))
    assert orig["status"] == "passed"
    bad = env.commit(repository, **{env.HELPER: env.BROKEN})
    check = review(bad)
    prior, saved = interrupt(tmp_path, attempts, orig, check, bad)
    prior_reviews = [prior]
    checks = [check]
    final = bad
    if route.startswith("repeat-"):
        assert check["status"] == "unverified"
        assert register(2, "copied", bad, env.plan(COPY, "orig"))["status"] == "passed"
        second = review(bad, prior_reviews)
        assert (
            second["status"] == "unverified"
            and second["replacement_requests"][0]["applied"]
        )
        checks.append(second)
        prior_reviews.append(env.archive(tmp_path, 2, second))
        if route == "repeat-alias":
            final = env.commit(repository, **{"feature.py": FORWARDED})
        if route == "repeat-repaired":
            final = env.commit(
                repository, **{"feature.py": FORWARDED, env.HELPER: env.FIRST}
            )
        assert (
            register(3, "again", final, env.plan(THIRD, "copied", 2))["status"]
            == "passed"
        )
        last = review(final, prior_reviews)
        assert [d["applied"] for d in last["replacement_requests"]] == [True, True]
        checks.append(last)
        record = env.archive(tmp_path, 3, last)
        record["request"]["selected_public_plans"] = selected_evidence_key(
            registered_attempts(tmp_path, attempts, repository)
        )
        _selected(
            tmp_path,
            repository,
            attempts,
            record,
            record,
            {"candidate": final.commit, "tree": final.tree},
            previous=prior_reviews,
        )
        assert selected_verification_passed(record) == (last["status"] == "passed")
    literal = register(len(attempts) + 1, "independent", final, env.plan(env.OTHER))
    result = checks[-1]["runs"][0]["result"]
    assert all(path.read_bytes() == contents for path, contents in saved.items())
    if route in {"repeat-alias", "repeat-wrapper"}:
        assert result["replacement_conflicts"] == [env.HELPER]
    assert literal["status"] == ("passed" if route == "repeat-repaired" else "failed")
    assert (checks[-1]["status"] == "passed") == (literal["status"] == "passed")


@pytest.mark.parametrize("repository", ["synthetic", "registered"], indirect=True)
@pytest.mark.parametrize("fixed", ["both", "one"])
def test_interrupted_failure_full_recheck(repository, history, tmp_path, fixed):
    attempts, register, review = history
    test = "tests/test_math.py"
    first = env.commit(
        repository,
        **{
            "tests/__init__.py": "",
            "feature.py": "from tests.plus import add\nfrom tests.times import times as multiply\ndef increment(n): return add(n)\n",
            "tests/plus.py": "def add(n): return n+2\ndef goal(): return 5\n",
            "tests/times.py": "def times(n): return 3*n\ndef goal(): return 12\n",
            "tests/oracle.py": "from .plus import goal as plus_goal\nfrom .times import goal as times_goal\n",
            test: (
                "from feature import increment, multiply\n"
                "from .oracle import plus_goal, times_goal\n"
                "def test_add(): assert increment(4) == plus_goal()\n"
                "def test_times(): assert multiply(4) == times_goal()\n"
            ),
            "tests/test_increment.py": "from feature import increment\ndef test_increment(): assert increment(4) == 5\n",
            "tests/test_multiply.py": "from feature import multiply\ndef test_multiply(): assert multiply(4) == 12\n",
        },
    )
    record = register(1, "orig", first, {"pytest": [test]})
    assert record["status"] == "failed"
    previous = review(first)
    assert [
        c["call"]
        for c in previous["runs"][0]["result"]["checks"][0]["observation"][
            "phase_results"
        ]
    ] == ["failed", "passed"]
    prior, saved = interrupt(tmp_path, attempts, record, previous, first)
    changes = {"tests/plus.py": "def add(n): return n+1\ndef goal(): return 5\n"}
    if fixed == "one":
        changes["tests/times.py"] = "def times(n): return 4*n\ndef goal(): return 16\n"
    candidate = env.commit(repository, **changes)
    replacement = {
        "pytest": ["tests/test_increment.py"],
        "replaces_unverified": {
            "request_id": "orig",
            "attempt": 1,
            "reason": "Confirm repaired increment with literal.",
        },
    }
    assert register(2, "after", candidate, replacement)["status"] == "passed"
    replay = review(candidate, [prior])
    assert not replay["replacement_requests"][0]["applied"]
    assert not replay["superseded"]
    result = replay["runs"][0]["result"]
    ctrl = result["input_control"]
    assert result["delivered_inputs"]["status"] == "passed"
    assert all(path.read_bytes() == raw for path, raw in saved.items())
    witness = register(3, "literal", candidate, {"pytest": ["tests/test_multiply.py"]})
    assert (ctrl["status"] == "passed") == (fixed == "both")
    assert (witness["status"] == "passed") == (fixed == "both")
    assert (replay["status"] == "passed") == (fixed == "both")
