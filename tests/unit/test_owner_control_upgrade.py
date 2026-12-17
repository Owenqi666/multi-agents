"""Recheck what an earlier successful control restored before reusing its opinion."""

import pytest
import test_owner_replacement_inputs as inputs

from multi_agent.cli import owner_selected_tests
from multi_agent.cli.owner_evidence import _selected
from multi_agent.cli.owner_selected_review import registered_attempts
from multi_agent.core.whole_task_flow import selected_evidence_key

history = inputs.history
repository = inputs.repository


@pytest.mark.parametrize(
    "change",
    [
        "wrong-pair",
        "same-reference",
        "unrelated",
        "equivalent",
        "moved-pair",
        "secondary",
    ],
)
def test_prior_control_checks_the_historical_implementation(
    tmp_path, repository, history, monkeypatch, change
):
    attempts, register, review = history
    reference = "from .fixture import target\ndef expected(): return target()\n"
    if change == "secondary":
        reference = (
            "from .fixture import target\nfrom .delta import offset\n"
            "def expected(): return target() + offset()\n"
        )
    original = inputs.commit(
        repository,
        **{
            "feature.py": "from tests.fixture import actual as scale\n",
            "tests/__init__.py": "",
            inputs.HELPER: inputs.FIRST,
            inputs.ORACLE: reference,
            "tests/delta.py": "def offset(): return 0\n",
            inputs.TEST: inputs.CALL,
            inputs.OTHER: inputs.INDEPENDENT,
        },
    )
    assert (
        register(1, "original", original, inputs.plan(inputs.TEST))["status"]
        == "passed"
    )
    edit = {
        "wrong-pair": {inputs.HELPER: inputs.BROKEN},
        "same-reference": {inputs.HELPER: inputs.FIRST.replace("-9", "-9 + 0")},
        "equivalent": {inputs.HELPER: inputs.FIXED},
        "moved-pair": {
            inputs.HELPER: inputs.BROKEN.replace("-8", "-9"),
            inputs.ORACLE: "def expected(): return -8\n",
        },
        "secondary": {
            inputs.HELPER: inputs.BROKEN.replace("-8", "-9"),
            "tests/delta.py": "def offset(): return 1\n",
        },
        "unrelated": {"README.md": "No change to the code.\n"},
    }
    current = inputs.commit(repository, **edit[change])
    # Reproduce the earlier observer: it did not see an implementation
    # re-exported by a module without a wrapper function.
    with monkeypatch.context() as previous:
        previous.setattr(
            owner_selected_tests, "_shared_imports", lambda *a, **kw: set()
        )
        earlier = review(current)
    # An edit to the directly imported oracle was already identified.
    assert earlier["status"] == ("unverified" if change == "moved-pair" else "passed")
    result = earlier["runs"][0]["result"]
    if change == "unrelated":
        assert "input_control" not in result
    else:
        control = result["input_control"]
        assert control["status"] == earlier["status"]
        control.pop("input_control_version", None)
    receipt = inputs.archive(tmp_path, 1, earlier)
    receipt["request"]["selected_public_plans"] = selected_evidence_key(
        registered_attempts(tmp_path, attempts, repository)
    )
    path = tmp_path / "review-1/selected-public-tests.json"
    saved = path.read_bytes()
    delivery = {"candidate": current.commit, "tree": current.tree}

    def read_back():
        _selected(tmp_path, repository, attempts, receipt, receipt, delivery)

    wrong = change in ("wrong-pair", "moved-pair", "secondary")
    if change == "moved-pair":
        read_back()
        assert review(current, [receipt])["status"] == "failed"
    elif wrong:
        with pytest.raises(ValueError, match="fresh review"):
            read_back()
        repeated = review(current, [receipt])
        control = repeated["runs"][0]["result"]["input_control"]
        if change == "wrong-pair":
            assert repeated["status"] == "unverified"
            assert control["displaced_modules"] == [inputs.HELPER]
        else:
            assert control["status"] == repeated["status"] == "failed"
    else:
        read_back()
        assert review(current, [receipt])["status"] == "passed"
    assert path.read_bytes() == saved
    witness = register(2, "literal", current, inputs.plan(inputs.OTHER))
    assert witness["status"] == ("failed" if wrong else "passed")
