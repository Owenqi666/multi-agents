"""Validate the identity and scope of recorded acceptance observations."""

from collections.abc import Mapping
from typing import Any

from .task_execution import task_execution_hash, task_execution_json


def scenario_key(scenario: Mapping[str, Any]) -> tuple[str, str]:
    """A plan ID names a requirement. A check name is local to one probe."""
    return scenario["probe_sha256"], scenario.get("check_name", scenario["id"])


def pytest_witness(row: Mapping[str, Any]) -> bool:
    """Validate the supplied phases, including optional case IDs on named selections."""
    obs = row.get("observation")
    if not isinstance(obs, Mapping):
        return False
    public = obs.get("public_test")
    phases = obs.get("phase_results")
    if (
        not isinstance(public, str)
        or not public.strip()
        or not isinstance(phases, (list, tuple))
        or not phases
        or not all(isinstance(p, Mapping) for p in phases)
        or type(obs.get("pytest_exit")) is not int
        or obs["pytest_exit"] not in (0, 1)
        or row.get("expected") != "passed"
    ):
        return False
    complete = row.get("actual") == "passed"
    whole = "::" not in public
    if whole and (
        obs.get("scope") != "file"
        or "collected" not in obs
        or (
            complete
            and (
                obs.get("deselected") is not False
                or obs.get("collection_errors") not in ([], ())
            )
        )
    ):
        return False
    # Older named receipts contain the ordered phase list alone. Where a
    # collector or case IDs are present, they must describe this exact node.
    if "collected" in obs or any("nodeid" in p for p in phases):
        reported = [p.get("nodeid") for p in phases]
        collected = obs.get("collected", reported)

        def matches(node: object) -> bool:
            if not isinstance(node, str):
                return False
            if whole:
                return node.startswith(public + "::")
            return node == public or (
                node.startswith(public + "[") and node.endswith("]")
            )

        if (
            not isinstance(collected, (list, tuple))
            or not all(matches(n) for n in (*collected, *reported))
            or len(set(collected)) != len(collected)
            or len(set(reported)) != len(reported)
            or not set(reported) <= set(collected)
            or (complete and len(reported) != len(collected))
        ):
            return False
    if row.get("actual") == "failed":
        return any(
            p.get("setup") == p.get("teardown") == "passed"
            and p.get("call") == "failed"
            and "wasxfail" not in p
            for p in phases
        )
    return (
        complete
        and not obs.get("deselected_nodes")
        and not obs.get("deselected")
        and all(
            "wasxfail" not in p
            and all(p.get(k) == "passed" for k in ("setup", "call", "teardown"))
            for p in phases
        )
    )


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
    identifiers = {scenario_key(s): s["id"] for s in registered.values()}
    scenarios = {s["id"]: s for o in row["obligations"] for s in o["scenarios"]}
    bindings: dict[str, list[str]] = {}
    for obligation in row["obligations"]:
        for scenario in obligation["scenarios"]:
            bindings.setdefault(scenario["id"], []).append(obligation["id"])
    keys = {}
    for value in gate["observations"]:
        name = identifiers.get((value["probe_sha256"], value.get("id")))
        if (
            name is None
            or name not in scenarios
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
