"""Distinguish results at a selected candidate frame from errors in its fixture or projection."""

import importlib.util
import json
import sys
from pathlib import Path

import pytest


@pytest.fixture
def observe(tmp_path, monkeypatch):
    scripts = Path(__file__).resolve().parents[2] / "scripts/workflow_benchmark"
    monkeypatch.syspath_prepend(str(scripts))
    from acceptance_observer import measure

    source = tmp_path / "candidate.py"
    source.write_text(
        "def read(value):\n"
        "    if value == 'handle':\n"
        "        try: raise ValueError('handled')\n"
        "        except ValueError: return None\n"
        "    if value == 'cleanup':\n"
        "        try: raise KeyError('original')\n"
        "        finally:\n"
        "            try: raise ValueError('internal')\n"
        "            except ValueError: pass\n"
        "    if isinstance(value, Exception):\n"
        "        raise value\n"
        "    return value\n"
    )
    spec = importlib.util.spec_from_file_location("candidate", source)
    candidate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(candidate)

    def observe(actions, *rows):
        calls = {name: (lambda f=f: f(candidate.read)) for name, f in actions.items()}
        return {r["name"]: r for r in measure(calls, rows, tmp_path)}

    return observe


def declaration(name, action, expected, *, path=(), select="outcome"):
    return {
        "id": name,
        "action": action,
        "function": "read",
        "file": "candidate.py",
        "select": select,
        "path": list(path),
        "expected_json": json.dumps(expected),
    }


def test_fixture_globals_are_available_to_public_annotation_resolution(monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[2] / "scripts/workflow_benchmark")
    )
    from acceptance_observer import load_fixture

    monkeypatch.setitem(sys.modules, "__workbench_public_fixture__", None)
    actions = load_fixture(
        "from pathlib import Path\nfrom typing import get_type_hints\n"
        "def annotated(value: 'Path'): pass\n"
        "def exercise(): return get_type_hints(annotated)['value']\n"
    )
    assert actions["exercise"]() is Path
    assert vars(sys.modules[actions["annotated"].__module__]) is actions


def test_public_exception_attribute_is_explicit_and_preserves_failing_controls(observe):
    from workbench_acceptance_author import validate

    class PublicError(Exception):
        def __init__(self, code):
            self.code = code
            super().__init__(f"resource error {code} (documentation)")

    expected = {"raises": "PublicError", "attribute": 42}
    attr = ["exc:attr:code"]
    rows = [
        declaration("correct", "good", expected, path=attr),
        declaration("fault", "bad", expected, path=attr),
        declaration("wrong-oracle", "good", {**expected, "attribute": 8}, path=attr),
        declaration("bad-field", "good", expected, path=["exc:attr:missing"]),
        declaration("return", "returns", {"returns": True}, path=attr),
        declaration(
            "text",
            "good",
            {"raises": "PublicError", "message": "resource error 42 (documentation)"},
            path=["exc:message"],
        ),
    ]
    definitions = "def good(): pass\ndef bad(): pass\ndef returns(): pass"
    validate({"python": definitions, "observations": rows, "coverage": []})
    for path, selection in [
        (["exc:attr:_private"], "outcome"),
        (attr, "first"),
        ([*attr, "attr:field"], "outcome"),
    ]:
        with pytest.raises(ValueError, match="invalid candidate observation site"):
            validate(
                {
                    "python": definitions,
                    "observations": [{**rows[0], "path": path, "select": selection}],
                    "coverage": [],
                }
            )
    measured = observe(
        {
            "good": lambda read: read(PublicError(42)),
            "bad": lambda read: read(PublicError(7)),
            "returns": lambda read: read(None),
        },
        *rows,
    )
    assert (
        measured["correct"]["passed"]
        and measured["text"]["passed"]
        and measured["return"]["passed"]
    )
    assert measured["fault"]["passed"] is measured["wrong-oracle"]["passed"] is False
    assert measured["fault"]["actual"]["attribute"] == 7
    assert measured["bad-field"]["kind"] == "unverified"
    assert measured["bad-field"]["observation"]["boundary"] == "projection"


def test_escaping_exception_belongs_to_the_observed_call(observe):
    def replaced(read):
        try:
            read(ValueError("same"))
        except ValueError:
            raise ValueError("same") from None

    def from_fixture(read):
        read({"raises": "ValueError"})
        raise ValueError("same")

    actions = {
        "candidate": lambda read: read(ValueError("same")),
        "replaced": replaced,
        "fixture": from_fixture,
        "value": lambda read: read({"raises": "ValueError"}),
        "constant": lambda read: {"raises": "ValueError"},
    }
    value = {"raises": "ValueError"}
    got = observe(
        actions,
        declaration(
            "raised",
            "candidate",
            {"raises": "ValueError", "message": "same"},
            path=["exc:message"],
        ),
        declaration("wrong-raise", "candidate", {"raises": "KeyError"}),
        declaration("expected-value", "candidate", value, select="first"),
        declaration("distinct", "replaced", value),
        declaration("shape", "fixture", value, select="first"),
        declaration("returned", "value", value, select="first"),
        declaration("ignored", "constant", value, select="first"),
    )
    assert (
        got["raised"]["passed"] and got["raised"]["observation"]["boundary"] == "raise"
    )
    assert not got["wrong-raise"]["passed"]
    assert not got["expected-value"]["passed"] and got["returned"]["passed"]
    assert got["returned"]["observation"]["boundary"] == "return"
    for name in ("shape", "distinct"):
        row = got[name]
        assert row["kind"] == "unverified" and row["reason"] == "ValueError"
        assert row["observation"]["boundary"] == "fixture"
        assert row["observation"]["observations"] == 1
        assert "actual" not in row and "passed" not in row
    assert got["ignored"]["observation"]["boundary"] == "not_reached"
    assert got["ignored"]["observation"]["observations"] == 0


def test_missing_projection_is_unverified_but_return_itself_is_measured(observe):
    class Record:
        @property
        def quantity(self):
            raise RuntimeError("projection only")

    got = observe(
        {
            "nothing": lambda read: read(None),
            "record": lambda read: read(Record()),
            "dictionary": lambda read: read({"value": 7}),
        },
        declaration("none", "nothing", None, select="first"),
        declaration("missing-attr", "nothing", None, path=["attr:quantity"]),
        declaration("missing-index", "nothing", None, path=["index:0"]),
        declaration("correct", "dictionary", 7, select="first", path=["item:value"]),
        declaration("wrong", "dictionary", 5, select="first", path=["item:value"]),
        declaration(
            "missing-key", "dictionary", {"raises": "KeyError"}, path=["item:absent"]
        ),
        declaration(
            "property-fails",
            "record",
            {"raises": "RuntimeError"},
            path=["attr:quantity"],
        ),
    )
    assert got["none"]["passed"] and got["none"]["actual"] is None
    assert got["correct"]["passed"] and not got["wrong"]["passed"]
    for name, reason in {
        "missing-attr": "AttributeError at attr:quantity (receiver: None)",
        "missing-index": "TypeError",
        "missing-key": "KeyError",
        "property-fails": "RuntimeError",
    }.items():
        row = got[name]
        assert row["kind"] == "unverified" and row["reason"] == reason
        assert row["observation"]["boundary"] == "projection"
        assert row["observation"]["observations"] == 1
        assert row["observation"]["candidate_file"] == "candidate.py"
        assert "actual" not in row and "passed" not in row


def test_handled_internal_errors_do_not_become_the_candidate_outcome(observe):
    def cleanup(read):
        with pytest.raises(KeyError, match="original"):
            read("cleanup")

    got = observe(
        {"handled": lambda read: read("handle"), "cleanup": cleanup},
        declaration("handled", "handled", {"returns": None}),
        declaration("unwind", "cleanup", {"raises": "ValueError"}),
    )
    assert (
        got["handled"]["passed"]
        and got["handled"]["observation"]["boundary"] == "return"
    )
    row = got["unwind"]
    assert row["kind"] == "unverified" and row["observation"]["boundary"] == "unwind"
    assert row["reason"] == "escaping candidate exception not identified"
    assert "actual" not in row and "passed" not in row
