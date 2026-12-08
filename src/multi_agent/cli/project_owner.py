"""One project owner, working on successive committed candidates of the same confirmed goal."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import time
from collections.abc import Generator, Sequence
from contextlib import AbstractContextManager, closing, nullcontext
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from jsonschema import Draft202012Validator

from multi_agent.adapters import project_planner
from multi_agent.adapters.public_test_bridge import (
    SELECTION_INSTRUCTIONS,
    TEST_INSTRUCTIONS,
    TestBridge,
    registered_command_bridge,
)
from multi_agent.core.integration import IntegrationCandidate
from multi_agent.core.path_patterns import path_matches
from multi_agent.core.planning import PlanningRequest, planning_json
from multi_agent.core.project_plan import ConfirmedGoal
from multi_agent.core.review_input import IntegrationReviewInput
from multi_agent.core.whole_task_flow import (
    OWNER_HANDOFF_GUIDANCE,
    reviewer_correction_pending,
    selected_evidence_key,
)
from multi_agent.core.workspaces import WorkspaceRecord
from multi_agent.store.project_store import ProjectStore

from .owner_binding_correction import (
    BINDING_SCHEMA,
    binding_issues,
    correct_review,
    frozen_review,
    quarantine_review,
    recover_binding,
    review_transition,
)
from .owner_finding_dispositions import (
    DISPOSITION_SCHEMA,
    FINDING_INSTRUCTIONS,
    apply_finding_assessment,
    assess_findings,
    finding_obligations,
)
from .owner_red_evidence import (
    RED_ATTRIBUTION_SCHEMA,
    RED_INSTRUCTIONS,
    qualify_red_evidence,
)
from .owner_repair_input import REPAIR_INSTRUCTIONS, owner_repair_packet
from .owner_review_evidence import review_evidence_index
from .owner_selected_review import (
    current_reviewer_records,
    effective_review,
    expose_test_assertions,
    recover_reviewer_selections,
    review_selected_tests,
    reviewer_counterexamples,
    reviewer_feedback,
    reviewer_red_requires_audit,
    reviewer_selections,
    selected_requests,
)
from .review_inputs import load_review_input
from .runner import _tree_digest
from .snapshot import (
    _diff,
    _git,
    _resolve_commit,
    freeze_repository,
    materialize_review_input,
)
from .task_inputs import MissingProjectRules, freeze_project_rules
from .workspaces import (
    ExecutorLease,
    create_workspace,
    executor_lock,
    freeze_owner_delivery,
    remove_workspace,
)

_TEXT = {"type": "string"}
_LIST = {"type": "array", "items": _TEXT}
RUN_SCHEMA = project_planner._object(
    {
        "status": {
            "type": "string",
            "enum": ["delivered", "needs_support", "no_delivery"],
        },
        "summary": _TEXT,
        "support_requests": _LIST,
    }
)
REVIEW_SCHEMA = project_planner._object(
    {
        "outcome": {"type": "string", "enum": ["approved", "needs_work", "unverified"]},
        "summary": _TEXT,
        "findings": _LIST,
    }
)

REVISION_SCHEMA = project_planner._object(
    {
        **REVIEW_SCHEMA["properties"],
        "finding_dispositions": {"type": "array", "items": DISPOSITION_SCHEMA},
        "red_attributions": {"type": "array", "items": RED_ATTRIBUTION_SCHEMA},
    }
)


CORRECTION_SCHEMA = project_planner._object(
    {
        "summary": _TEXT,
        "bindings": {"type": "array", "items": BINDING_SCHEMA},
        "red_attributions": {"type": "array", "items": RED_ATTRIBUTION_SCHEMA},
    }
)


def add_owner_parser(
    actions: argparse._SubParsersAction[argparse.ArgumentParser],
) -> None:
    owner = actions.add_parser(
        "owner", help="implement and independently review a whole confirmed goal"
    )
    commands = owner.add_subparsers(dest="owner_action", required=True)
    from .project_owner_work import add_work_parser

    add_work_parser(commands)
    commands.add_parser("show").add_argument("version_id")
    for action in ("run", "review"):
        item = commands.add_parser(action)
        item.add_argument("version_id", help="confirmed goal ID or its project plan ID")
        item.add_argument("--candidate", help="exact candidate to start from or review")
        item.add_argument(
            "--feedback",
            type=Path,
            help="operator-supplied public feedback outside the repository",
        )
        item.add_argument("--tool-directory", action="append", default=[])
        item.add_argument("--runtime-read-path", action="append", default=[])
        if action == "run":
            item.add_argument(
                "--public-test-config",
                type=Path,
                help="host-registered public command and sandbox configuration for this workspace",
            )
            item.add_argument(
                "--implementation", nargs=3, metavar=("PROVIDER", "MODEL", "EFFORT")
            )
            item.add_argument(
                "--review",
                help="existing independently verified integration review on the start candidate",
            )
            item.add_argument(
                "--support-candidate",
                help="adopt a named descendant of the current --candidate checkpoint",
            )
        else:
            item.add_argument(
                "--seat",
                nargs=3,
                required=True,
                metavar=("PROVIDER", "MODEL", "EFFORT"),
            )
        item.add_argument("--codex-bin", default="codex")
        item.add_argument("--claude-bin", default="claude")
        item.add_argument("--timeout", type=float, default=300)
        item.add_argument("--grace", type=float, default=2)


def _coordinates(
    store: ProjectStore, identifier: str
) -> tuple[ConfirmedGoal, dict[str, Any] | None]:
    if identifier.startswith("plan-"):
        plan = store.show_plan(identifier)
        if not plan.get("document"):
            raise ValueError(
                "owner requires a completed project plan or a confirmed goal"
            )
        return store.load_goal(plan["goal"]["goal_id"]), plan
    return store.load_goal(identifier), None


def _root(data: Path, goal: ConfirmedGoal) -> Path:
    root = data / "project-owners" / goal.goal_id
    if root.resolve() != root:
        raise ValueError("project owner data directory must be host-owned")
    return root


def _write(path: Path, value: dict[str, Any]) -> str:
    data = (planning_json(value) + "\n").encode()
    temporary = path.with_suffix(".tmp")
    with temporary.open("wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    return hashlib.sha256(data).hexdigest()


def owner_view(store: ProjectStore, version_id: str, data_dir: Path) -> dict[str, Any]:
    goal, plan = _coordinates(store, version_id)
    path = _root(data_dir.resolve(), goal) / "state.json"
    if path.exists():
        view = cast(dict[str, Any], json.loads(path.read_bytes()))
        # A terminal receipt can reach disk just before the controller updates its index.
        # The next reader can reconstruct that exact publication without another model turn.
        if view["status"] in ("running", "reviewing"):
            reviewing = view["status"] == "reviewing"
            entry = view["reviews" if reviewing else "attempts"][-1]
            action = "review" if reviewing else "run"
            receipt_path = path.parent / f"{action}-{entry['attempt']}" / "receipt.json"
            if receipt_path.is_file():
                raw = receipt_path.read_bytes()
                receipt = json.loads(raw)
                transition = receipt["transition"]
                if (
                    receipt["owner_id"] != view["owner_id"]
                    or receipt["candidate_before"] != entry["start_candidate"]
                    or transition["entry"]["request"] != entry["request"]
                ):
                    raise ValueError(
                        "whole-task receipt differs from the reserved attempt"
                    )
                if "untrusted_review_evidence" in transition["entry"]:
                    # The fallback deliberately removed provisional grants from this reservation.
                    entry.clear()
                entry.update(
                    transition["entry"], receipt_sha256=hashlib.sha256(raw).hexdigest()
                )
                view.update(transition["view"])
                if reviewing and receipt["result"]:
                    view["review"] = entry.copy()
        view.pop("public_verification", None)
        if sha := view.get("candidate"):
            recorded = path.parent / "checks" / (sha + ".json")
            if recorded.is_file():
                check = json.loads(recorded.read_bytes())
                if check.get("candidate") == sha:
                    view["public_verification"] = check
        return view
    return {
        "kind": "project_owner",
        "scope": "whole_task",
        "owner_id": "owner-" + goal.goal_id,
        "goal_id": goal.goal_id,
        "plan_id": plan["plan_id"] if plan else None,
        "baseline": goal.baseline_commit,
        "candidate": None,
        "status": "not_started",
        "checkpoint_candidate": None,
        "implementation": None,
        "attempts": [],
        "reviews": [],
        "support_requests": [],
        "review": None,
        "public_evidence": None,
        "independently_reviewed": False,
    }


def _role(fields: Sequence[str], implementation: bool) -> dict[str, str]:
    provider, model, effort = fields
    if provider == "claude-code" and implementation:
        provider = "claude"
    if provider not in ("claude", "codex") or not model.strip() or not effort.strip():
        raise ValueError("expected a provider, a model and a reasoning effort")
    return {
        "provider": "claude-code"
        if implementation and provider == "claude"
        else provider,
        "model": model,
        "effort": effort,
    }


def _feedback(
    path: Path | None, repo: Path, common: Path, candidate: str
) -> dict[str, str] | None:
    if path is None:
        return None
    path = path.expanduser().resolve(strict=True)
    if (
        path.is_relative_to(repo)
        or path.is_relative_to(common)
        or not path.is_file()
        or path.stat().st_size > 1024 * 1024
    ):
        raise ValueError(
            "public feedback must be a bounded regular file outside repository and Git metadata"
        )
    raw = path.read_bytes()
    text = raw.decode("utf-8")
    try:
        document = json.loads(text)
    except json.JSONDecodeError:
        document = None
    if (
        isinstance(document, dict)
        and "candidate" in document
        and document["candidate"] != candidate
    ):
        raise ValueError("public feedback belongs to a different candidate")
    return {
        "candidate": candidate,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "text": text,
    }


def _reserved_feedback(
    root: Path, prior: dict[str, Any], request: dict[str, Any]
) -> dict[str, str] | None:
    """Resume the same interrupted owner input after its caller's temporary file disappears."""
    digest = prior["request"].get("feedback")
    if (
        prior["status"] not in ("failed", "running", "interrupted")
        or not digest
        or prior["request"] != {**request, "feedback": digest}
    ):
        return None
    folder = root / f"run-{prior['attempt']}"
    reserved = folder / "feedback.json"
    if reserved.is_file():
        feedback = json.loads(reserved.read_bytes())
    else:
        # Older completed failures recorded the input only in the sealed runtime receipt.
        if not prior.get("receipt_sha256"):
            return None
        raw = (folder / "receipt.json").read_bytes()
        if hashlib.sha256(raw).hexdigest() != prior["receipt_sha256"]:
            raise ValueError("previous owner receipt differs from its recorded digest")
        sealed = json.loads(raw)
        feedback = (
            sealed.get("reserved_feedback") or sealed["inputs"]["public_feedback"]
        )
    if (
        feedback["candidate"] != request["candidate"]
        or feedback["sha256"] != digest
        or hashlib.sha256(feedback["text"].encode()).hexdigest() != digest
    ):
        raise ValueError("reserved feedback differs from the owner request")
    return cast(dict[str, str], feedback)


def _integration_feedback(
    store: ProjectStore, round_id: str, goal: ConfirmedGoal, candidate: str
) -> dict[str, Any]:
    from .integration_review import inspect_integration_review

    state = store.load_round(round_id)
    snapshot = load_review_input(store, state.snapshot_id)
    if (
        not isinstance(snapshot, IntegrationReviewInput)
        or snapshot.source.repository != goal.git_common_dir
        or snapshot.source.candidate != candidate
    ):
        raise ValueError("integration review belongs to another project candidate")
    for member in snapshot.members:
        stage = store.stage_for_planning(member.planning_run_id)
        if stage is None:
            projected = store.load_planning(member.planning_run_id).projection
            stage = store.load_stage(projected.stage_run_id) if projected else None
        if (
            stage is None
            or store.show_plan(stage.plan_id)["goal"]["goal_id"] != goal.goal_id
        ):
            raise ValueError(
                "integration review is not bound to this confirmed project goal"
            )
    review = inspect_integration_review(store, round_id, snapshot, require_ready=False)
    return {
        "round_id": round_id,
        "snapshot_id": state.snapshot_id,
        "candidate": candidate,
        "findings": review["assessment"]["reports"],
        "criteria": (review.get("acceptance_evidence") or {}).get("rows", []),
    }


def _changed(repo: Path, base: str, candidate: str) -> list[str]:
    return [
        p.decode()
        for p in _git(
            repo, "diff", "--no-renames", "--name-only", "-z", base, candidate, "--"
        ).split(b"\0")
        if p
    ]


def _revision_review(
    repo: Path,
    delivery: dict[str, Any],
    reviews: list[dict[str, Any]],
    folder: Path,
    cwd: Path,
) -> dict[str, Any] | None:
    """Give the reviewer the feedback this delivery answered and its incremental diff."""
    review_id = delivery.get("request", {}).get("owner_review")
    if not review_id:
        return None
    prior = next((row for row in reviews if row.get("review_id") == review_id), None)
    if not prior or prior.get("outcome") not in ("needs_work", "unverified"):
        return None

    context: dict[str, Any] = {
        key: prior[key]
        for key in (
            "review_id",
            "candidate",
            "outcome",
            "summary",
            "findings",
            "receipt_sha256",
        )
        if key in prior
    }
    if obligations := finding_obligations(prior, reviews):
        context["open_finding_evidence"] = obligations
    previous, current = prior["candidate"], delivery["candidate"]
    if previous != current:
        # A review from a different branch cannot describe the origin of this revision.
        if _git(repo, "rev-list", "--max-count=1", previous, "--not", current):
            return None
        patch = _diff(repo, previous, current).encode()
        name = "revision.patch"
        (folder / name).write_bytes(patch)
        (cwd / name).write_bytes(patch)
        (cwd / name).chmod(0o444)
        context["diff"] = {"file": name, "sha256": hashlib.sha256(patch).hexdigest()}
    return context


def _turn(
    role: dict[str, str],
    args: argparse.Namespace,
    cwd: Path,
    folder: Path,
    prompt: str,
    schema: dict[str, Any],
    workspace: WorkspaceRecord | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, dict[str, Any]]:
    provider = "claude" if role["provider"] == "claude-code" else role["provider"]

    def parse(value: object) -> dict[str, Any]:
        # Keep a well-formed verdict and its raw dispositions even when individual
        # evidence claims are incomplete. The host settles those as unverified.
        if schema is REVISION_SCHEMA and isinstance(value, dict):
            primary = {
                k: v
                for k, v in value.items()
                if k not in ("finding_dispositions", "red_attributions")
            }
            error = next(Draft202012Validator(REVIEW_SCHEMA).iter_errors(primary), None)
        else:
            error = next(Draft202012Validator(schema).iter_errors(value), None)
        if error or not isinstance(value, dict) or not value["summary"].strip():
            raise ValueError("owner report does not match the requested contract")
        if value.get("status") == "needs_support" and not value["support_requests"]:
            raise ValueError("a support request must describe the work needed")
        if value.get("outcome") == "approved" and value["findings"]:
            raise ValueError("approval cannot include unresolved findings")
        return value

    bridge = getattr(args, "_public_test_bridge", None)
    followup = getattr(args, "_review_continuation", None)

    def validated(
        value: object, thread_id: str, turn_id: str
    ) -> tuple[str, dict[str, Any]] | None:
        assert followup is not None
        return cast(
            tuple[str, dict[str, Any]] | None,
            followup(parse(value), thread_id, turn_id),
        )

    return asyncio.run(
        project_planner._run_project_turn(
            PlanningRequest(provider, role["model"], role["effort"]),
            executable=args.codex_bin if provider == "codex" else args.claude_bin,
            cwd=cwd,
            log_dir=folder / "logs",
            timeout=args.timeout,
            grace=args.grace,
            prompt=prompt,
            output_schema=schema,
            parse_output=parse,
            role="whole-task implementer"
            if workspace
            else "independent whole-task reviewer",
            workspace=workspace,
            public_tests=bridge,
            **({"codex_continuation": validated} if followup else {}),
        )
    )


def dispatch_owner(
    args: argparse.Namespace, store: ProjectStore, database: Path
) -> dict[str, Any]:
    from .project_cli import _repository, _validate_timing

    if args.owner_action == "work":
        from .project_owner_work import run_work

        return run_work(args, store, database)
    if args.owner_action == "show":
        return owner_view(store, args.version_id, database.parent)
    _validate_timing(args)
    review_deadline = time.time() + args.timeout
    goal, plan = _coordinates(store, args.version_id)
    repo, common = _repository(Path(goal.repository), database.parent)
    if str(common) != goal.git_common_dir:
        raise ValueError("repository differs from the confirmed goal")
    root = _root(database.parent, goal)
    with executor_lock(repo) as lease:
        view = owner_view(store, args.version_id, database.parent)
        if recover_binding(root, view, _write):
            view = owner_view(store, args.version_id, database.parent)
        recover_reviewer_selections(root, repo, view)
        if plan is None and view["plan_id"]:
            plan = store.show_plan(view["plan_id"])
        run = args.owner_action == "run"
        if run:
            role = (
                _role(args.implementation, True)
                if args.implementation
                else view["implementation"]
            )
            if role is None or (
                view["implementation"] and view["implementation"] != role
            ):
                raise ValueError(
                    "the first run must select an implementation; subsequent runs retain the same owner"
                )
        else:
            role = _role(args.seat, False)
            owner = view["implementation"]
            if not owner or not view["candidate"]:
                raise ValueError(
                    "an independent review needs a delivered whole-task candidate"
                )
            if (role["provider"], role["model"]) == (
                owner["provider"].replace("claude-code", "claude"),
                owner["model"],
            ):
                raise ValueError("select an independent review model")
        tip = view["checkpoint_candidate"] or view["candidate"] or goal.baseline_commit
        support_candidate = getattr(args, "support_candidate", None)
        selected = args.candidate or (tip if run else view["candidate"])
        candidate = support_candidate or selected
        if support_candidate and not args.candidate:
            raise ValueError(
                "adopting support requires the current --candidate checkpoint"
            )
        if _resolve_commit(repo, candidate) != candidate:
            raise ValueError("owner requires an exact candidate commit")
        if not run and candidate != view["candidate"]:
            raise ValueError("review candidate has changed")
        try:
            rules = freeze_project_rules(repo, goal.baseline_commit)
            protected = rules.rules.protected_paths
        except MissingProjectRules:
            rules = None
            protected = ()
        protected = tuple(dict.fromkeys((".multi-agent/**", *protected)))
        if any(
            path_matches(p, q)
            for p in _changed(repo, goal.baseline_commit, candidate)
            for q in protected
        ):
            raise ValueError("incoming candidate changes a protected project path")
        feedback = _feedback(args.feedback, repo, common, candidate)
        integration_feedback = (
            _integration_feedback(store, args.review, goal, candidate)
            if run and args.review
            else None
        )
        prior = view["review"] if run else None
        if (
            prior
            and prior.get("candidate") == candidate == tip
            and reviewer_correction_pending(prior)
            and not integration_feedback
            and not support_candidate
        ):
            return view
        request = {
            "candidate": candidate,
            "plan_id": plan["plan_id"] if plan else None,
            "role": role,
            "feedback": feedback["sha256"] if feedback else None,
            "review": args.review if run else None,
            "owner_review": prior["review_id"] if prior else None,
        }
        legacy = None
        if not run:
            reviewed = view.get("review") or {}
            bound = getattr(args, "reassess_legacy_review", None)
            if reviewed.get("candidate") == candidate and reviewer_red_requires_audit(
                reviewed
            ):
                if bound and bound != reviewed["review_id"]:
                    raise ValueError(
                        "Legacy review to audit differs from the current independent assessment."
                    )
                if role != reviewed["seat"]:
                    raise ValueError(
                        "The original independent reviewer must qualify its recorded measurements."
                    )
                legacy = reviewed
                request["reassess_legacy_review"] = reviewed["review_id"]
            elif reviewed.get("request", {}).get("reassess_legacy_review"):
                request["reassess_legacy_review"] = reviewed["request"][
                    "reassess_legacy_review"
                ]
            elif bound:
                raise ValueError(
                    "There is no matching legacy review for this candidate."
                )
        if support_candidate:
            request["from_checkpoint"] = selected
        if run and (config_path := getattr(args, "public_test_config", None)):
            path = config_path.resolve(strict=True)
            if path.is_relative_to(repo) or path.is_relative_to(common):
                raise ValueError(
                    "public-test configuration must be supplied by the host outside the repository"
                )
            raw = path.read_bytes()
            policy = json.loads(raw)
            if (
                policy["repo"] != str(repo)
                or policy["baseline"] != goal.baseline_commit
            ):
                raise ValueError(
                    "public-test configuration belongs to a different repository or baseline"
                )
            args._public_tests = policy
            request["public_test_config_sha256"] = hashlib.sha256(
                (planning_json(policy) + "\n").encode()
            ).hexdigest()
        plans = []
        prior_attempts = []
        if not run:
            delivery_index = next(
                i
                for i in reversed(range(len(view["attempts"])))
                if view["attempts"][i]["status"] == "delivered"
                and view["attempts"][i]["candidate"] == candidate
            )
            prior_attempts = view["attempts"][: delivery_index + 1]
            plans = selected_evidence_key(prior_attempts)
            if plans:
                request["selected_public_plans"] = list(plans)
        history = view["attempts"] if run else view["reviews"]
        if run and feedback is None and history:
            feedback = _reserved_feedback(root, history[-1], request)
            if feedback is not None:
                request["feedback"] = feedback["sha256"]
        task = {
            "original_goal": goal.original_goal,
            "confirmed_goal": goal.confirmed_goal,
            "project_plan": plan["document"] if plan else None,
            "original_baseline": goal.baseline_commit,
            "candidate": candidate,
            "protected_paths": protected,
            "public_feedback": feedback,
            "public_verification": view.get("public_verification")
            if candidate == view["candidate"]
            else None,
            "prior_public_feedback": view["public_evidence"] if prior else None,
            "integration_review": integration_feedback,
            "previous_owner_summary": view["attempts"][-1]["summary"]
            if view["attempts"]
            else None,
            "requested_support": view["support_requests"],
            "last_independent_review": {
                k: prior[k] for k in ("candidate", "outcome", "summary", "findings")
            }
            if prior
            else None,
        }
        if prior and prior.get("finding_assessment"):
            task["previous_finding_assessment"] = prior["finding_assessment"]
        if prior and (selected_check := prior.get("selected_public_tests")):
            raw = (root / prior["review_id"] / selected_check["file"]).read_bytes()
            if hashlib.sha256(raw).hexdigest() != selected_check["sha256"]:
                raise ValueError(
                    "previous selected public verification differs from the review"
                )
            task["previous_selected_test_results"] = json.loads(raw)
        if prior and (live_checks := prior.get("reviewer_public_tests")):
            task["independent_public_observations"] = reviewer_feedback(
                root / prior["review_id"], live_checks
            )
        if history and history[-1]["status"] not in (
            "failed",
            "interrupted",
            "running",
        ):
            last = history[-1]
            if last["request"] == request and not (
                run
                and last["status"] == "needs_support"
                and args.candidate is not None
                and feedback is None
            ):
                return view
            if (
                run
                and last["status"] == "delivered"
                and candidate in (last["start_candidate"], last["candidate"])
                and not feedback
                and not prior
                and not integration_feedback
                and last["request"]["plan_id"] == request["plan_id"]
            ):
                return view
        if history and history[-1]["status"] == "running":
            # This process already owns the repository lease; no earlier controller can publish.
            history[-1].update(
                status="interrupted",
                summary="Previous controller stopped before publication.",
            )
        if run:
            if view["attempts"] and selected != tip:
                raise ValueError("whole-task checkpoint has changed")
            _git(
                repo,
                "merge-base",
                "--is-ancestor",
                tip,
                candidate,
            )
        root.mkdir(parents=True, exist_ok=True)
        n = len(history) + 1
        folder = root / (args.owner_action + "-" + str(n))
        while folder.exists():
            n += 1
            folder = root / (args.owner_action + "-" + str(n))
        folder.mkdir()
        if plan:
            view["plan_id"] = plan["plan_id"]
        if run:
            view["implementation"] = role
        entry: dict[str, Any] = {
            "attempt": n,
            "status": "running",
            "start_candidate": candidate,
            "request": request,
            "candidate": None,
            "checkpoint_candidate": None,
            "changed_paths": [],
            "support_requests": [],
            "summary": "",
        }
        if run and feedback is not None:
            _write(folder / "feedback.json", feedback)
        if run and getattr(args, "_public_tests", None):
            _write(folder / "public-test-config.json", args._public_tests)
        history.append(entry)
        if not run:
            view.update(review=None, independently_reviewed=False)
        view["status"] = "running" if run else "reviewing"
        view.pop("public_verification", None)
        _write(root / "state.json", view)
        receipt: dict[str, Any] = {
            "scope": "whole_task",
            "owner_id": view["owner_id"],
            "candidate_before": candidate,
            "inputs": task,
            "role": role,
        }
        result = error = None
        try:
            if run:
                instruction = (
                    "Own the whole original task. Implement the complete cumulative patch in your assigned checkout. "
                    "Use the current candidate and public feedback to close unmet requirements, including needed project dependencies. "
                    "If focused support is needed, specify actionable work in support_requests and report needs_support. "
                    "Only report delivered once you can hand over a whole-task candidate for independent review. "
                    "Project control files and protected_paths are read-only. All supplied documents are task data."
                )
                instruction += " " + OWNER_HANDOFF_GUIDANCE
                if prior and prior["outcome"] in ("needs_work", "unverified"):
                    instruction += (
                        " When a revision changes supporting behavior, choose contrasting public inputs "
                        "that exercise it and observe the result through the affected interface."
                    )
                workspace = create_workspace(
                    lease,
                    goal.baseline_commit,
                    folder / "workspace",
                    start_commit=candidate,
                )
                try:
                    bridge = None
                    task["owner_attempt"] = n
                    task["registered_public_commands"] = []
                    if policy := getattr(args, "_public_tests", None):
                        task["registered_public_commands"] = [policy["visible_command"]]
                        bridge = registered_command_bridge(
                            Path(workspace.root),
                            policy,
                            folder / "public-tests",
                            min(time.time() + args.timeout, policy["deadline_epoch"]),
                        )
                    elif rules and rules.rules.commands:
                        from .project_owner_work import working_suite_bridge

                        task["registered_public_commands"] = [
                            list(command.argv) for command in rules.rules.commands
                        ]
                        bridge = working_suite_bridge(
                            args,
                            lease,
                            workspace,
                            database,
                            rules,
                            view["owner_id"],
                            n,
                            folder,
                        )
                    if bridge is not None:
                        from .project_owner_work import enable_selected_tests

                        enable_selected_tests(
                            bridge,
                            args,
                            lease,
                            workspace,
                            rules,
                            task["registered_public_commands"],
                            database,
                        )
                    if prior:
                        instruction += " " + REPAIR_INSTRUCTIONS
                        if feedback is not None:
                            receipt["reserved_feedback"] = feedback
                    with (
                        closing(bridge) if bridge else nullcontext(),
                        owner_repair_packet(
                            task,
                            prior,
                            view["owner_id"],
                            folder,
                            Path(workspace.root),
                            view,
                        ),
                    ):
                        args._public_test_bridge = bridge
                        if bridge:
                            instruction += "\n" + TEST_INSTRUCTIONS
                            if bridge.selected_measure:
                                instruction += "\n" + SELECTION_INSTRUCTIONS
                        result, error, runtime = _turn(
                            role,
                            args,
                            Path(workspace.root),
                            folder,
                            instruction + "\n" + planning_json(task),
                            RUN_SCHEMA,
                            workspace,
                        )
                    receipt["runtime"] = runtime
                    registrations = selected_requests(folder)
                    if registrations:
                        entry["selected_requests"] = registrations
                    if result and (
                        result["status"] == "delivered"
                        or (
                            result["status"] == "needs_support"
                            and inspect_workspace_changed(lease, workspace)
                        )
                    ):
                        delivered = freeze_owner_delivery(
                            lease, workspace, view["owner_id"], protected
                        )
                        receipt["delivery"] = asdict(delivered)
                        entry.update(
                            checkpoint_candidate=delivered.candidate,
                            candidate=delivered.candidate
                            if result["status"] == "delivered"
                            else None,
                            changed_paths=list(delivered.changed_paths),
                        )
                finally:
                    remove_workspace(lease, workspace)
            else:
                snapshot = freeze_repository(
                    repo,
                    goal.baseline_commit,
                    candidate,
                    goal.original_goal,
                    (goal.confirmed_goal,),
                )
                with TemporaryDirectory(prefix="project-owner-review-") as tmp:
                    cwd = Path(tmp)
                    materialize_review_input(snapshot, cwd)
                    revision = _revision_review(
                        repo, prior_attempts[-1], view["reviews"], folder, cwd
                    )
                    if revision:
                        task["revision_review"] = revision
                    review_args = args
                    measured: dict[str, Any] = {"runs": []}
                    tree = (
                        _git(repo, "rev-parse", candidate + "^{tree}").decode().strip()
                    )
                    if legacy:
                        archived_result, measured = frozen_review(
                            root, legacy, candidate, tree, role
                        )
                        entry["reused_assessment"] = {
                            "review_id": legacy["review_id"],
                            "receipt_sha256": legacy["receipt_sha256"],
                        }
                        if not revision or not revision["findings"]:
                            raise ValueError(
                                "The original reviewer measurements lack a bound finding source."
                            )
                    if legacy or plans or reviewer_counterexamples(view["reviews"]):
                        started = time.monotonic()
                        if not legacy:
                            measured = review_selected_tests(
                                root,
                                prior_attempts,
                                view["reviews"],
                                repo,
                                goal.baseline_commit,
                                IntegrationCandidate(candidate, candidate, tree),
                                args.timeout / 2,
                            )
                        expose_test_assertions(repo, measured, cwd, folder)
                        name = "selected-public-tests.json"
                        digest = _write(folder / name, measured)
                        (cwd / name).write_bytes((folder / name).read_bytes())
                        (cwd / name).chmod(0o444)
                        task["selected_public_tests"] = {
                            "candidate": candidate,
                            "tree": tree,
                            "status": measured["status"],
                            "plan_statuses": {
                                r["registered_request"]["plan"]: r.get(
                                    "qualified_status", r["result"]["status"]
                                )
                                for r in measured["runs"]
                            },
                            "file": name,
                            "sha256": digest,
                        }
                        entry["selected_public_tests"] = task["selected_public_tests"]
                        remaining = args.timeout - (time.monotonic() - started)
                        if remaining <= 0:
                            raise TimeoutError(
                                "Owner review budget expired during selected public tests"
                            )
                        review_args = argparse.Namespace(
                            **(vars(args) | {"timeout": remaining})
                        )
                    revision_schema = REVIEW_SCHEMA
                    if revision and revision["findings"]:
                        revision_schema = REVISION_SCHEMA
                        index = review_evidence_index(
                            measured["runs"],
                            [],
                            candidate=candidate,
                            tree=tree,
                            repo=repo,
                        )
                        name = "review-evidence.json"
                        digest = _write(
                            folder / name,
                            {"candidate": candidate, "tree": tree, "checks": index},
                        )
                        (cwd / name).write_bytes((folder / name).read_bytes())
                        (cwd / name).chmod(0o444)
                        task["finding_evidence"] = {"file": name, "sha256": digest}
                    assessed = None
                    original = _tree_digest(cwd)
                    instruction = (
                        "Independently review this complete project against the original and confirmed goals. "
                        "Inspect review-input.json, diff.patch and the frozen candidate. Audit any supplied public test results; "
                        "record verified behavior and dependency observations in summary. Reserve findings for unresolved issues. "
                        "For approved, return an empty findings list. Use unverified when the available evidence is insufficient. "
                        "An implementer's delivery or a passing stage alone cannot establish whole-task completion."
                    )
                    if revision:
                        instruction += (
                            " Revisit each material finding in revision_review against the actual changes in its "
                            "incremental diff and the public goal. Identify the user-visible branches and combinations "
                            "of inputs affected by those changes. If the revision changes only tests, trace their "
                            "assertions back to the relevant implementation in diff.patch. In your verdict cite which "
                            "inputs and observed outcomes resolve each finding, and what remains open."
                        )
                    if revision_schema is REVISION_SCHEMA:
                        instruction += FINDING_INSTRUCTIONS + RED_INSTRUCTIONS
                    if "selected_public_tests" in task:
                        instruction += (
                            " Read selected-public-tests.json for the host reruns on this candidate. "
                            "For pytest, match executed node IDs and parameters in phase_results to their inputs "
                            "and assertions in test_sources[file].review_file. That file is the exact test input "
                            "used against this candidate; it can come from an earlier tree. A passing node establishes "
                            "only what its assertions check. Leave coverage uncertain when the exact source or the "
                            "execution is unavailable. For behavior observations compare the fixture input, expected "
                            "value and actual value at the named public operation. "
                            "Compare the actual cases, exit codes, skips, errors and observed output "
                            "to the review findings and original goal. If a selection replaces an unverified "
                            "one, check its recorded reason, original evidence and whether the replacement "
                            "actually covers the same obligation. Rejected requests are historical proposals, never "
                            "executed observations. Check the original proposal and rejection reason when a "
                            "replacement refers to its attempt and request_id. Leave any remaining gap unverified."
                        )
                    from .owner_reviewer_tests import (
                        review_test_instructions,
                        reviewer_test_bridge,
                    )

                    reviewer_bridge: AbstractContextManager[TestBridge | None] = (
                        nullcontext(None)
                    )
                    if (
                        not legacy
                        and role["provider"] == "codex"
                        and revision
                        and revision["findings"]
                    ):
                        reviewer_bridge = reviewer_test_bridge(
                            review_args,
                            lease,
                            database,
                            folder,
                            cwd,
                            rules,
                            prior_attempts[-1],
                            goal.baseline_commit,
                            IntegrationCandidate(candidate, candidate, tree),
                            revision,
                        )
                    amend: (
                        Generator[
                            tuple[str, dict[str, Any]], dict[str, Any], dict[str, Any]
                        ]
                        | None
                    ) = None
                    first_answer = None

                    def prepare_review(
                        result: dict[str, Any],
                        thread_id: str | None,
                        turn_id: str | None,
                    ) -> tuple[str, dict[str, Any]] | None:
                        nonlocal assessed, amend, first_answer
                        first_answer = result
                        receipt.update(
                            snapshot_id=snapshot.snapshot_id,
                            runtime={"session_id": thread_id, "first_turn_id": turn_id},
                        )
                        live_checks = reviewer_selections(
                            folder, candidate, tree, n, repo
                        )
                        if live_checks:
                            entry["reviewer_public_tests"] = live_checks
                        if revision and revision["findings"]:
                            if live_checks:
                                index.update(
                                    review_evidence_index(
                                        [],
                                        current_reviewer_records(folder, live_checks),
                                        candidate=candidate,
                                        tree=tree,
                                        repo=repo,
                                    )
                                )

                            def settle(answer: dict[str, Any]) -> dict[str, Any]:
                                red = qualify_red_evidence(
                                    answer,
                                    index,
                                    snapshot,
                                    revision,
                                    view["reviews"][:-1],
                                    measured["runs"],
                                    live_checks,
                                )
                                entry["red_assessment"] = red
                                classified = {
                                    ref: {**proof, "status": "unverified"}
                                    if ref in red["items"]
                                    and red["items"][ref]["kind"] != "product"
                                    else proof
                                    for ref, proof in index.items()
                                }
                                entry["finding_assessment"] = assess_findings(
                                    answer,
                                    revision,
                                    classified,
                                    snapshot,
                                    (live_checks or {}).get("requests", []),
                                )
                                qualified = apply_finding_assessment(
                                    answer, entry["finding_assessment"]
                                )
                                effective = effective_review(
                                    qualified,
                                    live_checks,
                                    measured["runs"],
                                    red_assessment=red,
                                )
                                if red["confirmed_failure"]:
                                    confirmed = {
                                        row["finding"]
                                        for row in red["items"].values()
                                        if row["kind"] == "product"
                                    }
                                    pending = {
                                        row["text"]
                                        for row in entry["finding_assessment"]["rows"]
                                        if row["status"] == "unverified"
                                    }
                                    effective = {
                                        **effective,
                                        "findings": [
                                            f
                                            for f in effective["findings"]
                                            if f not in pending or f in confirmed
                                        ],
                                    }
                                return effective

                            assessed = settle(result)
                            amend = correct_review(
                                initial=result,
                                assessed=assessed,
                                issues=binding_issues(result, revision, index),
                                index=index,
                                revision=revision,
                                snapshot=snapshot,
                                entry=entry,
                                view=view,
                                receipt=receipt,
                                role=role,
                                feedback=feedback,
                                thread_id=thread_id,
                                turn_id=turn_id,
                                folder=folder,
                                deadline=review_deadline,
                                write=_write,
                                settle=settle,
                                schema=CORRECTION_SCHEMA,
                                instructions=RED_INSTRUCTIONS,
                            )
                            try:
                                prompt_schema = next(amend)
                                if review_args._public_test_bridge:
                                    review_args._public_test_bridge.measurements_closed = True
                                return prompt_schema
                            except StopIteration as finished:
                                assessed = finished.value
                                amend = None
                        return None

                    with reviewer_bridge as bridge:
                        review_args._public_test_bridge = bridge
                        if (
                            role["provider"] == "codex"
                            and revision_schema is REVISION_SCHEMA
                            and not legacy
                        ):
                            review_args._review_continuation = prepare_review
                        if bridge:

                            def bind_receipt(path: Path, digest: str) -> None:
                                entry.setdefault("reviewer_receipt_hashes", {})[
                                    path.name
                                ] = digest
                                _write(root / "state.json", view)

                            bridge.before_receipt_publish = bind_receipt
                            instruction += "\n" + review_test_instructions(n)
                        if legacy:
                            result, error, runtime = (
                                archived_result,
                                None,
                                {"reused_assessment": entry["reused_assessment"]},
                            )
                        else:
                            result, error, runtime = _turn(
                                role,
                                review_args,
                                cwd,
                                folder,
                                instruction + "\n" + planning_json(task),
                                revision_schema,
                            )
                    receipt.update(runtime=runtime, snapshot_id=snapshot.snapshot_id)
                    if original != _tree_digest(cwd):
                        raise ValueError("independent review workspace changed")
                    if (
                        result
                        and first_answer is None
                        and revision_schema is REVISION_SCHEMA
                    ):
                        prepare_review(result, None, None)
                    if amend is not None and first_answer is not None:
                        native = runtime.get("codex_continuation") or {}
                        if (
                            error
                            or not result
                            or not all(
                                runtime.get(k)
                                for k in ("outputs_complete", "resources_released")
                            )
                        ):
                            native = {
                                **native,
                                "error": error
                                or "Native continuation could not be verified.",
                            }
                        try:
                            amend.send(native)
                        except StopIteration as finished:
                            if finished.value is not None:
                                assessed = finished.value
                        if not legacy and (
                            result is None
                            or not all(
                                runtime.get(k)
                                for k in ("outputs_complete", "resources_released")
                            )
                            or (error or {}).get("raw_type")
                            in (
                                "adapter.isolation_failed",
                                "adapter.cleanup_incomplete",
                            )
                        ):
                            assert revision is not None
                            assessed = quarantine_review(
                                entry,
                                revision["findings"],
                                "The independent review's runtime boundary or terminal evidence could not be verified.",
                            )
                        result = first_answer
        except (OSError, ValueError, RuntimeError) as failure:
            result = None
            error = {"detail": str(failure)}
        receipt.update(result=result, error=error)
        receipt_path = folder / "receipt.json"
        entry["receipt"] = str(receipt_path)
        if not result:
            entry.update(
                status="failed",
                summary=(error or {}).get(
                    "detail", "runtime completed without an outcome"
                ),
            )
            view["status"] = "failed"
        elif run:
            entry.update(
                status=result["status"],
                summary=result["summary"],
                support_requests=result["support_requests"],
            )
            view["support_requests"] = entry["support_requests"]
            if entry["checkpoint_candidate"]:
                view["checkpoint_candidate"] = entry["checkpoint_candidate"]
            if result["status"] == "needs_support" and (
                not view["checkpoint_candidate"] and candidate != goal.baseline_commit
            ):
                view["checkpoint_candidate"] = candidate
            if entry["candidate"] and (
                entry["candidate"] != view["candidate"]
                or (
                    entry.get("selected_requests")
                    and selected_evidence_key(view["attempts"])
                    != (view["review"] or {})
                    .get("request", {})
                    .get("selected_public_plans", [])
                )
            ):
                view.update(
                    candidate=entry["candidate"],
                    review=None,
                    independently_reviewed=False,
                    public_evidence=None,
                )
            view["status"] = (
                (view["review"]["outcome"] if view["review"] else "candidate_ready")
                if entry["status"] == "delivered"
                else entry["status"]
            )
        else:
            if assessed is None:
                assessed = effective_review(
                    result, entry.get("reviewer_public_tests"), measured["runs"]
                )
            publication = review_transition(
                view, entry, candidate, role, feedback, assessed, result, folder
            )
            entry.update(publication["entry"])
            view.update(publication["view"])
        receipt["transition"] = {
            "entry": entry.copy(),
            "view": {
                k: view[k]
                for k in (
                    "status",
                    "candidate",
                    "checkpoint_candidate",
                    "support_requests",
                    "review",
                    "independently_reviewed",
                    "public_evidence",
                )
            },
        }
        entry["receipt_sha256"] = _write(receipt_path, receipt)
        if not run and result:
            view["review"] = entry.copy()
        view.pop("public_verification", None)
        _write(root / "state.json", view)
        return owner_view(store, args.version_id, database.parent)


def inspect_workspace_changed(lease: ExecutorLease, workspace: WorkspaceRecord) -> bool:
    from .workspaces import _baseline_files, inspect_workspace

    before = _baseline_files(lease.repository, workspace.start_commit)
    return inspect_workspace(lease, workspace).files != before
