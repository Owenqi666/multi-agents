"""A scratch continuation can use relocated wrappers without changing prior reviews."""

import json
import shutil
import sqlite3

import pytest
import test_project_stage as stages
import test_task_workflow_cli as cli

from multi_agent.cli.scratch_contract import bind_fork_providers
from multi_agent.cli.stage_scratch import allocate_stage_scratch
from multi_agent.core.planning_execution import prepared_for
from multi_agent.store.project_store import ProjectStore

workflow = cli.workflow


def test_fork_revises_and_reviews_through_new_frozen_programs(workflow):
    workflow.rules["default_implementation"] = {
        "provider": "claude-code",
        "default_model": "claude-sonnet-5-5",
        "default_effort": "high",
    }
    (workflow.repository / ".multi-agent/rules.yaml").write_text(
        json.dumps(workflow.rules)
    )
    cli.git(workflow.repository, "commit", "-qam", "Freeze scratch executor")
    workflow.baseline = cli.git(workflow.repository, "rev-parse", "HEAD")
    stages._direct_inputs(workflow)
    plan = stages._planned_project(workflow)
    first = {
        "id": "T-0221",
        "goal": "Record baseline status",
        "write_scope_root": "stage_scratch",
        "write_scope": ["audit.md"],
        "test_refs": [],
    }
    programs = {
        p: cli.executable(
            workflow,
            p,
            "stage-delegate",
            split_cards=[first],
            decision="needs_revision",
        )
        for p in ("codex", "claude")
    }
    origin = ("--data-dir", workflow.base, "project", "stage")
    stage = cli.successful(
        *origin,
        "start",
        plan["plan_id"],
        "write",
        "--mode",
        "delegate",
        "--stage-scratch",
        "--codex-bin",
        programs["codex"],
        "--claude-bin",
        programs["claude"],
    )
    sid = stage["stage_run_id"]
    refused = cli.successful(
        *origin,
        "leaf",
        sid,
        first["id"],
        "--implementation",
        "claude-code",
        "claude-sonnet-5-5",
        "high",
        "--review-only",
        code=1,
    )
    assert refused["planning"]["phase"] == "revision_required"
    old = workflow.base / "reviews.sqlite3"
    child = workflow.base / "continuation"
    child.mkdir()
    new = child / old.name
    with (
        sqlite3.connect(old.as_uri() + "?mode=ro", uri=True) as before,
        sqlite3.connect(new) as after,
    ):
        before.backup(after)
    _, identity = allocate_stage_scratch(
        new, sid, workflow.repository, workflow.repository / ".git"
    )
    replacement = {}
    corrected = first | {"goal": "Record the exact exit status and output"}
    for provider, program in programs.items():
        dest = child / provider
        shutil.copy2(program, dest)
        shutil.copy2(program.with_suffix(".json"), dest.with_suffix(".json"))
        cli.configure(
            dest,
            split_cards=[corrected],
            decision="ready",
            capture=str(child / "new-wire.jsonl"),
        )
        replacement[provider] = str(dest)
    with ProjectStore(new) as store:
        with store._connection:
            store._connection.execute(
                "UPDATE project_stage_runs SET scratch_identity=? WHERE stage_run_id=?",
                (json.dumps(identity), sid),
            )
        with pytest.raises(ValueError, match="separate copy"):
            bind_fork_providers(store, sid, new, replacement)
        bind_fork_providers(store, sid, old, replacement)
    result = cli.successful(
        "--data-dir",
        child,
        "project",
        "stage",
        "leaf",
        sid,
        first["id"],
        "--revise",
        "--review-only",
    )
    assert result["review_ready"] and result["task_run_id"] is None
    with ProjectStore.open_readonly(new) as store:
        revision = result["leaf_revision"]["split_run_id"]
        for run, kind, provider in (
            (revision, "draft", "codex"),
            (result["planning_run_id"], "review", "claude"),
        ):
            attempt = store.load_planning(run).current(kind)
            assert (
                prepared_for(attempt).policy.for_provider(provider).executable
                == replacement[provider]
            )
    with ProjectStore.open_readonly(old) as store:
        original = store.load_planning(refused["planning_run_id"])
        assert original.phase == "revision_required"
        assert prepared_for(original.current("review")).policy.for_provider(
            "claude"
        ).executable == str(programs["claude"])
        assert store.leaf_revision(sid, first["id"]) is None
