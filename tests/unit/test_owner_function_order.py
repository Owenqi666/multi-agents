"""Reordering ordinary functions can preserve an independent reference."""

import pytest
import test_owner_replacement_inputs as inputs

repository = inputs.repository
history = inputs.history


@pytest.mark.parametrize("route", ["reordered", "drift", "capture", "metadata"])
def test_return_edits_and_reordering(repository, history, route):
    _, register, review = history
    initial = inputs.FIRST + "def offset(): return 0\n"
    changed = (
        "def actual(n): return 3*n + 1\n"
        "def offset(): return 1\n"
        "def target(): return -9\n"
    )
    oracle = "from .fixture import target\ndef expected(): return target()\n"
    if route == "drift":
        changed = changed.replace("return 1", "return 0").replace("-9", "-8")
    if route == "capture":
        initial = (
            "def actual(n): return 3*n\ndef offset(): return 0\n"
            "def target(bias=offset()): return -9 + bias\n"
        )
        changed = (
            "def offset(): return 1\ndef actual(n): return 3*n + 2\n"
            "def target(bias=offset()): return -9 + bias\n"
        )
    if route == "metadata":
        changed = changed.replace("return 1", "return 0")
        oracle = (
            "from .fixture import target\n"
            "def expected(): return target() + target.__code__.co_firstlineno - 2\n"
        )
    first = inputs.commit(
        repository,
        **{
            "feature.py": "from tests.fixture import actual, offset\ndef scale(n): return actual(n) - offset()\n",
            "tests/__init__.py": "",
            inputs.HELPER: initial,
            inputs.ORACLE: oracle,
            inputs.TEST: inputs.CALL,
            inputs.OTHER: inputs.INDEPENDENT,
        },
    )
    assert register(1, "first", first, inputs.plan(inputs.TEST))["status"] == "passed"
    delivery = inputs.commit(repository, **{inputs.HELPER: changed})
    result = review(delivery)
    run = result["runs"][0]["result"]
    control = run["input_control"]
    witness = register(2, "literal", delivery, inputs.plan(inputs.OTHER))
    assert run["delivered_inputs"]["status"] == "passed"
    if route == "reordered":
        assert witness["status"] == result["status"] == "passed"
        assert control["retained_implementation"]["functions"] == ["actual", "offset"]
    else:
        assert witness["status"] == "failed"
        assert result["status"] == control["status"] != "passed"
