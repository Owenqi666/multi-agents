"""An inline repair can leave the old answer altered, even after displacement ends."""

import pytest
import test_owner_replacement_inputs as inputs

from multi_agent.cli.owner_selected_tests import run_selected_tests

repository = inputs.repository
history = inputs.history


@pytest.mark.parametrize(
    "route",
    [
        "inline",
        "inline-fixed",
        "inline-back",
        "new-path",
        "equivalent",
        "literal",
        "new-test",
        "data-only",
    ],
)
def test_changed_answer_after_separating_implementation(
    tmp_path, repository, history, route
):
    attempts, register, review = history
    feature = "from tests.fixture import actual\ndef scale(n): return actual(n)\n"
    oracle = "from .fixture import target\ndef expected(): return target()\n"
    bad_math = "def scale(n): return 3*n if n>=0 else 3*n+1\n"
    fixed_math = "def scale(n): return n * 3\n"
    start = inputs.commit(
        repository,
        **{
            "README.md": "For any integer n, scale(n) = 3*n. scale(-3) = -9.\n",
            "feature.py": feature,
            "test_literal.py": inputs.INDEPENDENT,
            "tests/__init__.py": "",
            inputs.TEST: inputs.CALL,
            inputs.HELPER: inputs.FIRST,
            inputs.ORACLE: oracle,
        },
    )
    original = register(1, "first", start, inputs.plan(inputs.TEST))
    assert original["status"] == "passed"
    broken = inputs.commit(repository, **{inputs.HELPER: inputs.BROKEN})
    first = review(broken)
    assert first["runs"][0]["result"]["input_control"]["displaced_modules"] == [
        inputs.HELPER
    ]
    prior = [inputs.archive(tmp_path, 1, first)]
    selected = inputs.TEST
    fixed = route in ("inline-fixed", "equivalent", "literal")
    updates = {"feature.py": fixed_math if fixed else bad_math}
    if route in ("new-path", "literal"):
        updates.update(
            {
                "feature.py": feature.replace(".fixture", ".numbers"),
                "tests/numbers.py": inputs.FIXED if fixed else inputs.BROKEN,
                inputs.ORACLE: oracle.replace(".fixture", ".numbers"),
            }
        )
        if route == "literal":
            selected = "test_literal.py"
    elif route == "inline-fixed":
        updates[inputs.HELPER] = "def target(): return -9\n"
    elif route == "equivalent":
        updates[inputs.HELPER] = "def target(): return -3*3\n"
    elif route == "data-only":
        updates[inputs.ORACLE] = "def expected(): return -8\n"
    elif route == "new-test":
        selected = inputs.OTHER
        updates[inputs.OTHER] = inputs.CALL
    end = inputs.commit(repository, **updates)
    before = review(end, prior)
    if route == "inline-back":
        attempts.append({"attempt": 2})
        prior.append(inputs.archive(tmp_path, 2, before))
    attempt = len(attempts) + 1
    applied = register(attempt, "next", end, inputs.plan(selected, "first"))
    assert applied["status"] == "passed"
    result = review(end, prior)
    anchor = run_selected_tests(
        repo=repository,
        baseline=original["baseline"],
        candidate=end,
        selection=inputs.plan("test_literal.py"),
        runtime=original["runtime"],
        seconds=15,
    )
    if route in ("inline", "inline-back", "new-test", "data-only"):
        assert before["status"] == result["status"] == "failed"
        assert result["replacement_requests"][0]["applied"] == (route != "inline-back")
    if route == "new-path":
        assert result["status"] == "unverified"
    if route == "equivalent":
        assert (
            result["runs"][0]["result"]["reference_controls"][0]["status"] == "passed"
        )
    assert anchor["status"] == ("passed" if fixed else "failed")
    assert (result["status"] == "passed") == fixed
