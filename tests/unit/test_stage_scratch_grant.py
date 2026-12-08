"""Stage-owned workspaces through the same HTTP and CLI paths operators use."""

import json
import stat

import pytest
import test_project_stage as stages
import test_task_workflow_cli as cli
import test_web_project_flow as web
from test_web_workspace import _serve

from multi_agent.cli.stage_scratch import allocate_stage_scratch, verified_stage_scratch
from multi_agent.store.project_store import ProjectStore

workflow = cli.workflow


def test_host_allocates_once_and_detects_replaced_directory(workflow):
    workflow.rules["default_implementation"] = {
        "provider": "claude-code",
        "default_model": "claude-sonnet-5-5",
        "default_effort": "high",
    }
    (workflow.repository / ".multi-agent/rules.yaml").write_text(
        json.dumps(workflow.rules)
    )
    cli.git(
        workflow.repository,
        "commit",
        "-qam",
        "Freeze the default executor for external artifacts",
    )
    workflow.baseline = cli.git(workflow.repository, "rev-parse", "HEAD")
    project = stages._planned_project(workflow)
    stages._direct_inputs(workflow)
    cards = [
        {
            "id": "T-0099",
            "write_scope_root": "stage_scratch",
            "write_scope": ["audit/ledger.md"],
        }
    ]
    programs = {
        name: str(cli.executable(workflow, name, "stage-delegate", split_cards=cards))
        for name in ("codex", "claude")
    }
    args = {"plan_id": project["plan_id"], "stage_id": "write", "mode": "delegate"}
    with _serve(workflow.repository, workflow.base, programs) as service:
        for unsupported in (
            {"stage_scratch": "/tmp/somewhere"},
            {"mode": "direct", "stage_scratch": True},
        ):
            status, _ = web._request(
                service,
                "POST",
                "/api/jobs",
                {"action": "project.stage.start", "args": {**args, **unsupported}},
            )
            assert status == 400
        stage = web._job(service, "project.stage.start", **args, stage_scratch=True)[
            "result"
        ]
        assert stage["split_verified"]
        identifier = stage["stage_run_id"]
        assert stage["scratch_workspace_id"] == identifier
        readback = web._get(service, f"resources/project-stages/{project['plan_id']}")[
            "data"
        ]
        assert readback["stages"][0]["scratch_workspace_id"] == identifier
        root = workflow.base / (identifier + "-scratch")
        assert root.is_dir() and not root.is_relative_to(workflow.repository)
        assert stat.S_IMODE(root.stat().st_mode) == 0o700
        assert not list(root.iterdir())
        with ProjectStore.open_readonly(workflow.base / "reviews.sqlite3") as store:
            assert verified_stage_scratch(store, identifier) == root
            assert store.load_stage(identifier).scratch_identity == (
                root.stat().st_dev,
                root.stat().st_ino,
            )
        assert (
            web._job(service, "project.stage.start", **args)["result"]["stage_run_id"]
            == identifier
        )
    original = root.with_name("saved-original")
    root.rename(original)
    for symlink in (True, False):
        if symlink:
            root.symlink_to(original, target_is_directory=True)
        else:
            root.mkdir(mode=0o700)
        resumed = cli.module_cli(
            "--data-dir", workflow.base, "project", "stage", "resume", identifier
        )
        assert resumed.returncode and "scratch directory identity" in resumed.stderr
        if symlink:
            root.unlink()
    assert cli.git(workflow.repository, "status", "--porcelain") == ""


def test_allocation_rejects_repository_and_existing_directory(tmp_path):
    base = tmp_path.resolve()
    repo = base / "sources"
    repo.mkdir()
    common = repo / ".git"
    common.mkdir()
    identifier = "stage-" + "a" * 32
    with pytest.raises(ValueError, match="outside"):
        allocate_stage_scratch(repo / "reviews.sqlite3", identifier, repo, common)
    with pytest.raises(ValueError, match="workspace ID"):
        allocate_stage_scratch(base / "reviews.sqlite3", "../another", repo, common)
    (base / (identifier + "-scratch")).mkdir()
    with pytest.raises(FileExistsError):
        allocate_stage_scratch(base / "reviews.sqlite3", identifier, repo, common)


@pytest.mark.parametrize("path", ["../scratch/scan.py", "/tmp/scan.py"])
def test_ordinary_stage_rejects_external_output_and_retains_its_scope(workflow, path):
    project = stages._planned_project(workflow)
    stages._direct_inputs(workflow)
    args = (
        "--data-dir",
        workflow.base,
        "project",
        "stage",
        "start",
        project["plan_id"],
        "write",
        "--mode",
        "delegate",
    )
    splitter = cli.executable(
        workflow,
        "codex",
        "stage-delegate",
        split_cards=[{"id": "T-0081", "write_scope": [path]}],
    )
    reviewer = cli.executable(workflow, "claude", "stage-delegate")
    stage = cli.successful(
        *args, "--codex-bin", splitter, "--claude-bin", reviewer, code=1
    )
    assert not stage["split_verified"] and not stage["leaves"]
    assert "scratch_workspace_id" not in stage
    assert stage["planning"]["details"]["validation_error"]
    assert not list(workflow.base.glob("stage-*-scratch"))
    changed = cli.module_cli(*args, "--stage-scratch")
    assert changed.returncode == 2 and "frozen write destination" in changed.stderr
