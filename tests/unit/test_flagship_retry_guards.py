"""Reject stale live dispatch before accounting for an attempt on a sealed v1 record."""

import asyncio

import pytest
import test_integration_rework_cli as integrations
import test_task_rework_context as repairs
import test_task_workflow_cli as cli
from test_integration_cli import create_args, show
from test_integration_verification_cli import (
    _arguments,
    _review_arguments,
    _test_arguments,
)

from multi_agent.cli.task_runner import execute_task_attempt
from multi_agent.core.task_execution import task_execution_hash
from multi_agent.store.task_review_store import TaskReviewStore

workflow = cli.workflow
feature = repairs.feature
reviewed_feature = repairs.reviewed_feature
reviewed = repairs.reviewed


def _refuse(monkeypatch, *args):
    with monkeypatch.context() as current:
        current.delenv("MULTI_AGENT_PROFILE", raising=False)
        result = cli.module_cli(*args)
    assert result.returncode == 2, (result.stdout, result.stderr)
    assert "gpt-6.3-astra ultra" in result.stderr


def test_retry_preserves_the_old_planning_budget(workflow, monkeypatch):
    cli.configure(workflow.executables["codex"], mode="model-error")
    plan = cli.successful(*cli.plan_arguments(workflow), code=1)["planning_run_id"]
    original = workflow.capture.read_bytes()
    _refuse(
        monkeypatch, "task", "plan", "--database", workflow.database, "--retry", plan
    )
    assert workflow.capture.read_bytes() == original
    with TaskReviewStore.open_readonly(workflow.database) as store:
        assert len(store.load_planning(plan).review_attempts) == 1


def test_retry_preserves_the_old_implementation_budget(workflow, monkeypatch):
    plan = cli.successful(*cli.plan_arguments(workflow))
    writer = cli.executable(
        workflow,
        "claude",
        "implementation",
        mode="model-error",
        task_hash=task_execution_hash(plan["card"]),
        writes={"frontend/status.js": cli.FIRST_BYTES.hex()},
    )
    args = (workflow, plan["planning_run_id"], writer)
    task = cli.successful(*cli.run_arguments(*args), code=1)["task_run_id"]
    wire = workflow.base / "implementation-wire.jsonl"
    original = wire.read_bytes()
    _refuse(monkeypatch, *cli.run_arguments(*args, directory="retry", retry=True))
    assert wire.read_bytes() == original and not (workflow.base / "retry").exists()
    with TaskReviewStore.open_readonly(workflow.database) as store:
        assert len(store.load_task(task).attempts) == 1


def test_rework_preserves_the_old_member_candidate(reviewed, monkeypatch):
    feature = reviewed.feature
    directory = feature.base / "retry"
    monkeypatch.delenv("MULTI_AGENT_PROFILE", raising=False)
    with pytest.raises(ValueError, match="gpt-6.3-astra ultra"):
        asyncio.run(
            execute_task_attempt(
                feature.database,
                "implementation",
                "plan",
                repository=feature.repo,
                directory=directory,
                rework_from=reviewed.round_id,
            )
        )
    assert not directory.exists()
    with TaskReviewStore.open_readonly(feature.database) as store:
        state = store.load_task("implementation")
        assert state.candidate_ready and len(state.attempts) == 1


def test_rework_preserves_the_old_integration_budget(workflow, monkeypatch):
    tests = integrations._structural_suite(workflow)
    members, _, _ = integrations._parallel_members(workflow)
    parent = cli.successful(*create_args(workflow, *members))
    cli.successful(*_test_arguments(workflow, parent, tests, "initial-test"))
    reviewers = integrations._reviewers(workflow, parent["candidate"]["commit"])
    review = cli.successful(
        *_review_arguments(workflow, parent, reviewers, "initial-review"),
        "--no-auto-rework",
        code=1,
    )["review"]
    monkeypatch.delenv("MULTI_AGENT_PROFILE", raising=False)
    refused = cli.successful(
        *_arguments(workflow, "rework", parent, "--review", review["round_id"]), code=1
    )["rework"]
    assert refused["status"] == "user_decision"
    assert "gpt-6.3-astra ultra" in refused["reason"]
    assert show(workflow, parent).get("rework") is None
