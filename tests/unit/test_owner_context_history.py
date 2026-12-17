"""Attribute older review measurements to the selection that actually ran."""

import hashlib
import json

import pytest
import test_owner_selected_history as plans

from multi_agent.cli.owner_records import write_record
from multi_agent.cli.owner_selected_review import (
    _registration,
    _review_measurements,
    selected_requests,
)

repository = plans.repository
history = plans.history
FILE = "tests/test_value.py"
SELECTION = {"pytest": [FILE + "::test_value"]}
CONTROL = {"pytest": [FILE + "::test_control"]}
EMPTY = hashlib.sha256(b"{}").hexdigest()
SOURCE = """import pytest
from .oracle import expected
from feature import value
def test_value():
    if not value: pytest.skip()
    assert value == expected
def test_control(): assert value >= 0
"""


def test_summary_only_replays_replacement_of_an_old_duplicate(tmp_path):
    def ref(name):
        return {"request_id": name, "plan": name, "observed_status": "unverified"}

    first, duplicate, fresh = ref("a"), ref("b"), ref("c")
    correction = {
        **ref("control"),
        "replaces_unverified": {"attempt": 2, "request_id": "b"},
    }
    attempts = [
        {"attempt": i, "selected_requests": [row]}
        for i, row in enumerate((first, duplicate, correction, fresh), 1)
    ]
    aliases = {"shared": {(1, "a"): first, (2, "b"): duplicate, (4, "c"): fresh}}
    prior = {
        "request": {"delivery_attempt": 4},
        "selected_public_tests": {"plan_statuses": {"shared": "failed"}},
    }
    # Originally a and b were one active selection. Correcting b retired a as well.
    assert _review_measurements(tmp_path, attempts, [prior], aliases) == {
        4: [("c", "failed")]
    }
    earlier = {**prior, "request": {"delivery_attempt": 2}}
    assert _review_measurements(tmp_path, attempts, [earlier, prior], aliases) == {
        2: [("a", "failed")],
        4: [("a", "failed")],
    }


@pytest.mark.parametrize("era", ["selector", "sources", "data"])
@pytest.mark.parametrize("generation", ["original", "reactivated"])
def test_correction_cannot_retire_an_archived_failure(
    repository, history, tmp_path, era, generation
):
    attempts, register, review = history

    def archive(number, name, commit):
        assert register(number, name, commit, SELECTION)["status"] == "unverified"
        path = tmp_path / f"run-{number}/public-tests/{name}.json"
        row = json.loads(path.read_bytes())
        row.pop("test_context_version")
        if era == "data":
            row["test_context_sha256"] = EMPTY
        else:
            row.pop("test_context_sha256")
        path.write_text(json.dumps(row))
        raw = path.read_bytes()
        refs = selected_requests(path.parents[1])
        if era == "selector":
            refs = [_registration(path.name, raw, row, legacy=True)]
        attempts[-1]["selected_requests"] = refs
        # Old reviews computed the data digest even for receipts that lacked it.
        old = _registration(path.name, raw, {**row, "test_context_sha256": EMPTY})
        return path, raw, old

    initial = plans.public.commit(
        repository,
        **{FILE: SOURCE, "tests/__init__.py": "", "tests/oracle.py": "expected = 2\n"},
    )
    path, raw, ref = archive(1, "first", initial)
    if generation == "reactivated":
        assert (
            register(2, "fixed", initial, CONTROL | plans.replace("first"))["status"]
            == "passed"
        )
        next_input = plans.public.commit(
            repository, **{"tests/oracle.py": "expected = 3\n"}
        )
        path, raw, ref = archive(3, "next", next_input)
    number = len(attempts)
    wrong = plans.public.commit(repository, **{"feature.py": "value = 1\n"})
    attempts.append({"attempt": number + 1})
    previous = review(wrong)
    (failed,) = [r for r in previous["runs"] if r["result"]["status"] == "failed"]
    assert failed["owner_attempt"] == number
    info = {"plan_statuses": {ref["plan"]: "failed"}}
    if era == "data":
        # Older summaries have no file. Later ones identify the exact measured request.
        folder = tmp_path / "review-1"
        folder.mkdir()
        filename = "selected-public-tests.json"
        measured = {**failed, "registered_request": ref}
        digest = write_record(folder / filename, {"runs": [measured]})
        info.update(file=filename, sha256=digest)
    prior = {
        "attempt": 1,
        "request": {"delivery_attempt": number + 1},
        "selected_public_tests": info,
    }
    fix = plans.replace(ref["request_id"])
    fix["replaces_unverified"]["attempt"] = number
    assert (
        register(number + 2, "correction", wrong, CONTROL | fix)["status"] == "passed"
    )
    assert review(wrong)["replacement_requests"][-1]["applied"]
    report = review(wrong, [prior])
    assert report["status"] == "failed"
    assert not report["replacement_requests"][-1]["applied"]
    assert path.read_bytes() == raw
    if generation == "reactivated":
        repaired = plans.public.commit(repository, **{"feature.py": "value = 3\n"})
        assert review(repaired, [prior])["status"] == "passed"
