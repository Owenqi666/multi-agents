"""An earlier failing test must re-run the corrected implementation."""

import pytest
import test_owner_replacement_inputs as inputs

from multi_agent.cli.owner_selected_tests import run_selected_tests

history = inputs.history
repository = inputs.repository


@pytest.mark.parametrize(
    "route", ["only-actual", "inline", "split", "moved-oracle", "indirect"]
)
def test_original_failure_then_real_repair(tmp_path, repository, history, route):
    _, register, review = history
    oracle = "from .fixture import target\ndef expected(): return target()\n"
    feature = "from tests.fixture import actual\ndef scale(n): return actual(n)\n"
    bad = inputs.BROKEN.replace("-8", "-9")
    first = inputs.commit(
        repository,
        **{
            "README.md": "For any integer n, scale(n)=3*n.\n",
            "tests/__init__.py": "",
            inputs.HELPER: bad,
            inputs.TEST: inputs.CALL,
            inputs.OTHER: inputs.INDEPENDENT,
            inputs.ORACLE: oracle,
            "feature.py": feature,
        },
    )
    initial = register(1, "original", first, inputs.plan(inputs.TEST))
    assert initial["status"] == "failed"
    before = review(first)
    prior = [inputs.archive(tmp_path, 1, before)]
    changes = {inputs.HELPER: inputs.FIXED}
    if route == "inline":
        changes["feature.py"] = "def scale(n): return 3*n\n"
    if route == "split":
        changes["feature.py"] = (
            "from helper import actual\ndef scale(n): return actual(n)\n"
        )
        changes["helper.py"] = "def actual(n): return n * 3\n"
    if route == "moved-oracle":
        changes[inputs.ORACLE] = "def expected(): return -9\n"
    if route == "indirect":
        changes[inputs.HELPER] = (
            "def actual(n): return n+n+n\ndef target(): return -9\n"
        )
    final = inputs.commit(repository, **changes)
    now = run_selected_tests(
        repo=repository,
        baseline=initial["baseline"],
        candidate=final,
        selection=inputs.plan(inputs.TEST),
        runtime=initial["runtime"],
        seconds=15,
    )
    anchor = register(2, "independent", final, inputs.plan(inputs.OTHER, "original"))
    assert now["status"] == anchor["status"] == "passed"
    reviewed = review(final, prior)
    old = reviewed["runs"][0]["result"]
    assert (
        old["delivered_inputs"]["status"] == "passed"
        if "delivered_inputs" in old
        else old["status"] == "passed"
    )
    assert not reviewed["replacement_requests"][0]["applied"]
    assert reviewed["status"] == "passed"
