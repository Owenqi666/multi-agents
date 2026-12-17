"""A control may retain code only after proving that its inputs are unchanged."""

import hashlib
import json

import pytest
import test_owner_replacement_inputs as inputs

from multi_agent.cli.owner_selected_review import (
    registered_attempts,
    selected_requests,
)

history = inputs.history
repository = inputs.repository

START = inputs.BROKEN.replace("-8", "-9")
APP = "from tests.fixture import actual\ndef scale(n): return actual(n)\n"
FORWARD = "from .fixture import target\ndef expected(): return target()\n"
FILES = {
    "feature.py": APP,
    "tests/__init__.py": "",
    inputs.HELPER: START,
    inputs.ORACLE: FORWARD,
    inputs.TEST: inputs.CALL,
    inputs.OTHER: inputs.INDEPENDENT,
}


@pytest.mark.parametrize("version", [1, 2, 4])
def test_fix_replays_old_failure_without_retiring_it(
    tmp_path, repository, history, version
):
    attempts, register, review = history
    first = inputs.commit(repository, **FILES)
    test = inputs.plan(inputs.TEST)
    initial = register(1, "first", first, test)
    assert initial["status"] == "failed" and initial["test_context_version"] == 4
    folder = tmp_path / "run-1"
    origin = folder / "public-tests/first.json"
    old = json.loads(origin.read_bytes())
    if version == 1:
        old.pop("test_context_version")
        old["test_context_sha256"] = hashlib.sha256(b"{}").hexdigest()
    if version == 2:
        old["test_context_version"] = 2
    if version != 4:
        origin.write_text(json.dumps(old))
        attempts[0]["selected_requests"] = selected_requests(folder)
    key = registered_attempts(tmp_path, attempts, repository)[0]["selected_requests"][
        0
    ]["plan"]
    previous = review(first)
    assert previous["status"] == "failed"
    assert (
        previous["runs"][0]["result"]["checks"][0]["observation"]["phase_results"][0][
            "call"
        ]
        == "failed"
    )
    prior = [inputs.archive(tmp_path, 1, previous)]
    receipt = tmp_path / "review-1/selected-public-tests.json"
    raw = (origin.read_bytes(), receipt.read_bytes())
    fixed = inputs.commit(repository, **{inputs.HELPER: inputs.FIXED})
    rerun = register(2, "after", fixed, test)
    assert rerun["status"] == "passed"
    assert rerun["test_context_sha256"] != initial["test_context_sha256"]
    assert (
        register(2, "fresh", fixed, inputs.plan(inputs.OTHER, "first"))["status"]
        == "passed"
    )
    reviewed = review(fixed, prior)
    assert reviewed["status"] == "passed"
    assert (
        not reviewed["superseded"]
        and not reviewed["replacement_requests"][0]["applied"]
    )
    assert len(reviewed["runs"]) == 3
    row = reviewed["runs"][0]
    assert row["registered_request"]["plan"] == key
    assert row["registered_request"]["observed_status"] == "failed"
    result = row["result"]
    assert result["test_sources"] == initial["test_sources"]
    assert result["candidate"] == fixed.commit
    control = result["input_control"]
    assert control["status"] == "passed" and control["checks"][0]["passed"]
    assert control["test_context_sha256"] == rerun["test_context_sha256"]
    proof = control["retained_implementation"]
    assert proof["registered_context_sha256"] == initial["test_context_sha256"]
    assert proof["module"] == inputs.HELPER and proof["functions"] == ["actual"]
    assert proof["registered_oid"] != proof["delivered_oid"]
    assert raw == (origin.read_bytes(), receipt.read_bytes())


@pytest.mark.parametrize(
    "route", ["changed", "moved", "line", "source", "mutate", "indirect", "init"]
)
def test_coincident_wrong_pair_never_certifies(tmp_path, repository, history, route):
    _, register, review = history
    source = FILES.copy()
    changes = {inputs.HELPER: inputs.FIXED.replace("3*n", "3*n + 4")}
    if route == "changed":
        changes[inputs.HELPER] = changes[inputs.HELPER].replace("-9", "-5")
    elif route == "moved":
        changes[inputs.ORACLE] = "def expected(): return -5\n"
    elif route == "line":
        changes[inputs.HELPER] = "\n" * 4 + changes[inputs.HELPER]
        source[inputs.ORACLE] = (
            "from .fixture import actual, target\n"
            "def expected(): return target() + actual.__code__.co_firstlineno - 1\n"
        )
    elif route == "source":
        n = len(START.splitlines()[0]) + 1
        m = len(changes[inputs.HELPER].splitlines()[0]) + 1
        source[inputs.ORACLE] = (
            "from .fixture import actual, target\nimport inspect\n"
            f"def expected(): return target() + 4 * (len(inspect.getsource(actual)) == {m})\n"
        )
        assert n != m
    elif route == "mutate":
        changes["feature.py"] = APP + (
            "from tests import oracle\noracle.expected = lambda: scale(-3)\n"
        )
    elif route == "indirect":
        changes[inputs.ORACLE] = (
            "from .fixture import actual\ndef expected(): return globals()['actual'](-3)\n"
        )
    elif route == "init":
        changes["tests/__init__.py"] = (
            "from . import fixture\nfixture.target = lambda: fixture.actual(-3)\n"
        )
    first = inputs.commit(repository, **source)
    record = register(1, "first", first, inputs.plan(inputs.TEST))
    assert record["status"] == "failed"
    prior = [inputs.archive(tmp_path, 1, review(first))]
    bad = inputs.commit(repository, **changes)
    checked = review(bad, prior)
    row = checked["runs"][0]["result"]
    assert row["delivered_inputs"]["status"] == "passed"
    control = row["input_control"]
    assert checked["status"] == control["status"] != "passed"
    assert (
        control.get("retained_implementation", {}).get(
            "registered_context_sha256", control["test_context_sha256"]
        )
        == record["test_context_sha256"]
    )
    assert "retained_implementation" not in control or route == "moved"
    assert register(2, "witness", bad, inputs.plan(inputs.OTHER))["status"] == "failed"
