"""Run the confirmed goal through its owner, public checks and independent reviewer."""

import argparse
import asyncio
import os
import time
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from uuid import uuid4

from multi_agent.adapters.codex_isolation import default_codex
from multi_agent.adapters.project_advisor import ADVICE_PROMPT_VERSION
from multi_agent.adapters.public_test_bridge import CONSOLE_OUTPUT_BYTES, TestBridge
from multi_agent.core.dispatch import OwnerScope
from multi_agent.core.integration import IntegrationCandidate
from multi_agent.core.model_policy import FLAGSHIP, require_flagship
from multi_agent.core.planning import PlanningRequest, planning_hash, planning_json
from multi_agent.core.task_execution import task_execution_value
from multi_agent.core.tasks import FrozenProjectRules
from multi_agent.core.workspaces import WorkspaceRecord
from multi_agent.store.project_store import ProjectStore

from .integration_tests import (
    execute_integration_tests,
    inspect_integration_test_result,
)
from .owner_evidence import OwnerChanged, delivered_attempts, owner_version
from .owner_records import (
    SUITE_STOP_NOTE,
    SUITE_STOP_RECORD,
    attempt_folder,
    read_receipt,
    read_record,
    release_suite,
    suite_unconfirmed,
)
from .owner_records import write_record as _write
from .owner_selected_review import review_progress_key
from .owner_suite_history import suite_history
from .project_consult import advisor_stop, consult, recover_support
from .project_owner import (
    _bind_feedback,
    _coordinates,
    _owner_role,
    _read_feedback,
    _root,
    dispatch_owner,
    owner_view,
    resume_owner,
)
from .snapshot import _git
from .task_cli import _interruptible
from .task_context import _sync_directory
from .task_inputs import MissingProjectRules, freeze_project_rules
from .task_test_context import capture_task_test_policy
from .workspaces import (
    DeliveryRejected,
    ExecutorLease,
    executor_lock,
    owner_test_files,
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
            default=FLAGSHIP if name == "seat" else None,
            metavar=("PROVIDER", "MODEL", "EFFORT"),
        )
    parser.add_argument("--candidate", help="expected current checkpoint when resuming")
    parser.add_argument("--feedback", type=Path)
    parser.add_argument(
        "--timeout", type=float, default=3600, help="total wall-clock budget in seconds"
    )
    parser.add_argument("--grace", type=float, default=2)
    parser.add_argument("--codex-bin", default=default_codex())
    parser.add_argument("--claude-bin", default="claude")
    parser.add_argument("--tool-directory", action="append", default=[])
    parser.add_argument("--runtime-read-path", action="append", default=[])


class _PauseWork(Exception):
    """The current candidate remains available while a non-code issue needs attention."""


class _UnconfirmedStop(_PauseWork):
    """A previous runner or advisor may still be active."""


def _require_stopped(view: dict[str, Any]) -> None:
    if view.get("failure_category") == "cleanup_incomplete":
        raise _UnconfirmedStop(view["workflow_note"])


def _archive_check(path: Path, archive: Path) -> None:
    """Keep the exact prior bytes before replacing the compact result."""
    folder = archive.parent
    try:
        if folder.resolve() != folder:
            raise ValueError("public check archive must be host-owned")
        if not folder.exists():
            folder.mkdir(mode=0o700)
            _sync_directory(folder.parent)
        os.link(path, archive, follow_symlinks=False)
        _sync_directory(folder)
    except (OSError, ValueError) as error:
        raise _PauseWork(
            f"Cannot archive the previous public check: {error}"
        ) from error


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
    receipt = delivered_attempts(view)[-1]
    root = database.parent / "project-owners" / view["goal_id"]
    with executor_lock(repo) as lease:
        # The delivery was selected before taking this lease. A second controller
        # may already have advanced it or left a suite running in the meantime.
        if suite_unconfirmed(root):
            raise _UnconfirmedStop(SUITE_STOP_NOTE)
        with ProjectStore.open_readonly(database) as reader:
            current = owner_view(reader, args.version_id, database.parent, lease=lease)
        _require_stopped(current)
        if not current.get("delivery_verified") or owner_version(
            current
        ) != owner_version(view):
            raise OwnerChanged("The owner or verification changed before tests ran")
        delivery = read_receipt(root, current, receipt, review=False)[0]["delivery"]
        candidate = IntegrationCandidate(delivery["ref"], sha, delivery["tree"])
        suite = database.parent / ("owner-tests-" + uuid4().hex)
        view["_suite_path"] = suite

        def reserve_check() -> None:
            try:
                if not current.get("public_verification"):
                    # Competing first checks have no published index to
                    # compare yet. Reserve the latest one on its delivery.
                    path = attempt_folder(root, receipt) / "initial-check.json"
                    view["_initial_check"] = (path, _write(path, {"suite": suite.name}))
                    return
                # Preserve exact bytes before the atomic replacement. A
                # confirmed stop allows retries but cannot restore a review.
                path = root / "checks" / (sha + ".json")
                _archive_check(path, suite / "previous-check.json")
                reservation = {
                    "candidate": sha,
                    "check_id": uuid4().hex,
                    "delivery_attempt": receipt["attempt"],
                    "delivery_receipt_sha256": receipt["receipt_sha256"],
                    "status": "unverified",
                    "reason": f"Public check {suite.name} has no published result",
                }
                _write(path, reservation)
            except (OSError, ValueError) as error:
                raise _PauseWork(f"Cannot reserve the public check: {error}") from error
            view["public_verification"] = reservation

        async def execute(stop: asyncio.Event) -> dict[str, Any]:
            return await _run_public_suite(
                args,
                lease,
                database,
                rules,
                view["owner_id"],
                receipt["attempt"],
                candidate,
                suite,
                seconds,
                stop,
                owner_root=root,
                preview=False,
                before_handoff=reserve_check,
            )

        tested, interrupted = asyncio.run(_interruptible(execute))
        if tested["status"] == "passed":
            tested["suite_history"] = suite_history(suite)
        if interrupted and not (tested.get("timed_out") or tested.get("cancelled")):
            # Preserve a command that settled before the interrupt. Do not launch
            # another model turn after the operator asked to stop.
            tested["review_deferred"] = True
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
    owner_root: Path,
    preview: bool,
    before_handoff: Callable[[], None] | None = None,
) -> dict[str, Any]:
    timed_out = False

    def expire() -> None:
        nonlocal timed_out
        timed_out = True
        stop.set()

    timer = asyncio.get_running_loop().call_later(seconds, expire)
    result = None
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
        handoff = {
            "owner_id": owner_id,
            "attempt": attempt,
            "candidate": candidate.commit,
            "suite": str(root),
        }
        pending: str | None = None

        def reserve() -> None:
            nonlocal pending
            if before_handoff is not None:
                before_handoff()
            pending = _write(
                owner_root / SUITE_STOP_RECORD, {**handoff, "in_flight": True}
            )

        result = await execute_integration_tests(
            **binding, stop=stop, before_first_command=reserve
        )
        if result.process_stopped is not True:
            # Preserve this fact under the suite's lease, even if the caller
            # exits before it can publish the compact measurement.
            _write(
                owner_root / SUITE_STOP_RECORD,
                {**handoff, "result": task_execution_value(result)},
            )
            return {
                "candidate": candidate.commit,
                "status": "unverified",
                "process_stopped": result.process_stopped,
                "reason": SUITE_STOP_NOTE,
            }
        if pending is not None:
            release_suite(owner_root, pending)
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
            **(
                {"timed_out": True}
                if timed_out and result.status != "succeeded"
                else {}
            ),
            **(
                {"cancelled": True}
                if result.status == "cancelled"
                and result.process_stopped is True
                and not timed_out
                else {}
            ),
        }
    except (ValueError, OSError) as error:
        if result is not None and result.process_stopped is not True:
            raise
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
    scope: OwnerScope,
    owner_id: str,
    attempt: int,
    folder: Path,
) -> TestBridge:
    """Measure the actual pending edits without handing an intermediate tree to the reviewer."""
    rules = scope.frozen
    assert rules is not None
    directory = folder / "public-tests"
    deadline = time.time() + args.timeout

    async def measure(token: str, left: float) -> dict[str, Any]:
        if suite_unconfirmed(folder.parent):
            return {"exit_code": 125, "output": SUITE_STOP_NOTE, "status": "unverified"}
        try:
            candidate = snapshot_owner_test_tree(
                lease, workspace, rules, choice=scope.choice
            )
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
            owner_root=folder.parent,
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


def _repair_feedback(
    evidence: dict[str, Any], review: dict[str, Any], advice: dict[str, Any] | None
) -> dict[str, Any]:
    return {
        **evidence,
        "specialist": advice,
        "review": {key: review[key] for key in ("outcome", "summary", "findings")},
    }


def _support_reservation(
    folder: Path, binding: dict[str, Any]
) -> tuple[Path, dict[str, Any] | None]:
    # During a flow the owner asks only new questions on this commit.
    # After a restart it sees the full list. Match the actual reservation
    # within this receipt, including the advisor, prompt and checkpoint.
    questions = binding["questions"]
    match = None
    for path in folder.glob("support-*.json"):
        saved, _ = read_record(path)
        prior = saved["binding"]
        if path.stem != "support-" + planning_hash(prior):
            raise ValueError("support reservation differs from the owner's request")
        if planning_json({**prior, "questions": questions}) != planning_json(binding):
            continue
        if match is not None:
            raise ValueError(
                "multiple support reservations for this attempt. "
                "Check the consultations and supply explicit feedback."
            )
        sent = prior.get("questions")
        if (
            not isinstance(sent, list)
            or not sent
            or sent != [q for q in questions if q in sent]
        ):
            raise ValueError(
                "support questions changed. Read the owner before retrying."
            )
        match = path, saved
    if match is not None:
        return match
    return folder / ("support-" + planning_hash(binding) + ".json"), None


def run_work(
    args: argparse.Namespace, store: ProjectStore, database: Path
) -> dict[str, Any]:
    from multi_agent.core.whole_task_flow import (
        run_owner_flow,
        specialist_failure,
        support_questions,
    )

    from .project_cli import _validate_timing

    _validate_timing(args)
    deadline = time.monotonic() + float(args.timeout)
    goal, _ = _coordinates(store, args.version_id)
    repo = Path(goal.repository)
    with executor_lock(repo) as lease:
        initial, recovered = resume_owner(
            store, args.version_id, database.parent, lease
        )
    start = (
        initial.get("checkpoint_candidate")
        or initial["candidate"]
        or initial["baseline"]
    )
    # An interrupted explicit work request names its input checkpoint, even
    # when the exact delivery has already advanced the tip. Match that input
    # only while reconciling this publication, never on a later invocation.
    feedback_digest = None
    if recovered:
        previous = initial["attempts"][-1]
        recovered = previous["status"] in (
            "delivered",
            "needs_support",
        ) and args.candidate in (None, previous["start_candidate"])
        if recovered and args.feedback:
            # Only a matching retry may name the previous input. New feedback
            # belongs to the caller's explicit checkpoint or the recovered tip.
            supplied = _read_feedback(args.feedback, repo, Path(goal.git_common_dir))
            feedback_digest = supplied["sha256"] if supplied is not None else None
            recovered = (
                feedback_digest is not None
                and feedback_digest == previous["request"]["feedback"]
            )
            _bind_feedback(
                supplied,
                previous["start_candidate"] if recovered else args.candidate or start,
            )
    if args.candidate and args.candidate != start and not recovered:
        raise ValueError(
            "whole-task checkpoint changed; read the current goal before resuming"
        )
    _owner_role(args.implementation, initial["implementation"])
    require_flagship(*args.seat)
    if args.advisor:
        require_flagship(*args.advisor)
    last = initial
    approved_version = None
    failure_category = None

    def remaining() -> float:
        nonlocal failure_category
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            failure_category = "timeout"
            raise _PauseWork("The wall-clock budget ended")
        return seconds

    with TemporaryDirectory(dir=database.parent, prefix="owner-work-") as temporary:
        folder = Path(temporary)
        first = True

        def invoke(
            action: str, sha: str, feedback: dict[str, Any] | None
        ) -> dict[str, Any]:
            nonlocal last
            path = args.feedback if action == "run" and first else None
            if feedback is not None:
                path = folder / (action + ".json")
                path.write_text(planning_json(feedback))
            options = vars(args) | {
                "owner_action": action,
                "candidate": sha,
                "feedback": path,
                "review": None,
                "_expected_owner": owner_version(last),
                "timeout": remaining() * (0.65 if action == "run" else 0.8),
            }
            if path is not None and feedback is None and feedback_digest is not None:
                options["_expected_feedback_sha256"] = feedback_digest
            last = dispatch_owner(argparse.Namespace(**options), store, database)
            return last

        def implement(sha: str, feedback: dict[str, Any] | None) -> dict[str, Any]:
            nonlocal first
            previous = (
                initial["attempts"][-1]
                if first and (not args.feedback or recovered) and initial["attempts"]
                else None
            )
            if previous and previous["status"] == "needs_support":
                # A review of an older delivery can change the overall status,
                # but cannot resolve a newer checkpoint's outstanding question.
                view = {**initial, "status": "needs_support"}
            elif (
                previous
                and previous["status"] == "delivered"
                and sha == initial["candidate"]
                and initial["status"] not in ("needs_work", "unverified")
            ):
                # An earlier explicit delivery can be tested again, including after an interrupted review.
                view = {**initial, "status": "candidate_ready"}
            else:
                if previous and previous["status"] == "delivered" and not args.feedback:
                    feedback = resume_repair(sha, previous)
                view = invoke("run", sha, feedback)
            first = False
            if view["status"] in ("failed", "no_delivery"):
                raise _PauseWork(view["attempts"][-1]["summary"])
            return view

        def owner_advice(
            sha: str, questions: list[str], *, completed_only: bool
        ) -> dict[str, Any] | None:
            if not args.advisor:
                raise _PauseWork(
                    "The owner requested assistance; select a support advisor or supply feedback"
                )
            nonlocal failure_category
            entry = last["attempts"][-1]
            advisor = PlanningRequest(*args.advisor)
            binding = {
                "owner_id": last["owner_id"],
                "goal_id": goal.goal_id,
                "project_id": goal.project_id,
                "baseline": sha,
                "questions": questions,
                "attempt": entry["attempt"],
                "receipt_sha256": entry["receipt_sha256"],
                "advisor": advisor,
                "template": ADVICE_PROMPT_VERSION,
            }
            root = _root(database.parent, goal)
            response = None
            resume_unstarted = False
            with executor_lock(repo) as writer:
                current = owner_view(
                    store, args.version_id, database.parent, lease=writer
                )
                _require_stopped(current)
                if owner_version(current) != owner_version(last):
                    raise OwnerChanged(
                        "The owner changed before the support consultation"
                    )
                read_receipt(root, last, entry, review=False)
                reservation, previous = _support_reservation(
                    attempt_folder(root, entry), binding
                )
                if previous is not None:
                    questions = previous["binding"]["questions"]
                    binding["questions"] = questions
                original = goal.confirmed_goal + "\n\n" + "\n".join(questions)
                if previous is not None:
                    identifier = previous["consultation_id"]
                    response = recover_support(
                        store,
                        database.parent,
                        identifier,
                        goal,
                        sha,
                        original,
                        advisor,
                        completed_only=completed_only,
                    )
                    resume_unstarted = response is None
                if completed_only and response is None:
                    return None
                if not resume_unstarted and (
                    response is None or response["status"] != "succeeded"
                ):
                    identifier = "consultation-" + uuid4().hex
                    _write(
                        reservation, {"consultation_id": identifier, "binding": binding}
                    )
                    response = None
                if response is None:
                    # Keep the lease across handoff, as for owner and review.
                    # A new lease holder can then distinguish loss from work in progress.
                    prompt = folder / "question.txt"
                    prompt.write_text(original)
                    options = vars(args) | {
                        "repo": repo,
                        "baseline": sha,
                        "original_goal": prompt,
                        "project_id": goal.project_id,
                        "consultation_id": identifier,
                        "_resume_unstarted": resume_unstarted,
                        "_support_reservation": reservation,
                        "advisor": [args.advisor],
                        "timeout": remaining() * 0.5,
                    }
                    response = consult(argparse.Namespace(**options), database.parent)
                if note := advisor_stop(response, locked=True):
                    raise _UnconfirmedStop(note)
            if response["status"] != "succeeded":
                for seat in response.get("seats", []):
                    category = (seat.get("error") or {}).get("failure_category")
                    if (
                        category in ("timeout", "cancelled")
                        and (seat.get("evidence") or {}).get("processes_stopped")
                        is True
                    ):
                        failure_category = category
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

        def support(sha: str, questions: list[str]) -> dict[str, Any]:
            answer = owner_advice(sha, questions, completed_only=False)
            assert answer is not None
            return answer

        def resume_repair(sha: str, entry: dict[str, Any]) -> dict[str, Any] | None:
            # No next owner input has been reserved yet. Reconstruct only an
            # exact completed work review, without calling the advisor again.
            questions = support_questions(entry)
            review = initial.get("review") or {}
            tested = initial.get("public_verification") or {}
            evidence = {"candidate": sha, "public_test": tested}
            if (
                not questions
                or not args.advisor
                or not initial["independently_reviewed"]
                or review.get("candidate") != sha
                or review.get("outcome") not in ("needs_work", "unverified")
                or tested.get("delivery_attempt") != entry["attempt"]
                or tested.get("delivery_receipt_sha256") != entry["receipt_sha256"]
                or (initial.get("public_evidence") or {}).get("text")
                != planning_json(evidence)
            ):
                return None
            answer = owner_advice(sha, questions, completed_only=True)
            return _repair_feedback(evidence, review, answer) if answer else None

        def verify_review(
            view: dict[str, Any], advice: dict[str, Any] | None
        ) -> tuple[bool, dict[str, Any]]:
            nonlocal last, approved_version, failure_category
            if not view.get("delivery_verified"):
                raise _PauseWork(view["workflow_note"] or "The delivery is unverified")
            sha = view["candidate"]
            entry = delivered_attempts(view)[-1]
            # Only this invocation's reservation may replace its prior check
            # in the expected version. Another recheck has a different ID.
            expected = view.copy()
            tested = {
                **_public_check(args, expected, repo, database, remaining() * 0.5),
                "check_id": uuid4().hex,
                "delivery_attempt": entry["attempt"],
                "delivery_receipt_sha256": entry["receipt_sha256"],
            }
            check_directory = _root(database.parent, goal) / "checks"
            with executor_lock(repo) as writer:
                if (
                    suite_unconfirmed(check_directory.parent)
                    and tested.get("process_stopped", True) is True
                ):
                    raise _UnconfirmedStop(SUITE_STOP_NOTE)
                current = owner_view(
                    store, args.version_id, database.parent, lease=writer
                )
                if tested.get("process_stopped", True) is True:
                    _require_stopped(current)
                if initial_check := expected.get("_initial_check"):
                    try:
                        read_record(*initial_check)
                    except (OSError, ValueError, TypeError) as error:
                        raise OwnerChanged(
                            "The public check reservation changed"
                        ) from error
                if not current.get("delivery_verified") or owner_version(
                    current
                ) != owner_version(expected):
                    raise OwnerChanged(
                        "The owner or verification changed while tests ran"
                    )
                check_directory.mkdir(exist_ok=True)
                path = check_directory / (sha + ".json")
                # Preparation may have failed before reserve_check ran. Archive
                # only after this writer has won the publication check.
                prior = view.get("public_verification")
                if prior and current.get("public_verification") == prior:
                    if suite := expected.get("_suite_path"):
                        _archive_check(path, suite / "previous-check.json")
                    else:
                        # Without registered commands there is no suite to prepare.
                        history = check_directory / "history"
                        _archive_check(
                            path, history / f"before-{tested['check_id']}.json"
                        )
                _write(path, tested)
            last = {
                **view,
                "public_verification": tested,
                "independently_reviewed": False,
            }
            if tested.get("process_stopped", True) is not True:
                failure_category = "cleanup_incomplete"
                raise _PauseWork(SUITE_STOP_NOTE)
            if tested.get("timed_out"):
                failure_category = "timeout"
                raise _PauseWork("The registered suite timed out")
            if tested.get("cancelled"):
                failure_category = "cancelled"
                raise _PauseWork("The registered suite was cancelled")
            if tested.get("review_deferred"):
                raise _PauseWork("The workflow stopped before the independent review")
            evidence = {"candidate": sha, "public_test": tested}
            reviewed = invoke("review", sha, evidence)
            review = reviewed.get("review") or {}
            if (
                not reviewed["independently_reviewed"]
                or review.get("candidate") != sha
                or reviewed["status"] == "failed"
                or planning_json(reviewed.get("public_verification"))
                != planning_json(tested)
            ):
                raise _PauseWork(
                    reviewed.get("workflow_note")
                    or "The independent review did not complete"
                )
            if tested["status"] == "unverified" and review["outcome"] != "needs_work":
                raise _PauseWork(
                    tested.get("reason") or "Public verification remains open"
                )
            approved = reviewed["workflow_outcome"] == "checks_and_review_passed"
            if approved:
                approved_version = owner_version(reviewed)
            return approved, _repair_feedback(evidence, review, advice)

        def validate_progress(parent: str, child: str) -> None:
            _git(repo, "merge-base", "--is-ancestor", parent, child)

        def tree_of(sha: str) -> str:
            return _git(repo, "rev-parse", sha + "^{tree}").decode().strip()

        delivered = None
        try:
            delivered = run_owner_flow(
                baseline=initial["baseline"],
                start=start,
                implement=implement,
                support=support,
                verify_review=verify_review,
                publish=lambda view: None,
                tree_of=tree_of,
                validate_progress=validate_progress,
                selection_key=lambda attempts: review_progress_key(
                    _root(database.parent, goal), attempts, last["reviews"], repo
                ),
            )
            detail = None
        except (_PauseWork, OwnerChanged) as reason:
            if isinstance(reason, _UnconfirmedStop):
                failure_category = "cleanup_incomplete"
            detail = str(reason)
    current = owner_view(store, args.version_id, database.parent)
    if owner_version(current) != owner_version(last):
        # Keep this invocation's candidate, measurement and assessment together,
        # even if a later controller completed successfully before we returned.
        view = {**last, "independently_reviewed": False}
        actual = current.get("public_verification") or {}
        if (
            actual.get("status") == "unverified"
            and actual.get("check_id")
            and actual["check_id"]
            == (last.get("public_verification") or {}).get("check_id")
        ):
            view["public_verification"] = actual
            detail = actual.get("reason") or detail
        if view["status"] == "approved":
            view["status"] = "candidate_ready"
        detail = (
            detail
            or "The owner or verification changed before this work request returned"
        )
    else:
        view = current
    completed = (
        not detail
        and approved_version is not None
        and delivered == view["candidate"]
        and owner_version(view) == approved_version
        and view["workflow_outcome"] == "checks_and_review_passed"
    )
    if not completed:
        # A failed or interrupted retry may still have a prior assessment in
        # the archive. Keep that history separate from this invocation.
        if (
            view["status"] == "failed"
            and view["attempts"] == initial["attempts"]
            and view["reviews"] == initial["reviews"]
            and view["attempts"]
            and view["attempts"][-1]["status"] == "delivered"
        ):
            view["status"] = "candidate_ready"
            view.pop("failure_category", None)
        if view.get("public_verification") == initial.get("public_verification"):
            view.pop("public_verification", None)
        if not view.get("review") or view["review"] == initial.get("review"):
            view.update(review=None, independently_reviewed=False, public_evidence=None)
            if view["status"] == "approved":
                view["status"] = "candidate_ready"
    return {
        **view,
        **({"failure_category": failure_category} if failure_category else {}),
        "workflow_outcome": "checks_and_review_passed" if completed else "open",
        "workflow_note": detail or view.get("workflow_note"),
    }


def enable_selected_tests(
    bridge: TestBridge,
    args: argparse.Namespace,
    lease: ExecutorLease,
    workspace: WorkspaceRecord,
    scope: OwnerScope,
    commands: list[list[str]],
    database: Path,
) -> None:
    """Use the same owner's bridge interval and frozen runtime for a structured selection."""
    from .owner_selected_tests import run_selected_tests, selected_runtime

    policy = getattr(args, "_public_tests", {}) or {}
    if policy:
        # A host-supplied benchmark command runs in the live checkout instead of
        # the ordinary suite's snapshot. Check it even without a Python runtime.
        registered = bridge.measure

        async def checked_command(token: str, left: float) -> dict[str, Any]:
            try:
                owner_test_files(lease, workspace, scope)
            except DeliveryRejected as error:
                return {"exit_code": 125, "output": str(error), "status": "unverified"}
            remaining = min(left, bridge.deadline_epoch - time.time())
            if remaining <= 0:
                raise TimeoutError(
                    "Public test deadline expired during the scope check"
                )
            return await registered(token, remaining)

        bridge.measure = checked_command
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
            str(bridge.archive.parent.parent),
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
            return
    if runtime is None:
        return

    async def measure(selection: dict[str, Any], left: float) -> dict[str, Any]:
        if suite_unconfirmed(bridge.archive.parent.parent):
            return {
                "kind": "rejected_public_selection",
                "exit_code": None,
                "status": "unverified",
                "output": SUITE_STOP_NOTE,
            }
        try:
            candidate = snapshot_owner_test_tree(
                lease,
                workspace,
                scope.frozen,
                choice=scope.choice,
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
