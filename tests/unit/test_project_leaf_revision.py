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


@pytest.mark.parametrize("template", ["v1", "v2"])
def test_bound_revised_leaf_resumes_once_and_rechecks_the_rejection(
    workflow, template, monkeypatch
):
    from dataclasses import replace

    from multi_agent.cli.planning_evidence import bind_planning_task
    from multi_agent.cli.task_context import (
        _check_projected_handoff,
        inspect_task_context,
    )
    from multi_agent.cli.workspaces import executor_lock
    from multi_agent.core.planning import planning_json
    from multi_agent.core.task_execution import prepared_for_task

    path = "frontend/status.js"
    card = {"id": "T-0293", "goal": "Update status", "write_scope": [path]}
    prefix, stage, actor = _start_stage(workflow, [card])
    leaf = (*prefix, "leaf", stage["stage_run_id"], card["id"])
    helpers.configure(actor, decision="needs_revision")
    rejected = helpers.successful(
        *leaf,
        "--implementation",
        "claude-code",
        "claude-sonnet-5-5",
        "high",
        "--review-only",
        code=1,
    )
    card["goal"] = "Render the ready value"
    helpers.configure(
        workflow.base / "bin/codex-workflow-stage-delegate", split_cards=[card]
    )
    helpers.configure(actor, decision="ready")
    revised = helpers.successful(*leaf, "--revise", "--review-only")
    identifier = revised["planning_run_id"]
    # Simulate a stop after binding, before a first implementation is reserved.
    with ProjectStore(workflow.database) as store:
        bind_planning_task(store, identifier, "bound", "before-dispatch")
        assert not store.load_task("bound").attempts
    helpers.configure(
        actor,
        role="implementation",
        mode="bad-result",
        task_hash=revised["planning"]["draft_projection"]["card_hash"],
        writes={path: helpers.FIXED_BYTES.hex()},
    )
    first = helpers.successful(*leaf, "--implementation-template", template, code=1)
    assert first["task_run_id"] == "bound" and first["implementation_attempt"] == 1
    helpers.configure(actor, mode="success")
    retry = helpers.successful(
        *helpers.run_arguments(
            workflow, identifier, actor, retry=True, directory="retry"
        )
    )
    assert retry["task_run_id"] == "bound" and retry["verification"] == "verified"
    assert helpers.successful(*leaf)["candidate"] == retry["candidate"]
    with ProjectStore.open_readonly(workflow.database) as store:
        first_attempt, last = store.load_task("bound").attempts
        for attempt in (first_attempt, last):
            assert attempt.request.prompt_template_version == (
                "implementation-handoff-v2"
                if template == "v2"
                else "implementation-managed-v1"
            )
            prepared = prepared_for_task(attempt)
            assert prepared.policy.timeout == 20
            assert "Clarify the status" in prepared.prompt
            assert card["goal"] in prepared.prompt
            assert rejected["planning_run_id"] in prepared.prompt
        provenance = store.load_task_provenance("bound")
        _check_projected_handoff(store, provenance)
        instruction, _, raw = provenance.planning_input.requirements.partition("\n")
        for field, value in (
            ("review_manifest_sha256", "a" * 64),
            ("rejected_planning_run_id", identifier),
            ("review_attempt", True),
            ("review", {"decision": "ready"}),
            ("unexpected", "extra"),
            (None, None),
        ):
            wrapper = json.loads(raw)
            if field:
                wrapper["previous_review"][field] = value
            else:
                del wrapper["previous_review"]
            changed = replace(
                provenance.planning_input,
                requirements=instruction + "\n" + planning_json(wrapper),
            )
            with pytest.raises(ValueError):
                _check_projected_handoff(
                    store, replace(provenance, planning_input=changed)
                )
        original = store.load_planning(rejected["planning_run_id"])
        origin = store.leaf_revision_origin(
            stage["stage_run_id"], card["id"], rejected["planning_run_id"]
        )
        for wrong_origin in (
            (revised["leaf_revision"]["split_run_id"], origin[1], origin[2]),
            (origin[0], "f" * 40, origin[2]),
            (origin[0], origin[1], rejected["planning_run_id"]),
        ):
            with monkeypatch.context() as patch:
                patch.setattr(
                    store,
                    "leaf_revision_origin",
                    lambda *_, result=wrong_origin: result,
                )
                with pytest.raises(ValueError):
                    _check_projected_handoff(store, provenance)
        receipt = Path(original.current("review").reconciliation.log_path)
        receipt.chmod(0o600)
        receipt.write_bytes(b"changed rejection")
        with pytest.raises(ValueError):
            _check_projected_handoff(store, provenance)
        with executor_lock(workflow.repository) as lease, pytest.raises(ValueError):
            inspect_task_context(store, "bound", last.number, lease)
