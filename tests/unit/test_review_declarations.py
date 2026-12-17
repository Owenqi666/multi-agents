"""User declarations follow one approved plan through review and rework."""

import json
from copy import deepcopy

import pytest
import test_task_workflow_cli as helpers
from test_integration_cli import create_args
from test_integration_rework_cli import _reviewers, _structural_suite
from test_integration_verification_cli import (
    _arguments,
    _review_arguments,
    _test_arguments,
)

from multi_agent.cli import review_inputs
from multi_agent.cli.review_inputs import decode_review_input, load_review_input
from multi_agent.cli.runner import _review_protocol
from multi_agent.cli.task_review_inputs import inspect_task_review_source
from multi_agent.cli.workspaces import executor_lock
from multi_agent.core.task_execution import task_execution_hash, task_execution_json
from multi_agent.store.project_store import ProjectStore

workflow = helpers.workflow


@pytest.mark.parametrize("integration", [False, True])
def test_bound_declarations_are_reviewed_and_follow_rework(
    workflow, integration, monkeypatch
):
    test_bin = _structural_suite(workflow)
    test_bin.with_suffix(".json").write_text("{}")
    declarations = {
        "dependencies": [
            {
                "task_id": "T-0009",
                "baseline_commit": workflow.baseline,
                "source": "user_declared",
                "detail": "External caller still polls.",
            }
        ],
        "decisions": [
            {
                "question": "Notify the caller?",
                "resolution": "Notify exactly once.\r\n",
                "source": "user_declared",
                "detail": "Preserve Unicode 甲",
            },
            {
                "question": "Which status?",
                "resolution": "ready",
                "source": "user_declared",
                "detail": "Release decision",
            },
        ],
    }
    path = workflow.base / "declarations.json"
    path.write_text(json.dumps(declarations))
    plan = helpers.successful(*helpers.plan_arguments(workflow), "--declarations", path)
    writer = helpers.executable(
        workflow,
        "claude",
        "implementation",
        task_hash=task_execution_hash(plan["card"]),
        writes={
            "frontend/status.js": helpers.FIRST_BYTES.hex(),
            "frontend/other.js": helpers.RETAINED_BYTES.hex(),
        },
    )
    task = helpers.successful(
        *helpers.run_arguments(workflow, plan["planning_run_id"], writer)
    )
    path.write_text("{}")
    helpers.configure(writer, writes={"frontend/status.js": helpers.FIXED_BYTES.hex()})
    run_id = task["task_run_id"]
    if integration:
        parent = helpers.successful(*create_args(workflow, task))
        helpers.successful(*_test_arguments(workflow, parent, test_bin, "checks"))
        reviewers = _reviewers(workflow, parent["candidate"]["commit"])
        outcome = helpers.successful(
            *_review_arguments(workflow, parent, reviewers, "review")
        )
        review = outcome["review"]
        again = outcome["rereview"]["review"]
        assert again["assessment"]["status"] == "ready"
        helpers.successful(
            *_arguments(
                workflow, "accept", outcome["revision"], "--review", again["round_id"]
            )
        )
    else:
        checks = helpers.successful(
            *helpers.suite_arguments(workflow, run_id, 1, test_bin)
        )
        reviewer = helpers.executable(
            workflow, "codex", "review", report=helpers.blocking_report()
        )
        review = helpers.successful(
            *helpers.review_arguments(
                workflow, run_id, 1, checks["test_attempt"], reviewer
            ),
            code=1,
        )
    assert review["assessment"]["status"] == "needs_rework"
    with ProjectStore.open_readonly(workflow.database) as store:
        snapshot = load_review_input(store, review["snapshot_id"])
        raw = snapshot.to_dict()
        expected = [
            dict(
                declarations,
                task_run_id=run_id,
                planning_run_id=plan["planning_run_id"],
                plan_hash=store.load_task_provenance(run_id).plan_hash,
            )
        ]
        assert raw.get("user_declarations") == expected
        for confirmation in (False, True):
            assert (
                "user_declarations"
                in _review_protocol(snapshot, confirmation=confirmation)[1]
            )
        legacy = deepcopy(raw)
        del legacy["user_declarations"]
        old = decode_review_input(legacy, expected_id=task_execution_hash(legacy))
        assert old.to_dict() == legacy
        assert "user_declarations" not in _review_protocol(old)[1]
        assert old.snapshot_id != snapshot.snapshot_id
        with monkeypatch.context() as patch:
            # No declarations may be dropped or shortened to fit the original budget.
            patch.setattr(
                review_inputs,
                "MAX_REVIEW_INPUT_BYTES",
                len(task_execution_json(legacy).encode()),
            )
            assert decode_review_input(legacy) == old
            with pytest.raises(ValueError, match="budget"):
                decode_review_input(raw)
        if not integration:
            with executor_lock(workflow.repository) as lease, pytest.raises(ValueError):
                inspect_task_review_source(store, old, lease)
        for change in (
            lambda entry: entry.update(task_run_id="other"),
            lambda entry: entry["decisions"][0].update(source="planner"),
            lambda entry: entry["dependencies"][0].update(baseline_commit="a" * 40),
            lambda entry: entry["decisions"].append(entry["decisions"][0]),
        ):
            altered = deepcopy(raw)
            change(altered["user_declarations"][0])
            with pytest.raises(ValueError):
                decode_review_input(altered, expected_id=task_execution_hash(altered))
        altered = deepcopy(raw)
        if integration:
            altered["members"][0]["external_dependencies"][0]["detail"] = (
                "Conflicting receipt"
            )
            with pytest.raises(ValueError):
                decode_review_input(altered, expected_id=task_execution_hash(altered))
            altered = deepcopy(raw)
        altered["user_declarations"][0]["decisions"][0]["resolution"] = "Never notify"
        with pytest.raises(ValueError):
            decode_review_input(altered, expected_id=snapshot.snapshot_id)
    if not integration:
        helpers.successful(
            "task",
            "rework",
            review["round_id"],
            "--database",
            workflow.database,
            "--directory",
            workflow.base / "rework",
        )
    reads = [
        row["payload"]
        for row in helpers.records(workflow.base / "review-wire.jsonl")
        if row["kind"] == "review-input"
    ]
    assert len(reads) == (2 if integration else 1)
    assert all(row["user_declarations"] == expected for row in reads)
    writes = [
        row["prompt"]
        for row in helpers.records(workflow.base / "implementation-wire.jsonl")
        if row["kind"] == "implementation"
    ]
    assert len(writes) == 2
    for prompt in writes:
        assert (
            "Notify exactly once." in prompt
            and "External caller still polls." in prompt
        )


def test_review_declarations_require_the_exact_original_plan(tmp_path):
    from dataclasses import replace

    from test_planning_store import ready

    from multi_agent.store.planning_codec import encode_planning_provenance

    with ProjectStore(tmp_path / "reviews.sqlite3") as store:
        value, _, _ = ready(store)
        store.create_planned_task("task", "plan", "bound")
        task = store.load_task_input("task")
        selected = (("task", "plan", task),)
        (record,) = store.review_declarations(selected)
        assert (
            record.dependencies == value.dependencies
            and record.decisions == value.decisions
        )
        with pytest.raises(ValueError):
            store.review_declarations((("task", "other", task),))
        with pytest.raises(ValueError):
            store.review_declarations(
                (("task", "plan", replace(task, requirements="other")),)
            )
        original = store.load_task_provenance("task")
        for forged in (replace(value, decisions=()), replace(value, dependencies=())):
            altered = replace(original, planning_input=forged)
            with store._connection:
                store._connection.execute(
                    "UPDATE task_planning_provenance SET plan_hash = ?, payload = ? WHERE task_run_id = 'task'",
                    (altered.plan_hash, encode_planning_provenance(altered)),
                )
            with pytest.raises(ValueError):
                store.review_declarations(selected)


def test_only_unplanned_tasks_can_have_no_provenance(tmp_path):
    from test_planning_store import ready

    with ProjectStore(tmp_path / "legacy.sqlite3") as store:
        value, card, _ = ready(store)
        store.create_planned_task("bound", "plan", "created")
        task = store.load_task_input("bound")
        store.create_task(
            "direct", card, value.frozen_rules, value.requirements, "created"
        )
        assert store.review_declarations((("direct", None, task),)) is None
        with pytest.raises(ValueError):
            store.review_declarations((("direct", "plan", task),))
        with store._connection:
            store._connection.execute(
                "DELETE FROM task_planning_provenance WHERE task_run_id = 'bound'"
            )
        with pytest.raises(ValueError):
            store.review_declarations((("bound", None, task),))
