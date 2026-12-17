"""Read the host's bounded behavioral test packet for one exact Git candidate."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from multi_agent.core import behavior_history
from multi_agent.core.review_input import behavior_components, check_repair_binding
from multi_agent.core.task_execution import task_execution_json

MAX_BEHAVIOR_BYTES = 256 * 1024


def repair_component_summaries(
    packets: list[dict[str, Any]],
    *,
    include_ordinary: bool = False,
) -> list[dict[str, Any]] | None:
    """Retain each probe's own rows when receipts concatenate their checks."""
    if not include_ordinary and not any(
        "repair_obligations" in part for p in packets for part in behavior_components(p)
    ):
        return None
    components = []
    offset = 0
    for packet in packets:
        parts = tuple(behavior_components(packet, for_repair=True))
        children = packet.get("component_evidence", ())
        nested = any("component_evidence" in child for child in children)
        for part in parts:
            check_repair_binding(part)
            summary = {
                k: v
                for k, v in part.items()
                if k
                not in (
                    "checks",
                    "repair_check_slice",
                    "acceptance_coverage",
                    "prior_criterion_review",
                )
            }
            if (
                children
                and "checks" in part
                and ("repair_check_slice" not in part or nested)
            ):
                # An inline component owns only its explicit rows. Nested slices
                # are relative to their immediate parent, not the outer packet.
                summary["checks"] = part["checks"]
            elif children and "repair_check_slice" in part:
                first, last = part["repair_check_slice"]
                summary["repair_check_slice"] = [offset + first, offset + last]
            elif "repair_obligations" in part or (include_ordinary and len(parts) == 1):
                summary["repair_check_slice"] = [offset, offset + len(packet["checks"])]
            components.append(summary)
        offset += len(packet["checks"])
    return components


def unverified_check(check: object) -> bool:
    return (
        isinstance(check, dict)
        and check.get("kind") == "unverified"
        and all(
            isinstance(check.get(k), str) and check[k].strip()
            for k in ("name", "reason")
        )
        and "passed" not in check
        and "actual" not in check
    )


def verdict_exit_code(verdict: bool | None) -> int:
    if verdict is True:
        return 0
    if verdict is False:
        return 1
    if verdict is None:
        return 2
    raise ValueError("invalid behavior verdict")


def combined_verdict(packets: Iterable[dict[str, Any]]) -> bool | None:
    codes = {verdict_exit_code(packet["passed"]) for packet in packets}
    if 1 in codes:
        return False
    if 2 in codes:
        return None
    if not codes:
        raise ValueError("no behavior receipts to combine")
    return True


def decode_behavior_evidence(raw: object, candidate: str) -> dict[str, Any]:
    if not isinstance(raw, dict) or not isinstance(candidate, str):
        raise TypeError("invalid behavior evidence")
    if (
        not re.fullmatch(r"[a-f0-9]{40}", candidate)
        or raw.get("candidate") != candidate
    ):
        raise ValueError("behavior evidence refers to a different candidate")
    probe = raw.get("probe_sha256")
    if not isinstance(probe, str) or not re.fullmatch(r"[a-f0-9]{64}", probe):
        raise ValueError("behavior evidence requires a frozen probe SHA256")
    status = raw.get("exit_code")
    if (
        type(status) is not int
        or "passed" not in raw
        or status != verdict_exit_code(raw["passed"])
    ):
        raise ValueError("behavior evidence exit status differs from its verdict")
    checks = raw.get("checks")
    if (
        not isinstance(checks, list)
        or not checks
        or any(not isinstance(check, (str, dict)) or not check for check in checks)
    ):
        raise ValueError("behavior evidence requires nonempty test observations")
    observations = [
        check["passed"]
        for check in checks
        if isinstance(check, dict) and "passed" in check
    ]
    if any(type(item) is not bool for item in observations) or (
        observations
        and (
            raw["passed"]
            and not all(observations)
            or len(observations) == len(checks)
            and raw["passed"] != all(observations)
        )
    ):
        raise ValueError("behavior evidence verdict differs from the individual checks")
    components = raw.get("component_evidence")
    parts = components if isinstance(components, list) else []
    contains_unmeasured = any(
        isinstance(p, dict) and "passed" in p and p["passed"] is None for p in parts
    )
    if contains_unmeasured and (
        not all(
            isinstance(p, dict)
            and p.get("candidate") == candidate
            and "passed" in p
            and type(p.get("exit_code")) is int
            and p["exit_code"] == verdict_exit_code(p["passed"])
            for p in parts
        )
        or combined_verdict(parts) is not raw["passed"]
        or not any(unverified_check(c) for c in checks)
    ):
        raise ValueError(
            "combined behavior verdict differs from its component receipts"
        )
    # Only the unmeasured format adds these bindings. The runner verifies the
    # isolated execution, and the registered host result is checked at enrollment.
    for p in parts if contains_unmeasured else [raw]:
        if p["passed"] is None and any(
            not isinstance(p.get(key), str) or not re.fullmatch(r"[a-f0-9]{64}", p[key])
            for key in (
                "result_sha256",
                "declarations_sha256",
                "observer_execution_sha256",
            )
        ):
            raise ValueError(
                "unverified observations lack their registered execution hashes"
            )
    if status == 2:
        # Successful checks in an incomplete packet must come from a separate, successful
        # component. The individual process receipt below never mixes measurements and null.
        has_success = contains_unmeasured and any(p["passed"] is True for p in parts)
        if (components is not None and not contains_unmeasured) or not all(
            unverified_check(c)
            or (has_success and isinstance(c, dict) and c.get("passed") is True)
            for c in checks
        ):
            raise ValueError(
                "unverified behavior receipt requires identified, unmeasured checks"
            )
    if len(task_execution_json(raw).encode()) > MAX_BEHAVIOR_BYTES:
        raise ValueError("behavior evidence exceeds the packet byte limit")
    return raw


def cited_contract(citation: object) -> bool:
    return behavior_history.cited_contract(citation)


def read_behavior_evidence(path: Path, candidate: str) -> dict[str, Any]:
    with path.open("rb") as stream:
        data = stream.read(MAX_BEHAVIOR_BYTES + 1)
    if len(data) > MAX_BEHAVIOR_BYTES:
        raise ValueError("behavior evidence exceeds the packet byte limit")
    packet = decode_behavior_evidence(json.loads(data), candidate)
    # Only new submissions are subject to this preflight. Old receipts remain
    # readable for audit and explicit correction, without granting eligibility.
    for part in behavior_components(packet, for_repair=True):
        check_repair_binding(part)
    return packet
