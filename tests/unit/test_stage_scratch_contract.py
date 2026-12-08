"""A stage grant and the frozen projection define the write-root for artifact cards."""

import hashlib
import json
from dataclasses import replace
from pathlib import Path

import pytest
import test_project_stage as stages
import test_task_workflow_cli as cli
from jsonschema import Draft202012Validator

from multi_agent.cli.planning_evidence import inspect_projected_draft
from multi_agent.cli.planning_inputs import (
    SCRATCH_REVIEW_VERSION,
    SCRATCH_SPLIT_VERSION,
)
from multi_agent.cli.planning_prompt import planning_output_schema
from multi_agent.cli.task_inputs import parse_task_card
from multi_agent.core.planning import planning_json, planning_value
from multi_agent.core.planning_execution import prepared_for
from multi_agent.store.project_store import ProjectStore

workflow = cli.workflow


def test_scratch_review_only_holds_projected_artifact_contract(workflow):
    workflow.rules["default_implementation"] = {
        "provider": "claude-code",
        "default_model": "claude-sonnet-5-5",
        "default_effort": "high",
    }
    (workflow.repository / ".multi-agent/rules.yaml").write_text(
        json.dumps(workflow.rules)
    )
    cli.git(workflow.repository, "add", ".multi-agent/rules.yaml")
    cli.git(workflow.repository, "commit", "-qm", "Freeze the artifact executor")
    workflow.baseline = cli.git(workflow.repository, "rev-parse", "HEAD").strip()
    stages._direct_inputs(workflow)
    project = stages._planned_project(workflow)
    cases = [
        {
            "id": "T-0221",
            "write_scope_root": "stage_scratch",
            "write_scope": ["evidence/ledger.md"],
            "test_refs": [],
        },
        {
            "id": "T-0222",
            "write_scope_root": "stage_scratch",
            "write_scope": ["audit.txt"],
            "test_refs": [],
            "depends_on": ["T-0221"],
        },
    ]
    bins = [
        arg
        for provider in ("claude", "codex")
        for arg in (
            "--" + provider + "-bin",
            cli.executable(workflow, provider, "stage-delegate", split_cards=cases),
        )
    ]
    prefix = ["--data-dir", workflow.base, "project", "stage"]
    stage = cli.successful(
        *prefix,
        "start",
        project["plan_id"],
        "write",
        "--mode",
        "delegate",
        "--stage-scratch",
        *bins,
        "--timeout",
        "20",
        "--grace",
        "0.2",
    )
    assert stage["split_verified"]
    stage_id = stage["stage_run_id"]
    leaf_args = [
        "--implementation",
        "claude-code",
        "claude-sonnet-5-5",
        "high",
        "--review-only",
    ]
    waiting = cli.module_cli(*prefix, "leaf", stage_id, "T-0222", *leaf_args)
    assert waiting.returncode and "no verified scratch artifacts" in waiting.stderr
    approved = cli.successful(*prefix, "leaf", stage_id, "T-0221", *leaf_args)
    assert (
        approved["review_ready"]
        and approved["task_run_id"] is None
        and approved["scratch_delivery"] is None
    )
    db = workflow.base / "reviews.sqlite3"
    with ProjectStore(db) as store:
        split = store.load_planning(stage["planning_run_id"])
        draft_attempt = split.current("draft")
        assert draft_attempt.request.prompt_template_version == SCRATCH_SPLIT_VERSION
        assert "Audits, reports and gap ledgers" in draft_attempt.request.prompt
        card_id = approved["planning_run_id"]
        leaf = store.load_planning(card_id)
        assert (
            leaf.planning_input.scratch_workspace_id
            == split.planning_input.scratch_workspace_id
            == stage_id
        )
        assert leaf.card.write_scope_root == "stage_scratch"
        inspect_projected_draft(store, card_id, leaf)
        review = leaf.current("review")
        assert (
            review.request.prompt_template_version == SCRATCH_REVIEW_VERSION
            and "repository is read-only" in review.request.prompt
        )
        with pytest.raises(ValueError, match="cannot be bound"):
            store.create_planned_task("forbidden", card_id, "2026-12-01T00:00:00Z")
        with pytest.raises(ValueError, match="host-reserved"):
            store.create_planning(
                "forged", split.planning_input, "2026-12-01T00:00:00Z"
            )
        schema = planning_output_schema(
            "draft", split=True, template_version=SCRATCH_SPLIT_VERSION
        )
        value = leaf.card.to_dict()
        Draft202012Validator(schema).validate({"cards": [value]})
        normal_schema = planning_output_schema("draft", split=True)
        assert not Draft202012Validator(normal_schema).is_valid({"cards": [value]})
        with pytest.raises(ValueError):
            parse_task_card(planning_json(value))
        with pytest.raises(ValueError):
            parse_task_card(
                planning_json(value | {"write_scope": ["../escape"]}), scratch=True
            )
        with pytest.raises(ValueError):
            parse_task_card(
                planning_json(value | {"write_scope": ["any/**"]}), scratch=True
            )
        with pytest.raises(ValueError):
            parse_task_card(planning_json(value | {"write_scope": []}), scratch=True)
        with pytest.raises(ValueError):
            parse_task_card(
                planning_json(value | {"write_scope_root": "repo"}), scratch=True
            )
        regular = replace(leaf.card, write_scope_root=None)
        assert (
            "write_scope_root" not in planning_value(regular)
            and "write_scope_root" not in regular.to_dict()
        )
        ordinary_bytes = planning_json(regular.to_dict()).encode()
        assert regular.task_hash == hashlib.sha256(ordinary_bytes).hexdigest()
        assert "scratch_workspace_id" not in planning_value(
            replace(leaf.planning_input, scratch_workspace_id=None)
        )

    claude = workflow.base / "bin/claude-workflow-stage-delegate"
    sample = "Observed gap from the upstream manifest.\n"
    cli.configure(
        claude,
        role="review",
        report={
            "artifacts": [{"path": "evidence/ledger.md", "content": sample}],
            "run_scripts": [],
        },
    )
    delivery = cli.successful(*prefix, "leaf", stage_id, "T-0221")
    assert delivery["candidate"] is None and delivery["scratch_delivery"]["verified"], (
        delivery["scratch_delivery"]
    )
    cli.configure(claude, role="stage-delegate")
    follower = cli.successful(*prefix, "leaf", stage_id, "T-0222", *leaf_args)
    assert follower["review_ready"] and follower["scratch_delivery"] is None
    with ProjectStore(db) as store:
        state = store.load_planning(follower["planning_run_id"])
        attempt = state.current("review")
        prepared = prepared_for(attempt)
        assert state.projection.scratch_dependencies[0].planning_run_id == card_id
        copy = (
            Path(prepared.attempt_context.path)
            / "scratch-inputs/T-0221/evidence/ledger.md"
        )
        assert copy.read_text() == sample and copy.stat().st_mode & 0o222 == 0
        assert "scratch-inputs/<card-id>" in attempt.request.prompt
        original = Path(delivery["scratch_delivery"]["root"]) / "evidence/ledger.md"
        original.chmod(0o600)
        original.write_text("replaced upstream evidence")
        assert copy.read_text() == sample
        with pytest.raises(ValueError, match="artifacts changed"):
            inspect_projected_draft(store, follower["planning_run_id"], state)


def test_scratch_split_replays_p1_rejection_and_stops_after_one_retry(workflow):
    fixture = (
        Path(__file__).parents[1]
        / "fixtures/benchmark/stage-split-recovery/attempts.json"
    )
    original = json.loads(fixture.read_bytes())["attempts"]["p1-initial"]
    (reason,) = original["host_validation_errors"]
    stages._direct_inputs(workflow)
    project = stages._planned_project(workflow)
    bins = [
        arg
        for provider in ("claude", "codex")
        for arg in (
            "--" + provider + "-bin",
            cli.executable(
                workflow,
                provider,
                "stage-delegate",
                split_cards=original["terminal_result"]["cards"],
            ),
        )
    ]
    prefix = ["--data-dir", workflow.base, "project", "stage"]
    stage = cli.successful(
        *prefix,
        "start",
        project["plan_id"],
        "write",
        "--mode",
        "delegate",
        "--stage-scratch",
        *bins,
        "--timeout",
        "20",
        "--grace",
        "0.2",
        code=1,
    )
    resume = (*prefix, "resume", stage["stage_run_id"])
    exhausted = cli.successful(*resume, code=1)
    assert cli.successful(*resume, code=1) == exhausted
    turns = [
        r["message"]["params"]
        for r in cli.records(workflow.base / "stage-delegate-wire.jsonl")
        if r.get("message", {}).get("method") == "turn/start"
    ]
    assert len(turns) == 2
    assert (
        reason not in turns[0]["input"][0]["text"]
        and reason in turns[1]["input"][0]["text"]
    )
    for turn in turns:
        card = turn["outputSchema"]["properties"]["cards"]
        assert card["minItems"] == 1
        assert "write_scope_root" in card["items"]["required"]
        assert card["items"]["properties"]["write_scope"]["minItems"] == 1
    with ProjectStore.open_readonly(workflow.base / "reviews.sqlite3") as store:
        a, b = store.load_planning(stage["planning_run_id"]).draft_attempts
        assert (
            a.request.prompt_template_version
            == b.request.prompt_template_version
            == SCRATCH_SPLIT_VERSION
        )
        f = Path(prepared_for(b).attempt_context.path) / "revision-feedback.json"
        (detail,) = json.loads(f.read_bytes())["host_rejections"]
        assert detail["attempt"] == 1 and detail["detail"] == reason
