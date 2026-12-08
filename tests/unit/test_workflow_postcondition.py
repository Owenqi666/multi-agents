"""Measure the state of the original argument when the public operation exits."""

import importlib.util
import json
from pathlib import Path

import pytest


def test_postcondition_at_return_and_exception_unwind(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[2] / "scripts/workflow_benchmark")
    )
    from acceptance_observer import measure
    from workbench_acceptance_author import validate

    source = tmp_path / "resource.py"
    source.write_text(
        "def move(node, reject, rollback):\n"
        "    node['parent'] = 'target'\n"
        "    try:\n"
        "        if reject: raise ValueError('invalid')\n"
        "    except ValueError:\n"
        "        if rollback: node['parent'] = 'original'\n"
        "        raise\n"
        "    node = None\n"
    )
    spec = importlib.util.spec_from_file_location("resource_fixture", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    move = module.move

    def fixture_error():
        try:
            move({}, True, True)
        except ValueError:
            raise ValueError("different exception") from None

    actions = {
        "dirty": lambda: move({}, True, False),
        "clean": lambda: move({}, True, True),
        "success": lambda: move({}, False, False),
        "replaced": fixture_error,
    }
    rows = [
        {
            "id": action,
            "action": action,
            "file": "resource.py",
            "function": "move",
            "select": "outcome",
            "path": ["post_arg:node", "item:parent"],
            "expected_json": json.dumps(
                {"returns": "target"}
                if action == "success"
                else {"raises": "ValueError", "after": "original"}
            ),
        }
        for action in actions
    ]
    design = {
        "python": "\n".join(f"def {name}(): pass" for name in actions),
        "observations": rows,
        "coverage": [],
    }
    validate(design)
    result = {r["name"]: r for r in measure(actions, rows, tmp_path)}
    assert result["dirty"]["passed"] is False
    assert result["dirty"]["actual"] == {"raises": "ValueError", "after": "target"}
    assert result["clean"]["passed"] and result["success"]["passed"]
    assert result["replaced"]["kind"] == "unverified"
    for path in (["item:parent", "post_arg:node"], ["post_arg:"]):
        with pytest.raises(ValueError, match="invalid candidate observation site"):
            validate({**design, "observations": [{**rows[0], "path": path}]})
