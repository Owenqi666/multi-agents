"""Request one source-bound splitter correction for an independently rejected leaf."""

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from multi_agent.core.planning import (
    PlanningAttempt,
    PlanningInput,
    PlanningPhase,
    ProjectedPlanningProvenance,
    planning_json,
)
from multi_agent.core.planning_execution import prepared_for
from multi_agent.core.project_plan import StageRun
from multi_agent.store.planning_store import PlanningStore
from multi_agent.store.project_store import ProjectStore

from .planning_evidence import (
    inspect_project_split,
    split_entry_hash,
)
from .planning_inputs import validate_planning_input
from .planning_runner import execute_planning_attempt


class LeafRevisionRejected(ValueError):
    """The replacement split did not produce a usable change to the selected leaf."""


def _revision_input(
    store: PlanningStore,
    stage_run_id: str,
    parent_id: str,
    stage_baseline: str,
    card_id: str,
    rejected_id: str,
    *,
    current: bool,
) -> tuple[PlanningAttempt, PlanningInput, dict[str, Any]]:
    """Rebuild the split request from the original stage and the sealed rejection."""
    from .continued_member import (
        handoff_evidence,
        rejected_leaf_feedback,
        repair_contract,
    )

    rejected = store.load_planning(rejected_id)
    card, prior = rejected.card, rejected.projection
    continued = store.continued_member(stage_run_id)
    split_id = continued["split_run_id"] if continued else parent_id
    if (
        rejected.phase != PlanningPhase.REVISION_REQUIRED
        or card is None
        or card.id != card_id
        or prior is None
        or prior.stage_run_id != stage_run_id
        or prior.split_run_id != split_id
    ):
        raise ValueError("the registered rejection is not from this stage and leaf")
    feedback = rejected_leaf_feedback(store, rejected_id, validate_current=current)
    original, cards, manifest = inspect_project_split(store, split_id)
    index = prior.entry_index
    frozen = rejected.planning_input.frozen_rules
    if (
        prior.split_attempt != original.number
        or prior.split_manifest_sha256 != manifest.sha256
        or not 0 <= index < len(cards)
        or prior.entry_hash != split_entry_hash(original, index)
        or prior.card_hash != card.task_hash
        or replace(cards[index], baseline_commit=frozen.baseline_commit) != card
    ):
        raise ValueError("rejected leaf differs from its original verified split")
    if continued:
        cards = (card,)
    parent = store.load_planning_input(parent_id)
    context = json.loads(parent.requirements.partition("\n")[2])
    context["original_stage_execution_baseline"] = stage_baseline
    context["execution_baseline"] = frozen.baseline_commit
    context["leaf_revision"] = {
        "card_id": card_id,
        "original_cards": [
            replace(entry, baseline_commit=frozen.baseline_commit).to_dict()
            for entry in cards
        ],
        "rejected_card": card.to_dict(),
        **feedback,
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
    return original, value, feedback


def verified_leaf_revision(
    store: PlanningStore,
    provenance: ProjectedPlanningProvenance,
    revision: dict[str, str],
) -> tuple[PlanningInput, dict[str, Any]]:
    """Verify the historical source independently of the current projected draft."""
    projection, card = provenance.projection, provenance.card
    rejected_id = revision["rejected_planning_run_id"]
    if (
        "blocked_reason" in revision
        or revision["split_run_id"] != projection.split_run_id
    ):
        raise ValueError("the revised leaf has no authorized replacement split")
    parent_id, baseline, first_id = store.leaf_revision_origin(
        projection.stage_run_id, card.id, rejected_id
    )
    _, expected, feedback = _revision_input(
        store,
        projection.stage_run_id,
        parent_id,
        baseline,
        card.id,
        rejected_id,
        current=False,
    )
    rejected = store.load_planning(rejected_id)
    first = store.load_planning(first_id)
    prior, replacement = rejected.projection, first.projection
    assert prior is not None and rejected.card is not None
    if (
        planning_json(store.load_planning_input(projection.split_run_id))
        != planning_json(expected)
        or replacement is None
        or first.card is None
        or replacement.stage_run_id != projection.stage_run_id
        or replacement.split_run_id != projection.split_run_id
        or first.card == rejected.card
        or first.card.write_scope != rejected.card.write_scope
        or first.card.depends_on != rejected.card.depends_on
        or first.card.baseline_commit != rejected.card.baseline_commit
        or first.planning_input.frozen_rules != expected.frozen_rules
        or replacement.dependencies != prior.dependencies
        or replacement.scratch_dependencies != prior.scratch_dependencies
        or replace(card, baseline_commit=first.card.baseline_commit) != first.card
        or prior.executor != replacement.executor
        or prior.executor != projection.executor
        or rejected.planning_input.review_request != first.planning_input.review_request
        or rejected.planning_input.review_request
        != provenance.planning_input.review_request
    ):
        raise ValueError(
            "revised leaf differs from its original rejection or frozen split"
        )
    return store.load_planning_input(parent_id), feedback


async def revise_leaf_split(
    store: ProjectStore,
    database: Path,
    stage: StageRun,
    repo: Path,
    card_id: str,
    rejected_id: str,
    stop: asyncio.Event,
) -> str | None:
    from .continued_member import launch_policy

    continued = store.continued_member(stage.stage_run_id)
    original, value, _ = _revision_input(
        store,
        stage.stage_run_id,
        stage.planning_run_id,
        stage.execution_baseline,
        card_id,
        rejected_id,
        current=True,
    )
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
