"""Distinguish a new fixture pair from an application setting with the same name."""

import copy

import pytest
import test_owner_replacement_inputs as values

from multi_agent.cli import owner_selected_review

history = values.history
repository = values.repository
ANSWER = "tests/answer.json"
SETTINGS = "tests/settings.json"
PREFIX = "import json\nfrom pathlib import Path\n"


def read(path, key):
    return f"json.loads(Path('{path}').read_text())['{key}']"


@pytest.mark.parametrize(
    "kind", ["good", "drift", "inactive", "same", "cached", "corrected"]
)
def test_setup_and_application_inputs(tmp_path, repository, history, kind):
    _, register, review = history
    fee = "tests/fees.json"
    source = {
        "feature.py": PREFIX
        + "fee=0\ndef scale(n): return n*3 + fee + "
        + read(SETTINGS, "offset")
        + "\n",
        values.TEST: PREFIX
        + "from feature import scale\ndef test_scale(): assert scale(-3) == "
        + read(ANSWER, "value")
        + "\n",
        values.OTHER: values.INDEPENDENT,
        "tests/conftest.py": PREFIX
        + "import pytest,feature\n@pytest.fixture(autouse=True)\ndef configure(monkeypatch): monkeypatch.setattr(feature,'fee',"
        + read(fee, "fee")
        + ")\n",
        fee: '{"fee":0}\n',
        SETTINGS: '{"offset":0}\n',
        ANSWER: '{"value":-9}\n',
    }
    edits = {
        SETTINGS: '{"offset":0,"other":1}\n',
        fee: '{"fee":1}\n',
        ANSWER: '{"value":-8}\n',
    }
    correct = kind in ("inactive", "good")
    if correct:
        edits = {path: " " + source[path] for path in edits}
    if kind in ("same", "corrected", "cached"):
        source[ANSWER] = '{"value":-9,"offset":0}\n'
        source["feature.py"] = (
            PREFIX
            + f"row=json.loads(Path('{ANSWER}').read_text())\ndef scale(n): return n*3 + row['offset']\n"
        )
        del source["tests/conftest.py"]
        if kind == "cached":
            source[values.TEST] = (
                "import feature\ndef test_scale(): assert feature.scale(-3)==feature.row['value']\n"
            )
        edits = {ANSWER: '{"value":-8,"offset":1}\n'}
    if kind == "inactive":
        source["feature.py"] = (
            PREFIX
            + "def scale(n): return n*3\ndef debug(): return "
            + read(SETTINGS, "offset")
            + "\n"
        )
        source["tests/conftest.py"] = (
            PREFIX
            + "import pytest\n@pytest.fixture\ndef unused(): return "
            + read(SETTINGS, "offset")
            + "\n"
        )
    first = values.commit(repository, **source)
    assert register(1, "first", first, values.plan(values.TEST))["status"] == "passed"
    current = values.commit(repository, **edits)
    result = review(current)
    c = result["runs"][0]["result"]["input_control"]
    assert result["status"] == ("passed" if correct else "unverified")
    if kind in ("good", "drift"):
        extra = c["configuration_control"]
        assert extra["configuration_inputs"] == [fee, SETTINGS]
        assert extra["status"] == ("passed" if correct else "failed")
        if correct:
            invalid = copy.deepcopy(result["runs"][0])
            del invalid["result"]["input_control"]["configuration_control"]
            with pytest.raises(ValueError):
                owner_selected_review.verify_input_control(
                    tmp_path, repository, invalid
                )
    elif kind == "inactive":
        assert "configuration_control" not in c
    witness = register(2, "literal", current, values.plan(values.OTHER))
    assert witness["status"] == ("passed" if correct else "failed")
    if kind == "corrected":
        # A wrong first literal remains a real failure. After repairing
        # the app, independent measurements can verify the fixed behavior.
        prior = [values.archive(tmp_path, 1, result)]
        fixed = values.commit(
            repository,
            **{
                "feature.py": source["feature.py"].replace(
                    " + row['offset']", " + row['offset']*0"
                )
            },
        )
        selection = values.plan(values.OTHER, "first")
        assert register(3, "again", fixed, selection)["status"] == "passed"
        follow = review(fixed, prior)
        assert follow["replacement_requests"][0]["applied"]
        assert follow["status"] == "passed"


def test_configuration_control_uses_the_remaining_deadline(monkeypatch, repository):
    calls = []

    def measure(*args, **kwargs):
        calls.append((args[-1], kwargs))
        return {"status": "passed", "configuration_inputs": [SETTINGS]}

    monkeypatch.setattr(owner_selected_review, "_measure", measure)
    result = owner_selected_review._control(repository, "baseline", None, {}, 0)
    assert result["status"] == "unverified"
    assert result["displaced_modules"] == [SETTINGS]
    assert "configuration_control" not in result
    assert calls == [(0, {"restore": True, "context": None})]


def test_configuration_measurement_binds_each_tree(repository, history, tmp_path):
    _, register, review = history
    source = {
        "feature.py": PREFIX
        + "def scale(n): return n*3 + "
        + read(SETTINGS, "offset")
        + "\n",
        values.TEST: PREFIX
        + "from feature import scale\ndef test_scale(): assert scale(-3) == "
        + read(ANSWER, "value")
        + "\n",
        SETTINGS: '{"offset":0}\n',
        ANSWER: '{"value":-9}\n',
    }
    initial = values.commit(repository, **source)
    assert register(1, "first", initial, values.plan(values.TEST))["status"] == "passed"
    current = values.commit(
        repository, **{p: " " + source[p] for p in (SETTINGS, ANSWER)}
    )
    accepted = review(current)
    assert accepted["status"] == "passed"
    row = accepted["runs"][0]
    verify = owner_selected_review.verify_input_control
    verify(tmp_path, repository, row)
    control = row["result"]["input_control"]
    for key, bad in (
        ("tree", initial.tree),
        ("candidate", initial.commit),
        ("exit_code", False),
        ("status", "unverified"),
        ("checks", []),
        ("configuration_inputs", [ANSWER]),
        ("test_context_sha256", control["test_context_sha256"]),
        ("test_context_sha256", row["result"]["test_context_sha256"]),
        ("test_context_sha256", "f" * 64),
        ("checks", [{"passed": True}]),
    ):
        altered = copy.deepcopy(row)
        altered["result"]["input_control"]["configuration_control"][key] = bad
        with pytest.raises(ValueError, match="fresh review"):
            verify(tmp_path, repository, altered)
    # Unversioned opinions must not infer a third measurement from two
    # passing results even if the registered digest is intact.
    prior = copy.deepcopy(row)
    previous = prior["result"]["input_control"]
    for key in (
        "configuration_inputs",
        "configuration_control",
        "input_control_version",
    ):
        del previous[key]
    with pytest.raises(ValueError, match="fresh review"):
        verify(tmp_path, repository, prior)
    verify(tmp_path, repository, row)
