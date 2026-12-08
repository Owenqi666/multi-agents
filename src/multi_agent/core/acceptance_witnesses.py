"""Identify two registered labels for exactly the same recorded runtime observation."""

from typing import Any

from .task_execution import task_execution_hash, task_execution_json


def substitutes(
    gate: dict[str, Any],
    row: dict[str, Any],
    cited: set[str],
    packet: dict[str, Any] | None,
) -> dict[str, dict[str, str]]:
    plan = gate.get("plan", {})
    if not packet or not plan or packet.get("candidate") != plan["candidate"]:
        return {}
    scope = packet.get("acceptance_coverage", {})
    if (
        scope.get("integration_id") != plan["integration_id"]
        or scope.get("plan_sha256") != gate["plan_sha256"]
        or gate["plan_sha256"] != task_execution_hash(plan)
    ):
        return {}
    executions = {(r["probe_sha256"], r["sha256"]) for r in scope["executions"]}
    registered = {s["id"]: s for s in plan["scenarios"]}
    scenarios = {s["id"]: s for o in row["obligations"] for s in o["scenarios"]}
    bindings: dict[str, list[str]] = {}
    for obligation in row["obligations"]:
        for scenario in obligation["scenarios"]:
            bindings.setdefault(scenario["id"], []).append(obligation["id"])
    keys = {}
    for value in gate["observations"]:
        name = value.get("id")
        if (
            name not in scenarios
            or scenarios[name]["status"] != "passed"
            or value.get("passed") is not True
        ):
            continue
        execution = value["probe_sha256"], value["result_sha256"]
        if (
            execution not in executions
            or execution
            != (registered[name]["probe_sha256"], scenarios[name]["result_sha256"])
            or task_execution_json(value["expected"])
            != task_execution_json(registered[name]["expected"])
            or task_execution_json(value["actual"])
            != task_execution_json(value["expected"])
        ):
            continue
        observation = value["observation"]
        # All selectors must identify the recorded call, including which call and projected value.
        traced = all(
            k in observation
            for k in (
                "action",
                "candidate_file",
                "function",
                "select",
                "path",
                "observations",
            )
        )
        tested = all(
            k in observation
            for k in ("public_test", "file_sha256", "phase_results", "pytest_exit")
        )
        command = (
            observation.get("mode") == "verified_registered_receipt"
            and "manifest_sha256" in observation
        )
        if traced or tested or command:
            keys[name] = task_execution_json(
                [
                    sorted(bindings[name]),
                    execution,
                    observation,
                    value["expected"],
                    value["actual"],
                ]
            )
    signed = {keys[name]: name for name in sorted(cited) if name in keys}
    return {
        name: {
            "represented_by": signed[key],
            "basis": "same registered obligation, execution, runtime observation and typed assertion",
            "probe_sha256": scenarios[name]["probe_sha256"],
            "result_sha256": scenarios[name]["result_sha256"],
        }
        for name, key in keys.items()
        if name not in cited and key in signed
    }
