"""Verify the archived owner and project its original reviewed card into a continuation."""

from __future__ import annotations

import json
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any

from multi_agent.core.integration import IntegrationCandidate
from multi_agent.core.planning import (
    PlanningInput,
    ProjectedPlanningProvenance,
    planning_hash,
)
from multi_agent.core.planning_execution import (
    PlanningExecutionPolicy,
    PlanningProviderPolicy,
)
from multi_agent.core.review_input import (
    IntegrationReviewInput,
    behavior_components,
    measured_repair_checks,
)
from multi_agent.core.tasks import TaskCard, reviewed_amendment
from multi_agent.store.integration_store import IntegrationStore
from multi_agent.store.planning_store import PlanningStore
from multi_agent.store.project_store import ProjectStore

from .acceptance_evidence import current_command_witnesses
from .behavior_evidence import read_behavior_evidence
from .integration_cli import _view
from .integration_verification import verification_view
from .planning_evidence import inspect_project_split, inspect_projected_draft
from .review_inputs import load_review_input
from .task_cli import view_task


def source_request(path: Path) -> dict[str, str]:
    request = json.loads(path.read_bytes())
    fields = {
        "source_database",
        "integration_id",
        "round_id",
        "task_run_id",
        "behavior_evidence",
    }
    if (
        not isinstance(request, dict)
        or set(request) != fields
        or not all(isinstance(value, str) and value for value in request.values())
    ):
        raise ValueError(
            "expected the archived database, rejected integration/round, member and public observation"
        )
    return request


def freeze_member(
    store: ProjectStore,
    database: Path,
    plan_id: str,
    stage_id: str,
    baseline: str,
    parent: PlanningInput,
    policy: PlanningExecutionPolicy,
    request: dict[str, str],
) -> dict[str, Any]:
    source_db = Path(request["source_database"]).resolve(strict=True)
    if source_db == database.resolve(strict=True) or parent.scratch_workspace_id:
        raise ValueError("expected an independently continued repository code stage")
    iid = request["integration_id"]
    with (
        IntegrationStore.open_readonly(source_db) as old,
        IntegrationStore.open_readonly(database) as copy,
    ):
        record = old.load_integration(iid)
        if record != copy.load_integration(iid) or not isinstance(
            record.result, IntegrationCandidate
        ):
            raise ValueError(
                "continued database does not contain this archived integration"
            )
        if record.result.commit != baseline:
            raise ValueError(
                "continued member requires the exact rejected cumulative SHA"
            )
        actual = _view(record, "show")
        verified = verification_view(
            old, record, target_current=actual["target_is_current"]
        )
        review = verified["reviews"][-1]
        if not (
            actual["verification"]
            == verified["test_evidence_verification"]
            == review["verification"]
            == "verified"
            and not verified["acceptance"]
            and review["round_id"] == request["round_id"]
            and review["assessment"]["status"] == "needs_rework"
        ):
            raise ValueError(
                "archived integration lacks the specified current verified rejection"
            )
        member = next(
            (m for m in record.members if m.task_run_id == request["task_run_id"]), None
        )
        if member is None:
            raise ValueError("source task is not a member of the rejected integration")
        previous = verified.get("rework") or {}
        if (
            previous.get("child_id") != iid
            or previous.get("result", {}).get("status") != "succeeded"
            or previous["request"]["member"]["task_run_id"] != member.task_run_id
        ):
            raise ValueError("archived task is not the actual previous rework member")
        rejected = load_review_input(old, review["snapshot_id"])
    with ProjectStore.open_readonly(source_db) as old_project:
        original = old_project.load_planning(member.planning_run_id)
        projection, card = original.projection, original.card
        if not (
            projection
            and card
            and previous["request"]["requested_actor"]["decision"]["choice"]
            == asdict(projection.executor)
            and original.bound_task_run_id == member.task_run_id
            and card == member.task_input.card
            and card.write_scope_root != "stage_scratch"
            and original.review_artifact
            and original.review_artifact.decision == "ready"
        ):
            raise ValueError(
                "source member lacks its original independently reviewed card"
            )
        source_stage = old_project.load_stage(projection.stage_run_id)
        copied = store.load_planning(member.planning_run_id)
        if (
            source_stage.stage_id != stage_id
            or source_stage != store.load_stage(source_stage.stage_run_id)
            or copied != original
            or original.planning_input.draft_request != parent.draft_request
            or original.planning_input.review_request != parent.review_request
        ):
            raise ValueError(
                "copied source stage, original role identities or frozen card changed"
            )
        plan = store.show_plan(plan_id)
        target_goal = plan["goal"]
        while plan["plan_id"] != source_stage.plan_id and plan.get("source_plan_id"):
            plan = store.show_plan(plan["source_plan_id"])
        original_plan = old_project.show_plan(source_stage.plan_id)
        if (
            plan != original_plan
            or original_plan["goal"]["git_common_dir"] == target_goal["git_common_dir"]
            or any(
                original_plan["goal"][k] != target_goal[k]
                for k in ("baseline_commit", "original_goal", "confirmed_goal")
            )
        ):
            raise ValueError(
                "archived member is outside the continued project goal and plan lineage"
            )
        inspect_projected_draft(old_project, member.planning_run_id, original)
        attempt, _, manifest = inspect_project_split(store, projection.split_run_id)
        if (
            manifest.sha256 != projection.split_manifest_sha256
            or attempt.number != projection.split_attempt
            or view_task(source_db, planning_run_id=member.planning_run_id)[
                "verification"
            ]
            != "verified"
        ):
            raise ValueError(
                "archived split or independent card review no longer verifies"
            )
    evidence = read_behavior_evidence(Path(request["behavior_evidence"]), baseline)
    if not isinstance(
        rejected, IntegrationReviewInput
    ) or not current_command_witnesses(evidence, rejected):
        raise ValueError("behavior observations differ from the current test commands")
    checks = measured_repair_checks(
        evidence, (f["finding"] for f in verified["blocking_findings"])
    )
    if not checks:
        raise ValueError(
            "continued member needs a finding-bound measured public counterexample and passing controls"
        )
    return {
        "source": request,
        "source_plan_id": source_stage.plan_id,
        "source_stage": source_stage.stage_run_id,
        "source_planning": member.planning_run_id,
        "split_run_id": projection.split_run_id,
        "split_manifest_sha256": manifest.sha256,
        "source_card_sha256": card.task_hash,
        "card_id": card.id,
        "executor": asdict(projection.executor),
        "baseline": baseline,
        "reviewed_card": card.to_dict(),
        "policy": asdict(policy),
        "review_findings": verified["blocking_findings"],
        "test_evidence_hash": verified["test"]["evidence_hash"],
        "behavior_evidence": evidence,
        "repair_checks": checks,
        "behavior_sha256": planning_hash(evidence),
    }


def definition(proof: dict[str, Any], baseline: str) -> TaskCard:
    card = TaskCard.from_dict(proof["reviewed_card"])
    if card.task_hash != proof["source_card_sha256"] or baseline != proof["baseline"]:
        raise ValueError("archived card contract or rejected baseline changed")
    return replace(card, baseline_commit=baseline)


def launch_policy(proof: dict[str, Any]) -> PlanningExecutionPolicy:
    policy = proof["policy"]
    return PlanningExecutionPolicy(
        tuple(
            PlanningProviderPolicy(
                **{**p, "executable_identity": tuple(p["executable_identity"])}
            )
            for p in policy["providers"]
        ),
        policy["timeout"],
        policy["grace"],
    )


def handoff_evidence(continued: dict[str, Any]) -> dict[str, Any]:
    return {
        "authority": "The exact selected card is the original reviewed contract. These observations target its repair.",
        "source_planning": continued["source_planning"],
        "original_card_sha256": continued["source_card_sha256"],
        "source_review": continued["source"]["round_id"],
        "source_test": continued["test_evidence_hash"],
        "review_findings": continued["review_findings"],
        "observed_behavior": continued.get(
            "repair_checks", continued["behavior_evidence"]["checks"]
        ),
    }


def repair_contract(
    proof: dict[str, Any], previous_review: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Host clarification for a new reviewed projection; never modify the archived card."""
    red = proof["behavior_evidence"]
    context = {
        "original_reviewed_card_baseline": proof["reviewed_card"]["baseline_commit"],
        "current_rejected_candidate": proof["baseline"],
        "archived_card_sha256": proof["source_card_sha256"],
        "source_review_round": proof["source"]["round_id"],
        "source_finding_evidence": proof["review_findings"],
        "observed_counterexamples": [
            row
            for row in proof.get("repair_checks", red["checks"])
            if not isinstance(row, dict)
            or (row.get("kind") != "unverified" and row.get("passed") is not True)
        ],
        "observed_behavior_sha256": proof["behavior_sha256"],
        "repair_obligation": (
            "Review the unchanged card together with this host-bound rework addendum. "
            "The original reviewed card, its public goal, interfaces and write scope remain authoritative. "
            "The implementation starts at current_rejected_candidate. References to retaining original source "
            "are relative to original_reviewed_card_baseline. Within the original write scope, a defective change "
            "introduced by the previous implementation may be corrected. Use both revisions to verify attribution. "
            "Meet the original acceptance conditions and correct the evidenced findings and observed counterexamples "
            "consistent with them. The host will retest actual behavior and obtain independent review. "
            "Assess this obligation and the current source; identify any remaining ambiguity, conflict with the original "
            "contract or out-of-scope change. Historical findings alone do not prove a proposed implementation."
        ),
    }
    if previous_review:
        context["previous_leaf_rejection"] = previous_review
    return context


def rejected_leaf_feedback(
    store: PlanningStore, run_id: str, *, validate_current: bool = True
) -> dict[str, Any]:
    from multi_agent.core.planning import PlanningPhase, planning_json

    from .planning_evidence import inspect_planning_execution
    from .planning_inputs import parse_planning_review

    state = store.load_planning(run_id)
    review = state.current("review")
    if (
        state.phase != PlanningPhase.REVISION_REQUIRED
        or state.bound_task_run_id is not None
        or not state.card
        or not review
        or not review.usable
        or not review.stopped
    ):
        raise ValueError(
            "only a terminal independently rejected, unbound archived member can be resubmitted"
        )
    if validate_current:
        inspect_projected_draft(store, run_id, state)
    manifest = inspect_planning_execution(store, run_id, "review", review.number)
    decision = parse_planning_review(planning_json(review.runtime.result), state.card)
    if decision != state.review_artifact or decision.decision != "needs_revision":
        raise ValueError(
            "original leaf rejection does not match the sealed independent review"
        )
    return {
        "rejected_planning_run_id": run_id,
        "review_attempt": review.number,
        "review_manifest_sha256": manifest.sha256,
        "review": asdict(decision),
    }


def verified_repair_contract(
    store: PlanningStore, provenance: ProjectedPlanningProvenance, proof: dict[str, Any]
) -> dict[str, Any] | None:
    saved = json.loads(provenance.planning_input.requirements.partition("\n")[2])
    contract = saved.get("repair_contract")
    if contract is None:
        return None
    previous = contract.get("previous_leaf_rejection")
    if previous:
        run_id = previous["rejected_planning_run_id"]
        previous_state = store.load_planning(run_id)
        same_projection = (
            previous_state.projection == provenance.projection
            and previous_state.card == provenance.card
        )
        bounded = bool(
            previous_state.card
            and previous_state.projection
            and previous_state.projection.stage_run_id
            == provenance.projection.stage_run_id
            and previous_state.projection.split_run_id == proof["split_run_id"]
            and provenance.projection.split_run_id != proof["split_run_id"]
            and reviewed_amendment(previous_state.card, provenance.card)
        )
        if not (same_projection or bounded):
            raise ValueError("repair instructions reference a different rejected leaf")
        previous = rejected_leaf_feedback(store, run_id, validate_current=False)
    result = repair_contract(proof, previous)
    if contract.get("observed_counterexamples") != result["observed_counterexamples"]:
        packet = proof["behavior_evidence"]
        if not any(
            "repair_obligations" in part for part in behavior_components(packet)
        ):
            # An older signed projection included unreached rows alongside measured failures.
            legacy_rows = [
                row
                for row in packet["checks"]
                if not isinstance(row, dict) or row.get("passed") is not True
            ]
            if contract.get("observed_counterexamples") == legacy_rows:
                result["observed_counterexamples"] = legacy_rows
    if previous and provenance.projection.split_run_id != proof["split_run_id"]:
        record = store.leaf_revision(
            provenance.projection.stage_run_id, provenance.card.id
        )
        if (
            not record
            or record["rejected_planning_run_id"] != run_id
            or record["split_run_id"] != provenance.projection.split_run_id
        ):
            raise ValueError("amendment does not match its registered source rejection")
        _, cards, manifest = inspect_project_split(store, record["split_run_id"])
        if (
            cards != (provenance.card,)
            or manifest.sha256 != provenance.projection.split_manifest_sha256
        ):
            raise ValueError(
                "the archived amendment differs from its native split evidence"
            )
        add_planner_amendment(
            result, provenance.card, record["split_run_id"], manifest.sha256
        )
    return result


def add_planner_amendment(
    contract: dict[str, Any], card: TaskCard, split_id: str, manifest: str
) -> None:
    contract["planner_amendment"] = {
        "split_run_id": split_id,
        "split_manifest_sha256": manifest,
        "clarification": card.interface_contracts[-1].definition,
        "acceptance_check": card.acceptance_criteria[-1],
        "authority": "The original splitter proposes this narrowly qualified exception after the latest independent rejection. Review the exception on its merits under the unchanged goal, tests and write scope; all other original terms still apply.",
    }
