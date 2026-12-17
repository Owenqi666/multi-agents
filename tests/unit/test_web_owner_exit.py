"""Preserve partial owner output and classify only confirmed controller exits."""

import json
import sys

import pytest
import test_web_workspace as workspace
from test_web_workspace import _finished, _request, _serve, _wait_for

from multi_agent.web import server

repository = workspace.repository


@pytest.mark.parametrize(
    "action,kind,category,exit_code,code,error_kind",
    [
        (
            "project.owner.run",
            "project_owner",
            "cancelled",
            130,
            "cli_cancelled",
            "cancelled",
        ),
        (
            "project.owner.review",
            "project_owner",
            "cancelled",
            130,
            "cli_cancelled",
            "cancelled",
        ),
        (
            "project.owner.work",
            "project_owner",
            "cancelled",
            130,
            "cli_cancelled",
            "cancelled",
        ),
        ("project.owner.work", "project_owner", "timeout", 1, "cli_timeout", "timeout"),
        (
            "project.owner.run",
            "project_owner",
            "cleanup_incomplete",
            1,
            "cli_cleanup_incomplete",
            "failed",
        ),
        ("project.owner.work", "project_owner", None, 0, None, None),
        ("project.owner.work", "project_owner", "cancelled", 0, None, None),
        ("project.confirm", "project_owner", "cancelled", 130, None, None),
        ("project.owner.review", "other", "cancelled", 130, None, None),
    ],
)
def test_qualified_owner_outcome_preserves_receipt(
    tmp_path,
    repository,
    monkeypatch,
    action,
    kind,
    category,
    exit_code,
    code,
    error_kind,
):
    output = {
        "kind": kind,
        "goal_id": "goal-1",
        "scope": "whole_task",
        "status": "candidate_ready",
        "workflow_outcome": "open",
    }
    if category:
        output["failure_category"] = category

    def prepare(*a, **kw):
        return [
            sys.executable,
            "-ISB",
            "-c",
            f"print({json.dumps(output)!r}); raise SystemExit({exit_code})",
        ]

    monkeypatch.setattr(server, "prepare_action", prepare)
    data = tmp_path / "data"
    with _serve(repository, data, {}) as api:
        status, accepted = _request(
            api, "POST", "/api/jobs", {"action": action, "args": {}}
        )
        assert status == 202
        job = _wait_for(lambda: _finished(api, accepted["job_id"]))
        assert job["result"] == output and job["exit_code"] == exit_code
        assert job["resources"] == [{"kind": "goal", "id": "goal-1"}]
        assert job["error_kind"] == error_kind
        assert (job["error"] or {}).get("code") == code
    with _serve(repository, data, {}) as restarted:
        assert restarted.jobs.get(job["job_id"]) == job
