"""Carry a verified same-candidate measurement into an additive independent review."""

from typing import Any

from multi_agent.core.acceptance_witnesses import scenario_key
from multi_agent.core.review_input import behavior_verdict
from multi_agent.core.task_execution import task_execution_hash, task_execution_json

from .acceptance_evidence import permits_extension
from .behavior_evidence import (
    combined_verdict,
    decode_behavior_evidence,
    repair_component_summaries,
    verdict_exit_code,
)


def _uses(plan: dict[str, Any]) -> dict[str, set[tuple[str, str, int, str]]]:
    uses: dict[str, set[tuple[str, str, int, str]]] = {}
    for row in plan["rows"]:
        for obligation in row["obligations"]:
            for scenario in obligation["scenarios"]:
                uses.setdefault(scenario, set()).add(
                    (
                        row["task_run_id"],
                        row["task_hash"],
                        row["ordinal"],
                        obligation["id"],
                    )
                )
    return uses


def supplement(
    prior: dict[str, Any],
    prior_packet: dict[str, Any] | None,
    judgments: dict[str, Any],
    plan: dict[str, Any],
    new_packet: dict[str, Any] | None,
    fresh: list[dict[str, Any]],
    *,
    round_id: str,
    snapshot_id: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    old = prior["plan"]
    if (
        prior.get("plan_sha256") != task_execution_hash(old)
        or judgments.get("plan_sha256") != prior["plan_sha256"]
        or task_execution_json(judgments.get("plan")) != task_execution_json(old)
        or judgments.get("independently_reviewed") is not True
    ):
        raise ValueError(
            "the prior independent judgments refer to a different registration"
        )
    if any(
        old[k] != plan[k] for k in ("integration_id", "candidate")
    ) or not permits_extension(old, plan):
        raise ValueError(
            "supplement requires the same candidate and an additive registration"
        )
    earlier = _uses(old)
    later = _uses(plan)
    if any(later.get(key) != bindings for key, bindings in earlier.items()):
        raise ValueError(
            "an earlier scenario cannot be reassigned to another criterion or obligation"
        )
    if prior_packet is None and (
        prior["observations"] or new_packet is None or not fresh
    ):
        raise ValueError(
            "a previously unmeasured review requires a new registered observation"
        )
    packets = []
    for registered, received in ((old, prior_packet), (plan, new_packet)):
        if received is None:
            continue
        # Summaries omit ordinary components' rows and nested receipts. An
        # inconsistent success must not become eligible by losing that detail.
        if received.get("passed") is True and behavior_verdict(received) is not True:
            raise ValueError("supplement cannot carry inconsistent behavioral evidence")
        packets.append(received)
        scope = received.get("acceptance_coverage")
        if (
            not isinstance(scope, dict)
            or received.get("candidate") != registered["candidate"]
            or scope.get("integration_id") != registered["integration_id"]
            or scope.get("plan_sha256") != task_execution_hash(registered)
        ):
            raise ValueError(
                "supplement requires each original candidate-bound registered receipt"
            )
    executions = [
        run for packet in packets for run in packet["acceptance_coverage"]["executions"]
    ]
    hashes = [r["probe_sha256"] for r in executions]
    if len(set(hashes)) != len(hashes):
        raise ValueError(
            "supplementary observations must come from separate registered probes"
        )
    passed = combined_verdict(packets)
    packet = decode_behavior_evidence(
        {
            "candidate": plan["candidate"],
            "passed": passed,
            "exit_code": verdict_exit_code(passed),
            "probe_sha256": task_execution_hash(
                [(r["probe_sha256"], r["sha256"]) for r in executions]
            ),
            "checks": [check for p in packets for check in p["checks"]],
            "component_evidence": repair_component_summaries(
                packets, include_ordinary=True
            ),
            "acceptance_coverage": {
                "version": 1,
                "integration_id": plan["integration_id"],
                "plan_sha256": task_execution_hash(plan),
                "executions": executions,
            },
            "prior_criterion_review": {
                "round_id": round_id,
                "snapshot_id": snapshot_id,
                "plan_sha256": prior["plan_sha256"],
                "criteria": [
                    {
                        k: r[k]
                        for k in (
                            "task_run_id",
                            "task_hash",
                            "ordinal",
                            "text",
                            "failed",
                            "missing",
                            "reviewers",
                        )
                    }
                    for r in judgments["rows"]
                ],
            },
        },
        plan["candidate"],
    )
    eligible = {scenario_key(s) for s in old["scenarios"]}
    previous = [
        v
        for v in prior["observations"]
        if v.get("kind") == "required_probe"
        or (v["probe_sha256"], v.get("id")) in eligible
    ]
    return packet, [*previous, *fresh]
