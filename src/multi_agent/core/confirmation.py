"""Cross-confirmation targets, validated answers and complete decisions."""

from collections.abc import Mapping
from typing import Any

from .reports import BLOCKING_SEVERITIES
from .state import AttemptStatus, RoundState, RoundStatus, round_status

_CONFIRM_PROPERTIES: dict[str, Any] = {
    "target_seat": {"type": "string"},
    "finding_id": {"type": "string"},
    "decision": {"type": "string", "enum": ["agree", "disagree", "uncertain"]},
    "reason": {"type": "string"},
}
CONFIRM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": {"type": "string"},
        "confirmations": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": _CONFIRM_PROPERTIES,
                "required": list(_CONFIRM_PROPERTIES),
                "additionalProperties": False,
            },
        },
    },
    "required": ["summary", "confirmations"],
    "additionalProperties": False,
}


def targets_for(reports: dict[str, dict[str, Any]], seat: str) -> list[dict[str, Any]]:
    return [
        {"target_seat": owner, "finding_id": finding["id"], "finding": finding}
        for owner, report in reports.items()
        if owner != seat
        for finding in report["findings"]
        if finding["severity"] in BLOCKING_SEVERITIES
    ]


def validate_confirmation(
    value: object, targets: list[dict[str, Any]]
) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != {"summary", "confirmations"}:
        raise ValueError("confirmation must contain summary and confirmations")
    if not isinstance(value["summary"], str) or not value["summary"].strip():
        raise ValueError("confirmation summary must be nonempty text")
    _utf8(value["summary"])
    if not isinstance(value["confirmations"], (list, tuple)):
        raise TypeError("confirmations must be an array")
    allowed = {(item["target_seat"], item["finding_id"]) for item in targets}
    seen: set[tuple[str, str]] = set()
    rows = []
    for item in value["confirmations"]:
        if not isinstance(item, Mapping) or set(item) != set(_CONFIRM_PROPERTIES):
            raise ValueError(
                "invalid confirmation fields; seat identity is assigned by the runner"
            )
        if any(not isinstance(v, str) or not v.strip() for v in item.values()):
            raise ValueError("confirmation fields must be nonempty strings")
        for text in item.values():
            _utf8(text)
        key = (item["target_seat"], item["finding_id"])
        if key not in allowed or key in seen:
            raise ValueError("confirmation target is invalid or repeated")
        if item["decision"] not in ("agree", "disagree", "uncertain"):
            raise ValueError("invalid confirmation decision")
        seen.add(key)
        rows.append(dict(item))
    return {"summary": value["summary"], "confirmations": rows}


def _utf8(text: str) -> None:
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as error:
        raise ValueError("confirmation text must be valid UTF-8") from error


def confirmation_resolved(
    review: RoundState, confirmation: RoundState, reports: dict[str, dict[str, Any]]
) -> bool:
    """Require one agreement per requested target on the two executed rounds."""
    if round_status(confirmation) != RoundStatus.READY_FOR_ASSESSMENT:
        return False
    return submitted_confirmations_agree(review, confirmation, reports)


def submitted_confirmations_agree(
    review: RoundState, confirmation: RoundState, reports: dict[str, dict[str, Any]]
) -> bool:
    """Detect disputes carried into a subsequent review, never approve this round.

    A failed seat submitted no opinion. A successful seat omitting a target
    did submit a report and left that finding explicitly unanswered.
    """
    expected = tuple(
        seat.config for seat in review.seats if targets_for(reports, seat.config.key)
    )
    if (
        not expected
        or review.snapshot_id != confirmation.snapshot_id
        or tuple(seat.config for seat in confirmation.seats) != expected
    ):
        return False
    for seat in confirmation.seats:
        if not seat.attempts or seat.attempts[-1].status != AttemptStatus.SUCCEEDED:
            continue
        targets = targets_for(reports, seat.config.key)
        answers = validate_confirmation(seat.attempts[-1].result, targets)[
            "confirmations"
        ]
        # The validator rejects foreign and duplicate answers but permits omissions
        # so that incomplete confirmations can still be displayed.
        if len(answers) != len(targets) or any(
            row["decision"] != "agree" for row in answers
        ):
            return False
    return True
