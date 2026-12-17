"""Project an exact stage split entry and run it through independent review."""

from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from multi_agent.core.dispatch import ImplementationChoice
from multi_agent.core.model_policy import FLAGSHIP, legacy_profile, require_flagship
from multi_agent.core.planning import (
    PlanningInput,
    PlanningPhase,
    PlanningRequest,
    PlanningState,
    ProjectedDependency,
    ProjectedDraft,
    planning_json,
)
from multi_agent.core.planning_events import PlanningSplitValidated
from multi_agent.core.planning_execution import prepared_for
from multi_agent.core.project_plan import StageRun
from multi_agent.core.project_roles import (
    split_topology,
    validate_implementation_handoff,
    validate_leaf_executor,
)
from multi_agent.core.task_state import TaskPhase
from multi_agent.core.tasks import TaskCard, reviewed_amendment
from multi_agent.store.project_store import ProjectStore

from .continued_member import (
    add_planner_amendment,
    handoff_evidence,
    launch_policy,
    rejected_leaf_feedback,
    repair_contract,
)
from .continued_member import definition as continued_definition
from .leaf_revision import LeafRevisionRejected, revise_leaf_split
from .planning_evidence import (
    inspect_project_split,
    inspect_projected_draft,
    scratch_dependency,
    split_entry_hash,
)
from .planning_inputs import parse_planning_draft
from .planning_runner import execute_planning_attempt
from .project_integration import view_delegated_integration
from .snapshot import _resolve_commit
from .task_cli import _interruptible, _new_dispatch, _run, view_task
from .task_inputs import freeze_project_rules


def _leaf_view(database: Path, identifier: str) -> dict[str, Any]:
    planning = view_task(database, planning_run_id=identifier)
    task_id = planning["task_run_id"]
    implementation = view_task(database, task_run_id=task_id) if task_id else None
    candidate = implementation["candidate"] if implementation else None
    attempt = implementation["implementation_attempt"] if implementation else None
    verified = bool(
        candidate and implementation and implementation["verification"] == "verified"
    )
    reviews = planning["attempts"]["review"]
    latest = reviews[-1]["runtime"] if reviews else None
    reason = planning["details"]["validation_error"]
    if not reason and latest and planning["phase"] in ("failed", "revision_required"):
        result = latest["result"]
        reason = latest["detail"] or (
            result.get("reason") if isinstance(result, dict) else None
        )
    if not reason and planning["details"]["source_errors"]:
        reason = planning["details"]["source_errors"][0]
    if implementation and not verified and not reason:
        detail = implementation["details"]
        reason = next(iter(detail["source_errors"]), None) or implementation["phase"]
    return {
        "planning_run_id": identifier,
        "task_run_id": task_id,
        "candidate": candidate,
        "implementation_attempt": attempt,
        "candidate_verified": verified,
        "review_ready": planning["phase"] in ("ready", "bound")
        and planning["verification"] == "verified",
        "blocked_reason": reason,
        "planning": planning,
        "implementation": implementation,
    }


def _revision_view(
    store: ProjectStore, stage_id: str, card_id: str, leaf_id: str
) -> dict[str, Any]:
    revision = store.leaf_revision(stage_id, card_id)
    if revision is None:
        proof = store.continued_member(stage_id)
        if proof:
            state = store.load_planning(leaf_id)
            wrapper = json.loads(state.planning_input.requirements.partition("\n")[2])
            feedback = (wrapper.get("repair_contract") or {}).get(
                "previous_leaf_rejection"
            )
            if feedback:
                return {
                    "leaf_revision": {
                        "kind": "archived_contract_clarification",
                        **feedback,
                    }
                }
        return {}
    split = store.load_planning(revision["split_run_id"])
    previous = leaf_id == revision["rejected_planning_run_id"]
    leaf = store.load_planning(leaf_id)
    can_resume = "blocked_reason" not in revision and (
        previous
        and split.phase in (PlanningPhase.PENDING, PlanningPhase.READY)
        or not previous
        and leaf.phase == PlanningPhase.AWAITING_REVIEW
        and not leaf.review_attempts
    )
    return {
        "leaf_revision": {
            **revision,
            "split_phase": split.phase.value,
            "can_resume": can_resume,
        }
    }


def delegated_view(
    store: ProjectStore, database: Path, stage: StageRun
) -> dict[str, Any]:
    parent = view_task(database, planning_run_id=stage.planning_run_id)
    state = store.load_planning(stage.planning_run_id)
    attempt = state.current("draft")
    definitions = (
        next(
            (
                event.cards
                for event in attempt.events
                if isinstance(event, PlanningSplitValidated)
            ),
            (),
        )
        if attempt
        else ()
    )
    continued = store.continued_member(stage.stage_run_id)
    if continued:
        _, _, manifest = inspect_project_split(store, continued["split_run_id"])
        if manifest.sha256 != continued["split_manifest_sha256"]:
            raise ValueError("archived split evidence changed")
        definitions = (continued_definition(continued, stage.execution_baseline),)
    leaf_runs = store.leaf_runs(stage.stage_run_id)
    leaves = {
        card_id: _leaf_view(database, identifier)
        for card_id, identifier in leaf_runs.items()
    }
    scratch = state.planning_input.scratch_workspace_id is not None
    acceptance: dict[str, Any] = {}
    if scratch:
        from .scratch_execution import read_scratch_delivery
        from .scratch_prerequisite import scratch_acceptance_view

        acceptance = scratch_acceptance_view(store, database, stage.stage_run_id)
        for card_id, identifier in leaf_runs.items():
            try:
                leaves[card_id]["scratch_delivery"] = read_scratch_delivery(
                    store, identifier
                )
            except (OSError, ValueError):
                if not acceptance["scratch_acceptance_sha256"]:
                    raise
                # A child consumes the accepted database copy. The original
                # leaf still cannot be re-reviewed or used as fresh evidence.
                leaves[card_id]["scratch_delivery"] = None
                leaves[card_id]["scratch_delivery_unavailable"] = True
    records = []
    for card in definitions:
        leaf = leaves.get(card.id)
        revision = (
            _revision_view(store, stage.stage_run_id, card.id, leaf_runs[card.id])
            if leaf
            else {}
        )
        if (
            revision
            and leaf_runs[card.id]
            != revision["leaf_revision"]["rejected_planning_run_id"]
        ):
            revised = store.load_planning(leaf_runs[card.id]).card
            assert revised is not None
            card = replace(revised, baseline_commit=card.baseline_commit)
        unmet = [
            item
            for item in card.depends_on
            if not continued
            and not (
                leaves.get(item, {}).get("candidate_verified")
                or (leaves.get(item, {}).get("scratch_delivery") or {}).get("verified")
            )
        ]
        records.append(
            {
                "card_id": card.id,
                "definition": card.to_dict(),
                "unmet_dependencies": unmet,
                "prior_planning_run_ids": store.leaf_history(
                    stage.stage_run_id, card.id
                )[:-1],
                **revision,
                **(
                    leaf
                    or {
                        "planning_run_id": None,
                        "task_run_id": None,
                        "candidate": None,
                        "candidate_verified": False,
                        "review_ready": False,
                        **({"scratch_delivery": None} if scratch else {}),
                        "blocked_reason": f"waiting for {', '.join(unmet)}"
                        if unmet
                        else None,
                    }
                ),
            }
        )
    split_verified = bool(
        definitions and (continued or parent["verification"] == "verified")
    )
    can_integrate = bool(
        split_verified and all(item["candidate_verified"] for item in records)
    )
    goal = store.show_plan(stage.plan_id)["goal"]
    integration = (
        view_delegated_integration(
            database,
            Path(goal["git_common_dir"]),
            stage.execution_baseline,
            tuple(
                (item["task_run_id"], item["implementation_attempt"], item["candidate"])
                for item in records
            ),
        )
        if can_integrate
        else None
    )
    return {
        "kind": "project_stage",
        **stage.to_dict(),
        **acceptance,
        "topology": split_topology(state.planning_input.draft_request),
        "goal_id": goal["goal_id"],
        "planning": parent,
        "split_verified": split_verified,
        **(
            {
                "continued_member": {
                    k: continued[k]
                    for k in (
                        "source_planning",
                        "source_stage",
                        "source_card_sha256",
                        "split_run_id",
                        "split_manifest_sha256",
                    )
                }
            }
            if continued
            else {}
        ),
        "leaves": records,
        "can_integrate": can_integrate,
        "integration": integration,
        "candidate": integration["candidate"] if integration else None,
        "candidate_verified": bool(integration and integration["candidate"]),
        "tests_passed": bool(integration and integration["tests_passed"]),
        "review_satisfied": bool(integration and integration["review_satisfied"]),
        "test_attempt": integration["test_attempt"] if integration else None,
        "review_round_id": integration["review_round_id"] if integration else None,
    }


def _dependencies(
    store: ProjectStore, database: Path, stage: StageRun, card: TaskCard
) -> tuple[ProjectedDependency, ...]:
    leaves = store.leaf_runs(stage.stage_run_id)
    ready = []
    for card_id in card.depends_on:
        identifier = leaves.get(card_id)
        if identifier is None:
            raise ValueError(f"leaf {card_id} has no verified candidate")
        result = _leaf_view(database, identifier)
        if not result["candidate_verified"]:
            raise ValueError(f"leaf {card_id} has no verified candidate")
        ready.append(
            ProjectedDependency(
                card_id,
                identifier,
                result["task_run_id"],
                result["implementation_attempt"],
                result["candidate"],
            )
        )
    return tuple(ready)


def _leaf_baseline(
    repo: Path,
    common: Path,
    database: Path,
    stage: StageRun,
    dependencies: tuple[ProjectedDependency, ...],
    revision: str | None,
) -> tuple[str, dict[str, Any] | None]:
    from .project_stage import _contains

    candidates = tuple(dict.fromkeys(item.candidate for item in dependencies))
    choices = (
        (_resolve_commit(repo, revision),)
        if revision is not None
        else candidates or (stage.execution_baseline,)
    )
    for choice in choices:
        if not _contains(repo, choice, stage.execution_baseline):
            continue
        if all(_contains(repo, choice, candidate) for candidate in candidates):
            return choice, None
        integration = view_delegated_integration(
            database,
            common,
            stage.execution_baseline,
            tuple(
                (item.task_run_id, item.implementation_attempt, item.candidate)
                for item in dependencies
            ),
        )
        if (
            integration
            and integration["review_satisfied"]
            and _contains(repo, choice, integration["candidate"])
        ):
            return choice, integration
    raise ValueError(
        "the leaf baseline must contain the stage and all exact upstream candidates"
    )


def _executor(fields: list[str], splitter: PlanningRequest) -> ImplementationChoice:
    choice = _new_dispatch(
        argparse.Namespace(implementation=fields, fallback=None, task_type=None)
    ).requested
    assert choice is not None
    validate_leaf_executor(splitter, choice)
    return choice


def _check_frozen_roles(
    state: PlanningState,
    executor: ImplementationChoice | None,
    reviewer: PlanningRequest | None,
) -> None:
    assert state.projection is not None
    if executor is not None and executor != state.projection.executor:
        raise ValueError("an existing leaf retains its exact executor and baseline")
    if reviewer is not None and reviewer != state.planning_input.review_request:
        raise ValueError("an existing leaf retains its exact card reviewer")


def _claim(
    args: argparse.Namespace,
    store: ProjectStore,
    database: Path,
    stage: StageRun,
    repo: Path,
    common: Path,
    *,
    executor: ImplementationChoice | None,
    reviewer: PlanningRequest | None,
    previous_id: str | None = None,
    revision_split: str | None = None,
    archived_rejection: dict[str, Any] | None = None,
) -> str:
    prior = None
    previous_card = None
    baseline_revision = args.baseline
    if previous_id is not None:
        previous = store.load_planning(previous_id)
        _check_frozen_roles(previous, executor, reviewer)
        prior = previous.projection
        previous_card = previous.card
        assert prior is not None
        executor = prior.executor
        reviewer = previous.planning_input.review_request
    if executor is None:
        if legacy_profile():
            raise ValueError(
                "first claim requires --implementation PROVIDER MODEL EFFORT"
            )
        executor = ImplementationChoice(*FLAGSHIP)
    require_flagship(executor.provider, executor.model, executor.effort)
    if reviewer is not None:
        require_flagship(reviewer.provider, reviewer.model, reviewer.effort)
    split_id = revision_split or (
        prior.split_run_id if prior else stage.planning_run_id
    )
    continued = store.continued_member(stage.stage_run_id)
    if continued:
        if (
            previous_id and not (archived_rejection or revision_split)
        ) or args.card_id != continued["card_id"]:
            raise ValueError(
                "archived correction preserves one originally reviewed leaf"
            )
        split_id = revision_split or continued["split_run_id"]
        if asdict(executor) != continued["executor"]:
            raise ValueError(
                "archived correction requires the original implementation identity"
            )
    attempt, cards, manifest = inspect_project_split(store, split_id)
    selected = next(
        ((index, card) for index, card in enumerate(cards) if card.id == args.card_id),
        None,
    )
    if selected is None:
        if revision_split is not None:
            raise LeafRevisionRejected(
                "the upstream revision omitted the rejected leaf"
            )
        raise ValueError(f"unknown leaf {args.card_id} in {stage.stage_run_id}")
    index, definition = selected
    if revision_split is not None:
        assert prior is not None and previous_card is not None
        baseline_revision = previous_card.baseline_commit
        if (
            definition.write_scope != previous_card.write_scope
            or definition.depends_on != previous_card.depends_on
        ):
            raise LeafRevisionRejected(
                "a revised leaf must retain its frozen write scope and dependencies"
            )
        if replace(definition, baseline_commit=baseline_revision) == previous_card:
            raise LeafRevisionRejected(
                "the upstream revision returned the rejected card unchanged"
            )
    parent = store.load_planning_input(stage.planning_run_id)
    scratch = parent.scratch_workspace_id is not None
    dependencies: tuple[ProjectedDependency, ...]
    if scratch:
        from .stage_scratch import verified_stage_scratch

        verified_stage_scratch(store, stage.stage_run_id)
        leaves = store.leaf_runs(stage.stage_run_id)
        scratch_deps = (
            tuple(
                scratch_dependency(store, leaves.get(card_id), card_id)
                for card_id in definition.depends_on
            )
            or None
        )
        dependencies = ()
        if (
            baseline_revision is not None
            and _resolve_commit(repo, baseline_revision) != stage.execution_baseline
        ):
            raise ValueError("a scratch leaf retains the read-only stage baseline")
    elif continued:
        original = store.load_planning(continued["source_planning"])
        assert original.projection is not None
        dependencies = original.projection.dependencies
        scratch_deps = None
        if (
            baseline_revision is not None
            and _resolve_commit(repo, baseline_revision) != stage.execution_baseline
        ):
            raise ValueError(
                "archived correction retains the rejected cumulative starting point"
            )
        baseline_revision = stage.execution_baseline
    else:
        dependencies = _dependencies(store, database, stage, definition)
        scratch_deps = None
    if (
        revision_split is not None
        and prior is not None
        and (dependencies, scratch_deps)
        != (prior.dependencies, prior.scratch_dependencies)
    ):
        raise ValueError("the rejected leaf's verified upstream candidates changed")
    if (
        prior is not None
        and revision_split is None
        and not archived_rejection
        and (dependencies, scratch_deps)
        == (prior.dependencies, prior.scratch_dependencies)
    ):
        raise ValueError("refreezing requires a changed verified upstream candidate")
    baseline, integration = _leaf_baseline(
        repo,
        common,
        database,
        stage,
        dependencies,
        baseline_revision,
    )
    rules = freeze_project_rules(repo, baseline)
    card = replace(definition, baseline_commit=baseline)
    validate_implementation_handoff(
        parent.draft_request,
        executor,
        reported_planner_model=attempt.runtime.reported_model,
    )
    reviewer = parent.review_request if reviewer is None else reviewer
    projection = ProjectedDraft(
        stage.stage_run_id,
        split_id,
        attempt.number,
        manifest.sha256,
        index,
        split_entry_hash(attempt, index),
        card.task_hash,
        executor,
        dependencies,
        scratch_deps,
    )
    handoff = {
        "selected_leaf": card.id,
        "parent_projection": projection,
        "project_stage": parent.requirements.partition("\n")[2],
        "upstream_integration": (
            {
                key: integration[key]
                for key in (
                    "integration_id",
                    "candidate",
                    "test_attempt",
                    "test_evidence_hash",
                    "review_round_id",
                    "review_snapshot_id",
                )
            }
            if integration is not None
            else None
        ),
    }
    if continued:
        source_card = continued_definition(continued, baseline)
        if revision_split and previous_id:
            archived_rejection = rejected_leaf_feedback(store, previous_id)
        if card != source_card and not (
            revision_split and reviewed_amendment(source_card, card)
        ):
            raise ValueError(
                "archived split does not reproduce the original reviewed member"
            )
        handoff["archived_member"] = handoff_evidence(continued)
        contract = repair_contract(continued, archived_rejection)
        if revision_split:
            add_planner_amendment(contract, card, split_id, manifest.sha256)
        handoff["repair_contract"] = contract
    elif split_id != stage.planning_run_id:
        feedback = json.loads(
            store.load_planning_input(split_id).requirements.partition("\n")[2]
        )["leaf_revision"]
        handoff["previous_review"] = {
            key: feedback[key]
            for key in (
                "rejected_planning_run_id",
                "review_attempt",
                "review_manifest_sha256",
                "review",
            )
        }
    value = PlanningInput(
        "Implement and review only the exact selected leaf card, using the stage below as context.\n"
        + planning_json(handoff),
        rules,
        parent.draft_request,
        reviewer,
        scratch_workspace_id=parent.scratch_workspace_id,
    )
    parse_planning_draft(
        planning_json(card.to_dict()),
        value,
        configured_roles=True,
        verified_dependency_ids=projection.dependency_ids,
    )
    identifier = uuid4().hex
    store.reserve_leaf(
        identifier,
        projection,
        card,
        value,
        datetime.now(UTC).isoformat(),
        replaces_run_id=previous_id,
    )
    return identifier


def launch_leaf(
    args: argparse.Namespace, store: ProjectStore, database: Path
) -> dict[str, Any]:
    from .project_cli import _repository

    stage = store.load_stage(args.stage_run_id)
    if stage.mode != "delegate":
        raise ValueError("leaf operations require a delegated stage")
    goal = store.show_plan(stage.plan_id)["goal"]
    repo, common = _repository(Path(goal["repository"]), database.parent)
    if str(common) != goal["git_common_dir"]:
        raise ValueError("repository Git metadata differs from the confirmed goal")
    identifier = store.leaf_runs(stage.stage_run_id).get(args.card_id)
    contract = getattr(args, "scratch_contract", None)
    if contract is not None and (
        identifier is None
        or stage.scratch_identity is None
        or args.review_only
        or args.refreeze
        or args.revise
        or not store.load_planning(identifier).can_bind
    ):
        raise ValueError(
            "supply a scratch contract on the implementation of an already reviewed scratch leaf"
        )
    revise = getattr(args, "revise", False)
    if args.refreeze and identifier is None:
        raise ValueError("refreezing requires an existing leaf")
    if revise and identifier is None:
        raise ValueError("revising requires an existing rejected leaf")
    requested_executor = (
        _executor(
            args.implementation,
            store.load_planning_input(stage.planning_run_id).draft_request,
        )
        if args.implementation is not None
        else None
    )
    requested_reviewer = (
        PlanningRequest(*args.card_review) if args.card_review is not None else None
    )
    continuing = identifier is not None and not args.refreeze
    if not continuing:
        identifier = _claim(
            args,
            store,
            database,
            stage,
            repo,
            common,
            executor=requested_executor,
            reviewer=requested_reviewer,
            previous_id=identifier,
        )
    assert identifier is not None
    state = store.load_planning(identifier)
    projection = state.projection
    assert projection is not None
    executor = projection.executor
    if continuing:
        _check_frozen_roles(state, requested_executor, requested_reviewer)
        if (
            args.baseline is not None
            and _resolve_commit(repo, args.baseline)
            != state.planning_input.frozen_rules.baseline_commit
        ):
            raise ValueError("an existing leaf retains its exact executor and baseline")
    continued = store.continued_member(stage.stage_run_id)
    amend_archived = False
    if continued and revise:
        history = store.leaf_history(stage.stage_run_id, args.card_id)
        if len(history) == 1:
            feedback = rejected_leaf_feedback(store, identifier)
            identifier = _claim(
                args,
                store,
                database,
                stage,
                repo,
                common,
                executor=executor,
                reviewer=requested_reviewer,
                previous_id=identifier,
                archived_rejection=feedback,
            )
            state = store.load_planning(identifier)
        elif len(history) == 2 and state.phase == PlanningPhase.REVISION_REQUIRED:
            amend_archived = True
        elif not _revision_view(store, stage.stage_run_id, args.card_id, identifier):
            raise ValueError("no source-bound rejected archived leaf to resume")
    revision = store.leaf_revision(stage.stage_run_id, args.card_id)

    def result() -> dict[str, Any]:
        assert identifier is not None
        scratch = {}
        if state.planning_input.scratch_workspace_id is not None:
            from .scratch_execution import read_scratch_delivery

            scratch["scratch_delivery"] = read_scratch_delivery(store, identifier)
        return {
            "kind": "project_leaf",
            "plan_id": stage.plan_id,
            "stage_id": stage.stage_id,
            "stage_run_id": stage.stage_run_id,
            "card_id": args.card_id,
            **_revision_view(store, stage.stage_run_id, args.card_id, identifier),
            **_leaf_view(database, identifier),
            **scratch,
        }

    if (
        revise
        and (not continued or amend_archived)
        and (revision is None or identifier == revision["rejected_planning_run_id"])
    ):
        rejected_id = identifier
        if revision is not None and "blocked_reason" in revision:
            return result()
        split_id, interrupted = asyncio.run(
            _interruptible(
                lambda stop: revise_leaf_split(
                    store, database, stage, repo, args.card_id, rejected_id, stop
                )
            )
        )
        if interrupted or split_id is None:
            return {**result(), **({"interrupted": True} if interrupted else {})}
        try:
            identifier = _claim(
                args,
                store,
                database,
                stage,
                repo,
                common,
                executor=requested_executor,
                reviewer=requested_reviewer,
                previous_id=identifier,
                revision_split=split_id,
            )
        except LeafRevisionRejected as error:
            store.reject_leaf_revision(split_id, str(error))
            return result()
        state = store.load_planning(identifier)
    inspect_projected_draft(store, identifier, state)
    assert state.projection is not None
    parent = store.load_planning(state.projection.split_run_id).current("draft")
    assert parent is not None
    if state.phase != PlanningPhase.BOUND:
        validate_implementation_handoff(
            state.planning_input.draft_request,
            executor,
            reported_planner_model=parent.runtime.reported_model,
        )
    prepared = prepared_for(parent)
    assert prepared is not None
    policy = launch_policy(continued) if continued else prepared.policy
    if stage.scratch_identity is not None:
        from .scratch_contract import scratch_provider_policy

        policy = scratch_provider_policy(store, stage.stage_run_id, policy)

    if state.phase in (
        PlanningPhase.AWAITING_REVIEW,
        PlanningPhase.FAILED,
        PlanningPhase.CANCELLED,
    ):
        first = not state.review_attempts
        if (
            len(state.review_attempts)
            >= policy.for_provider(
                state.planning_input.review_request.provider
            ).max_attempts
        ):
            return result()

        async def review(stop: asyncio.Event) -> None:
            await execute_planning_attempt(
                database,
                identifier,
                "review",
                repository=repo if first else None,
                directory=database.parent / f"leaf-review-{uuid4().hex}"
                if first
                else None,
                policy=policy if first else None,
                stop=stop,
            )

        _, interrupted = asyncio.run(_interruptible(review))
        if interrupted:
            return {**result(), "interrupted": True}
        state = store.load_planning(identifier)
    if args.review_only:
        return result()
    if state.phase == PlanningPhase.BOUND and state.bound_task_run_id:
        # Binding commits separately from the first implementation reservation.
        task = store.load_task(state.bound_task_run_id)
        if task.phase != TaskPhase.READY or task.attempts:
            return result()
    elif state.phase != PlanningPhase.READY:
        return result()
    if state.planning_input.scratch_workspace_id is not None:
        from .scratch_execution import execute_scratch_leaf

        if contract is not None:
            from .scratch_contract import bind_scratch_contract

            bind_scratch_contract(store, identifier, contract)
        execute_scratch_leaf(store, identifier)
        return result()
    _, status = _run(
        argparse.Namespace(
            database=database,
            repository=repo,
            directory=database.parent / f"leaf-work-{identifier}",
            planning_run_id=identifier,
            retry=False,
            implementation_template=args.implementation_template,
            task_type=None,
            fallback=None,
            implementation=(executor.provider, executor.model, executor.effort),
            max_attempts=None,
            timeout=None,
            grace=None,
            codex_bin=policy.for_provider("codex").executable,
            claude_bin=policy.executables().get("claude"),
        )
    )
    return {**result(), "interrupted": True} if status == 130 else result()
