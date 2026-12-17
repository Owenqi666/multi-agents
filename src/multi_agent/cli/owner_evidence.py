"""Validate a whole-task delivery, its measurements and the matching review at read time."""

from __future__ import annotations

import hashlib
from pathlib import Path

from multi_agent.core.integration import IntegrationCandidate
from multi_agent.core.integration_testing import (
    IntegrationTestCommand,
    IntegrationTestResult,
)
from multi_agent.core.planning import planning_hash, planning_json
from multi_agent.core.project_plan import ConfirmedGoal
from multi_agent.core.task_test_execution import TaskTestPolicy
from multi_agent.core.whole_task_flow import (
    selected_evidence_key,
    selected_verification_passed,
)

from .integration_tests import inspect_integration_test_result
from .owner_records import (
    Record,
    attempt_folder,
    check_owner_commit,
    read_receipt,
    read_record,
    stop_unconfirmed,
    verify_delivery,
)
from .owner_selected_review import measured_status, review_plan, verify_input_control
from .owner_selected_tests import RUNTIME_INPUTS_VERSION
from .owner_suite_history import check_for_delivery, suite_folder, verify_suite_history
from .snapshot import _OID, _git, _resolve_commit
from .task_inputs import freeze_project_rules
from .workspaces import ExecutorLease


class OwnerChanged(ValueError):
    """The caller's checkpoint, test result or review has been superseded."""


def owner_version(view: Record) -> str:
    # Status may be projected differently for a retry. Only the underlying
    # records and the current test observation identify the caller's position.
    return planning_hash(
        {
            key: view.get(key)
            for key in (
                "owner_id",
                "goal_id",
                "plan_id",
                "baseline",
                "candidate",
                "checkpoint_candidate",
                "attempts",
                "reviews",
                "public_verification",
            )
        }
    )


def delivered_attempts(view: Record) -> list[Record]:
    attempts: list[Record] = view["attempts"]
    for position in reversed(range(len(attempts))):
        entry = attempts[position]
        if entry["status"] == "delivered":
            if entry["candidate"] == view["candidate"]:
                return attempts[: position + 1]
            break
    raise ValueError("current owner candidate lacks a matching delivery")


def _delivery(root: Path, goal: ConfirmedGoal, view: Record, entry: Record) -> Record:
    receipt, _ = read_receipt(root, view, entry, review=False)
    verify_delivery(goal, entry, receipt)
    delivery: Record = receipt["delivery"]
    if (
        delivery["candidate"] != entry["candidate"]
        or entry["checkpoint_candidate"] != entry["candidate"]
        or receipt["result"]["status"] != "delivered"
        or receipt["result"]["summary"] != entry["summary"]
        or receipt["result"]["support_requests"] != entry["support_requests"]
        or delivery["changed_paths"] != entry["changed_paths"]
        or receipt["role"] != view["implementation"]
    ):
        raise ValueError("current owner delivery differs from the recorded result")
    return delivery


def _restore_support_input(
    root: Path, repo: Path, goal: ConfirmedGoal, view: Record
) -> None:
    """Reconcile older help requests which never pinned their explicit input."""
    checkpoint = view["checkpoint_candidate"]
    advanced = False
    for entry in reversed(view["attempts"]):
        if entry.get("checkpoint_candidate"):
            advanced = True
            continue
        if entry["status"] != "needs_support":
            continue
        prior = entry["request"].get("from_checkpoint")
        supplied = entry["start_candidate"]
        if not prior or supplied == prior:
            continue
        receipt, _ = read_receipt(root, view, entry, review=False)
        inputs = receipt["inputs"]
        if (
            receipt.get("delivery")
            or receipt["error"] is not None
            or stop_unconfirmed(receipt)
            or receipt["result"]["status"] != "needs_support"
            or receipt["result"]["support_requests"] != entry["support_requests"]
            or receipt["role"] != view["implementation"]
            or inputs["original_baseline"] != goal.baseline_commit
            or inputs["original_goal"] != goal.original_goal
            or inputs["confirmed_goal"] != goal.confirmed_goal
            or inputs["owner_attempt"] != entry["attempt"]
            or inputs["candidate"] != supplied
            or entry["request"]["candidate"] != supplied
            or not _OID.fullmatch(prior)
            or not _OID.fullmatch(supplied)
        ):
            raise ValueError("cannot verify the earlier support checkpoint")
        try:
            exact = _resolve_commit(repo, supplied)
            _git(repo, "merge-base", "--is-ancestor", prior, supplied)
        except ValueError as failure:
            raise ValueError(
                f"cannot verify support checkpoint {supplied} as a descendant of {prior}. "
                "Check both original commits before retrying"
            ) from failure
        if exact != supplied:
            raise ValueError(f"expected the exact support checkpoint {supplied}")
        check_owner_commit(repo, goal.baseline_commit, supplied, receipt["role"])
        if not advanced and checkpoint == prior:
            # Preserve the original receipt and prior complete proposal.
            checkpoint = supplied
        elif checkpoint != supplied:
            try:
                _git(repo, "merge-base", "--is-ancestor", supplied, checkpoint)
            except ValueError as failure:
                raise ValueError(
                    f"cannot confirm the later work includes support checkpoint {supplied}"
                ) from failure
        advanced = True
    view["checkpoint_candidate"] = checkpoint


def _verify_suite(
    root: Path,
    lease: ExecutorLease,
    view: Record,
    entry: Record,
    delivery: Record,
    check: Record,
) -> None:
    """Reopen the registered suite through the same verifier used at execution.

    The compact owner ledger stores only the command rows. Rehydrate the
    required success conditions, then verify each against its actual manifest,
    runtime, preparation, checkout and binary logs, including older records.
    """
    rows = check["commands"]
    rules = freeze_project_rules(lease.source, view["baseline"])
    if (
        not rows
        or len(rows) != len(rules.rules.commands)
        or check.get("timed_out")
        or check.get("reason") is not None
    ):
        raise ValueError("whole-task public checks are incomplete")
    folder = suite_folder(root, rows)
    preparation = folder / "context" / "integration-test.json"
    context, digest = read_record(preparation)
    policy = context["policy"]
    frozen = TaskTestPolicy(
        **{
            **policy,
            "executable_identity": tuple(policy["executable_identity"]),
            "tool_directories": tuple(policy["tool_directories"]),
            "runtime_read_paths": tuple(policy["runtime_read_paths"]),
        }
    )
    commands = []
    for sequence, (row, command) in enumerate(
        zip(rows, rules.rules.commands, strict=True), 1
    ):
        if (
            row["name"] != command.name
            or row["qualified"] is not True
            or type(row["exit_code"]) is not int
            or row["exit_code"] != 0
            or row["manifest"]
            != str(folder / "logs" / f"command-{sequence}" / "execution.json")
        ):
            raise ValueError("public test result differs from the registered command")
        commands.append(
            IntegrationTestCommand(
                sequence=sequence,
                command=command,
                request_attempted=True,
                request_settled=True,
                reported_exit_code=0,
                exit_code=0,
                process_stopped=True,
                manifest_path=row["manifest"],
                manifest_sha256=row["sha256"],
                qualified=True,
                reason=None,
            )
        )
    measured = IntegrationTestResult(
        status="succeeded",
        process_stopped=True,
        commands=tuple(commands),
        preparation_path=str(preparation),
        preparation_sha256=digest,
        reason=None,
    )
    inspect_integration_test_result(
        measured,
        integration_id=view["owner_id"],
        attempt=entry["attempt"],
        lease=lease,
        database=folder.parent / "reviews.sqlite3",
        root=folder,
        candidate=IntegrationCandidate(
            delivery["ref"], delivery["candidate"], delivery["tree"]
        ),
        rules=rules,
        policy=frozen,
    )
    verify_suite_history(root, view, folder, context, check)


def _selected(
    root: Path,
    repo: Path,
    attempts: list[Record],
    review: Record,
    inputs: Record,
    delivery: Record,
    *,
    previous: list[Record] | None = None,
) -> None:
    external_inputs: set[str] = set()
    attempts, active, retired, decisions = review_plan(
        root, attempts, previous or [], repo, external_inputs=external_inputs
    )
    plans = selected_evidence_key(attempts)
    info = review.get("selected_public_tests")
    if (
        plans != review["request"].get("selected_public_plans", [])
        or bool(plans) != bool(info)
        or planning_json(inputs.get("selected_public_tests")) != planning_json(info)
    ):
        raise ValueError(
            "owner selected public tests differ from the independent review"
        )
    if not info:
        return
    candidate, tree = delivery["candidate"], delivery["tree"]
    if (
        info["file"] != "selected-public-tests.json"
        or info["candidate"] != candidate
        or info["tree"] != tree
    ):
        raise ValueError("selected public tests belong to a different candidate")
    folder = attempt_folder(root, review, review=True)
    measured, _ = read_record(folder / info["file"], info["sha256"])
    for name, expected in (("runs", active), ("superseded", retired)):
        observed = [
            (row["owner_attempt"], row["registered_request"]) for row in measured[name]
        ]
        if planning_json(observed) != planning_json(expected):
            raise ValueError("public test runs do not match the active selections")
    # A rerun can reveal a different gap even if the registration was
    # unverified. Refresh only opinions that lack an available measurement.
    required = {
        planning_json(decision)
        for decision in decisions
        if decision.get("earlier_controls")
        or (
            (prior := decision.get("prior_measurement"))
            and not prior.get("summary_only")
        )
    }
    if required and not required.issubset(
        planning_json(d) for d in measured.get("replacement_requests", ())
    ):
        raise ValueError(
            "review lacks the prior measurement for a corrected selection. Request a fresh review"
        )
    statuses = {}
    for row in measured["runs"]:
        ref, result = row["registered_request"], row["result"]
        if (
            result["candidate"] != candidate
            or result["tree"] != tree
            or ref["plan"] in statuses
        ):
            raise ValueError("selected public test run has no matching registration")
        if result["status"] == "passed" and (
            measured_status(result) != "passed"
            or type(result["exit_code"]) is not int
            or result["exit_code"] != 0
            or not result["checks"]
            or not all(c.get("passed") is True for c in result["checks"])
        ):
            raise ValueError("selected public test success lacks measured cases")
        if result["status"] == "passed":
            # Old measurements could omit an external read entirely, even
            # when another file supplied a valid digest for that same run.
            version = result.get("runtime_inputs_version")
            if ref["sha256"] in external_inputs and (
                type(version) is not int or version != RUNTIME_INPUTS_VERSION
            ):
                raise ValueError("external reference inputs need a fresh review")
            if "input_control" in result:
                verify_input_control(root, repo, row)
        statuses[ref["plan"]] = result["status"]
    if (
        measured["candidate"] != candidate
        or measured["tree"] != tree
        or measured["status"] != info["status"]
        or statuses != info["plan_statuses"]
        or (measured["status"] == "passed" and set(statuses.values()) != {"passed"})
    ):
        raise ValueError("selected public test evidence is incomplete or inconsistent")


def review_key(entry: Record, check: Record | None) -> Record:
    return {
        "delivery_attempt": entry["attempt"],
        "delivery_receipt_sha256": entry["receipt_sha256"],
        "public_verification_sha256": planning_hash(check)
        if check is not None
        else None,
    }


def _review(
    root: Path,
    repo: Path,
    goal: ConfirmedGoal,
    view: Record,
    attempts: list[Record],
    delivery: Record,
    review: Record,
) -> bool:
    """Verify the original opinion, then report whether its host check is current."""
    receipt, _ = read_receipt(root, view, review, review=True)
    request, inputs = review["request"], receipt["inputs"]
    check = inputs["public_verification"]
    feedback = inputs["public_feedback"]
    if (
        planning_json(review) != planning_json(view["reviews"][-1])
        or review["review_id"] != attempt_folder(root, review, review=True).name
        or review["candidate"] != delivery["candidate"]
        or review["seat"] != receipt["role"]
        or request["candidate"] != review["candidate"]
        or receipt["candidate_before"] != review["candidate"]
        or inputs["candidate"] != review["candidate"]
        or inputs["original_goal"] != goal.original_goal
        or inputs["confirmed_goal"] != goal.confirmed_goal
        or inputs["original_baseline"] != goal.baseline_commit
        or receipt["error"] is not None
        or stop_unconfirmed(receipt)
        or not receipt.get("snapshot_id")
        or review["status"] != review["outcome"]
        or receipt["result"]
        != {k: review[k] for k in ("summary", "outcome", "findings")}
        or (review["outcome"] == "approved" and review["findings"])
        or planning_json(feedback) != planning_json(view["public_evidence"])
        or request["feedback"]
        != (hashlib.sha256(feedback["text"].encode()).hexdigest() if feedback else None)
    ):
        raise ValueError(
            "the independent review does not cover the current delivery and checks"
        )
    if "delivery_attempt" in request:
        for key, value in review_key(attempts[-1], check).items():
            if planning_json(request[key]) != planning_json(value):
                raise ValueError(
                    "the independent review belongs to another delivery or measurement"
                )
    elif sum(a["candidate"] == delivery["candidate"] for a in attempts) != 1:
        raise ValueError(
            "the historical review does not identify this delivery attempt"
        )
    _selected(
        root, repo, attempts, review, inputs, delivery, previous=view["reviews"][:-1]
    )
    return planning_json(check) == planning_json(view.get("public_verification"))


# Only these provider failures can be superseded by a later owner result.
_RUNTIME_FAILURES = (
    "timeout",
    "cancelled",
    "auth_expired",
    "rate_limited",
    "model_unavailable",
)


def _settled_failure(receipt: Record) -> bool:
    error = receipt["error"]
    return (
        not receipt["result"]
        and bool(error)
        and not stop_unconfirmed(receipt)
        and (
            error.get("failure_category") != "cancelled"
            or (receipt.get("runtime") or {}).get("processes_stopped") is True
        )
    )


def _later_result(root: Path, view: Record, delivery: Record | None) -> bool:
    """Require a settled result distinct from the reported failure."""
    status = view["status"]
    if status in ("no_delivery", "needs_support"):
        # A turn without a delivery has no candidate proof of its own.
        last = view["attempts"][-1]
        receipt, _ = read_receipt(root, view, last, review=False)
        if (
            last["status"] != view["status"]
            or receipt["result"]["status"] != last["status"]
            or receipt["error"] is not None
            or stop_unconfirmed(receipt)
        ):
            raise ValueError("the latest owner turn does not confirm its outcome")
        return True
    if status == "candidate_ready":
        return delivery is not None and view["attempts"][-1] is delivery
    return view["independently_reviewed"] is True and status == (
        view.get("review") or {}
    ).get("outcome")


def _resolve_retained_failure(
    root: Path, view: Record, delivery: Record | None = None
) -> None:
    """An older writer may leave an unknown top-level field on a new result."""
    category = view.get("failure_category")
    if not category:
        return
    if category not in _RUNTIME_FAILURES:
        raise ValueError("the retained owner failure cannot be verified")
    histories = ((False, view["attempts"]), (True, view["reviews"]))
    latest = None
    if view["status"] == "failed":
        # Attempt numbers order one history only. A downlevel writer records
        # the new category in the receipt but not in the latest index entry.
        failed = [
            (reviewing, history[-1])
            for reviewing, history in histories
            if history and history[-1]["status"] == "failed"
        ]
        if all(last.get("failure_category") for _, last in failed):
            return
        if len(failed) != 1:
            view["workflow_note"] = (
                "Cannot verify which owner or review failure was last"
            )
            return
        reviewing, last = failed[0]
        receipt, _ = read_receipt(root, view, last, review=reviewing)
        latest = (receipt["error"] or {}).get("failure_category")
        if not _settled_failure(receipt) or (
            latest is not None and latest not in _RUNTIME_FAILURES
        ):
            view["workflow_note"] = "Cannot verify the latest owner failure"
            return
    elif not _later_result(root, view, delivery):
        return
    for reviewing, history in histories:
        for prior in reversed(history):
            if prior["status"] != "failed" or prior.get("failure_category") != category:
                continue
            receipt, _ = read_receipt(root, view, prior, review=reviewing)
            if (
                _settled_failure(receipt)
                and receipt["error"]["failure_category"] == category
            ):
                if latest is None:
                    view.pop("failure_category")
                else:
                    view["failure_category"] = latest
                view["workflow_note"] = latest
                return
    raise ValueError("the retained failure lacks a matching stopped attempt")


def current_evidence(
    root: Path,
    goal: ConfirmedGoal,
    view: Record,
    lease: ExecutorLease | None,
    *,
    progress_only: bool = False,
) -> str | None:
    """Derive eligibility and identify an intact opinion superseded only by a host check."""
    historical_review: str | None = None
    view.update(workflow_outcome="open", workflow_note=None)
    if view.get("failure_category"):
        view["workflow_note"] = view["failure_category"]
    if view["status"] == "running" and view["attempts"][-1].get("publication_sha256"):
        view["workflow_note"] = (
            "Resume the owner to reconcile its pending Git publication"
        )
    sha = view.get("candidate")
    checkpoint = view.get("checkpoint_candidate")
    approval = view["status"] == "approved"
    if not (
        sha
        or checkpoint
        or approval
        or view["independently_reviewed"]
        or view.get("failure_category") in _RUNTIME_FAILURES
    ):
        return None
    view["delivery_verified"] = False
    verified = False
    check: Record = {}
    try:
        if sha and not _OID.fullmatch(sha):
            raise ValueError("invalid whole-task candidate")
        if progress_only:
            raise ValueError(
                "the execution lock is unavailable for verification during a workspace job. "
                "Refresh after the job finishes"
            )
        if lease is None:
            raise ValueError("the repository's existing execution lock is unavailable")
        if checkpoint and checkpoint != sha:
            for source in reversed(view["attempts"]):
                if source.get("checkpoint_candidate") == checkpoint:
                    receipt, _ = read_receipt(root, view, source, review=False)
                    if receipt["delivery"]["candidate"] != checkpoint:
                        raise ValueError(
                            "owner support checkpoint differs from the delivery"
                        )
                    verify_delivery(goal, source, receipt)
                    break
        _restore_support_input(root, lease.repository, goal, view)
        if not sha:
            if approval or view["independently_reviewed"]:
                raise ValueError("the independent review lacks its candidate")
            _resolve_retained_failure(root, view)
            view.pop("delivery_verified")
            return None
        attempts = delivered_attempts(view)
        entry = attempts[-1]
        delivery = _delivery(root, goal, view, entry)
        view["delivery_verified"] = True
        path = root / "checks" / (sha + ".json")
        if path.exists() or path.is_symlink():
            check, _ = read_record(path)
            check = check_for_delivery(root, goal, view, attempts, check)
            if check["status"] == "passed":
                _verify_suite(root, lease, view, entry, delivery, check)
            view["public_verification"] = check
        verified = True
        review = view.get("review")
        if approval and (
            view["independently_reviewed"] is not True
            or (review or {}).get("outcome") != "approved"
        ):
            raise ValueError("the current approval lacks its independent review")
        if not review and view["independently_reviewed"]:
            raise ValueError("the current independent review is missing")
        if review and not _review(
            root, lease.repository, goal, view, attempts, delivery, review
        ):
            if "public_verification" not in view:
                raise ValueError("the public check used for review is missing")
            historical_review = review["review_id"]
            raise ValueError("public checks changed after the independent review")
        _resolve_retained_failure(root, view, entry)
        if (
            review
            and approval
            and view["checkpoint_candidate"] == sha
            and view["attempts"][-1] is entry
            and view.get("public_verification", {}).get("status") == "passed"
            and selected_verification_passed(review)
        ):
            view["workflow_outcome"] = "checks_and_review_passed"
    except (
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        IndexError,
        RuntimeError,
    ) as fault:
        note = f"Whole-task evidence requires verification ({fault})"
        view.update(independently_reviewed=False, workflow_note=note)
        if approval:
            view["status"] = "candidate_ready" if sha else "unverified"
        if not verified and sha:
            view["public_verification"] = {
                "candidate": sha,
                "status": "unverified",
                "reason": note,
                **({"check_id": check["check_id"]} if check.get("check_id") else {}),
            }
    return historical_review
