"""Exercise a different public API and inspect control provenance."""

import pytest
import test_owner_replacement_inputs as inputs

history = inputs.history
repository = inputs.repository


@pytest.mark.parametrize(
    "route",
    [
        "aliases",
        "reversed",
        "reexport",
        "moved-wrong",
        "valid-then-invalid",
        "reference-to-app",
        "same-file",
        "runtime",
        "dynamic-origin",
        "dynamic-pair",
    ],
)
def test_other_call_graph(repository, history, route):
    _, register, review = history
    test = "tests/test_combine.py"
    selection = {"pytest": [test]}
    helper = "tests/arithmetic.py"
    reference = "tests/reference.py"
    initial = {
        "tests/__init__.py": "",
        helper: "def adjust(x, y): return x-y\ndef result(): return 3\n",
        reference: "from .arithmetic import result as baseline\ndef expected(): return baseline()\n",
        "bridge.py": "from tests.arithmetic import adjust as calculate\n",
        "metrics.py": "from bridge import calculate as calc\ndef merge(a,b): return calc(a,b)\n",
        test: "from metrics import merge as combine\nfrom .reference import expected as outcome\ndef test_combine(): assert combine(6,-3) == outcome()\n",
    }
    if route == "reversed":
        initial[test] = initial[test].replace(
            "combine(6,-3) == outcome()", "outcome() == combine(6,-3)"
        )
    if route == "reexport":
        initial[reference] = "from .arithmetic import result as expected\n"
    if route == "same-file":
        initial[test] = initial[test].replace(
            ".reference import expected", ".arithmetic import result"
        )
    good = initial[helper].replace("x-y", "x+y")
    if route in ("valid-then-invalid", "dynamic-pair"):
        initial[helper] = good
    if route in ("dynamic-origin", "dynamic-pair"):
        initial["metrics.py"] = (
            "from importlib import import_module\n"
            "def merge(x,y): return import_module('tests.arithmetic').adjust(x,y)\n"
        )
    if route == "reference-to-app":
        initial[reference] = (
            "from metrics import merge\nfrom .arithmetic import result\n"
            "def expected(): return result() if merge(6,-3) == 9 else merge(6,-3)\n"
        )
    first = inputs.commit(repository, **initial)
    record = register(1, "base", first, selection)
    assert record["status"] == (
        "passed" if route in ("valid-then-invalid", "dynamic-pair") else "failed"
    )
    update = {helper: good}
    if route == "moved-wrong":
        update[helper] = good.replace("x+y", "x+y+1")
        update[reference] = "def expected(): return 4\n"
    if route in ("valid-then-invalid", "dynamic-pair"):
        update[helper] = good.replace("x+y", "x-y").replace("3", "9")
    if route == "reference-to-app":
        update[helper] = good.replace("x+y", "x+y+1")
    if route in ("runtime", "dynamic-origin"):
        update[helper] = good.replace("x+y", "x+y+1")
        update["metrics.py"] = (
            "from importlib import import_module\n"
            "ref = import_module('tests.reference')\n"
            "def merge(x,y): return import_module('tests.arithmetic').adjust(x,y)\n"
            "ref.expected = lambda: merge(6,-3)\n"
        )
    delivery = inputs.commit(repository, **update)
    measured = review(delivery)
    run = measured["runs"][0]["result"]
    assert run["delivered_inputs"]["status"] == "passed"
    control = run["input_control"]
    good_case = route in ("aliases", "reversed", "reexport", "same-file")
    assert (measured["status"] == "passed") == good_case
    if good_case:
        assert control["retained_implementation"]["functions"] == ["adjust"]
