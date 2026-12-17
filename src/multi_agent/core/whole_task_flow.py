"""Sequence whole-problem delivery, requested help and independent verification."""

from collections.abc import Callable
from typing import Any

type View = dict[str, Any]

OWNER_HANDOFF_GUIDANCE = (
    "The project advisor can read and search frozen source. It cannot run tests or provision an environment. "
    "Use the host test interface for the commands listed in registered_public_commands when available. "
    "If you find missing functionality, continue implementing it. If you judge the whole implementation ready "
    "for independent review, explicitly report delivered. In your summary distinguish observed test results "
    "from additional checks you could not run, explain why, and flag their remaining coverage for the reviewer."
)


def specialist_failure(
    response: View, candidate: str, questions: list[str], project_id: str
) -> View | None:
    """Return the failed advisor's evidence, bound to the requested checkpoint."""
    if (
        response.get("kind") != "goal_consultation"
        or response.get("status") != "failed"
    ):
        return None
    if (
        response.get("baseline_commit") != candidate
        or response.get("project_id") != project_id
    ):
        raise ValueError(
            "Failed consultation belongs to a different checkpoint or project"
        )
    seats = [
        {"number": seat["number"], "request": seat["request"], "error": seat["error"]}
        for seat in response["seats"]
        if seat["status"] == "failed"
    ]
    # project.validation is emitted only when the advisor's returned document
    # fails validation. Snapshot changes, cleanup errors and interruption stay fatal.
    if not seats or not all(
        isinstance(seat["error"], dict)
        and seat["error"].get("detail")
        and (
            seat["error"].get("failure_category") == "auth_expired"
            or seat["error"].get("raw_type") == "project.validation"
        )
        for seat in seats
    ):
        return None
    return {
        "candidate": candidate,
        "questions": questions,
        "consultation_id": response["consultation_id"],
        "status": "failed",
        "seats": seats,
        "owner_guidance": OWNER_HANDOFF_GUIDANCE,
    }


def selected_verification_passed(review: View) -> bool:
    selected = review.get("selected_public_tests")
    if selected is None:
        return True
    if not isinstance(selected, dict):
        return False
    statuses = selected.get("plan_statuses")
    # An unregistered proposal adds no required execution. The reviewer still judges its coverage.
    if statuses == {}:
        return selected.get("status") == "unverified"
    return (
        selected.get("status") == "passed"
        and isinstance(statuses, dict)
        and all(status == "passed" for status in statuses.values())
    )


type Registration = tuple[int, View]


def selection_history(
    attempts: list[View],
    measured_after: dict[int, list[tuple[str, str]]],
    *,
    measurement_details: dict[tuple[int, str], View] | None = None,
) -> tuple[list[Registration], list[Registration], list[View]]:
    """Keep one active registration per input, and retire only the referenced generation."""
    failed: set[str] = set()
    latest: dict[str, str] = {}
    evidence: dict[str, View | None] = {}

    def record_measurements(delivery: int) -> None:
        for plan, status in measured_after.get(delivery, ()):
            latest[plan] = status
            if measurement_details is not None:
                evidence[plan] = measurement_details.get((delivery, plan))
            if status == "failed":
                failed.add(plan)

    record_measurements(0)  # Older reviews did not record the delivery attempt.
    active: dict[str, Registration] = {}
    ids: dict[tuple[int, str], Registration] = {}
    superseded = []
    decisions = []
    for turn in attempts:
        attempt = turn["attempt"]
        for ref in turn.get("selected_requests", ()):
            key = (attempt, ref["request_id"])
            if ref.get("kind") == "rejected_public_selection":
                ids[key] = (attempt, ref)
                continue
            replacement = ref["plan"]
            if ref["observed_status"] == "failed":
                failed.add(replacement)
            # A registration after retirement starts a new obligation. A correction
            # naming the old request must never retire the new one.
            registration = active.setdefault(replacement, (attempt, ref))
            correction = ref.get("replaces_unverified")
            if correction:
                old = ids.get((correction["attempt"], correction["request_id"]))
                target = old[1]["plan"] if old else None
                rejected_target = bool(
                    old and old[1].get("kind") == "rejected_public_selection"
                )
                applies = rejected_target
                prior = None
                if (
                    old
                    and isinstance(target, str)
                    and not rejected_target
                    and active.get(target) is old
                    and target not in failed
                    and replacement != target
                    and latest.get(target, old[1]["observed_status"]) == "unverified"
                ):
                    applies = True
                    superseded.append(active.pop(target))
                    latest.pop(target, None)
                    # The same plan may be registered again after retirement.
                    # Preserve only the measurement used for this decision.
                    prior = evidence.pop(target, None)
                decisions.append(
                    {
                        "requested_by_attempt": attempt,
                        "requested_by": ref["request_id"],
                        "target": correction,
                        "target_plan": target,
                        "replacement_plan": replacement,
                        "applied": applies,
                        "target_kind": "rejected_public_selection"
                        if rejected_target
                        else "registered_selection"
                        if old
                        else "unknown",
                        **(
                            {
                                "effect": "Documents the rejected request; no registered check was removed."
                            }
                            if rejected_target
                            else {}
                        ),
                    }
                )
                if prior is not None:
                    decisions[-1]["prior_measurement"] = prior
            ids[key] = registration
        record_measurements(attempt)
    return list(active.values()), superseded, decisions


def selected_evidence_key(attempts: list[View]) -> list[str]:
    """Ignore retries and timestamps, but notice checks reselected after retirement."""
    keys = set()
    for attempt in attempts:
        for ref in attempt.get("selected_requests", ()):
            keys.add(ref["plan"])
            if ref["observed_status"] == "failed":
                keys.add("observed-failure:" + ref["plan"])
    active, retired, corrections = selection_history(attempts, {})
    for change in corrections:
        target = change["target_plan"]
        plan = change["replacement_plan"]
        if target and target != plan:
            keys.add(f"replace:{target}:{plan}")
    earlier = {ref["plan"] for _, ref in retired}
    for _, ref in active:
        if ref["plan"] in earlier:
            keys.add("reselected:" + ref["plan"])
    return sorted(keys)


def support_questions(attempt: View) -> list[str]:
    """Use the same ordered questions when resuming an interrupted handoff."""
    questions = dict.fromkeys(q.strip() for q in attempt.get("support_requests", []))
    return [q for q in questions if q]


def run_owner_flow(
    *,
    baseline: str,
    implement: Callable[[str, View | None], View],
    support: Callable[[str, list[str]], View],
    verify_review: Callable[[View, View | None], tuple[bool, View]],
    publish: Callable[[View], None],
    tree_of: Callable[[str], str],
    validate_progress: Callable[[str, str], None],
    start: str | None = None,
    selection_key: Callable[[list[View]], list[str]] = selected_evidence_key,
) -> str:
    """Keep one accountable owner and publish only its explicit, whole-problem deliveries."""
    current = start or baseline
    if current != baseline:
        validate_progress(baseline, current)
    owner_id = goal_id = delivered = None
    feedback = None
    reviewed_inputs: set[tuple[str, frozenset[str]]] = set()
    requested: set[tuple[str, str]] = set()
    failed_support_trees: set[str] = set()
    while True:
        view = implement(current, feedback)
        if (
            view.get("scope") != "whole_task"
            or view.get("baseline") != baseline
            or not view.get("owner_id")
            or not view.get("goal_id")
            or (owner_id and (view["owner_id"], view["goal_id"]) != (owner_id, goal_id))
        ):
            raise ValueError("Expected the same confirmed goal and whole-task owner")
        owner_id, goal_id = view["owner_id"], view["goal_id"]
        attempt = view["attempts"][-1]
        candidate = view.get("candidate")
        complete = (
            view["status"] == "candidate_ready"
            and attempt["status"] == "delivered"
            and candidate is not None
            and attempt.get("candidate") == candidate
        )
        progress = candidate if complete else view.get("checkpoint_candidate")
        if progress and progress != current:
            validate_progress(current, progress)
            current = progress
        if complete:
            if current == baseline:
                raise ValueError("Whole-task delivery contains no implementation")
            review_input = (
                tree_of(current),
                frozenset(selection_key(view["attempts"])),
            )
            if review_input in reviewed_inputs:
                break
            publish(view)
            delivered = current
            reviewed_inputs.add(review_input)

        # A request is meaningful only on its own candidate. Never feed an old answer as fresh evidence.
        fresh = [q for q in support_questions(attempt) if (current, q) not in requested]
        answer = None
        if (
            fresh
            and (complete or view["status"] == "needs_support")
            and (
                not failed_support_trees or tree_of(current) not in failed_support_trees
            )
        ):
            requested.update((current, q) for q in fresh)
            answer = support(current, fresh)
            if answer.get("candidate") != current:
                raise ValueError("Specialist feedback belongs to a different candidate")
            if answer.get("status") == "failed":
                if not progress:
                    raise ValueError(
                        "Cannot resume a failed consultation without an owner checkpoint"
                    )
                failed_support_trees.add(tree_of(current))
        if not complete:
            if view["status"] == "needs_support" and answer is not None:
                feedback = answer
                continue
            break

        accepted, feedback = verify_review(view, answer)
        if feedback.get("candidate") != current:
            raise ValueError("Independent feedback belongs to a different candidate")
        if accepted:
            return current
    if delivered is None:
        raise ValueError(
            "Owner stopped without a complete candidate or a new support request"
        )
    return delivered
