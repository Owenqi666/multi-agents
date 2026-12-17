"""Render historical owner observations without repeating every passing node ID."""

from copy import deepcopy
from typing import Any

from multi_agent.core.planning import planning_json


def _fold_passes(result: dict[str, Any]) -> None:
    passed = {"setup": "passed", "call": "passed", "teardown": "passed"}
    for source in (
        result,
        result.get("input_control", {}),
        *result.get("reference_controls", ()),
    ):
        for check in source.get("checks", ()):
            obs = check.get("observation")
            if check.get("passed") is not True or not isinstance(obs, dict):
                continue
            cases = obs.get("collected")
            if (
                isinstance(obs.get("public_test"), str)
                and isinstance(cases, list)
                and len(cases) > 1
                and all(isinstance(node, str) for node in cases)
                and "phases_for_each_collected_node" not in obs
                and obs.get("phase_results")
                == [{"nodeid": node, **passed} for node in cases]
            ):
                del obs["phase_results"]
                obs["phases_for_each_collected_node"] = passed


def owner_task_json(task: dict[str, Any]) -> str:
    previous = task.get("previous_selected_test_results")
    if not previous or not previous.get("superseded"):
        return planning_json(task)

    # The owner gets a private view. Never edit current runs or evidence on disk.
    report = dict(previous)
    for key in ("superseded", "replacement_requests"):
        if key in previous:
            report[key] = deepcopy(previous[key])
    try:
        for row in report["superseded"]:
            _fold_passes(row["original_observation"])
        for change in report.get("replacement_requests", ()):
            _fold_passes(change.get("prior_measurement", {}).get("result", {}))
    except (AttributeError, KeyError, TypeError):
        # A historical receipt with a different shape can still be read verbatim.
        return planning_json(task)
    return planning_json({**task, "previous_selected_test_results": report})
