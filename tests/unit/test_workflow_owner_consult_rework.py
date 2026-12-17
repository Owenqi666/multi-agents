"""A consultation can interrupt a repair without replacing its independent review."""

import json
from pathlib import Path

import pytest
import test_workflow_whole_task_owner as fixtures

job = fixtures.job

ROLES = r"""
import json, os, sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
from multi_agent.cli import project_consult, project_owner
from multi_agent.cli.main import main

async def advise(*args, **kwargs):
    return {"draft_goal": "Use True.", "repository_observations": [],
            "assumptions": [], "questions": [], "remaining_disagreements": []}, None, {}

def reply(role, args, cwd, folder, prompt, schema, workspace=None):
    task = json.loads(prompt.rsplit("\n", 1)[1])
    if workspace is None:
        test = json.loads(task["public_feedback"]["text"])["public_test"]
        passed = test["status"] == "passed"
        return {"outcome": "approved" if passed else "needs_work", "summary": "Check ready",
                "findings": [] if passed else ["False"]}, None, {}
    mode = os.environ["SUPPORT_TIMING"]
    first = folder.name == "run-1"
    if (first and mode == "before") or (folder.name == "run-2" and mode in ("ask", "checkpoint")):
        if mode != "ask":
            (cwd / "partial.py").write_text("# in progress\n")
        return {"status": "needs_support", "summary": "Consult",
                "support_requests": ["Which boolean?"]}, None, {}
    (cwd / "consumer.py").write_text(f"ready = {not first}\n")
    return {"status": "delivered", "summary": "Complete", "support_requests": []}, None, {}

project_owner._turn = reply
project_consult.run_project_advisor = advise
raise SystemExit(main())
"""


@pytest.mark.parametrize("mode", ["before", "direct", "ask", "checkpoint"])
def test_repair_across_consultation(job, tmp_path, mode):
    from cohort import read, save
    from report import tests_and_rework
    from workbench import Workbench

    Path(job["isolated_workbench_entry"]).write_text(ROLES)
    bench = Workbench(job)
    bench.env["SUPPORT_TIMING"] = mode
    candidate = bench.execute()
    assert bench.whole_task["review"] == "signed"
    output = max(bench.root.glob("*-owner-run.json"))
    view = read(output)
    history = view["attempts"]
    turn = history[-1]
    if mode in ("ask", "checkpoint"):
        assert history[1]["status"] == "needs_support"
        assert (turn["start_candidate"] != history[0]["candidate"]) == (
            mode == "checkpoint"
        )
        assert (
            turn["request"]["owner_review"]
            == history[1]["request"]["owner_review"]
            == "review-1"
        )
        inputs = read(Path(turn["receipt"]))["inputs"]
        assert json.loads(inputs["public_feedback"]["text"])["consultation_id"]
        assert inputs["last_independent_review"]["outcome"] == "needs_work"
    errors = []
    tests, repairs = tests_and_rework(tmp_path, {}, "W", True, errors=errors)
    assert not errors
    assert repairs == (0 if mode == "before" else 1)
    assert len(tests) == (1 if mode == "before" else 2)
    if mode == "direct":
        for wrong in (candidate, job["baseline"]):
            save(
                output,
                {
                    **view,
                    "attempts": [*history[:-1], {**turn, "start_candidate": wrong}],
                },
            )
            gaps = []
            assert tests_and_rework(tmp_path, {}, "W", True, errors=gaps) == (
                tests,
                None,
            )
            assert gaps
