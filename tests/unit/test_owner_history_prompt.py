"""Only redundant passing case details can be folded in an owner's history."""

import json
from copy import deepcopy

import pytest

from multi_agent.cli.owner_history_prompt import owner_task_json
from multi_agent.core.planning import planning_json

PASSED = {"setup": "passed", "call": "passed", "teardown": "passed"}
NODES = [f"test_items.py::test_item[{n}]" for n in range(48)]


def observation():
    return {
        "public_test": "test_items.py::test_item",
        "collected": NODES,
        "phase_results": [{"nodeid": name, **PASSED} for name in NODES],
    }


def test_historical_observations_round_trip_without_changing_the_receipt():
    check = {"passed": True, "observation": observation()}
    row = {"checks": [check], "output": "test output", "diagnostic_truncated": True}
    rerun = {
        **row,
        "status": "unverified",
        "missing_cases": ["test_items.py::test_item[earlier]"],
        "input_control": {**row, "displaced_modules": ["tests/ref.py"]},
        "reference_controls": [{**row, "context_candidate": "previous"}],
    }
    history = {
        "runs": [{"result": rerun}],
        "superseded": [{"original_observation": row}],
        "replacement_requests": [
            {"prior_measurement": {"sha256": "prior", "result": rerun}},
            {"prior_measurement": {"summary_only": True}},
            {"applied": False},
        ],
        "rejected_requests": [{"reason": "missing path"}],
    }
    task = {"previous_selected_test_results": history, "confirmed_goal": "Keep cases"}
    frozen = planning_json(task)
    rendered = owner_task_json(task)
    assert len(rendered) < len(frozen)
    assert planning_json(task) == frozen
    decoded = json.loads(rendered)
    projected = decoded["previous_selected_test_results"]
    assert projected["runs"] == history["runs"]
    earlier = projected["replacement_requests"][0]["prior_measurement"]["result"]
    for result in (
        projected["superseded"][0]["original_observation"],
        earlier,
        earlier["input_control"],
        *earlier["reference_controls"],
    ):
        obs = result["checks"][0]["observation"]
        stages = obs.pop("phases_for_each_collected_node")
        assert stages == PASSED and "phase_results" not in obs
        obs["phase_results"] = [{"nodeid": node, **stages} for node in obs["collected"]]
    assert planning_json(decoded) == frozen


@pytest.mark.parametrize(
    "case",
    ["prior", "failed", "xfail", "missing", "order", "other", "ambiguous", "status"],
)
def test_keep_nonstandard_cases_verbatim(case):
    data = observation()
    phases = data["phase_results"]
    if case == "prior":
        data.pop("collected")
    elif case == "failed":
        phases[0]["call"] = "failed"
    elif case == "xfail":
        phases[0]["wasxfail"] = "earlier failure"
    elif case == "missing":
        phases.pop()
    elif case == "order":
        phases.reverse()
    elif case == "other":
        data.pop("public_test")
    elif case == "ambiguous":
        data["phases_for_each_collected_node"] = "unknown"
    row = {"checks": [{"passed": case != "status", "observation": data}]}
    history = {"superseded": [{"original_observation": row}]}
    task = {"previous_selected_test_results": history}
    original = deepcopy(task)
    assert owner_task_json(task) == planning_json(original)
    assert task == original


@pytest.mark.parametrize(
    "previous",
    [
        {"superseded": [{"summary_only": True}]},
        {"superseded": [{"original_observation": {"checks": None}}]},
        {"superseded": [{"original_observation": {"checks": [None]}}]},
        {"superseded": [{"original_observation": {}}], "replacement_requests": [None]},
    ],
)
def test_unknown_history_shapes_preserve_the_original_prompt(previous):
    task = {"previous_selected_test_results": previous}
    assert owner_task_json(task) == planning_json(task)
