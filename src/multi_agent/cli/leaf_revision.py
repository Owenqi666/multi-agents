"""Request one source-bound splitter correction for an independently rejected leaf."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from multi_agent.core.planning import PlanningPhase, planning_json
from multi_agent.core.planning_execution import prepared_for
from multi_agent.core.project_plan import StageRun
from multi_agent.store.project_store import ProjectStore

from .planning_evidence import (
    inspect_planning_execution,
    inspect_project_split,
    inspect_projected_draft,
)
from .planning_inputs import parse_planning_review, validate_planning_input
from .planning_runner import execute_planning_attempt


class LeafRevisionRejected(ValueError):
    """The replacement split did not produce a usable change to the selected leaf."""


async def revise_leaf_split(
    store: ProjectStore,
    database: Path,
    stage: StageRun,
    repo: Path,
    card_id: str,
    rejected_id: str,
    stop: asyncio.Event,
) -> str | None:
    rejected = store.load_planning(rejected_id)
    card = rejected.card
    review = rejected.current("review")
    if (
        rejected.phase != PlanningPhase.REVISION_REQUIRED
        or card is None
        or review is None
        or not review.usable
        or rejected.bound_task_run_id is not None
    ):
        raise ValueError(
            "only a verified needs_revision review on an unbound leaf can be revised"
        )
    inspect_projected_draft(store, rejected_id, rejected)
    manifest = inspect_planning_execution(store, rejected_id, "review", review.number)
    decision = parse_planning_review(planning_json(review.runtime.result), card)
    if decision != rejected.review_artifact or decision.decision != "needs_revision":
        raise ValueError(
            "the rejected leaf review differs from its verified native evidence"
        )
    from .continued_member import handoff_evidence, launch_policy, repair_contract

    continued = store.continued_member(stage.stage_run_id)
    original, cards, _ = inspect_project_split(
        store, continued["split_run_id"] if continued else stage.planning_run_id
    )
    if continued:
        cards = (card,)
    parent = store.load_planning_input(stage.planning_run_id)
    context = json.loads(parent.requirements.partition("\n")[2])
    frozen = rejected.planning_input.frozen_rules
    context["original_stage_execution_baseline"] = stage.execution_baseline
    context["execution_baseline"] = frozen.baseline_commit
    context["leaf_revision"] = {
        "card_id": card_id,
        "original_cards": [
            replace(entry, baseline_commit=frozen.baseline_commit).to_dict()
            for entry in cards
        ],
        "rejected_card": card.to_dict(),
        "review": decision,
        "rejected_planning_run_id": rejected_id,
        "review_attempt": review.number,
        "review_manifest_sha256": manifest.sha256,
    }
    direction = (
        "Address only the latest independent rejection with a bounded clarification on the original reviewed card. "
        "Use the actual findings, observed behavior and source. All other terms and permissions remain in force."
        if continued
        else "Address the independent review's blocking issues on leaf_revision.card_id only. "
        "Read the current execution_baseline, which includes this leaf's verified prerequisites. "
        "Return all cards at this baseline with the same IDs, write scopes and dependencies. "
        "Other cards are already frozen. Preserve the selected stage's requirements."
    )
    if continued:
        context["archived_member_repair"] = {
            **handoff_evidence(continued),
            **repair_contract(continued),
        }
    value = replace(
        parent,
        frozen_rules=frozen,
        requirements=direction + "\n" + planning_json(context),
    )
    validate_planning_input(value, configured_roles=True)
    split_id = store.reserve_leaf_revision(
        stage, card_id, rejected_id, uuid4().hex, value, datetime.now(UTC).isoformat()
    )
    state = store.load_planning(split_id)
    if state.planning_input != value:
        raise ValueError(
            "the rejected review no longer matches the registered revision"
        )
    # A reserved but unstarted split is recoverable. An actual model attempt
    # consumes this correction even on failure or cancellation.
    if state.phase == PlanningPhase.PENDING and not state.draft_attempts:
        prepared = prepared_for(original)
        assert prepared is not None
        inherited = launch_policy(continued) if continued else prepared.policy
        if stage.scratch_identity is not None:
            from .scratch_contract import scratch_provider_policy

            inherited = scratch_provider_policy(store, stage.stage_run_id, inherited)
        policy = replace(
            inherited,
            providers=tuple(
                replace(item, max_attempts=1) for item in inherited.providers
            ),
        )
        state = await execute_planning_attempt(
            database,
            split_id,
            "draft",
            repository=repo,
            directory=database.parent / f"leaf-revision-{uuid4().hex}",
            policy=policy,
            stop=stop,
        )
    return split_id if state.phase == PlanningPhase.READY else None
