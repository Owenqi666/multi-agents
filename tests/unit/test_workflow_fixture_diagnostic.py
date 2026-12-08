"""Regression for validation feedback sent to the public fixture author."""

from pathlib import Path

import pytest


@pytest.fixture
def validate_fixture(monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[2] / "scripts/workflow_benchmark")
    )
    from workbench_acceptance_author import validate

    def check(source):
        return validate({"python": source, "observations": [], "coverage": []})

    return check


@pytest.mark.parametrize(
    ("source", "where", "reason", "hint"),
    [
        (
            "from typing import TypeVar\nU = TypeVar('do_not_echo_this_literal')\nclass Parcel: pass\n",
            "line 2 (Assign)",
            "Call to 'TypeVar'",
            "zero-argument fixture action",
        ),
        (
            "import typing\n# Module declaration\nclass Parcel: pass\nU = typing.TypeVar('U')\n",
            "line 3 (ClassDef)",
            "class 'Parcel'",
            "define local classes",
        ),
        (
            "import json\ndata = json.dumps(\n    unbound\n)\n",
            "line 2 (Assign)",
            "Call to 'dumps'",
            "fresh input data",
        ),
        (
            "value = 1\nvalue = 2",
            "line 2 (Assign)",
            "'value' is already bound",
            "new simple name",
        ),
        ("__value = 1", "line 1 (Assign)", "begins with '__'", "new simple name"),
        (
            "import sample\nsample.name = 1",
            "line 2 (Assign)",
            "single simple name",
            "fresh input data",
        ),
        (
            "def exercise():\n    return setattr(object(), 'x', 2)\nclass Parcel: pass",
            "line 2 (Name in top-level FunctionDef)",
            "using 'setattr'",
            "unmodified public API",
        ),
        (
            "def exercise():\n    if enabled:\n        eval('value')\n    exec('pass')",
            "line 3 (Name in top-level FunctionDef)",
            "using 'eval'",
            "unmodified public API",
        ),
        ("def exercise(:", "line 1 (SyntaxError)", "invalid Python syntax", "action"),
    ],
)
def test_reports_first_rejection_and_permitted_shape(
    validate_fixture, source, where, reason, hint
):
    from workbench_acceptance_author import FixtureSelectionRejected

    with pytest.raises(FixtureSelectionRejected) as error:
        validate_fixture(source)
    message = str(error.value)
    assert isinstance(error.value, ValueError)
    assert where in message and reason in message and hint in message
    assert "do_not_echo_this_literal" not in message


def test_diagnostic_does_not_expand_a_long_call_or_show_arguments(validate_fixture):
    name = "opaque_name_" * 70
    with pytest.raises(ValueError) as error:
        validate_fixture(f"data = {name}('do_not_echo_this_literal')")
    message = str(error.value)
    assert len(message) < 350
    assert name not in message and "do_not_echo_this_literal" not in message


def test_accepted_local_runtime_setup_and_module_data_remain_accepted(validate_fixture):
    source = (
        "import json as codec\n"
        "from typing import TypeVar\n"
        "def pack(values):\n    return codec.dumps(values)\n"
        "VALUES = ['alpha']\n"
        "PACKED = pack(VALUES)\n"
        "def exercise():\n"
        "    Item = TypeVar('Item')\n"
        "    class Parcel:\n        pass\n"
        "    return Parcel, Item\n"
    )
    assert validate_fixture(source)["python"] == source
