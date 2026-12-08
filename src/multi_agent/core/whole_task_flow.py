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


def reviewer_correction_pending(review: View) -> bool:
    """An unresolved reviewer measurement is evidence work on this delivery."""
    if review.get("outcome") != "unverified":
        return False
    live = review.get("reviewer_public_tests") or {}
    return (
        (review.get("binding_correction") or {}).get("status") == "unverified"
        or any(
            r["request_id"] not in live.get("superseded", ())
            and r["observed_status"] in ("unverified", "not_registered")
            for r in live.get("requests", ())
        )
        or any(
            plan.startswith("reviewer:") and status == "unverified"
            for plan, status in (review.get("selected_public_tests") or {})
            .get("plan_statuses", {})
            .items()
        )
    )


def selected_verification_passed(review: View) -> bool:
    live = review.get("reviewer_public_tests", {})
    selected = review.get("selected_public_tests") or {}
    ruling = review.get("red_assessment") or {}
    corrected = ruling.get("corrected_requests", {})
    if live.get("status", "passed") != "passed" and (
        not corrected
        or (ruling.get("candidate"), ruling.get("tree"))
        != (live.get("candidate"), live.get("tree"))
        or not live.get("requests")
        or any(
            r["observed_status"] != "passed"
            and not (
                r["observed_status"] == "failed"
                and corrected.get(r["sha256"]) == r["plan"]
            )
            for r in live["requests"]
            if r["request_id"] not in live.get("superseded", ())
        )
    ):
        return False
    if (
        selected.get("plan_statuses") == {}
        or selected.get("status", "passed") == "passed"
    ):
        return True
    return bool(
        corrected
        and selected.get("plan_statuses")
        and (ruling.get("candidate"), ruling.get("tree"))
        == (selected.get("candidate"), selected.get("tree"))
        and all(
            status == "passed" or (status == "failed" and plan in corrected.values())
            for plan, status in selected["plan_statuses"].items()
        )
    )


def selected_evidence_key(attempts: list[View]) -> list[str]:
    """Identify new selections and explicit corrections independently of incidental timestamps."""
    keys = set()
    original: dict[tuple[int, str], str] = {}
    for attempt in attempts:
        for ref in attempt.get("selected_requests", ()):
            plan = ref["plan"]
            keys.add(plan)
            if ref["observed_status"] == "failed":
                keys.add("observed-failure:" + plan)
            if change := ref.get("replaces_unverified"):
                target = original.get((change["attempt"], change["request_id"]))
                if target and target != plan:
                    keys.add(f"replace:{target}:{plan}")
            original[(attempt["attempt"], ref["request_id"])] = plan
    return sorted(keys)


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
                frozenset(selected_evidence_key(view["attempts"])),
            )
            if review_input in reviewed_inputs:
                break
            publish(view)
            delivered = current
            reviewed_inputs.add(review_input)

        # A request is meaningful only on its own candidate. Never feed an old answer as fresh evidence.
        questions = dict.fromkeys(
            q.strip() for q in attempt.get("support_requests", [])
        )
        fresh = [q for q in questions if q and (current, q) not in requested]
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
        if accepted or feedback.get("next_actor") == "reviewer":
            return current
    if delivered is None:
        raise ValueError(
            "Owner stopped without a complete candidate or a new support request"
        )
    return delivered
