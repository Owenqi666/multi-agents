"""A fresh correction can compare a changed answer with a changed implementation."""

import pytest
import test_owner_selected_history as plans

from multi_agent.cli.owner_records import write_record
from multi_agent.cli.owner_selected_review import (
    review_selected_tests,
    selected_measurement_summary,
)

repository = plans.repository
history = plans.history
commit = plans.public.commit

HELPER = "tests/fixture.py"
ORACLE = "tests/oracle.py"
TEST = "tests/test_scale.py"
OTHER = "tests/test_other.py"
FIRST = "def actual(n): return n * 3\ndef target(): return -9\n"
BROKEN = "def actual(n): return 3*n if n >= 0 else 3*n + 1\ndef target(): return -8\n"
FIXED = "def actual(n): return 3*n\ndef target(): return -9\n"
CALL = "from feature import scale\nfrom .oracle import expected\ndef test_scale(): assert scale(-3) == expected()\n"
INDEPENDENT = "from feature import scale\ndef test_scale(): assert scale(-3) == -9\n"
SIBLING = (
    "def test_unused():\n    from .fixture import target\n    assert target() == -9\n"
)


def archive(root, number, report):
    path = root / f"review-{number}/selected-public-tests.json"
    path.parent.mkdir()
    return {
        "attempt": number,
        "request": {"delivery_attempt": number},
        "selected_public_tests": selected_measurement_summary(
            report, write_record(path, report)
        ),
    }


def plan(test, previous=None, generation=1):
    selection = {"pytest": [test + "::test_scale"]}
    if previous:
        selection["replaces_unverified"] = {
            "request_id": previous,
            "attempt": generation,
            "reason": "Check scale(-3) separately on the delivered implementation.",
        }
    return selection


@pytest.mark.parametrize(
    "route", ["same", "copy", "constant", "fixed", "sibling", "equivalent"]
)
def test_replacement_keeps_ambiguous_inputs_open(tmp_path, repository, history, route):
    attempts, register, review = history
    check = CALL
    reference = "from .fixture import target\ndef expected(): return target()\n"
    changed = {HELPER: BROKEN}
    if route == "constant":
        # Restoring only the displaced implementation misses the changed reference.
        check = CALL.replace("expected()", "expected")
        reference = "expected = -9\n"
        changed = {HELPER: BROKEN.replace("-8", "-9"), ORACLE: "expected = -8\n"}
    replacement = (
        INDEPENDENT + (SIBLING if route == "sibling" else "")
        if route in ("fixed", "sibling")
        else check
    )
    start = commit(
        repository,
        **{
            "tests/__init__.py": "",
            HELPER: FIRST,
            ORACLE: reference,
            TEST: check,
            OTHER: replacement,
            "feature.py": "from tests.fixture import actual\ndef scale(n): return actual(n)\n",
        },
    )
    original = register(1, "first", start, plan(TEST))
    assert original["status"] == "passed"
    delivered = commit(repository, **changed)
    observed = review(delivered)
    control = observed["runs"][0]["result"]["input_control"]
    assert observed["status"] == "unverified" and control["displaced_modules"] == [
        HELPER
    ]
    prior = [archive(tmp_path, 1, observed)]

    corrected = route in ("fixed", "sibling", "equivalent")
    current = commit(repository, **{HELPER: FIXED}) if corrected else delivered
    new = plan(TEST if route == "same" else OTHER, "first")
    assert register(2, "next", current, new)["status"] == "passed"
    timeout = review_selected_tests(
        tmp_path, attempts, prior, repository, original["baseline"], current, 0
    )
    assert timeout["status"] == "unverified"
    checked = review(current, prior)
    decision = checked["replacement_requests"][0]
    assert decision["applied"]
    previous = decision["prior_measurement"]
    assert previous["sha256"] == prior[0]["selected_public_tests"]["sha256"]
    assert previous["result"]["input_control"] == control
    assert previous["result"]["candidate"] == delivered.commit
    assert checked["superseded"][0]["original_observation"]["status"] == "passed"
    (row,) = checked["runs"]
    result = row["result"]
    assert result["checks"][0]["passed"] is True
    if corrected:
        assert checked["status"] == "passed"
        return
    assert checked["status"] == result["status"] == "unverified"
    assert result["replacement_conflicts"] == [HELPER]
    assert (
        result["delivered_inputs"]["status"] == "passed" and result["exit_code"] is None
    )
    if route == "copy":
        # Re-registering another copy must preserve the first control's original inputs.
        prior.append(archive(tmp_path, 2, checked))
        copied = commit(repository, **{"tests/test_copy.py": check})
        assert (
            register(3, "copy", copied, plan("tests/test_copy.py", "next", 2))["status"]
            == "passed"
        )
        again = review(copied, prior)
        assert again["status"] == "unverified"
        prior.append(archive(tmp_path, 3, again))
        good = commit(repository, **{HELPER: FIXED, "test_fixed.py": INDEPENDENT})
        assert (
            register(4, "final", good, plan("test_fixed.py", "copy", 3))["status"]
            == "passed"
        )
        assert review(good, prior)["status"] == "passed"


def test_reference_change_differs_from_failed_assertion(tmp_path, repository, history):
    _, register, review = history
    old = "def expected(): return -9\n"
    current = "def expected(): return -12 - (-3)\n"
    good = "def scale(n): return n*3\n"
    broken = "def scale(n): return n\n"
    first = commit(
        repository,
        **{
            "feature.py": broken,
            "tests/__init__.py": "",
            ORACLE: old,
            TEST: CALL,
        },
    )
    registered = register(1, "first", first, plan(TEST))
    assert registered["status"] == "failed"
    original = review(first)
    assert original["status"] == "failed"
    previous = [archive(tmp_path, 1, original)]
    fixed = commit(repository, **{"feature.py": good, ORACLE: current})
    blocked = review(fixed, previous)
    row = blocked["runs"][0]
    current_run = row["result"]
    control = current_run["input_control"]
    assert row["registered_request"]["observed_status"] == "failed"
    assert (
        blocked["status"] == current_run["status"] == control["status"] == "unverified"
    )
    assert current_run["delivered_inputs"]["status"] == "passed"
    assert current_run["checks"][0]["passed"] and control["checks"][0]["passed"]
    assert control["displaced_modules"] == [ORACLE]
    assert control["source_candidate"] == first.commit
    assert "input_control.displaced_modules" in current_run["output"]
    assert "input_control.source_candidate" in current_run["output"]
    assert "assertions passed" in current_run["output"]
    paired = commit(
        repository,
        **{"feature.py": broken, ORACLE: old.replace("-9", "-3")},
    )
    failed = review(paired, previous)
    check = failed["runs"][0]["result"]
    assert failed["status"] == check["input_control"]["status"] == "failed"
    assert not check["input_control"]["checks"][0]["passed"]
    assert "input_control.displaced_modules" not in check["output"]
    restored = commit(repository, **{"feature.py": good, ORACLE: old})
    repaired = review(restored, previous)
    assert repaired["status"] == "passed"
    assert repaired["runs"][0]["registered_request"] == row["registered_request"]
    assert not repaired["superseded"]
