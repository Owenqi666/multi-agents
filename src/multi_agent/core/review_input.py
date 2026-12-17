"""Immutable executed review inputs, separate from legacy supplied evidence."""

import hashlib
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, cast

from .acceptance_witnesses import pytest_witness
from .events import JSONValue, freeze_json
from .integration import IntegrationMember
from .planning import DependencyReceipt, UserDecision
from .snapshot import FrozenSnapshot
from .task_execution import (
    task_execution_hash,
    task_execution_json,
    task_execution_value,
)
from .task_state import TaskInput
from .task_test_events import TaskTestExecutionPrepared


class _UnboundObservation(ValueError):
    """A component cannot prove ownership of the rows it claims."""


def behavior_components(
    packet: Mapping[str, Any], *, for_repair: bool = False
) -> Iterator[Mapping[str, Any]]:
    parts = packet.get("component_evidence")
    if not isinstance(parts, (list, tuple)) or not parts:
        if for_repair and "component_evidence" in packet:
            raise _UnboundObservation("invalid behavior components")
        yield packet
        return
    if for_repair and "repair_obligations" in packet:
        raise _UnboundObservation("repair obligations must identify one component")
    rows = packet.get("checks", ())
    remaining = (
        Counter(task_execution_json(row) for row in rows) if for_repair else Counter()
    )
    next_row = 0
    for part in parts:
        if not isinstance(part, Mapping):
            if for_repair:
                raise _UnboundObservation("invalid behavior component")
            continue
        span = part.get("repair_check_slice")
        if span is not None:
            if not (
                isinstance(span, (list, tuple))
                and len(span) == 2
                and all(type(index) is int for index in span)
                and 0 <= span[0] < span[1] <= len(rows)
            ):
                raise ValueError(
                    "repair probe rows do not belong to this combined receipt"
                )
            start, end = span
            if for_repair and start < next_row:
                raise ValueError(
                    "repair probes cannot share another component's observations"
                )
            next_row = end
            if (
                for_repair
                and "checks" in part
                and task_execution_json(part["checks"])
                != task_execution_json(rows[start:end])
            ):
                raise _UnboundObservation("repair observations differ from their slice")
            part = {**part, "checks": rows[start:end]}
        if for_repair:
            if "exit_code" in packet or "exit_code" in part:
                verdict = part.get("passed")
                if (
                    "passed" not in part
                    or not (type(verdict) is bool or verdict is None)
                    or type(part.get("exit_code")) is not int
                    or part["exit_code"]
                    != (2 if verdict is None else 0 if verdict else 1)
                ):
                    raise _UnboundObservation(
                        "component exit differs from its behavior verdict"
                    )
            if not isinstance(part.get("checks", ()), (list, tuple)):
                raise _UnboundObservation("invalid behavior component observations")
            if part.get("candidate") != packet.get("candidate"):
                raise _UnboundObservation(
                    "behavior component refers to another candidate"
                )
            # Legacy stage summaries omit ordinary checks. Each claimed row,
            # however, must consume a distinct, identical row from its parent.
            for row in part.get("checks", ()):
                key = task_execution_json(row)
                if not remaining[key]:
                    raise _UnboundObservation(
                        "repair observation is absent from its parent"
                    )
                remaining[key] -= 1
        yield from behavior_components(part, for_repair=for_repair)


def repair_finding_hash(finding: Mapping[str, Any]) -> str:
    """Bind a measured target to the source quotation and review feedback that selected it."""
    fields = (
        "id",
        "path",
        "line_start",
        "line_end",
        "title",
        "quote",
        "impact",
        "rationale",
    )
    return task_execution_hash({key: finding.get(key) for key in fields})


def _named(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def check_repair_binding(packet: Mapping[str, Any]) -> None:
    """Identify each target and control exactly once within its own probe."""
    if "repair_obligations" not in packet:
        return
    binding = packet["repair_obligations"]
    if not isinstance(binding, Mapping) or not isinstance(
        binding.get("findings"), Mapping
    ):
        raise TypeError("repair evidence needs registered findings")
    findings = binding["findings"]
    controls = binding.get("controls", ())
    if (
        not findings
        or not all(_named(fid) for fid in findings)
        or not all(
            isinstance(ids, (list, tuple))
            and ids
            and all(_named(i) for i in ids)
            and len(set(ids)) == len(ids)
            for ids in (controls, *findings.values())
        )
    ):
        raise ValueError("repair evidence needs distinct named targets and controls")
    targets = {i for ids in findings.values() for i in ids}
    rows = packet.get("checks")
    if not isinstance(rows, (list, tuple)) or not all(
        isinstance(row, Mapping) and _named(row.get("name")) for row in rows
    ):
        raise ValueError("repair observations require nonempty names")
    names = {row["name"] for row in rows}
    if (
        targets.intersection(controls)
        or len(names) != len(rows)
        or not (targets.union(controls) <= names)
    ):
        raise ValueError(
            "repair targets and controls must identify separate unique rows"
        )


def repair_observation_status(
    packet: Mapping[str, Any], finding_id: str | None = None
) -> str | None:
    """Evaluate only the target and control IDs registered for this individual probe."""
    if "repair_obligations" not in packet:
        return None
    try:
        check_repair_binding(packet)
    except (TypeError, ValueError):
        return "unverified"
    binding = packet["repair_obligations"]
    findings = binding["findings"]
    controls_ids = binding["controls"]
    measured = {
        row["name"]: row["passed"]
        for row in packet["checks"]
        if _measured_repair_row(row)
    }
    controls = [measured.get(i) for i in controls_ids]
    selected = (
        findings.values() if finding_id is None else [findings.get(finding_id, ())]
    )
    targets = [[measured.get(i) for i in ids] for ids in selected]
    if (
        targets
        and all(v is True for v in controls)
        and all(False in vs for vs in targets)
    ):
        return "reproduced"
    if not targets or None in controls or any(not vs or None in vs for vs in targets):
        return "unverified"
    return "measured"


def _reports_missing_call(row: Mapping[str, Any]) -> bool:
    """Honor explicit observer failures without imposing a schema on legacy notes."""
    observation = row.get("observation")
    if not isinstance(observation, Mapping):
        return False
    boundary = observation.get("boundary")
    count = observation.get("observations")
    return boundary in ("not_reached", "fixture", "projection", "unwind") or (
        boundary in ("return", "raise", "mixed")
        and isinstance(count, (int, float))
        and count <= 0
    )


def _measured_repair_row(row: Mapping[str, Any]) -> bool:
    return (
        row.get("kind") == "behavior"
        and not _reports_missing_call(row)
        and _consistent_assertion(row)
    )


def _reports_pytest(row: Mapping[str, Any]) -> bool:
    """Recognize pytest receipts without reserving phase_results in legacy notes."""
    observation = row.get("observation")
    if not isinstance(observation, Mapping):
        return False
    if "pytest_exit" in observation:
        return True
    if "public_test" in observation:
        return any(
            key in observation
            for key in (
                "phase_results",
                "collected",
                "collection_errors",
                "deselected",
                "deselected_nodes",
            )
        )
    # A surviving call verdict is still evidence when the selector was lost.
    phases = observation.get("phase_results")
    return isinstance(phases, (list, tuple)) and any(
        isinstance(p, Mapping)
        and p.get("call") in ("passed", "failed", "skipped", "unverified")
        for p in phases
    )


def failed_pytest_call(row: Mapping[str, Any]) -> bool:
    """A failed teardown can prevent certification without erasing the call failure."""
    observation = row.get("observation")
    if not isinstance(observation, Mapping):
        return False
    phases = observation.get("phase_results")
    return isinstance(phases, (list, tuple)) and any(
        isinstance(p, Mapping) and p.get("call") == "failed" and "wasxfail" not in p
        for p in phases
    )


def _consistent_assertion(row: Mapping[str, Any]) -> bool:
    if "expected" not in row or "actual" not in row:
        return False
    observation = row.get("observation", {})
    if not isinstance(observation, Mapping):
        return False
    if _reports_pytest(row) and not pytest_witness(row):
        return False
    boundary = observation.get("boundary", "return")
    if boundary not in ("return", "raise", "mixed"):
        return False
    reached = observation.get("select") == "outcome" or boundary == "return"
    matches = reached and task_execution_json(row["expected"]) == task_execution_json(
        row["actual"]
    )
    return row.get("passed") is matches


def _positive_receipt(packet: Mapping[str, Any]) -> bool:
    if (
        packet.get("passed") is not True
        or type(packet.get("exit_code")) is not int
        or packet["exit_code"] != 0
    ):
        return False
    if "checks" in packet:
        measured = False
        for row in packet["checks"]:
            if isinstance(row, Mapping):
                if row.get("kind") == "unverified":
                    if (
                        "passed" in row
                        or "actual" in row
                        or failed_pytest_call(row)
                        or not all(_named(row.get(key)) for key in ("name", "reason"))
                    ):
                        return False
                    continue
                if _reports_missing_call(row) or (
                    "passed" in row and row["passed"] is not True
                ):
                    return False
                if (
                    "expected" in row or "actual" in row or _reports_pytest(row)
                ) and not _consistent_assertion(row):
                    return False
                if not row or (row.get("kind") == "behavior" and "passed" not in row):
                    return False
            elif not _named(row):
                return False
            # Older non-repair reviews also include free text or case descriptions.
            measured = True
        if not measured:
            return False
    return all(_positive_receipt(part) for part in packet.get("component_evidence", ()))


def behavior_verdict(packet: object) -> bool | None:
    """Assess an optional receipt without changing the bytes of historical snapshots."""
    if packet is None:
        return True
    if not isinstance(packet, Mapping) or packet.get("passed") is not True:
        return (
            False
            if isinstance(packet, Mapping) and packet.get("passed") is False
            else None
        )
    try:
        parts = list(behavior_components(packet, for_repair=True))
        if not packet.get("checks") or not _positive_receipt(packet):
            return None
        if any(repair_observation_status(p) == "unverified" for p in parts):
            return None
    except (ValueError, TypeError):
        return None
    return True


def measured_repair_checks(
    packet: Mapping[str, Any], findings: Iterable[Mapping[str, Any]] | None = None
) -> list[Mapping[str, Any]]:
    """Return the measured targets and controls only when all current findings reproduce."""
    if packet.get("passed") is not False:
        return []
    required = (
        {(f["id"], repair_finding_hash(f)) for f in findings}
        if findings is not None
        else None
    )
    reproduced = set()
    checks: list[Mapping[str, Any]] = []
    try:
        parts = list(behavior_components(packet, for_repair=True))
    except _UnboundObservation:
        return []
    # Old combined receipts omit the rows of ordinary stage probes. Where their
    # names collide with a claimed target, only the individual probe can resolve it.
    unowned: Counter[str] = Counter()
    if required and packet.get("component_evidence"):
        unowned.update(
            r["name"]
            for r in packet["checks"]
            if isinstance(r, Mapping) and _named(r.get("name"))
        )
        for part in parts:
            unowned.subtract(
                r["name"]
                for r in part.get("checks", ())
                if isinstance(r, Mapping) and _named(r.get("name"))
            )
    for part in parts:
        binding = part.get("repair_obligations")
        if (
            part.get("passed") is not False
            or part.get("candidate") != packet.get("candidate")
            or not isinstance(binding, Mapping)
            or not binding.get("controls")
        ):
            continue
        try:
            check_repair_binding(part)
        except (TypeError, ValueError):
            continue
        rows = part["checks"]
        measured_rows = [
            r for r in rows if not unowned[r["name"]] and _measured_repair_row(r)
        ]
        measured_part = {
            **part,
            "checks": [r for r in rows if not unowned[r["name"]]],
        }
        sources = part.get("finding_source_sha256", {})
        if not isinstance(sources, Mapping) or not isinstance(
            binding.get("findings"), Mapping
        ):
            continue
        selected = set()
        for fid, targets in binding["findings"].items():
            digest = sources.get(fid)
            if digest is not None and not isinstance(digest, str):
                continue
            identity = (fid, digest)
            if required is not None and identity not in required:
                continue
            if repair_observation_status(measured_part, fid) == "reproduced":
                reproduced.add(identity)
                selected.update(targets)
        if selected:
            selected.update(binding["controls"])
            checks.extend(r for r in measured_rows if r["name"] in selected)
    return checks if required is None or required <= reproduced else []


def has_measured_counterexample(
    packet: Mapping[str, Any], findings: Iterable[Mapping[str, Any]] | None = None
) -> bool:
    return bool(measured_repair_checks(packet, findings))


@dataclass(frozen=True, slots=True, kw_only=True)
class ExecutedLog:
    content: bytes

    @property
    def byte_count(self) -> int:
        return len(self.content)

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.content).hexdigest()


@dataclass(frozen=True, slots=True, kw_only=True)
class ExecutedCommand:
    manifest: JSONValue
    stdout: ExecutedLog
    stderr: ExecutedLog

    def __post_init__(self) -> None:
        object.__setattr__(self, "manifest", freeze_json(self.manifest))


@dataclass(frozen=True, slots=True, kw_only=True)
class ReviewDeclarations:
    """Nonempty user statements in the original task and planning order."""

    task_run_id: str
    planning_run_id: str
    plan_hash: str
    dependencies: tuple[DependencyReceipt, ...]
    decisions: tuple[UserDecision, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class ExecutedSuite:
    task_input: TaskInput
    prepared: TaskTestExecutionPrepared
    test_attempt: int
    test_history_length: int
    test_history_hash: str
    commands: tuple[ExecutedCommand, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class ExecutedReviewInput:
    source: FrozenSnapshot
    executed_suite: ExecutedSuite
    version: int = 2
    kind: str = "executed_task_review"
    user_declarations: tuple[ReviewDeclarations, ...] | None = field(
        default=None, metadata={"omit_none": True}
    )

    def to_dict(self) -> dict[str, Any]:
        return {
            **cast(dict[str, Any], task_execution_value(self)),
            "source": self.source.to_dict(),
        }

    @property
    def snapshot_id(self) -> str:
        return task_execution_hash(self.to_dict())


@dataclass(frozen=True, slots=True, kw_only=True)
class IntegrationReviewInput:
    source: FrozenSnapshot
    integration_id: str
    test_attempt: int
    test_evidence_hash: str
    commands: tuple[ExecutedCommand, ...]
    members: tuple[IntegrationMember, ...]
    test_change_paths: tuple[str, ...] = ()
    version: int = 1
    kind: str = "executed_integration_review"
    user_declarations: tuple[ReviewDeclarations, ...] | None = field(
        default=None, metadata={"omit_none": True}
    )
    behavior_evidence: JSONValue = field(default=None, metadata={"omit_none": True})

    acceptance_evidence: JSONValue = field(default=None, metadata={"omit_none": True})

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "acceptance_evidence", freeze_json(self.acceptance_evidence)
        )
        object.__setattr__(
            self, "behavior_evidence", freeze_json(self.behavior_evidence)
        )
        if self.version != (
            3
            if self.acceptance_evidence is not None
            else 1
            if self.behavior_evidence is None
            else 2
        ):
            raise ValueError("integration review version differs from its evidence")

    @property
    def behavior_passed(self) -> bool | None:
        verdict = behavior_verdict(self.behavior_evidence)
        if verdict is not True:
            return verdict
        return self.acceptance_evidence is None or (
            isinstance(self.acceptance_evidence, Mapping)
            and self.acceptance_evidence.get("passed") is True
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            **cast(dict[str, Any], task_execution_value(self)),
            "source": self.source.to_dict(),
        }

    @property
    def snapshot_id(self) -> str:
        return task_execution_hash(self.to_dict())


def integration_review_basis(data: dict[str, Any]) -> str:
    """Match every input except the optional observations and their registration."""
    return task_execution_hash(
        {
            k: v
            for k, v in data.items()
            if k not in ("version", "behavior_evidence", "acceptance_evidence")
        }
    )


type ReviewInput = FrozenSnapshot | ExecutedReviewInput | IntegrationReviewInput


def review_source(value: ReviewInput) -> FrozenSnapshot:
    return value if isinstance(value, FrozenSnapshot) else value.source
