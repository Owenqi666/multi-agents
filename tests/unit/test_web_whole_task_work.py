"""Drive one owner job through HTTP, native transport fixtures, repository checks and review."""

import json
import sys

import test_task_workflow_cli as helper
from test_web_project_flow import OPUS, SONNET, _get, _job
from test_web_workspace import _serve

workflow = helper.workflow


def test_whole_task_job_repairs_public_failure_on_same_owner(workflow):
    repo = workflow.repository
    codex = workflow.base / "bin" / "codex-test"
    codex.write_text(
        f"#!{sys.executable}\n" + (helper.FAKES / "test_cli.py").read_text()
    )
    codex.chmod(0o755)
    claude = workflow.base / "bin" / "claude-local"
    # The CLI, model permission profiles, Git freezes, and public commands are real.
    # Only these two model replies and the local command transport are scripted.
    fixture = f"""
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
write = "-p" in args and "Read,Grep,Glob,Edit,Write" in args
os.environ["FAKE_IMPLEMENTATION"] = "1" if write or args == ["--version"] else "0"
if write:
    path = Path("frontend/status.js")
    path.write_bytes({helper.FIXED_BYTES!r} if path.read_bytes() == {helper.FIRST_BYTES!r} else {helper.FIRST_BYTES!r})
    reply = {{"status": "delivered", "summary": "Updated the status.", "support_requests": []}}
elif "-p" in args:
    passed = Path("source/candidate/frontend/status.js").read_bytes() == {helper.FIXED_BYTES!r}
    reply = {{"outcome": "approved" if passed else "needs_work", "summary": "Checked the exposed status.",
              "findings": [] if passed else ["The caller still sees draft."]}}
    if passed:
        reply["finding_dispositions"] = [{{"finding": 1, "kind": "direct",
            "rationale": "The exported status is the corrected literal in the frozen file.",
            "evidence": ["candidate:frontend/status.js#L1"], "contrasts": []}}]
if "-p" in args:
    os.environ["FAKE_RUNTIME_REPORT"] = json.dumps(reply)
"""
    claude.write_text(
        f"#!{sys.executable}\n" + fixture + (helper.FAKES / "fake_cli.py").read_text()
    )
    claude.chmod(0o755)
    with _serve(
        repo, workflow.base, {"codex": str(codex), "claude": str(claude)}
    ) as server:
        goal = _job(
            server,
            "project.confirm",
            baseline=workflow.baseline,
            original_goal="Publish ready",
            confirmed_goal="Publish ready",
        )["result"]["goal_id"]
        assert (
            _get(server, f"resources/goal/{goal}?owner=1")["data"]["owner"]["candidate"]
            is None
        )
        done = _job(
            server,
            "project.owner.work",
            goal_id=goal,
            implementation=SONNET,
            seat=OPUS,
            timeout=45,
        )
        result = done["result"]
        assert result.get("workflow_note") is None, result
        assert result["workflow_outcome"] == "checks_and_review_passed"
        view = _get(server, f"resources/goal/{goal}?owner=1")["data"]["owner"]
        assert view["status"] == "approved", view
        first, last = view["attempts"]
        assert first["candidate"] == last["start_candidate"] != last["candidate"]
        assert last["candidate"] == view["candidate"] == view["review"]["candidate"]
        assert [r["outcome"] for r in view["reviews"]] == ["needs_work", "approved"]
        checks = workflow.base / "project-owners" / goal / "checks"
        failed = json.loads((checks / (first["candidate"] + ".json")).read_bytes())
        assert failed["status"] == "failed" and failed["commands"][-1]["exit_code"] == 7
        passed = view["public_verification"]
        assert passed["status"] == "passed" and passed["candidate"] == view["candidate"]
        assert [c["exit_code"] for c in passed["commands"]] == [0, 0]
        assert helper.git(repo, "rev-parse", "HEAD") == workflow.baseline
        assert not (repo / "artifact.bin").exists()
