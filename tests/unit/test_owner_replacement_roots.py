"""A replacement can move the selected file and still read the original data."""

import pytest
import test_owner_replacement_inputs as inputs

repository = inputs.repository
history = inputs.history

DATA = "tests/price.json"
ROOT = "test_recheck.py"
OTHER = "validation/tests/test_price.py"


@pytest.mark.parametrize(
    "action", ["edit", "new", "delete", "restore", "literal", "elsewhere"]
)
def test_original_inputs_follow_the_replacement(tmp_path, repository, history, action):
    _, register, review = history
    header = "import json\nfrom pathlib import Path\nfrom feature import scale\n"
    default = -9 if action == "new" else -8
    reader = (
        f"amount = Path('{DATA}')\n"
        f"def quoted(): return json.loads(amount.read_text()) if amount.exists() else {default}\n"
    )
    check = "def test_scale(): assert scale(-3) == quoted()"
    source = {
        "tests/__init__.py": "",
        "feature.py": "from tests.fixture import actual as scale\n",
        inputs.HELPER: inputs.FIRST,
        inputs.TEST: header
        + "from .fixture import target\n"
        + reader
        + check
        + " == target()\n",
        inputs.OTHER: inputs.INDEPENDENT,
        ROOT: inputs.INDEPENDENT
        if action == "literal"
        else header + reader + check + "\n",
        OTHER: header + reader + check + "\n",
    }
    if action != "new":
        source[DATA] = "-9\n"
    original = inputs.commit(repository, **source)
    first = register(1, "primary", original, inputs.plan(inputs.TEST))
    assert first["status"] == "passed"
    edits = {inputs.HELPER: inputs.BROKEN}
    if action == "delete":
        (repository / DATA).unlink()
    else:
        edits[DATA] = "-8\n"
    conflict = review(inputs.commit(repository, **edits))
    assert conflict["status"] == "unverified"
    control = conflict["runs"][0]["result"]["input_control"]
    assert control["source_candidate"] == original.commit
    assert control["displaced_modules"] == [inputs.HELPER]
    previous = [inputs.archive(tmp_path, 1, conflict)]
    correct = action in ("restore", "literal")
    changes = {
        inputs.HELPER: inputs.FIRST,
        "feature.py": "def scale(n): return 3*n" + ("\n" if correct else " + 1\n"),
    }
    if action == "restore":
        changes[DATA] = " -9\n"
    delivered = inputs.commit(repository, **changes)
    path = OTHER if action == "elsewhere" else ROOT
    correction = register(2, "new", delivered, inputs.plan(path, "primary"))
    assert correction["status"] == "passed"
    result = review(delivered, previous)
    assert result["replacement_requests"][0]["applied"]
    run = result["runs"][0]["result"]
    witness = register(3, "fixed", delivered, inputs.plan(inputs.OTHER))
    assert witness["status"] == ("passed" if correct else "failed")
    assert result["status"] == witness["status"]
    (check_result,) = run["reference_controls"]
    assert check_result["candidate"] == delivered.commit
    assert check_result["tree"] == witness["tree"] == delivered.tree
    assert check_result["context_candidate"] == original.commit
    assert check_result["status"] == witness["status"]
