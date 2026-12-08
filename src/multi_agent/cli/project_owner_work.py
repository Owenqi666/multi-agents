"""Run the confirmed goal through its owner, public checks and independent reviewer."""

import argparse
import asyncio
import hashlib
import json
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

from multi_agent.adapters.public_test_bridge import CONSOLE_OUTPUT_BYTES, TestBridge
from multi_agent.core.integration import IntegrationCandidate
from multi_agent.core.planning import planning_json
from multi_agent.core.tasks import FrozenProjectRules
from multi_agent.core.whole_task_flow import selected_verification_passed
from multi_agent.core.workspaces import WorkspaceRecord
from multi_agent.store.project_store import ProjectStore

from .integration_tests import (
    execute_integration_tests,
    inspect_integration_test_result,
)
from .owner_binding_correction import recover_binding
from .owner_selected_review import reviewer_red_requires_audit
from .project_consult import consult
from .project_owner import (
    _coordinates,
    _role,
    _root,
    _write,
    dispatch_owner,
    owner_view,
)
from .snapshot import _git
from .task_cli import _interruptible
from .task_inputs import MissingProjectRules, freeze_project_rules
from .task_test_context import capture_task_test_policy
from .workspaces import (
    DeliveryRejected,
    ExecutorLease,
    executor_lock,
    snapshot_owner_test_tree,
)


def add_work_parser(commands: Any) -> None:
    parser = commands.add_parser(
        "work", help="implement, test and independently review the whole goal"
    )
    parser.add_argument("version_id")
    for name in ("implementation", "seat", "advisor"):
        parser.add_argument(
            "--" + name,
            nargs=3,
            required=name == "seat",
            metavar=("PROVIDER", "MODEL", "EFFORT"),
        )
    parser.add_argument("--candidate", help="expected current checkpoint when resuming")
    parser.add_argument("--feedback", type=Path)
    parser.add_argument(
        "--timeout", type=float, default=3600, help="total wall-clock budget in seconds"
    )
    parser.add_argument("--grace", type=float, default=2)
    parser.add_argument("--codex-bin", default="codex")
    parser.add_argument("--claude-bin", default="claude")
    parser.add_argument("--tool-directory", action="append", default=[])
    parser.add_argument("--runtime-read-path", action="append", default=[])


class _PauseWork(Exception):
    """The current candidate remains available while a non-code issue needs attention."""


def _public_check(
    args: argparse.Namespace,
    view: dict[str, Any],
    repo: Path,
    database: Path,
    seconds: float,
) -> dict[str, Any]:
    sha = view["candidate"]
    try:
        rules = freeze_project_rules(repo, view["baseline"])
    except MissingProjectRules as error:
        return {"status": "unverified", "candidate": sha, "reason": str(error)}
    if not rules.rules.commands:
        return {
            "status": "unverified",
            "candidate": sha,
            "reason": "No public checks registered at the goal baseline",
        }
    receipt = next(
        item
        for item in reversed(view["attempts"])
        if item["status"] == "delivered" and item["candidate"] == sha
    )
    delivery = json.loads(Path(receipt["receipt"]).read_bytes())["delivery"]
    candidate = IntegrationCandidate(delivery["ref"], sha, delivery["tree"])
    with executor_lock(repo) as lease:

        async def execute(stop: asyncio.Event) -> dict[str, Any]:
            return await _run_public_suite(
                args,
                lease,
                database,
                rules,
                view["owner_id"],
                receipt["attempt"],
                candidate,
                database.parent / ("owner-tests-" + uuid4().hex),
                seconds,
                stop,
                preview=False,
            )

        tested, interrupted = asyncio.run(_interruptible(execute))
        if interrupted and not tested.get("timed_out"):
            raise KeyboardInterrupt
        return tested


async def _run_public_suite(
    args: argparse.Namespace,
    lease: ExecutorLease,
    database: Path,
    rules: FrozenProjectRules,
    owner_id: str,
    attempt: int,
    candidate: IntegrationCandidate,
    root: Path,
    seconds: float,
    stop: asyncio.Event,
    *,
    preview: bool,
) -> dict[str, Any]:
    timed_out = False

    def expire() -> None:
        nonlocal timed_out
        timed_out = True
        stop.set()

    timer = asyncio.get_running_loop().call_later(seconds, expire)
    try:
        policy = capture_task_test_policy(
            args.codex_bin,
            timeout=seconds,
            grace=args.grace,
            tool_directories=tuple(getattr(args, "tool_directory", ())),
            runtime_read_paths=tuple(getattr(args, "runtime_read_path", ())),
        )
        binding: dict[str, Any] = {
            "integration_id": owner_id,
            "attempt": attempt,
            "lease": lease,
            "database": database,
            "root": root,
            "candidate": candidate,
            "rules": rules,
            "policy": policy,
        }
        result = await execute_integration_tests(**binding, stop=stop)
        if result.status == "succeeded":
            inspect_integration_test_result(result, **binding)
            status = "passed"
        else:
            status = (
                "failed"
                if any(
                    c.qualified and c.exit_code not in (None, 0)
                    for c in result.commands
                )
                else "unverified"
            )
        rows = []
        remaining = CONSOLE_OUTPUT_BYTES
        for item in result.commands:
            row: dict[str, Any] = {
                "name": item.command.name,
                "exit_code": item.exit_code,
                "qualified": item.qualified,
                "manifest": item.manifest_path,
                "sha256": item.manifest_sha256,
            }
            if preview:
                row["argv"] = list(item.command.argv)
            if item.qualified and (item.exit_code or preview) and item.manifest_path:
                for name in ("stdout", "stderr"):
                    with (Path(item.manifest_path).parent / (name + ".bin")).open(
                        "rb"
                    ) as stream:
                        limit = min(4096, remaining) if preview else 4096
                        stream.seek(max(0, stream.seek(0, 2) - limit))
                        output = stream.read()
                        row[name] = output.decode(errors="replace")
                        remaining -= len(output)
            rows.append(row)
        return {
            "candidate": candidate.commit,
            "status": status,
            "commands": rows,
            "reason": result.reason,
            **({"timed_out": True} if timed_out else {}),
        }
    except (ValueError, OSError) as error:
        return {
            "candidate": candidate.commit,
            "status": "unverified",
            "reason": str(error),
        }
    finally:
        timer.cancel()


def working_suite_bridge(
    args: argparse.Namespace,
    lease: ExecutorLease,
    workspace: WorkspaceRecord,
    database: Path,
    rules: FrozenProjectRules,
    owner_id: str,
    attempt: int,
    folder: Path,
) -> TestBridge:
    """Measure the actual pending edits without handing an intermediate tree to the reviewer."""
    directory = folder / "public-tests"
    deadline = time.time() + args.timeout

    async def measure(token: str, left: float) -> dict[str, Any]:
        try:
            candidate = snapshot_owner_test_tree(lease, workspace, rules)
        except DeliveryRejected as error:
            return {"exit_code": 125, "output": str(error), "status": "unverified"}
        checked = await _run_public_suite(
            args,
            lease,
            database,
            rules,
            owner_id,
            attempt,
            candidate,
            database.parent / ("owner-tests-" + uuid4().hex),
            max(0.01, deadline - time.time()),
            asyncio.Event(),
            preview=True,
        )
        return _suite_feedback(checked)

    return TestBridge(Path(workspace.root), directory, deadline, measure)


def _suite_feedback(checked: dict[str, Any]) -> dict[str, Any]:
    rows = checked.get("commands", [])
    code = None
    if checked["status"] == "passed":
        code = 0
    elif checked["status"] == "failed":
        code = next(
            (r["exit_code"] for r in rows if r["qualified"] and r["exit_code"]), None
        )
    return {
        **checked,
        "exit_code": code,
        "output": "\n".join(
            r[k] for r in rows for k in ("stdout", "stderr") if r.get(k)
        )
        or checked.get("reason")
        or "",
    }


def _reviewed_public_check(
    root: Path, review: dict[str, Any], view: dict[str, Any]
) -> dict[str, Any] | None:
    """Reuse a completed project suite only if the recorded review saw the identical receipt."""
    check = view.get("public_verification")
    if (
        not isinstance(check, dict)
        or check.get("candidate") != review["candidate"]
        or check.get("status") not in ("passed", "failed")
    ):
        return None
    raw = (root / f"review-{review['attempt']}" / "receipt.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != review["receipt_sha256"]:
        raise ValueError(
            "Original independent review receipt differs from its recorded digest."
        )
    reviewed = json.loads(raw)["inputs"].get("public_feedback")
    if reviewed and reviewed.get("candidate") == review["candidate"]:
        data = json.loads(reviewed["text"])
        if isinstance(data, dict) and data.get("public_test") == check:
            return check
    return None


def run_work(
    args: argparse.Namespace, store: ProjectStore, database: Path
) -> dict[str, Any]:
    from multi_agent.core.whole_task_flow import (
        reviewer_correction_pending,
        run_owner_flow,
        specialist_failure,
    )

    from .project_cli import _validate_timing

    _validate_timing(args)
    goal, _ = _coordinates(store, args.version_id)
    repo = Path(goal.repository)
    initial = owner_view(store, args.version_id, database.parent)
    if initial["status"] == "reviewing":
        with executor_lock(repo):
            initial = owner_view(store, args.version_id, database.parent)
            if recover_binding(_root(database.parent, goal), initial, _write):
                initial = owner_view(store, args.version_id, database.parent)
    start = (
        initial.get("checkpoint_candidate")
        or initial["candidate"]
        or initial["baseline"]
    )
    if args.candidate and args.candidate != start:
        raise ValueError(
            "whole-task checkpoint changed; read the current goal before resuming"
        )
    selected = (
        _role(args.implementation, True)
        if args.implementation
        else initial["implementation"]
    )
    if initial["implementation"] and initial["implementation"] != selected:
        raise ValueError(
            "Subsequent runs retain the original implementation model and effort"
        )
    owner_model = selected and selected["model"]
    if not owner_model or args.seat[1] == owner_model:
        raise ValueError("select a task owner and a different independent review model")
    if (initial.get("review") or {}).get(
        "candidate"
    ) == start and reviewer_correction_pending(initial.get("review") or {}):
        return {
            **initial,
            "workflow_outcome": "open",
            "workflow_note": "Independent review still needs verified evidence for this delivery.",
        }
    previous = initial.get("review") or {}
    legacy_review = (
        previous
        if not args.feedback
        and start == previous.get("candidate") == initial["candidate"]
        and (initial.get("attempts") or [{}])[-1].get("status") == "delivered"
        and reviewer_red_requires_audit(previous)
        else None
    )
    deadline = time.monotonic() + float(args.timeout)

    def remaining() -> float:
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise _PauseWork("The wall-clock budget ended")
        return seconds

    with TemporaryDirectory(dir=database.parent, prefix="owner-work-") as temporary:
        folder = Path(temporary)
        first = True

        def invoke(
            action: str, sha: str, feedback: dict[str, Any] | None
        ) -> dict[str, Any]:
            path = args.feedback if action == "run" and first else None
            if feedback is not None:
                path = folder / (action + ".json")
                path.write_text(planning_json(feedback))
            options = vars(args) | {
                "owner_action": action,
                "candidate": sha,
                "feedback": path,
                "review": None,
                "timeout": remaining() * (0.65 if action == "run" else 0.8),
            }
            return dispatch_owner(argparse.Namespace(**options), store, database)

        def implement(sha: str, feedback: dict[str, Any] | None) -> dict[str, Any]:
            nonlocal first
            if (
                first
                and not args.feedback
                and initial["attempts"]
                and (
                    (
                        initial["status"] == "needs_support"
                        and initial["support_requests"]
                    )
                    or (
                        sha == initial["candidate"]
                        and (
                            legacy_review
                            or initial["status"] not in ("needs_work", "unverified")
                        )
                        and initial["attempts"][-1]["status"] == "delivered"
                    )
                )
            ):
                # An earlier explicit delivery can be tested again, including after an interrupted review.
                view = (
                    initial
                    if initial["status"] == "needs_support"
                    else {**initial, "status": "candidate_ready"}
                )
            else:
                view = invoke("run", sha, feedback)
            first = False
            return view

        def support(sha: str, questions: list[str]) -> dict[str, Any]:
            if not args.advisor:
                raise _PauseWork(
                    "The owner requested assistance; select a support advisor or supply feedback"
                )
            prompt = folder / "question.txt"
            prompt.write_text(goal.confirmed_goal + "\n\n" + "\n".join(questions))
            options = vars(args) | {
                "repo": repo,
                "baseline": sha,
                "original_goal": prompt,
                "project_id": goal.project_id,
                "consultation_id": None,
                "advisor": [args.advisor],
                "timeout": remaining() * 0.5,
            }
            response = consult(argparse.Namespace(**options), database.parent)
            if response["status"] != "succeeded":
                failure = specialist_failure(response, sha, questions, goal.project_id)
                if failure is not None:
                    return failure
                raise _PauseWork(
                    "The support consultation did not complete: "
                    + response["consultation_id"]
                )
            return {
                "candidate": sha,
                "consultation_id": response["consultation_id"],
                "answer": response["draft"],
            }

        def verify_review(
            view: dict[str, Any], advice: dict[str, Any] | None
        ) -> tuple[bool, dict[str, Any]]:
            nonlocal legacy_review
            sha = view["candidate"]
            root = _root(database.parent, goal)
            tested = (
                _reviewed_public_check(root, legacy_review, initial)
                if legacy_review
                else None
            )
            legacy_review = None
            if tested is None:
                tested = _public_check(args, view, repo, database, remaining() * 0.5)
                with executor_lock(repo):
                    (root / "checks").mkdir(exist_ok=True)
                    _write(root / "checks" / (sha + ".json"), tested)
            evidence = {"candidate": sha, "public_test": tested, "specialist": advice}
            reviewed = invoke("review", sha, evidence)
            review = reviewed.get("review") or {}
            if review.get("candidate") != sha or reviewed["status"] == "failed":
                raise _PauseWork("The independent review did not complete")
            if tested["status"] == "unverified" and review["outcome"] != "needs_work":
                raise _PauseWork(tested["reason"] or "Public verification remains open")
            approved = (
                tested["status"] == "passed"
                and review["outcome"] == "approved"
                and selected_verification_passed(review)
            )
            return approved, {
                **evidence,
                **(
                    {"next_actor": "reviewer"}
                    if reviewer_correction_pending(review)
                    else {}
                ),
                "review": {
                    "outcome": review["outcome"],
                    "summary": review["summary"],
                    "findings": review["findings"],
                },
            }

        def validate_progress(parent: str, child: str) -> None:
            _git(repo, "merge-base", "--is-ancestor", parent, child)

        def tree_of(sha: str) -> str:
            return _git(repo, "rev-parse", sha + "^{tree}").decode().strip()

        try:
            run_owner_flow(
                baseline=initial["baseline"],
                start=start,
                implement=implement,
                support=support,
                verify_review=verify_review,
                publish=lambda view: None,
                tree_of=tree_of,
                validate_progress=validate_progress,
            )
            detail = None
        except _PauseWork as reason:
            detail = str(reason)
    view = owner_view(store, args.version_id, database.parent)
    verified = view.get("public_verification") or {}
    review = view.get("review") or {}
    completed = bool(
        view["status"] == "approved"
        and view["candidate"]
        and view.get("checkpoint_candidate") == view["candidate"]
        and verified.get("candidate") == view["candidate"]
        and verified.get("status") == "passed"
        and review.get("candidate") == view["candidate"]
        and review.get("outcome") == "approved"
        and selected_verification_passed(review)
        and not detail
    )
    return {
        **view,
        "workflow_outcome": "checks_and_review_passed" if completed else "open",
        "workflow_note": detail,
    }


def selection_runtime_for_project(
    args: argparse.Namespace,
    lease: ExecutorLease,
    database: Path,
    owner_root: Path,
    commands: list[list[str]],
    policy: dict[str, Any],
) -> dict[str, Any] | None:
    """Use the same registered runtime and read grants for owners and independent reviewers."""
    from .owner_selected_tests import selected_runtime

    runtime = selected_runtime(
        commands,
        policy.get("runtime_read_paths", getattr(args, "runtime_read_path", ())),
        policy.get("forbidden_runtime_paths", ()),
        pytest_options=policy.get("selected_pytest_options", ()),
        tool_directories=getattr(args, "tool_directory", ()),
    )
    if runtime and not policy:
        # The normal project bridge applies its existing test policy to every runtime
        # grant. Do not let a registered command imply a read grant on the project DB,
        # original checkout, home or credentials.
        capture_task_test_policy(
            args.codex_bin,
            timeout=args.timeout,
            grace=args.grace,
            tool_directories=tuple(getattr(args, "tool_directory", ())),
            runtime_read_paths=tuple(getattr(args, "runtime_read_path", ())),
        )
        runtime["forbidden_runtime_paths"] = [
            str(lease.source),
            str(database),
            str(owner_root),
            *(
                str(Path.home() / n)
                for n in (".codex", ".claude", ".ssh", ".aws", ".config")
            ),
        ]
        paths = [
            Path(runtime["python"]).parent.parent,
            *map(Path, runtime["runtime_read_paths"]),
        ]
        if any(
            (
                Path.home().resolve().is_relative_to(path)
                or any(
                    path.is_relative_to(blocked) or Path(blocked).is_relative_to(path)
                    for blocked in runtime["forbidden_runtime_paths"]
                )
            )
            for path in paths
        ):
            return None
    return runtime


def enable_selected_tests(
    bridge: TestBridge,
    args: argparse.Namespace,
    lease: ExecutorLease,
    workspace: WorkspaceRecord,
    rules: FrozenProjectRules | None,
    commands: list[list[str]],
    database: Path,
) -> None:
    """Use the same owner's bridge interval and frozen runtime for a structured selection."""
    from .owner_selected_tests import run_selected_tests

    policy = getattr(args, "_public_tests", {}) or {}
    runtime = selection_runtime_for_project(
        args, lease, database, bridge.archive.parent.parent, commands, policy
    )
    if runtime is None:
        return

    async def measure(selection: dict[str, Any], left: float) -> dict[str, Any]:
        try:
            candidate = snapshot_owner_test_tree(
                lease,
                workspace,
                rules,
                extra_protected=tuple(
                    pattern
                    for p in policy.get("protected_paths", ())
                    if p != ".git"
                    for pattern in (p, p + "/**")
                ),
            )
        except DeliveryRejected as error:
            return {
                "kind": "rejected_public_selection",
                "exit_code": None,
                "status": "unverified",
                "output": str(error),
            }
        result = await asyncio.to_thread(
            run_selected_tests,
            repo=lease.repository,
            baseline=workspace.task_baseline,
            candidate=candidate,
            selection=selection,
            runtime=runtime,
            seconds=min(left, max(0, bridge.deadline_epoch - time.time())),
        )

        if result.get("kind") == "selected_public_tests":
            # Preserve the exact source used by a live selection even if Sol edits
            # again before delivering. The private repository owns its evidence ref.
            ref = f"refs/multi-agent/selected-tests/{candidate.commit}"
            _git(lease.repository, "update-ref", "--no-deref", ref, candidate.commit)
            result["source_ref"] = ref
        return result

    bridge.selected_measure = measure
