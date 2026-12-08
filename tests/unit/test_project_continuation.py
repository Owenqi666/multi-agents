"""A continuation uses a distinct Git checkout and the original frozen planning evidence."""

import subprocess

import test_task_workflow_cli as cli
from test_project_stage import _planned_project

workflow = cli.workflow


def test_continue_exact_plan_into_an_independent_checkout(workflow):
    plan = _planned_project(workflow)
    prefix = ("--data-dir", workflow.base, "project")
    clone = workflow.base / "next-repository"
    subprocess.run(
        ["git", "clone", "--quiet", "--no-local", str(workflow.repository), str(clone)],
        check=True,
    )
    args = (*prefix, "continue", plan["plan_id"], "--repo", clone)
    copied = cli.successful(*args)
    assert copied["origin"] == "continuation"
    assert copied["evidence"]["source_goal_id"] == plan["goal"]["goal_id"]
    assert copied["source_plan_id"] == plan["plan_id"]
    assert copied["document"] == plan["document"]
    assert copied["source_snapshot_id"] == plan["source_snapshot_id"]
    assert copied["planner_request"] is None
    assert copied["goal"]["repository"] == str(clone)
    assert copied["goal"]["git_common_dir"] == str(clone / ".git")
    for key in ("original_goal", "confirmed_goal", "baseline_commit"):
        assert copied["goal"][key] == plan["goal"][key]
    assert cli.successful(*args) == copied
    assert cli.successful(*prefix, "show", plan["plan_id"]) == plan
    history = cli.successful(*prefix, "show", copied["goal"]["project_id"])
    assert history["plans"][0]["origin"] == "continuation"
    assert (
        "independent Git repository"
        in cli.module_cli(
            *prefix, "continue", plan["plan_id"], "--repo", workflow.repository
        ).stderr
    )
