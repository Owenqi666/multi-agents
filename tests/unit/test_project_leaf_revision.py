"""A rejected delegated leaf keeps its evidence and has one upstream correction."""

import asyncio
import json
from pathlib import Path

import pytest
import test_task_workflow_cli as helpers
from test_project_delegation_dependencies import _start_stage

from multi_agent.cli import leaf_revision
from multi_agent.core.planning_execution import prepared_for
from multi_agent.store.project_store import ProjectStore

workflow = helpers.workflow


@pytest.mark.parametrize("outcome", ["ready", "reject_again", "changed_scope"])
def test_leaf_revision_is_independently_reviewed_once(workflow, outcome, monkeypatch):
    upstream, selected = "T-0291", "T-0292"
    cards = [
        {
            "id": upstream,
            "goal": "Ready the status",
            "write_scope": ["frontend/status.js"],
        },
        {
            "id": selected,
            "goal": "Read the status in the banner",
            "write_scope": ["frontend/banner.js"],
            "depends_on": [upstream],
        },
    ]
    prefix, stage, reviewer = _start_stage(workflow, cards)
    leaf = (*prefix, "leaf", stage["stage_run_id"])
    choice = ("--implementation", "claude-code", "claude-sonnet-5-5", "high")
    sibling_review = helpers.successful(*leaf, upstream, *choice, "--review-only")
    implementation = helpers.executable(
        workflow,
        "claude",
        "implementation",
        task_hash=sibling_review["planning"]["draft_projection"]["card_hash"],
        writes={"frontend/status.js": helpers.FIRST_BYTES.hex()},
    )
    arguments = helpers.run_arguments(
        workflow, sibling_review["planning_run_id"], implementation
    )
    offset = arguments.index("--implementation")
    del arguments[offset : offset + 4]
    sibling = helpers.successful(*arguments)
    helpers.configure(reviewer, decision="needs_revision")
    refused = helpers.successful(*leaf, selected, *choice, "--review-only", code=1)
    assert (
        refused["planning"]["phase"] == "revision_required"
        and not refused["task_run_id"]
    )
    assert "leaf_revision" not in refused
    cards[1]["goal"] = "Render the verified status in the banner"
    if outcome == "changed_scope":
        cards[1]["write_scope"] = ["frontend/extra.js"]
    helpers.configure(
        workflow.base / "bin/codex-workflow-stage-delegate", split_cards=cards
    )
    if outcome != "reject_again":
        helpers.configure(reviewer, decision="ready")
    call = (*leaf, selected, "--revise", "--review-only")
    if outcome == "ready":
        # Stop after the durable reservation but before the provider is launched.
        with ProjectStore(workflow.database) as store, monkeypatch.context() as patch:

            async def unstarted(database, run_id, stage, **kwargs):
                return store.load_planning(run_id)

            patch.setattr(leaf_revision, "execute_planning_attempt", unstarted)
            assert (
                asyncio.run(
                    leaf_revision.revise_leaf_split(
                        store,
                        workflow.database,
                        store.load_stage(stage["stage_run_id"]),
                        workflow.repository,
                        selected,
                        refused["planning_run_id"],
                        asyncio.Event(),
                    )
                )
                is None
            )
        paused = helpers.successful(*prefix, "show", stage["stage_run_id"])["leaves"][1]
        assert paused["leaf_revision"]["can_resume"]
    first = helpers.successful(*call, code=0 if outcome == "ready" else 1)
    revision = first["leaf_revision"]
    assert revision["rejected_planning_run_id"] == refused["planning_run_id"]
    assert revision["can_resume"] is False and not first["task_run_id"]
    with ProjectStore.open_readonly(workflow.database) as store:
        split = store.load_planning(revision["split_run_id"])
        context = json.loads(split.planning_input.requirements.partition("\n")[2])
        feedback = context["leaf_revision"]
        rejected = store.load_planning(refused["planning_run_id"])
        effective = sibling["candidate"]
        assert context["execution_baseline"] == effective != stage["execution_baseline"]
        assert (
            context["original_stage_execution_baseline"] == stage["execution_baseline"]
        )
        assert split.planning_input.frozen_rules == rejected.planning_input.frozen_rules
        assert all(
            row["baseline_commit"] == effective for row in feedback["original_cards"]
        )
        attempt = split.draft_attempts[0]
        prepared = prepared_for(attempt)
        source = (
            Path(prepared.attempt_context.path) / "source/baseline/frontend/status.js"
        )
        assert source.read_bytes() == helpers.FIRST_BYTES
        assert all(
            row["baseline_commit"] == effective
            for row in attempt.runtime.result["cards"]
        )
        assert feedback["review"]["decision"] == "needs_revision"
        assert (
            feedback["review"]["task_hash"]
            == store.load_planning(refused["planning_run_id"]).card.task_hash
        )
        assert feedback["review"]["blocking_issues"]
        assert len(split.draft_attempts) == 1
        assert rejected.phase == "revision_required"
        if outcome != "changed_scope":
            assert (
                store.load_planning(first["planning_run_id"]).card.baseline_commit
                == effective
            )
    if outcome == "changed_scope":
        assert (
            first["planning_run_id"] == refused["planning_run_id"]
            and "write scope" in revision["blocked_reason"]
        )
    else:
        assert first["planning_run_id"] != refused["planning_run_id"]
        assert first["review_ready"] == (outcome == "ready")
        assert len(first["planning"]["attempts"]["review"]) == 1
    assert helpers.successful(*call, code=0 if outcome == "ready" else 1) == first
    view = helpers.successful(*prefix, "show", stage["stage_run_id"])
    assert view["leaves"][0]["candidate"] == sibling["candidate"]
    assert view["leaves"][1]["leaf_revision"] == revision
    if outcome == "ready":
        assert paused["leaf_revision"]["split_run_id"] == revision["split_run_id"]
        helpers.configure(
            implementation,
            task_hash=first["planning"]["draft_projection"]["card_hash"],
            writes={"frontend/banner.js": "72656164790a"},
        )
        arguments = helpers.run_arguments(
            workflow, first["planning_run_id"], implementation
        )
        arguments[arguments.index("--directory") + 1] = (
            workflow.base / "revised-candidate"
        )
        offset = arguments.index("--implementation")
        del arguments[offset : offset + 4]
        delivered = helpers.successful(*arguments)
        assert delivered["verification"] == "verified" and delivered["candidate"]
        selection = delivered["attempts"][0]["request"]["template_selection"]
        assert (
            selection["source_kind"] == "delegated"
            and selection["planner_model"] == "gpt-6.2-sol"
        )
        assert helpers.successful(*prefix, "show", stage["stage_run_id"])[
            "can_integrate"
        ]
        integration = helpers.successful(*prefix, "integrate", stage["stage_run_id"])
        candidate = integration["candidate"]["commit"]
        assert helpers.git(
            workflow.repository, "show", f"{candidate}:frontend/status.js"
        ) == helpers.FIRST_BYTES.decode().rstrip("\n")
        assert (
            helpers.git(workflow.repository, "show", f"{candidate}:frontend/banner.js")
            == "ready"
        )
