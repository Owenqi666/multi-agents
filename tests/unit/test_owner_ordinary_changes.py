"""An unrelated helper edit should not revert a real application correction."""

import pytest
import test_owner_replacement_inputs as inputs

history = inputs.history
repository = inputs.repository


@pytest.mark.parametrize(
    "kind", ["independent", "unrelated", "integer", "collection", "wrong-oracle"]
)
def test_unrelated_edit(repository, history, kind):
    _, register, review = history
    app = "def scale(n): return n*3\n"
    if kind == "unrelated":
        app = "import math\ndef scale(n): return math.trunc(3*n)\n"
    if kind == "integer":
        app = "def scale(n): return int(3*n)\n"
    if kind == "collection":
        app = "def scale(n): return sum([n,n,n])\n"
    helper = "def metadata(): return 0\ndef answer(): return -9\n"
    files = {
        "feature.py": app,
        "tests/__init__.py": "",
        inputs.HELPER: helper,
        inputs.ORACLE: "from .fixture import answer\ndef expected(): return answer()\n",
        inputs.TEST: inputs.CALL,
    }
    initial = inputs.commit(repository, **files)
    assert register(1, "first", initial, inputs.plan(inputs.TEST))["status"] == "passed"
    revised = helper.replace("return 0", "return 1")
    if kind == "wrong-oracle":
        revised = revised.replace("-9", "-8")
    final = inputs.commit(repository, **{inputs.HELPER: revised})
    observed = review(final)
    assert observed["status"] == ("failed" if kind == "wrong-oracle" else "passed")


def test_moved_reference_does_not_authorize_a_static_replacement(
    tmp_path, repository, history
):
    _, register, review = history
    source = {
        "feature.py": "from tests.fixture import actual\ndef scale(n): return actual(n)\n",
        "tests/__init__.py": "",
        inputs.HELPER: inputs.FIRST,
        inputs.ORACLE: "from .fixture import target\ndef expected(): return target()\n",
        inputs.TEST: inputs.CALL,
    }
    initial = inputs.commit(repository, **source)
    assert register(1, "first", initial, inputs.plan(inputs.TEST))["status"] == "passed"
    bad = inputs.commit(repository, **{inputs.HELPER: inputs.BROKEN})
    conflict = review(bad)
    assert conflict["status"] == "unverified"
    prior = [inputs.archive(tmp_path, 1, conflict)]
    moved = inputs.commit(
        repository,
        **{
            inputs.HELPER: inputs.BROKEN.replace("-8", "-9"),
            inputs.ORACLE: "def expected(): return -8\n",
        },
    )
    assert (
        register(2, "second", moved, inputs.plan(inputs.TEST, "first"))["status"]
        == "passed"
    )
    report = review(moved, prior)
    assert report["replacement_requests"][0]["applied"]
    assert report["status"] == "unverified"
    assert report["runs"][0]["result"]["replacement_conflicts"] == [inputs.HELPER]
