"""Replay a v1 registration and a v2 review with v3 fixture tracking."""

import hashlib
import json

import pytest
import test_owner_fixture_inputs as fixtures

from multi_agent.cli.owner_records import write_record
from multi_agent.cli.owner_selected_review import _registration, selected_requests
from multi_agent.core.planning import planning_json

repository = fixtures.repository
history = fixtures.history


@pytest.mark.parametrize("prior_status", ["unverified", "failed"])
def test_v1_registration_and_v2_mixed_review_survive_v3_upgrade(
    tmp_path, repository, history, prior_status
):
    attempts, register, review = history
    files, selection, _ = fixtures.selected_files("direct")
    files["tests/test_answer.py"] = """import pytest
from feature import value
def test_answer(expected):
    if value == 0: pytest.skip()
    assert value == expected
def test_control(): assert value >= 0
"""
    commit = fixtures.public.commit
    initial = commit(repository, **files)
    assert register(1, "original", initial, selection)["status"] == "unverified"
    first = tmp_path / "run-1"
    file = first / "public-tests/original.json"
    row = json.loads(file.read_bytes())
    # Same V1 and V2 fixture scopes as test_owner_fixture_inputs.
    row.pop("test_context_version")
    row["test_context_sha256"] = hashlib.sha256(b"{}").hexdigest()
    file.write_text(json.dumps(row))
    raw = file.read_bytes()
    attempts[0]["selected_requests"] = selected_requests(first)
    context = {
        "tests/__init__.py": [
            "100644",
            fixtures.projects._git(repository, "rev-parse", "HEAD:tests/__init__.py"),
        ]
    }
    v2 = {
        "test_context_version": 2,
        "test_context_sha256": hashlib.sha256(
            planning_json(context).encode()
        ).hexdigest(),
    }
    old = _registration(file.name, raw, {**row, **v2})
    delivery = initial
    if prior_status == "failed":
        delivery = commit(repository, **{"feature.py": "value = 2\n"})
    replay = review(delivery)
    assert replay["status"] == prior_status
    (run,) = replay["runs"]
    assert run["registered_request"]["plan"] != old["plan"]
    run["registered_request"] = old
    run["result"].update(v2)
    archive = tmp_path / "review-1/selected-public-tests.json"
    archive.parent.mkdir()
    previous = {
        "attempt": 1,
        "request": {"delivery_attempt": 1, "selected_public_plans": [old["plan"]]},
        "selected_public_tests": {
            "candidate": delivery.commit,
            "tree": delivery.tree,
            "status": prior_status,
            "file": archive.name,
            "sha256": write_record(archive, replay),
            "plan_statuses": {old["plan"]: prior_status},
        },
    }
    if prior_status == "unverified":
        # A fresh review with no correction should be able to verify the repair.
        repaired = commit(repository, **{"feature.py": "value = 1\n"})
        attempts.append({"attempt": 2})
        assert review(repaired, [previous])["status"] == "passed"
    else:
        correction = {
            "pytest": ["tests/test_answer.py::test_control"],
            "replaces_unverified": {
                "attempt": 1,
                "request_id": "original",
                "reason": "Replace a skipped test with a control.",
            },
        }
        assert register(2, "control", delivery, correction)["status"] == "passed"
        checked = review(delivery, [previous])
        assert not checked["replacement_requests"][0]["applied"]
        assert checked["status"] == "failed"
    assert file.read_bytes() == raw
