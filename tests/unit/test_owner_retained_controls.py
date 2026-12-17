"""A later collection error cannot erase a measured displacement."""

import pytest
import test_owner_replacement_inputs as inputs

from multi_agent.cli.owner_selected_review import review_selected_tests

history = inputs.history
repository = inputs.repository


@pytest.mark.parametrize(
    "route", ["collection", "timeout", "fixed", "failed", "duplicate", "chain"]
)
def test_keep_controls_until_retirement(tmp_path, repository, history, route):
    attempts, register, review = history
    oracle = "from .fixture import target\ndef expected(): return target()\n"
    start = inputs.commit(
        repository,
        **{
            "README.md": "For every integer n, scale(n) must return 3*n.\n",
            "tests/__init__.py": "",
            "feature.py": "from tests.fixture import actual\ndef scale(n): return actual(n)\n",
            inputs.TEST: inputs.CALL,
            inputs.OTHER: inputs.CALL,
            inputs.ORACLE: oracle,
            inputs.HELPER: inputs.FIRST,
        },
    )
    first = register(1, "first", start, inputs.plan(inputs.TEST))
    assert first["status"] == "passed"
    target = "first"
    if route == "duplicate":
        target = "second"
        assert (
            register(1, target, start, inputs.plan(inputs.TEST))["status"] == "passed"
        )
    bad = inputs.commit(repository, **{inputs.HELPER: inputs.BROKEN})
    original = review(bad)
    assert original["runs"][0]["result"]["input_control"]["displaced_modules"] == [
        inputs.HELPER
    ]
    prior = [inputs.archive(tmp_path, 1, original)]
    if route == "timeout":
        interrupted = review_selected_tests(
            tmp_path, attempts, prior, repository, first["baseline"], bad, 0
        )
        current = bad
        generation = 2
    else:
        middle = inputs.commit(
            repository,
            **{
                inputs.ORACLE: "def expected(): return -9\n"
                if route == "failed"
                else oracle.replace("def expected", "def renamed")
            },
        )
        attempts.append({"attempt": 2})
        interrupted = review(middle, prior)
        current = inputs.commit(
            repository,
            **{
                inputs.ORACLE: oracle,
                inputs.HELPER: inputs.FIXED if route == "fixed" else inputs.BROKEN,
            },
        )
        assert route == "fixed" or bad.tree == current.tree
        generation = 3
    assert interrupted["status"] == ("failed" if route == "failed" else "unverified")
    retry = inputs.archive(tmp_path, 2, interrupted)
    retry["request"]["delivery_attempt"] = generation - 1
    prior.append(retry)
    assert (
        register(generation, "next", current, inputs.plan(inputs.TEST, target))[
            "status"
        ]
        == "passed"
    )
    result = review(current, prior)
    change = result["replacement_requests"][0]
    if route == "failed":
        assert not change["applied"] and result["status"] != "passed"
        return
    assert change["applied"] and change["prior_measurement"]["review_attempt"] == 2
    assert result["status"] == ("passed" if route == "fixed" else "unverified")
    assert (
        change["earlier_controls"][0]["sha256"]
        == prior[0]["selected_public_tests"]["sha256"]
    )
    if route == "chain":
        prior.append(inputs.archive(tmp_path, 3, result))
        assert (
            register(4, "again", current, inputs.plan(inputs.OTHER, "next", 3))[
                "status"
            ]
            == "passed"
        )
        final = review(current, prior)
        assert final["status"] == "unverified"
        assert final["runs"][0]["result"]["replacement_conflicts"] == [inputs.HELPER]
