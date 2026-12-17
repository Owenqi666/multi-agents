"""Start one direct stage and read its existing formal task evidence."""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from multi_agent.core.dispatch import ImplementationChoice
from multi_agent.core.handoff_routing import TEMPLATE_CHOICES, normalize_template
from multi_agent.core.integration import IntegrationCandidate
from multi_agent.core.model_policy import (
    FLAGSHIP,
    model_timeout,
    planning_providers,
    require_flagship,
)
from multi_agent.core.planning import PlanningInput, PlanningPhase, PlanningRequest
from multi_agent.core.planning_execution import (
    PlanningExecutionPolicy,
    prepared_attempts,
)
from multi_agent.core.project_plan import (
    ProjectPlan,
    StageDependency,
    StageIntegrationProof,
    StagePlan,
    StageRun,
)
from multi_agent.core.project_roles import (
    resolve_implementation_handoff,
    split_topology,
    stage_roles,
)
from multi_agent.store.integration_store import IntegrationStore
from multi_agent.store.project_store import ProjectStore

from .integration_cli import inspect_integration_candidate
from .integration_git import _verify_refs, read_ref
from .integration_verification import stage_review_satisfied, verification_view
from .planning_context import capture_planning_policy
from .planning_evidence import frozen_implementation_planner
from .planning_inputs import validate_planning_input
from .planning_runner import execute_planning_attempt
from .snapshot import _git, _resolve_commit
from .stage_scratch import allocate_stage_scratch, verified_stage_scratch
from .task_cli import _PLAN_INPUTS, _interruptible, _plan, _program, _run, view_task
from .task_inputs import RULES_PATH, freeze_project_rules
from .workspaces import existing_executor_lease


def add_stage_parser(
    actions: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    stage = actions.add_parser(
        "stage", help="claim or read stages of a saved project plan"
    )
    operations = stage.add_subparsers(dest="stage_action", required=True)
    inherit = operations.add_parser(
        "inherit-acceptance",
        help="verify and carry an accepted stage into an independent continuation",
    )
    inherit.add_argument("plan_id")
    inherit.add_argument("stage_id")
    inherit.add_argument("--source-database", type=Path, required=True)
    start = operations.add_parser("start", help="plan a direct or delegated stage")
    start.add_argument("plan_id")
    start.add_argument("stage_id")
    start.add_argument("--mode", choices=("direct", "delegate"), default="direct")
    start.add_argument(
        "--stage-scratch",
        action="store_true",
        help="keep the repository read-only and give delegated cards a stage-owned scratch directory",
    )
    start.add_argument(
        "--implementation-template",
        choices=TEMPLATE_CHOICES,
        help="freeze the first implementation template for a direct stage",
    )
    start.add_argument(
        "--baseline", help="choose a commit containing all verified prerequisites"
    )
    start.add_argument(
        "--topology",
        choices=("three-tier", "two-tier"),
        help="delegation topology (default: two-tier)",
    )
    leads = start.add_mutually_exclusive_group()
    leads.add_argument("--sol", nargs=2, metavar=("MODEL", "EFFORT"))
    leads.add_argument(
        "--splitter",
        nargs=3,
        metavar=("PROVIDER", "MODEL", "EFFORT"),
        help="select the model that splits a delegated stage",
    )
    start.add_argument(
        "--card-review",
        nargs=3,
        metavar=("PROVIDER", "MODEL", "EFFORT"),
    )
    start.add_argument(
        "--continue-member",
        type=Path,
        help="project the original reviewed member of an archived rejected integration",
    )
    start.add_argument("--codex-bin")
    start.add_argument("--claude-bin")
    start.add_argument("--timeout", type=float, default=model_timeout(300))
    start.add_argument("--grace", type=float, default=2)
    resume = operations.add_parser("resume", help="explicitly continue a claimed stage")
    resume.add_argument("stage_run_id")
    resume.add_argument(
        "--prepare",
        action="store_true",
        help="capture execution policy if the first attempt was never prepared",
    )
    resume.add_argument("--codex-bin")
    resume.add_argument("--claude-bin")
    resume.add_argument("--timeout", type=float)
    resume.add_argument("--grace", type=float)
    leaf = operations.add_parser("leaf", help="review or implement one delegated card")
    leaf.add_argument("stage_run_id")
    leaf.add_argument("card_id")
    leaf.add_argument(
        "--implementation", nargs=3, metavar=("PROVIDER", "MODEL", "EFFORT")
    )
    leaf.add_argument(
        "--card-review",
        nargs=3,
        metavar=("PROVIDER", "MODEL", "EFFORT"),
        help="choose this leaf's reviewer on first claim; defaults to the stage reviewer",
    )
    leaf.add_argument("--baseline")
    leaf.add_argument(
        "--scratch-contract",
        type=Path,
        help="freeze an operator-owned interpreter and output contract for an approved scratch leaf",
    )
    launch = leaf.add_mutually_exclusive_group()
    launch.add_argument("--review-only", action="store_true")
    launch.add_argument("--implementation-template", choices=TEMPLATE_CHOICES)
    correction = leaf.add_mutually_exclusive_group()
    correction.add_argument(
        "--revise",
        action="store_true",
        help="send one rejected leaf to its original splitter for revision and independent review",
    )
    correction.add_argument(
        "--refreeze",
        action="store_true",
        help="review a previously unbound leaf against changed upstream candidates",
    )
    correction.add_argument("--revise-delivery", type=Path, metavar="FEEDBACK")
    leaf.add_argument("--revision-directory", type=Path)
    leaf.add_argument("--revision-provider-bin", type=Path)
    leaf.add_argument(
        "--parent-revision",
        type=Path,
        help="use this sealed delivery revision as the editing base",
    )
    leaf.add_argument(
        "--revision-scope",
        type=Path,
        help="restrict edits to selected inclusive parent line ranges in a JSON file",
    )
    review_scratch = operations.add_parser(
        "review-scratch",
        help="independently review and accept current verified scratch deliveries",
    )
    review_scratch.add_argument("stage_run_id")
    review_scratch.add_argument(
        "--seat", nargs=3, default=FLAGSHIP, metavar=("PROVIDER", "MODEL", "EFFORT")
    )
    accept = operations.add_parser(
        "accept-scratch",
        help="accept an independently reviewed scratch stage in this continuation",
    )
    accept.add_argument("stage_run_id")
    accept.add_argument("card_id")
    accept.add_argument("--source-data-dir", type=Path, required=True)
    accept.add_argument("--revision-directory", type=Path, required=True)
    accept.add_argument("--approval", type=Path, required=True)
    accept.add_argument("--approval-sha256", required=True)
    review_delivery = operations.add_parser(
        "review-delivery", help="check a scratch report against its frozen findings"
    )
    review_delivery.add_argument("stage_run_id")
    review_delivery.add_argument("card_id")
    review_delivery.add_argument("--spec", type=Path, required=True)
    review_delivery.add_argument("--revision-directory", type=Path)
    integrate = operations.add_parser(
        "integrate",
        help="integrate all current verified candidates for one delegated stage",
    )
    integrate.add_argument("stage_run_id")
    integrate.add_argument(
        "--target", help="reuse a local branch at the stage execution baseline"
    )
    operations.add_parser("show").add_argument("stage_run_id")
    operations.add_parser("list").add_argument("plan_id")


def _test_and_review(
    task: dict[str, Any], required_names: set[str]
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    if task["verification"] != "verified":
        return None, None
    tests = next(
        (
            item
            for item in task["tests"]
            if item["implementation_attempt"] == task["implementation_attempt"]
            and item["candidate"] == task["candidate"]
            and item["phase"] == "succeeded"
            and item["verification"] == "verified"
            and required_names <= {command["name"] for command in item["commands"]}
        ),
        None,
    )
    if tests is None:
        return None, None
    review = next(
        (
            item
            for item in reversed(task["reviews"])
            if item["metadata"]["kind"] == "review"
            and item["implementation_attempt"] == task["implementation_attempt"]
            and item["candidate"] == task["candidate"]
        ),
        None,
    )
    if review is not None and (
        not review["current_eligible"]
        or review["test_attempt"] != tests["test_attempt"]
    ):
        review = None
    return tests, review


def _matching_implementation(task: dict[str, Any], sol: PlanningRequest) -> bool:
    attempt = next(
        (
            item
            for item in task["attempts"]
            if item["runtime"]["number"] == task["implementation_attempt"]
        ),
        None,
    )
    if attempt is None:
        return False
    request = attempt["request"]["decision"]["choice"]
    return bool(request == asdict(sol))


def stage_view(store: ProjectStore, database: Path, stage: StageRun) -> dict[str, Any]:
    if stage.mode == "delegate":
        from .project_delegation import delegated_view

        return delegated_view(store, database, stage)
    goal_id = store.show_plan(stage.plan_id)["goal"]["goal_id"]
    planning = view_task(database, planning_run_id=stage.planning_run_id)
    task_run_id = planning["task_run_id"]
    task = view_task(database, task_run_id=task_run_id) if task_run_id else None
    candidate = task["candidate"] if task else None
    tests, review = (None, None)
    candidate_verified = bool(
        task
        and task["verification"] == "verified"
        and _matching_implementation(
            task, store.load_planning_input(stage.planning_run_id).draft_request
        )
    )
    if task is not None and candidate_verified:
        tests, review = _test_and_review(task, set(planning["card"]["test_refs"]))
    return {
        "kind": "project_stage",
        **stage.to_dict(),
        "goal_id": goal_id,
        "task_run_id": task_run_id,
        "candidate": candidate,
        "candidate_verified": candidate_verified,
        "tests_passed": tests is not None,
        "review_satisfied": review is not None,
        "test_attempt": tests["test_attempt"] if tests is not None else None,
        "review_round_id": review["round_id"] if review is not None else None,
        "planning": planning,
        "implementation": task,
    }


def _prerequisite_run(
    store: ProjectStore, plan_id: str, stage_id: str
) -> StageRun | None:
    current = store.find_stage(plan_id, stage_id)
    if current is not None:
        return current
    plan = store.show_plan(plan_id)
    document = plan["document"]
    needed = {stage_id}
    definitions = {}
    for item in reversed(document["stages"]):
        if item["stage_id"] in needed:
            needed.update(item["depends_on"])
            definitions[item["stage_id"]] = item
    seen = {plan_id}
    while source_id := plan.get("source_plan_id"):
        if source_id in seen:
            raise ValueError("cyclic source plan history")
        seen.add(source_id)
        if any(
            store.find_stage(plan["plan_id"], predecessor) is not None
            for predecessor in needed - {stage_id}
        ):
            break
        source = store.show_plan(source_id)
        previous = source["document"]
        previous_stages = {item["stage_id"]: item for item in previous["stages"]}
        if (
            (
                source["goal"]["goal_id"] != plan["goal"]["goal_id"]
                and not (
                    plan.get("origin") == "continuation"
                    and plan["evidence"]["source_goal_id"] == source["goal"]["goal_id"]
                    and source["document"] == plan["document"]
                    and all(
                        source["goal"][key] == plan["goal"][key]
                        for key in (
                            "baseline_commit",
                            "original_goal",
                            "confirmed_goal",
                        )
                    )
                )
            )
            or previous["architecture"] != document["architecture"]
            or previous["shared_interfaces"] != document["shared_interfaces"]
            or any(
                previous_stages.get(key) != value for key, value in definitions.items()
            )
        ):
            break
        inherited = store.find_stage(source_id, stage_id)
        if inherited is not None:
            return inherited
        plan = source
    return None


def _recorded_dependency(
    store: ProjectStore, plan_id: str, run: StageRun
) -> StageDependency | None:
    """Read a self-contained delivery without reopening the old checkout."""
    if run.scratch_identity is None:
        from .project_continuation import inherited_dependency

        return inherited_dependency(store, plan_id, run)
    from multi_agent.core.planning import planning_hash

    from .scratch_prerequisite import accepted_stage

    proof = accepted_stage(store, run.stage_run_id)
    if proof is None:
        raise ValueError(f"stage {run.stage_id} requires an accepted scratch delivery")
    return StageDependency(
        stage_id=run.stage_id,
        stage_run_id=run.stage_run_id,
        plan_id=run.plan_id,
        scratch=planning_hash(proof),
        scratch_baseline=run.execution_baseline,
    )


@dataclass(frozen=True)
class ContinuedStage:
    run: StageRun
    local_goal_id: str | None = None
    receipt: StageDependency | None = None


def continued_prerequisites(
    store: ProjectStore, plan_id: str, claimed: set[str]
) -> dict[str, ContinuedStage]:
    """A missing cross-checkout proof must not fall back to the old live stage."""
    from multi_agent.store.database import selected_archive

    if selected_archive.get() is not None:
        return {}
    candidates = store.continued_stage_ids(plan_id) - claimed
    if not candidates:
        return {}
    plan = store.show_plan(plan_id)
    document = plan["document"]
    if not document or not plan.get("source_plan_id"):
        return {}
    result: dict[str, ContinuedStage] = {}
    for stage in document["stages"]:
        key = stage["stage_id"]
        if key not in candidates:
            continue
        run = _prerequisite_run(store, plan_id, key)
        if run is None:
            continue
        origin = store.show_plan(run.plan_id)["goal"]
        if origin["goal_id"] == plan["goal"]["goal_id"]:
            continue
        if origin["git_common_dir"] == plan["goal"]["git_common_dir"]:
            # The user returned to the original checkout. Its delivery is
            # still live and must be re-read under the regular stage gate.
            result[key] = ContinuedStage(run, local_goal_id=origin["goal_id"])
            continue
        try:
            result[key] = ContinuedStage(
                run, receipt=_recorded_dependency(store, plan_id, run)
            )
        except (ValueError, OSError):
            result[key] = ContinuedStage(run)
    return result


def _prerequisites(
    store: ProjectStore, database: Path, plan_id: str, stage: StagePlan
) -> tuple[StageDependency, ...]:
    dependencies: list[StageDependency] = []
    for identifier in stage["depends_on"]:
        run = _prerequisite_run(store, plan_id, identifier)
        if run is None:
            raise ValueError(
                f"stage {identifier} has no verified delivery for plan {plan_id}"
            )
        carried = _recorded_dependency(store, plan_id, run)
        if carried is not None:
            dependencies.append(carried)
            continue
        result = stage_view(store, database, run)
        if not result["review_satisfied"]:
            raise ValueError(
                f"stage {identifier} requires an exact candidate with verified tests and review"
            )
        dependency = StageDependency(
            stage_id=identifier,
            stage_run_id=run.stage_run_id,
            candidate=result["candidate"],
            test_attempt=result["test_attempt"],
            review_round_id=result["review_round_id"],
        )
        if run.plan_id != plan_id:
            dependency["plan_id"] = run.plan_id
        if run.mode == "delegate":
            integration = result["integration"]
            dependency["integration"] = StageIntegrationProof(
                integration_id=integration["integration_id"],
                candidate=integration["candidate"],
                test_attempt=integration["test_attempt"],
                test_evidence_hash=integration["test_evidence_hash"],
                review_round_id=integration["review_round_id"],
                review_snapshot_id=integration["review_snapshot_id"],
            )
        else:
            dependency["task_run_id"] = result["task_run_id"]
            dependency["implementation_attempt"] = result["implementation"][
                "implementation_attempt"
            ]
        dependencies.append(dependency)
    return tuple(dependencies)


def _contains(repo: Path, baseline: str, prerequisite: str) -> bool:
    if baseline == prerequisite:
        return True
    try:
        common = (
            _git(repo, "merge-base", baseline, prerequisite).decode("ascii").strip()
        )
    except ValueError:
        return False
    return common == prerequisite


def _integrated_prerequisites(
    repo: Path,
    common: Path,
    database: Path,
    chosen: str,
    missing: tuple[StageDependency, ...],
) -> dict[str, StageIntegrationProof]:
    needed = {
        (item["task_run_id"], item["implementation_attempt"], item["candidate"]): item[
            "stage_id"
        ]
        for item in missing
        if "task_run_id" in item and "implementation_attempt" in item
    }
    covered: dict[str, StageIntegrationProof] = {}
    with IntegrationStore.open_readonly(database) as store:
        for record in reversed(store.list_integration_candidates(str(common))):
            result = record.result
            if not isinstance(result, IntegrationCandidate) or not _contains(
                repo, chosen, result.commit
            ):
                continue
            matches = [
                needed[key]
                for member in record.members
                if (
                    key := (
                        member.task_run_id,
                        member.attempt,
                        member.delivery.candidate,
                    )
                )
                in needed
                and needed[key] not in covered
            ]
            if not matches:
                continue
            inspect_integration_candidate(record)
            evidence = verification_view(
                store,
                record,
                target_current=read_ref(common, record.target_ref)
                == record.target_baseline,
            )
            reviews = evidence["reviews"]
            if stage_review_satisfied(evidence):
                suite = evidence["test"]
                review = reviews[-1]
                proof = StageIntegrationProof(
                    integration_id=record.integration_id,
                    candidate=result.commit,
                    test_attempt=suite["attempt"],
                    test_evidence_hash=suite["evidence_hash"],
                    review_round_id=review["round_id"],
                    review_snapshot_id=review["snapshot_id"],
                )
                covered.update({stage_id: proof for stage_id in matches})
            if len(covered) == len(needed):
                break
    return covered


def _execution_baseline(
    repo: Path,
    common: Path,
    database: Path,
    plan_base: str,
    dependencies: tuple[StageDependency, ...],
    revision: str | None,
) -> tuple[str, tuple[StageDependency, ...]]:
    candidates = tuple(
        dict.fromkeys(item["candidate"] for item in dependencies if "candidate" in item)
    )
    choices = (
        (_resolve_commit(repo, revision),)
        if revision is not None
        else candidates or (plan_base,)
    )
    for chosen in choices:
        if not _contains(repo, chosen, plan_base) or any(
            not _contains(repo, chosen, item["scratch_baseline"])
            for item in dependencies
            if "scratch_baseline" in item
        ):
            continue
        missing = tuple(
            item
            for item in dependencies
            if "candidate" in item and not _contains(repo, chosen, item["candidate"])
        )
        if not missing:
            return chosen, dependencies
        if revision is not None:
            covered = _integrated_prerequisites(repo, common, database, chosen, missing)
            if len(covered) == len(missing):
                return chosen, tuple(
                    {**item, "integration": covered[item["stage_id"]]}
                    if item["stage_id"] in covered
                    else item
                    for item in dependencies
                )
    raise ValueError(
        "the stage baseline must contain the plan and every verified prerequisite candidate "
        "by ancestry or verified integration"
    )


def _prerequisite_refs(
    store: ProjectStore, database: Path, common: Path, stage: StageRun
) -> tuple[tuple[str, str], ...]:
    from .project_continuation import inherited_dependency

    refs: dict[str, str] = {}

    def expect(ref: str, commit: str) -> None:
        if refs.setdefault(ref, commit) != commit:
            raise ValueError(f"stage prerequisites disagree about reference {ref}")

    with IntegrationStore.open_readonly(database) as integrations:
        for item in stage.dependencies:
            if "task_run_id" in item:
                candidate = store.load_task(item["task_run_id"]).current_candidate
                if not candidate or candidate.delivery.candidate != item["candidate"]:
                    raise ValueError("stage prerequisite task candidate changed")
                expect(candidate.delivery.ref, item["candidate"])
            proof = item.get("integration")
            if not proof:
                continue
            if "plan_id" in item:
                source = store.load_stage(item["stage_run_id"])
                if inherited_dependency(store, stage.plan_id, source) is not None:
                    # A carried receipt pins the commit in the new clone.
                    # The original repository and its private refs may be absent.
                    continue
            record = integrations.load_integration(proof["integration_id"])
            result = record.result
            if (
                not isinstance(result, IntegrationCandidate)
                or result.commit != proof["candidate"]
                or record.repository != str(common)
            ):
                raise ValueError("stage prerequisite integration changed")
            expect(result.ref, result.commit)
            if integrations.load_integration_acceptance(record.integration_id) is None:
                expect(record.target_ref, record.target_baseline)
            if "task_run_id" not in item:
                # A delegated stage depends on all its verified leaf candidates.
                for member in record.members:
                    expect(member.delivery.ref, member.delivery.candidate)
    return tuple(sorted(refs.items()))


def _handoff(
    plan_id: str,
    goal: dict[str, Any],
    document: ProjectPlan,
    stage: StagePlan,
    baseline: str,
    dependencies: tuple[StageDependency, ...],
    *,
    delegate: bool = False,
) -> str:
    context = {
        "plan_id": plan_id,
        "goal_id": goal["goal_id"],
        "original_goal": goal["original_goal"],
        "confirmed_goal": goal["confirmed_goal"],
        "planning_baseline": goal["baseline_commit"],
        "execution_baseline": baseline,
        "architecture": document["architecture"],
        "shared_interfaces": document["shared_interfaces"],
        "selected_stage": stage,
        "verified_prerequisites": dependencies,
        "other_stages": [
            {"stage_id": item["stage_id"], "title": item["title"]}
            for item in document["stages"]
            if item["stage_id"] != stage["stage_id"]
        ],
    }
    instruction = (
        "Split only selected_stage into executable task cards from the confirmed project plan below. "
        if delegate
        else "Implement only selected_stage from the confirmed project plan below. "
    )
    if any("scratch" in item for item in dependencies):
        instruction += "Read the approved stage artifacts in stage-inputs/ in this context as reference data for the selected stage. "
    return (
        instruction
        + (
            "Other stages and the original user wording provide context. "
            "The workbench has checked the project-level prerequisites. "
        )
        + (
            "Use the selected stage's scope, acceptance and named tests across the split.\n"
            if delegate
            else "Use the selected stage's scope, acceptance and named tests for this one formal card.\n"
        )
        + json.dumps(context, ensure_ascii=False, sort_keys=True)
    )


class StageClaimConflict(ValueError):
    """A repeat start conflicts with the saved claim."""


def resolve_stage_claim(
    store: ProjectStore,
    plan_id: str,
    stage_id: str,
    mode: str,
    *,
    topology: str | None,
    sol: PlanningRequest | None,
    splitter: PlanningRequest | None,
    reviewer: PlanningRequest | None,
    implementation_template: str | None = None,
    stage_scratch: bool = False,
    baseline: str | None = None,
) -> tuple[StageRun | None, PlanningRequest, PlanningRequest]:
    """Resolve both first starts and repeated starts against the exact frozen roles."""
    if stage_scratch and mode != "delegate":
        raise ValueError("stage scratch requires delegated mode")
    if implementation_template is not None and mode != "direct":
        raise ValueError(
            "an implementation template on stage start requires direct mode"
        )
    existing = store.find_stage(plan_id, stage_id)
    if existing is not None:
        if existing.mode != mode:
            raise StageClaimConflict(
                f"stage has already been claimed in {existing.mode} mode"
            )
        if baseline is not None:
            repository = Path(store.show_plan(plan_id)["goal"]["repository"])
            if _resolve_commit(repository, baseline) != existing.execution_baseline:
                raise StageClaimConflict(
                    "an existing stage retains its frozen execution baseline"
                )
        frozen = store.load_planning_input(existing.planning_run_id)
        if stage_scratch and existing.scratch_identity is None:
            raise StageClaimConflict(
                "an existing stage retains its frozen write destination"
            )
        if implementation_template is not None and normalize_template(
            implementation_template
        ) != (existing.implementation_template or "v1"):
            raise StageClaimConflict(
                "a direct stage retains its frozen implementation template"
            )
        saved_topology = (
            split_topology(frozen.draft_request) if mode == "delegate" else None
        )
        selections = (
            (topology, saved_topology),
            (splitter, frozen.draft_request),
            (sol, frozen.draft_request),
            (reviewer, frozen.review_request),
        )
        if any(value is not None and value != saved for value, saved in selections):
            raise StageClaimConflict(
                "an existing stage retains its frozen topology, planner and card reviewer"
            )
        topology = saved_topology
        reviewer = frozen.review_request
        if sol is None and splitter is None:
            if existing.mode == "delegate":
                splitter = frozen.draft_request
            else:
                sol = frozen.draft_request
    lead, reviewer = stage_roles(
        mode, topology=topology, splitter=splitter, sol=sol, reviewer=reviewer
    )
    return existing, lead, reviewer


def _start(
    args: argparse.Namespace, store: ProjectStore, database: Path
) -> dict[str, Any]:
    from .project_cli import _repository

    plan = store.show_plan(args.plan_id)
    if plan["document"] is None:
        raise ValueError("a successful project plan version is required")
    document: ProjectPlan = plan["document"]
    selected = next(
        (item for item in document["stages"] if item["stage_id"] == args.stage_id), None
    )
    if selected is None:
        raise ValueError(f"unknown stage {args.stage_id} in plan {args.plan_id}")
    existing, lead, reviewer = resolve_stage_claim(
        store,
        args.plan_id,
        args.stage_id,
        args.mode,
        topology=args.topology,
        splitter=PlanningRequest(*args.splitter) if args.splitter else None,
        sol=PlanningRequest("codex", *args.sol) if args.sol else None,
        reviewer=PlanningRequest(*args.card_review) if args.card_review else None,
        implementation_template=args.implementation_template,
        stage_scratch=args.stage_scratch,
        baseline=args.baseline,
    )
    from .continued_member import freeze_member, source_request

    request_path = getattr(args, "continue_member", None)
    request = source_request(request_path) if request_path else None
    if request and (args.mode != "delegate" or args.stage_scratch):
        raise ValueError(
            "archived member continuation requires a delegated repository stage"
        )
    if existing is not None:
        saved = store.continued_member(existing.stage_run_id)
        if request and (not saved or saved["source"] != request):
            raise ValueError(
                "existing stage has a different archived continuation source"
            )
        if existing.scratch_identity is not None:
            verified_stage_scratch(store, existing.stage_run_id)
        return stage_view(store, database, existing)
    for request_role in (lead, reviewer):
        require_flagship(request_role.provider, request_role.model, request_role.effort)
    goal = plan["goal"]
    repo, common = _repository(Path(goal["repository"]), database.parent)
    if str(common) != goal["git_common_dir"]:
        raise ValueError("repository Git metadata differs from the confirmed goal")

    def resolve_prerequisites() -> tuple[str, tuple[StageDependency, ...]]:
        required = _prerequisites(store, database, args.plan_id, selected)
        return _execution_baseline(
            repo, common, database, goal["baseline_commit"], required, args.baseline
        )

    baseline, dependencies = resolve_prerequisites()
    rules = freeze_project_rules(repo, baseline)
    stage_run_id = f"stage-{uuid4().hex}"
    value = PlanningInput(
        _handoff(
            args.plan_id,
            goal,
            document,
            selected,
            baseline,
            dependencies,
            delegate=args.mode == "delegate",
        ),
        rules,
        lead,
        reviewer,
        scratch_workspace_id=stage_run_id if args.stage_scratch else None,
    )
    validate_planning_input(value, configured_roles=True)
    policy = _capture_policy(args)
    continued = (
        freeze_member(
            store,
            database,
            args.plan_id,
            args.stage_id,
            baseline,
            value,
            policy,
            request,
        )
        if request
        else None
    )
    scratch = (
        allocate_stage_scratch(database, stage_run_id, repo, common)
        if args.stage_scratch
        else None
    )
    record = StageRun(
        stage_run_id,
        args.plan_id,
        args.stage_id,
        uuid4().hex,
        args.mode,
        baseline,
        dependencies,
        datetime.now(UTC).isoformat(),
        implementation_template=normalize_template(args.implementation_template)
        if args.mode == "direct"
        else None,
        scratch_identity=scratch[1] if scratch else None,
    )

    @contextmanager
    def guard() -> Iterator[None]:
        # Rebuild the full proof, including any integrated direct prerequisites.
        # A new valid review cannot authorize the previously prepared handoff.
        if resolve_prerequisites() != (baseline, dependencies):
            raise ValueError("stage prerequisites changed before reservation")
        refs = _prerequisite_refs(store, database, common, record)
        if not refs:
            yield
            return
        with existing_executor_lease(common, source=repo), _verify_refs(common, refs):
            yield

    try:
        store.reserve_stage(
            record,
            value,
            continued_member=continued,
            _guard=guard if dependencies else None,
        )
    except Exception:
        if scratch is not None:
            scratch[0].rmdir()
        raise

    if continued:
        return stage_view(store, database, record)
    return _prepare_stage(store, database, record, repo, policy)


def _capture_policy(args: argparse.Namespace) -> PlanningExecutionPolicy:
    return capture_planning_policy(
        {p: _program(getattr(args, p + "_bin"), p) for p in planning_providers()},
        dict.fromkeys(planning_providers(), 2),
        args.timeout if args.timeout is not None else model_timeout(300),
        args.grace if args.grace is not None else 2,
    )


def _prepare_stage(
    store: ProjectStore,
    database: Path,
    record: StageRun,
    repo: Path,
    policy: PlanningExecutionPolicy,
) -> dict[str, Any]:
    async def plan_card(stop: asyncio.Event) -> None:
        state = await execute_planning_attempt(
            database,
            record.planning_run_id,
            "draft",
            repository=repo,
            directory=database.parent / f"{record.stage_run_id}-planning-{uuid4().hex}",
            policy=policy,
            stop=stop,
        )
        if state.phase == PlanningPhase.AWAITING_REVIEW and not stop.is_set():
            await execute_planning_attempt(
                database, record.planning_run_id, "review", stop=stop
            )

    _, interrupted = asyncio.run(_interruptible(plan_card))
    if interrupted:
        return {**stage_view(store, database, record), "interrupted": True}
    return _implement(store, database, record, repo)


def _implement(
    store: ProjectStore, database: Path, record: StageRun, repo: Path
) -> dict[str, Any]:
    state = store.load_planning(record.planning_run_id)
    if (
        state.phase not in (PlanningPhase.READY, PlanningPhase.BOUND)
        or state.card is None
        or record.dispatch_error
        or (
            state.bound_task_run_id
            and store.load_task(state.bound_task_run_id).attempts
        )
    ):
        return stage_view(store, database, record)
    policy = prepared_attempts(state)[0].policy
    sol, reported = frozen_implementation_planner(store, state)
    choice = ImplementationChoice(sol.provider, sol.model, sol.effort)
    try:
        resolve_implementation_handoff(
            sol,
            state.card,
            state.planning_input.frozen_rules,
            requested=choice,
            reported_planner_model=reported,
        )
    except ValueError as error:
        paths = ", ".join(state.card.write_scope)
        store.block_stage_dispatch(
            record.stage_run_id, f"{RULES_PATH} ({paths}): {error}"
        )
        return stage_view(store, database, store.load_stage(record.stage_run_id))

    _, status = _run(
        argparse.Namespace(
            database=database,
            repository=repo,
            directory=database.parent / f"{record.stage_run_id}-implementation",
            planning_run_id=record.planning_run_id,
            retry=False,
            implementation_template=record.implementation_template,
            task_type=None,
            implementation=(choice.provider, choice.model, choice.effort),
            fallback=None,
            timeout=policy.timeout,
            grace=policy.grace,
            max_attempts=None,
            codex_bin=policy.for_provider("codex").executable,
            claude_bin=policy.executables().get("claude"),
        )
    )
    result = stage_view(store, database, record)
    if status == 130:
        result["interrupted"] = True
    return result


def _resume(
    args: argparse.Namespace, store: ProjectStore, database: Path, record: StageRun
) -> dict[str, Any]:
    from .project_cli import _repository

    if store.continued_member(record.stage_run_id):
        return stage_view(store, database, record)
    if record.scratch_identity is not None:
        verified_stage_scratch(store, record.stage_run_id)
    state = store.load_planning(record.planning_run_id)
    if args.prepare and (
        state.phase != PlanningPhase.PENDING
        or state.draft_attempts
        or state.review_attempts
    ):
        raise ValueError(
            "an existing planning attempt retains its original execution policy"
        )
    supplied = (args.codex_bin, args.claude_bin, args.timeout, args.grace)
    if any(item is not None for item in supplied) and not args.prepare:
        raise ValueError("execution settings require an unprepared stage and --prepare")
    if (
        state.bound_task_run_id and store.load_task(state.bound_task_run_id).attempts
    ) or record.dispatch_error:
        return stage_view(store, database, record)
    goal = store.show_plan(record.plan_id)["goal"]
    repo, common = _repository(Path(goal["repository"]), database.parent)
    if str(common) != goal["git_common_dir"]:
        raise ValueError("repository Git metadata differs from the confirmed goal")
    if state.phase == PlanningPhase.PENDING and not state.draft_attempts:
        if not args.prepare:
            raise ValueError(
                "the first attempt was never prepared; resume using --prepare"
            )
        return _prepare_stage(store, database, record, repo, _capture_policy(args))
    if state.phase not in (PlanningPhase.READY, PlanningPhase.BOUND):
        _, status = _plan(
            argparse.Namespace(
                database=database,
                retry=record.planning_run_id,
                **dict.fromkeys(_PLAN_INPUTS),
            )
        )
        if status == 130:
            return {**stage_view(store, database, record), "interrupted": True}
        if status != 0:
            return stage_view(store, database, record)
    return _implement(store, database, record, repo)


def list_stage_views(store: ProjectStore, plan_id: str) -> dict[str, Any]:
    stages = []
    for record in store.list_stages(plan_id):
        item: dict[str, Any] = record.to_dict()
        if record.mode == "delegate":
            frozen = store.load_planning_input(record.planning_run_id)
            item["topology"] = split_topology(frozen.draft_request)
        stages.append(item)
    result: dict[str, Any] = {
        "kind": "project_stages",
        "plan_id": plan_id,
        "stages": stages,
    }
    carried = continued_prerequisites(
        store, plan_id, {item["stage_id"] for item in stages}
    )
    if carried:
        result["continued_prerequisites"] = [
            source.receipt for source in carried.values() if source.receipt is not None
        ]
        local = [
            {**source.run.to_dict(), "goal_id": source.local_goal_id}
            for source in carried.values()
            if source.local_goal_id is not None
        ]
        if local:
            result["local_stage_sources"] = local
    return result


def dispatch_stage(
    args: argparse.Namespace, store: ProjectStore, database: Path
) -> dict[str, Any]:
    if args.stage_action == "inherit-acceptance":
        from .project_continuation import inherit_acceptance

        return inherit_acceptance(
            store, database, args.plan_id, args.stage_id, args.source_database
        )
    if args.stage_action == "review-scratch":
        from .scratch_stage_review import review_stage

        return review_stage(args, store, database)
    if args.stage_action == "accept-scratch":
        from .scratch_prerequisite import accept_scratch

        return accept_scratch(args, store)
    if args.stage_action == "start":
        return _start(args, store, database)
    if args.stage_action == "review-delivery":
        from .scratch_review import run_cli

        return run_cli(args, store)
    if (
        args.stage_action == "leaf"
        and getattr(args, "revise_delivery", None) is not None
    ):
        from .scratch_revision import revise_delivery

        if (
            any(
                getattr(args, k, None) is not None
                for k in (
                    "scratch_contract",
                    "implementation_template",
                    "card_review",
                    "implementation",
                    "baseline",
                )
            )
            or args.review_only
        ):
            raise ValueError(
                "delivery revision retains its approved card, implementation and scope"
            )
        if not args.revision_directory:
            raise ValueError(
                "a directed delivery revision requires --revision-directory"
            )
        return revise_delivery(
            store,
            args.stage_run_id,
            args.card_id,
            args.revise_delivery,
            args.revision_directory,
            args.revision_provider_bin,
            args.parent_revision,
            args.revision_scope,
        )
    if args.stage_action == "leaf" and (
        getattr(args, "revision_directory", None)
        or getattr(args, "revision_provider_bin", None)
        or getattr(args, "parent_revision", None)
        or getattr(args, "revision_scope", None)
    ):
        raise ValueError("revision settings require --revise-delivery")
    if args.stage_action == "leaf":
        from .project_delegation import launch_leaf

        return launch_leaf(args, store, database)
    if args.stage_action == "resume":
        return _resume(args, store, database, store.load_stage(args.stage_run_id))
    if args.stage_action == "integrate":
        from .project_integration import integrate_stage

        return integrate_stage(
            store, database, store.load_stage(args.stage_run_id), args.target
        )
    if args.stage_action == "show":
        return stage_view(store, database, store.load_stage(args.stage_run_id))
    return list_stage_views(store, args.plan_id)
