"""A control must not silently undo a new provider of both code and answers."""

import pytest
import test_owner_replacement_inputs as inputs

history = inputs.history
repository = inputs.repository

PACKAGE = "tests/fixture/__init__.py"
CONDITION = (
    "if True:\n    FACTOR = 3\n    EXPECTED = -9\n"
    "def actual(n): return FACTOR*n\ndef target(): return EXPECTED\n"
)
ORDER = (
    "RATE = 3\nBASE = RATE\nRATE = 2\n"
    "def actual(n): return n*BASE\ndef target(): return -3*BASE\n"
)


@pytest.mark.parametrize(
    "route",
    [
        "module-to-package",
        "package-to-module",
        "new-package",
        "conditional",
        "order",
        "independent",
        "unchanged",
        "unrelated",
    ],
)
def test_control_observes_the_delivered_binding(repository, history, route):
    _, register, review = history
    helper = PACKAGE if route == "package-to-module" else inputs.HELPER
    before = after = inputs.FIRST
    if route == "conditional":
        before = CONDITION
        after = before.replace("3", "2").replace("-9", "-6")
    if route == "order":
        before = ORDER
        after = before.replace("BASE = RATE\nRATE = 2", "RATE = 2\nBASE = RATE")
    if route == "unchanged":
        before = "if True:\n    EXTRA = 1\n" + before
        after = before + "def unused(): return 2\n"
    if route == "independent":
        after = before.replace("-9", "-9 + 0")
    first = inputs.commit(
        repository,
        **{
            "tests/__init__.py": "",
            helper: before,
            "feature.py": "from tests.fixture import actual\ndef scale(n): return actual(n)\n",
            inputs.ORACLE: "from .fixture import target\ndef expected(): return target()\n",
            inputs.TEST: inputs.CALL,
            inputs.OTHER: inputs.INDEPENDENT,
        },
    )
    original = register(1, "before", first, inputs.plan(inputs.TEST))
    assert original["status"] == "passed"
    if route in ("module-to-package", "package-to-module"):
        (repository / helper).unlink()
    changed = {helper: after}
    if route in ("module-to-package", "new-package"):
        changed = {PACKAGE: inputs.BROKEN}
    if route == "package-to-module":
        changed = {inputs.HELPER: inputs.BROKEN}
    if route == "unrelated":
        changed = {"tests/unrelated/__init__.py": inputs.BROKEN}
    current = inputs.commit(repository, **changed)
    result = review(current)
    run = result["runs"][0]["result"]
    control = run["input_control"]
    witness = register(2, "fixed", current, inputs.plan(inputs.OTHER))
    if route in ("independent", "unchanged", "unrelated"):
        assert result["status"] == control["status"] == witness["status"] == "passed"
    else:
        assert witness["status"] == "failed"
        assert run["delivered_inputs"]["status"] == "passed"
        assert result["status"] == control["status"] == "unverified"
        assert set(control["displaced_modules"]) & changed.keys()
