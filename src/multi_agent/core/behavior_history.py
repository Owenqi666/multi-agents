"""Track behavioral checks across reviews and same-tree integration rebases."""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from itertools import pairwise
from typing import Any, Literal

from .acceptance_witnesses import scenario_key
from .review_input import (
    behavior_components,
    behavior_verdict,
    integration_review_basis,
)
from .task_execution import task_execution_hash, task_execution_json


def _registered_cases(plan: dict[str, Any]) -> set[tuple[str, str]]:
    return {scenario_key(s) for s in plan.get("scenarios", ())}


def review_verdict(packet: object, gate: object) -> bool | None:
    """An overall pass can still contain an explicit gap in a required probe."""
    result = behavior_verdict(packet)
    if result is not True or not isinstance(packet, dict) or not isinstance(gate, dict):
        return result
    if any(probe.get("unverified") for probe in gate.get("required_probes", ())):
        return None
    # A retest or an extension clears credit. The original packet still
    # identifies which of its checks belonged to the registered contract.
    plan = gate.get("plan", {})
    required = set(plan.get("required_probes", ()))
    cases = _registered_cases(plan)
    for part in behavior_components(packet, for_repair=True):
        probe = part.get("probe_sha256")
        for row in part.get("checks", ()):
            if (
                isinstance(row, dict)
                and row.get("kind") == "unverified"
                and (probe in required or (probe, row.get("name")) in cases)
            ):
                return None
    return True


@dataclass(frozen=True, slots=True)
class _Scenario:
    criterion: tuple[str, int]
    probe: str
    check_name: str
    expected: str
    # Names in messages belong to the source plan. Different plans can
    # label the same probe output differently without changing its identity.
    name: str = field(compare=False)

    @classmethod
    def from_plan(cls, row: dict[str, Any], case: dict[str, Any]) -> _Scenario:
        return cls(
            (row["task_run_id"], row["ordinal"]),
            *scenario_key(case),
            task_execution_json(case["expected"]),
            case["id"],
        )


def _registered_scenarios(plan: dict[str, Any]) -> set[_Scenario]:
    by_id = {s["id"]: s for s in plan.get("scenarios", ())}
    return {
        _Scenario.from_plan(row, by_id[name])
        for row in plan.get("rows", ())
        for obligation in row["obligations"]
        for name in obligation["scenarios"]
    }


def _scenarios(gate: dict[str, Any] | None, *, outstanding: bool) -> set[_Scenario]:
    """Identify a registered case by its criterion, probe, name and expectation."""
    if not gate:
        return set()
    by_id = {s["id"]: s for s in gate["plan"]["scenarios"]}
    return {
        _Scenario.from_plan(row, by_id[case["id"]])
        for row in gate["rows"]
        for obligation in row["obligations"]
        for case in obligation["scenarios"]
        if (case["status"] != "passed") == outstanding
    }


def cited_contract(citation: object) -> bool:
    return (
        isinstance(citation, dict)
        and all(
            isinstance(citation.get(k), str) and citation[k].strip()
            for k in ("label", "quote", "sha256")
        )
        and re.fullmatch(r"[a-f0-9]{64}", citation["sha256"]) is not None
    )


def amends_behavior(amendment: object, round_id: str, snapshot_id: str) -> bool:
    return (
        isinstance(amendment, dict)
        and amendment.get("prior_round") == round_id
        and amendment.get("prior_snapshot") == snapshot_id
        and isinstance(amendment.get("reason"), str)
        and bool(amendment["reason"].strip())
        and isinstance(amendment.get("sources"), list)
        and bool(amendment["sources"])
        and all(cited_contract(citation) for citation in amendment["sources"])
    )


@dataclass(frozen=True, slots=True)
class BehaviorReview:
    """Consecutive reviews of exactly the same snapshot, in link order."""

    rounds: tuple[str, ...]
    snapshot_id: str
    basis: str | None
    packet: dict[str, Any] | None
    plan_hash: str | None
    verdict: bool | None
    repeat_snapshot_id: str | None = None
    inherited_from: str | None = None
    gate: dict[str, Any] | None = None

    @property
    def round_id(self) -> str:
        return self.rounds[-1]

    @classmethod
    def from_snapshot(
        cls, rounds: tuple[str, ...], snapshot_id: str, data: dict[str, Any]
    ) -> BehaviorReview:
        packet = data.get("behavior_evidence")
        verdict = review_verdict(packet, data.get("acceptance_evidence"))
        # Only a pending observation or its explicit correction needs a
        # second comparison with the optional evidence sections removed.
        needs_basis = verdict is not True or (
            packet is not None and "amendment" in packet
        )
        return cls(
            rounds,
            snapshot_id,
            integration_review_basis(data) if needs_basis else None,
            packet,
            data.get("acceptance_evidence", {}).get("plan_sha256"),
            verdict,
            gate=data.get("acceptance_evidence"),
        )

    def missing_registrations(
        self,
        plan: dict[str, Any],
        prior: BehaviorReview | None,
        history: tuple[BehaviorReview, ...],
        completed: Callable[[str], bool],
        candidate: str,
    ) -> list[str]:
        """Cover cases added after the parent's last review, even before its first."""
        registered = _registered_scenarios(plan)
        reviewed = (
            _registered_scenarios(prior.gate["plan"]) if prior and prior.gate else set()
        )
        missing = self._uncovered(registered - reviewed, history, completed, candidate)
        return sorted({item.name for item in missing})

    def covers_scenarios(
        self,
        prior: BehaviorReview,
        history: tuple[BehaviorReview, ...],
        completed: Callable[[str], bool],
        candidate: str,
    ) -> bool:
        return not self._uncovered(
            _scenarios(prior.gate, outstanding=True),
            history,
            completed,
            candidate,
            prior,
        )

    def _uncovered(
        self,
        required: set[_Scenario],
        history: tuple[BehaviorReview, ...],
        completed: Callable[[str], bool],
        candidate: str,
        prior: BehaviorReview | None = None,
    ) -> set[_Scenario]:
        # A new registration may have no observation yet. It still needs
        # the same local reproduction and cited correction as a failed
        # case. If there was an observation, reproduce its inputs too.
        if not required:
            return set()
        passed = _scenarios(self.gate, outstanding=False)
        missing = required - passed
        if not missing:
            return missing
        for observed, fixed in pairwise(history):
            if (
                observed.verdict is False
                and fixed.verdict is True
                and fixed.replaces(observed, completed)
                and all(
                    row.packet and row.packet.get("candidate") == candidate
                    for row in (observed, fixed, self)
                )
                and (
                    prior is None
                    or prior.packet is None
                    or remeasured(prior, observed, candidate)
                )
            ):
                missing.difference_update(
                    _corrected_cases(passed, observed, fixed, self)
                )
        return missing

    def replaces(self, prior: BehaviorReview, completed: Callable[[str], bool]) -> bool:
        return self.replacement_status(prior, completed) == "replaced"

    def replacement_status(
        self, prior: BehaviorReview, completed: Callable[[str], bool]
    ) -> Literal["replaced", "repeat"] | None:
        if (
            not self.packet
            or not prior.packet
            or self.basis is None
            or self.basis != prior.basis
        ):
            return None
        if amends_behavior(
            self.packet.get("amendment"), prior.round_id, prior.snapshot_id
        ):
            if not completed(prior.round_id):
                return None
            if any(map(completed, self.rounds)):
                return "replaced"
            return "repeat" if self.verdict is True else None
        link = self.packet.get("prior_criterion_review")
        old = prior.packet.get("checks")
        # A supplement may carry an unresolved observation forward as part of a
        # larger negative packet. It cannot silently change a failure to success.
        if (
            isinstance(link, dict)
            and link.get("round_id") == prior.round_id
            and link.get("snapshot_id") == prior.snapshot_id
            and prior.plan_hash is not None
            and link.get("plan_sha256") == prior.plan_hash
            and isinstance(old, list)
            and bool(old)
            and isinstance(self.packet.get("checks"), list)
            and task_execution_json(self.packet["checks"][: len(old)])
            == task_execution_json(old)
            and self.verdict is not True
            and completed(prior.round_id)
        ):
            return "replaced"
        return None


def unresolved_behavior(
    history: Iterable[BehaviorReview], completed: Callable[[str], bool]
) -> BehaviorReview | None:
    """Return one outstanding packet to review. Independent failures stay separate."""
    return next(iter(pending_reviews(history, completed)), None)


def pending_reviews(
    history: Iterable[BehaviorReview], completed: Callable[[str], bool]
) -> tuple[BehaviorReview, ...]:
    pending: dict[str, BehaviorReview] = {}
    prior_key: str | None = None
    repeat = None
    for current in history:
        repeat = None
        key = (
            task_execution_hash(current.packet) if current.verdict is not True else None
        )
        if prior_key is not None and prior_key in pending and key != prior_key:
            prior = pending[prior_key]
            status = current.replacement_status(prior, completed)
            if status == "replaced":
                del pending[prior_key]
            elif status == "repeat":
                # Keep the failure. Only another review of this exact amendment
                # can finish it, and an intervening snapshot ends that option.
                repeat = replace(prior, repeat_snapshot_id=current.snapshot_id)
        if key is not None:
            pending[key] = current
        prior_key = key
    if repeat is not None:
        return (repeat, *(p for p in pending.values() if p.round_id != repeat.round_id))
    return tuple(reversed(pending.values()))


def _assertions(review: BehaviorReview) -> dict[tuple[str, str], dict[str, Any] | None]:
    """Index each probe once. Repeated names cannot establish an exact correction."""
    rows: dict[tuple[str, str], dict[str, Any] | None] = {}
    if not review.packet:
        return rows
    for part in behavior_components(review.packet, for_repair=True):
        probe = part.get("probe_sha256")
        for row in part.get("checks", ()):
            if not isinstance(row, dict):
                continue
            name = row.get("name", row.get("id"))
            if isinstance(probe, str) and isinstance(name, str):
                key = (probe, name)
                rows[key] = row if key not in rows else None
    return rows


def _corrected_cases(
    passed: set[_Scenario],
    observed: BehaviorReview,
    fixed: BehaviorReview,
    latest: BehaviorReview,
) -> Iterable[_Scenario]:
    """A cited correction may change the expectation, never the observation."""
    before = _assertions(observed)
    after = _assertions(fixed)
    current = after if fixed is latest else _assertions(latest)
    for case in passed:
        key = (case.probe, case.check_name)
        old = before.get(key)
        if (
            not old
            or old.get("passed") is not False
            or "expected" not in old
            or "actual" not in old
            or task_execution_json(old["actual"]) != case.expected
        ):
            continue
        corrected = task_execution_json(
            {**old, "expected": old["actual"], "passed": True}
        )
        if all(
            task_execution_json(rows.get(key)) == corrected for rows in (after, current)
        ):
            yield replace(case, expected=task_execution_json(old["expected"]))


def _check_keys(row: dict[str, Any]) -> Iterable[str]:
    """Require the same input and target. Outcomes and diagnostics can change."""
    missing = row.get("kind") == "unverified"
    data = {k: v for k, v in row.items() if k not in ("actual", "passed", "expected")}
    if missing:
        data.pop("reason", None)
        data.pop("diagnostic", None)
    if data.get("kind") in ("unverified", "behavior"):
        data.pop("kind")

    if isinstance(data.get("name"), str):
        yield task_execution_json(("case", data["name"]))
        # Before the first measurement a named fixture may have only
        # the planned input and/or expectation. Bind whichever were
        # declared, without requiring output metadata that did not exist.
        planned = missing and data.keys() <= {"name", "input"}
        if planned or not missing:
            fields = {k: row[k] for k in ("input", "expected") if k in row}
            if planned:
                if fields:
                    yield task_execution_json(("fixture", data["name"], fields))
                return
            if len(fields) == 2:
                for field, value in fields.items():
                    yield task_execution_json(("fixture", data["name"], {field: value}))
            if fields:
                yield task_execution_json(("fixture", data["name"], fields))

    obs = data.get("observation")
    nodes = set()
    if isinstance(obs, dict):
        obs = obs.copy()
        for k in ("boundary", "observations"):
            obs.pop(k, None)
        if "registered_command" in obs:
            for k in (
                "exit_code",
                "test_evidence_hash",
                "manifest_sha256",
                "stdout_sha256",
                "workbench_stdout_sha256",
            ):
                obs.pop(k, None)
        if "public_test" in obs:
            # Selection and collected cases matter, not order or an early exit.
            nodes.update(obs.pop("collected", ()))
            nodes.update(
                p["nodeid"]
                for p in obs.pop("phase_results", ())
                if isinstance(p, dict) and "nodeid" in p
            )
            for k in (
                "pytest_exit",
                "collection_errors",
                "deselected",
                "deselected_nodes",
            ):
                obs.pop(k, None)
        data["observation"] = obs
    selector = task_execution_hash(data)
    yield selector
    if not missing or "expected" in row:
        yield task_execution_json(
            (selector, "expected", "expected" in row, row.get("expected"))
        )
    for node in nodes:
        yield task_execution_json((selector, "test", node))


def _check_counts(
    packet: dict[str, Any], *, measured: bool, plan: dict[str, Any] | None = None
) -> Counter[tuple[str, str]]:
    """A supplement hashes its results. Identify probes by their individual receipts."""
    checks: Counter[tuple[str, str]] = Counter()
    required = set((plan or {}).get("required_probes", ()))
    cases = _registered_cases(plan or {})
    parts = tuple(behavior_components(packet, for_repair=True))
    remaining = len(packet["checks"])
    for part in parts:
        probe = part.get("probe_sha256")
        # Only an unambiguous single-probe summary owns all rows implicitly.
        rows = part.get("checks", packet["checks"] if len(parts) == 1 else ())
        if not isinstance(probe, str) or not probe or not rows:
            raise ValueError("cannot identify the probe for each behavioral check")
        remaining -= len(rows)
        for row in rows:
            if isinstance(row, dict):
                if measured and type(row.get("passed")) is not bool:
                    continue
                if (
                    plan
                    and part.get("passed") is True
                    and row.get("kind") == "unverified"
                    and probe not in required
                    and (probe, row.get("name")) not in cases
                ):
                    # A separate optional probe need not fill an unrelated gap.
                    continue
                for key in _check_keys(row):
                    checks[probe, key] += 1
            elif isinstance(row, str):
                checks[probe, task_execution_json(row)] += 1
    if remaining:
        raise ValueError("some behavioral checks have no recorded probe")
    return checks


def remeasured(
    original: BehaviorReview, review: BehaviorReview, candidate: str
) -> bool:
    """Match the probe and each obligation, without transferring the old verdict."""
    old, fresh = original.packet, review.packet
    if not old or not fresh or fresh.get("candidate") != candidate:
        return False
    try:
        plan = (original.gate or {}).get("plan")
        required = _check_counts(old, measured=False, plan=plan)
        return bool(required) and required <= _check_counts(fresh, measured=True)
    except (KeyError, TypeError, ValueError):
        return False
