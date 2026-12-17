"""A child carries the accepted package from the exact producing stage."""

import copy
import json
import sqlite3
from contextlib import closing
from types import SimpleNamespace

import pytest

from multi_agent.cli.scratch_prerequisite import (
    _bundles,
    accepted_stage,
    digest,
    scratch_acceptance_view,
)
from multi_agent.core.planning import planning_hash, planning_json

BODY = "a"
NAME = "T-0210/observation.txt"


@pytest.fixture
def package():
    with closing(sqlite3.connect(":memory:")) as db:
        db.row_factory = sqlite3.Row
        db.executescript(
            """
            CREATE TABLE project_stage_runs(
                stage_run_id, plan_id, stage_id, planning_run_id, mode,
                execution_baseline, scratch_identity, dependencies);
            CREATE TABLE scratch_stage_acceptances(stage_run_id, proof, files);
            CREATE TABLE project_stage_leaves(stage_run_id, planning_run_id);
            CREATE TABLE project_leaf_revisions(stage_run_id, split_run_id);
            INSERT INTO project_stage_runs VALUES
                ('parent','plan-a','capture','p1','delegate','abc','[1,2]','[]'),
                ('child','plan-b','consume','p2','direct','abc',NULL,'[]');
            """
        )
        proof = {
            "stage_run_id": "parent",
            "stage_id": "capture",
            "plan_id": "plan-a",
            "baseline": "abc",
            "files": {NAME: {"bytes": 1, "sha256": digest(BODY.encode())}},
            "approval_sha256": "1" * 64,
            "review_input_sha256": "2" * 64,
            "review_path": "/original/review.json",
        }
        yield SimpleNamespace(_connection=db), proof, {NAME: BODY}


def save(store, proof, contents):
    db = store._connection
    db.execute(
        "INSERT INTO scratch_stage_acceptances VALUES ('parent',?,?)",
        (planning_json(proof), planning_json(contents)),
    )
    dep = {
        "stage_run_id": "parent",
        "stage_id": "capture",
        "plan_id": "plan-a",
        "scratch_baseline": "abc",
        "scratch": planning_hash(proof),
    }
    db.execute(
        "UPDATE project_stage_runs SET dependencies=? WHERE stage_run_id='child'",
        (json.dumps([dep]),),
    )


@pytest.mark.parametrize("revised", [False, True])
def test_archive_and_continuation_use_material_accepted_on_parent_plan(
    package, revised
):
    store, proof, contents = package
    if revised:
        del proof["review_input_sha256"], proof["review_path"]
        proof.update(
            card_id="T-0210",
            revision_sha256="3" * 64,
            original_manifest_sha256="4" * 64,
        )
    save(store, proof, contents)
    assert accepted_stage(store, "parent") == proof
    assert _bundles(store, "p2") == {"stage-inputs/parent/" + NAME: BODY}


@pytest.mark.parametrize(
    "change",
    [
        "plan_id",
        "stage_id",
        "stage_run_id",
        "baseline",
        "approval_sha256",
        "review_input_sha256",
        "size_type",
        "renamed",
        "changed",
        "invalid_body",
        "missing_files",
        "not_scratch",
    ],
)
def test_inconsistent_receipt_is_rejected_before_and_after_freeze(
    package, change, tmp_path
):
    store, original, files = package
    proof = copy.deepcopy(original)
    if change == "size_type":
        proof["files"][NAME]["bytes"] = True
    elif change == "renamed":
        files["other"] = files.pop(NAME)
    elif change == "changed":
        files[NAME] = "b"
    elif change == "invalid_body":
        files[NAME] = 1
    elif change == "missing_files":
        del proof["files"]
    elif change == "not_scratch":
        store._connection.execute("UPDATE project_stage_runs SET scratch_identity=NULL")
    else:
        proof[change] = "another"
    # Even a dependency that copied the bad record's hash cannot rehabilitate it.
    save(store, proof, files)
    with pytest.raises(ValueError, match="scratch"):
        accepted_stage(store, "parent")
    with pytest.raises(ValueError, match="scratch"):
        _bundles(store, "p2")
    assert scratch_acceptance_view(store, tmp_path / "db", "parent") == {
        "scratch_acceptance_sha256": None,
        "scratch_acceptance_problem": "invalid_record",
    }


@pytest.mark.parametrize(
    "field", ["stage_id", "plan_id", "scratch_baseline", "scratch"]
)
def test_dependency_cannot_relabel_an_accepted_stage(package, field):
    store, proof, files = package
    save(store, proof, files)
    db = store._connection
    (raw,) = db.execute(
        "SELECT dependencies FROM project_stage_runs WHERE planning_run_id='p2'"
    ).fetchone()
    dep = json.loads(raw)[0]
    dep[field] = "different"
    db.execute(
        "UPDATE project_stage_runs SET dependencies=? WHERE planning_run_id='p2'",
        (planning_json([dep]),),
    )
    assert accepted_stage(store, "parent") == proof
    with pytest.raises(ValueError, match="scratch"):
        _bundles(store, "p2")


@pytest.mark.parametrize("column", ["proof", "files"])
def test_partial_record_appears_as_unverified_without_an_exception(
    package, tmp_path, column
):
    store, proof, files = package
    save(store, proof, files)
    store._connection.execute(f"UPDATE scratch_stage_acceptances SET {column}='{{'")
    view = scratch_acceptance_view(store, tmp_path / "db", "parent")
    assert view["scratch_acceptance_sha256"] is None
    assert view["scratch_acceptance_problem"] == "invalid_record"
    with pytest.raises(ValueError):
        accepted_stage(store, "parent")


def test_missing_historical_table_has_no_acceptance(package):
    store, _, _ = package
    store._connection.execute("DROP TABLE scratch_stage_acceptances")
    assert accepted_stage(store, "parent") is None
    assert _bundles(store, "p2") == {}
