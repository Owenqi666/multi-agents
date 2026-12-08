"""Immutable executed review inputs, separate from legacy supplied evidence."""

import hashlib
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, cast

from .events import JSONValue, freeze_json
from .integration import IntegrationMember
from .snapshot import FrozenSnapshot
from .task_execution import (
    task_execution_hash,
    task_execution_json,
    task_execution_value,
)
from .task_state import TaskInput
from .task_test_events import TaskTestExecutionPrepared


def behavior_components(
    packet: Mapping[str, Any], *, for_repair: bool = False
) -> Iterator[Mapping[str, Any]]:
    parts = packet.get("component_evidence")
    if not isinstance(parts, (list, tuple)) or not parts:
        yield packet
        return
    rows = packet.get("checks", ())
    next_row = 0
    for part in parts:
        if not isinstance(part, Mapping):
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
            part = {**part, "checks": rows[start:end]}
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


def repair_observation_status(
    packet: Mapping[str, Any], finding_id: str | None = None
) -> str | None:
    """Evaluate only the target and control IDs registered for this individual probe."""
    binding = packet.get("repair_obligations")
    if binding is None:
        return None
    if not isinstance(binding, Mapping) or not isinstance(
        binding.get("findings"), Mapping
    ):
        raise TypeError("repair evidence lacks its registered finding observations")
    findings = binding["findings"]
    controls_ids = binding.get("controls")
    if not isinstance(controls_ids, (list, tuple)) or not all(
        isinstance(ids, (list, tuple)) and all(isinstance(i, str) for i in ids)
        for ids in (controls_ids, *findings.values())
    ):
        raise ValueError("repair evidence needs registered observation IDs")
    measured = {
        row["name"]: row["passed"]
        for row in packet.get("checks", ())
        if isinstance(row, Mapping) and row.get("kind") == "behavior"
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


def _measured_repair_row(row: Mapping[str, Any]) -> bool:
    if row.get("kind") != "behavior" or "expected" not in row or "actual" not in row:
        return False
    observation = row.get("observation", {})
    reached = (
        observation.get("select") == "outcome"
        or observation.get("boundary", "return") == "return"
    )
    matches = reached and task_execution_json(row["expected"]) == task_execution_json(
        row["actual"]
    )
    return row.get("passed") is matches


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
    parts = list(behavior_components(packet, for_repair=True))
    # Old combined receipts omit the rows of ordinary stage probes. Where their
    # names collide with a claimed target, only the individual probe can resolve it.
    unowned: Counter[str] = Counter()
    if required and packet.get("component_evidence"):
        unowned.update(
            r["name"]
            for r in packet["checks"]
            if isinstance(r, Mapping) and "name" in r
        )
        for part in parts:
            unowned.subtract(
                r["name"]
                for r in part.get("checks", ())
                if isinstance(r, Mapping) and "name" in r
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
        rows = [
            r for r in part.get("checks", ()) if isinstance(r, Mapping) and "name" in r
        ]
        if len({r["name"] for r in rows}) != len(rows):
            continue  # A target or control ID must identify one row within this probe.
        measured_rows = [
            r for r in rows if unowned[r["name"]] <= 0 and _measured_repair_row(r)
        ]
        measured_part = {**part, "checks": measured_rows}
        sources = part.get("finding_source_sha256", {})
        if not isinstance(sources, Mapping) or not isinstance(
            binding.get("findings"), Mapping
        ):
            continue
        selected = set()
        for fid, targets in binding["findings"].items():
            identity = (fid, sources.get(fid))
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
        behavior = self.behavior_evidence
        if isinstance(behavior, Mapping):
            if "passed" in behavior and behavior["passed"] is None:
                return None
            if behavior.get("passed") is True and any(
                repair_observation_status(p) == "unverified"
                for p in behavior_components(behavior)
            ):
                return None
        if self.acceptance_evidence is not None and not (
            isinstance(self.acceptance_evidence, Mapping)
            and self.acceptance_evidence.get("passed") is True
        ):
            return False
        return self.behavior_evidence is None or (
            isinstance(self.behavior_evidence, Mapping)
            and self.behavior_evidence.get("passed") is True
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            **cast(dict[str, Any], task_execution_value(self)),
            "source": self.source.to_dict(),
        }

    @property
    def snapshot_id(self) -> str:
        return task_execution_hash(self.to_dict())


type ReviewInput = FrozenSnapshot | ExecutedReviewInput | IntegrationReviewInput


def review_source(value: ReviewInput) -> FrozenSnapshot:
    return value if isinstance(value, FrozenSnapshot) else value.source
