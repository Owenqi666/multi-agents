"""A generic read-only parent is reviewed once and consumed through normal project commands."""

import hashlib
import json
from pathlib import Path

import pytest
import test_project_stage as stages
import test_task_workflow_cli as cli

workflow = cli.workflow


@pytest.mark.parametrize("decision", ["ready", "needs_revision"])
def test_original_scratch_leaves_need_independent_acceptance(workflow, decision):
    repo = workflow.repository
    workflow.rules["default_implementation"] = {
        "provider": "claude-code",
        "default_model": "claude-sonnet-5-5",
        "default_effort": "high",
    }
    (repo / ".multi-agent/rules.yaml").write_text(json.dumps(workflow.rules))
    cli.git(repo, "commit", "-qam", "Freeze toy public roles")
    workflow.baseline = cli.git(repo, "rev-parse", "HEAD")
    plan = stages._planned_project(workflow)
    transport = workflow.base / "bin/codex-transport.py"
    transport.write_text(
        transport.read_text().replace(
            'name = "model-2" if "cursor" in params else "model-1"',
            'name = "gpt-6.1-terra" if "cursor" in params else "gpt-6.2-sol"',
        )
    )
    cards = [
        {
            "id": code,
            "goal": "Describe an existing field",
            "write_scope": ["observation.txt"],
            "write_scope_root": "stage_scratch",
            "test_refs": [],
        }
        for code in ["T-0210", "T-0211"]
    ]
    codex = cli.executable(workflow, "codex", "stage-delegate", split_cards=cards)
    claude = cli.executable(
        workflow,
        "claude",
        "stage-delegate",
        scratch_response={
            "artifacts": [
                {"path": "observation.txt", "content": "observed\r\nvalue\n"}
            ],
            "run_scripts": [],
        },
    )
    # Only the test transport assembles this response. Both true review and product
    # readback use the same immutable stage input and the ordinary provider adapter.
    anchor = 'runpy.run_path(settings["transport"], run_name="__main__")'
    assert anchor in codex.read_text()
    setup = f"""
if Path("review-input.json").is_file():
    body = Path("review-input.json").read_bytes()
    doc = json.loads(body)
    for name, descriptor in doc["files"].items():
        resource = (Path("artifacts") / name).read_bytes()
        assert hashlib.sha256(resource).hexdigest() == descriptor["sha256"]
    payload = {{"input_hash": hashlib.sha256(body).hexdigest(), "decision": {decision!r},
               "reason": "Checked source and frozen files", "blocking_issues": {["missing observation"] if decision != "ready" else []!r}}}
    os.environ["FAKE_RUNTIME_REPORT"] = json.dumps(payload)
"""
    codex.write_text(codex.read_text().replace(anchor, setup + "\n" + anchor))
    head = ("--data-dir", workflow.base, "project", "stage")
    flags = (
        "--mode",
        "delegate",
        "--codex-bin",
        codex,
        "--claude-bin",
        claude,
        "--timeout",
        "20",
    )
    stage = cli.successful(
        *head, "start", plan["plan_id"], "write", "--stage-scratch", *flags
    )
    run = stage["stage_run_id"]
    assert cli.module_cli(
        *head, "review-scratch", run, "--seat", "codex", "gpt-6.1-terra", "high"
    ).returncode
    for row in cards:
        leaf = cli.successful(
            *head,
            "leaf",
            run,
            row["id"],
            "--implementation",
            "claude-code",
            "claude-sonnet-5-5",
            "high",
        )
        assert leaf["scratch_delivery"]["verified"] and not leaf["candidate"]
    same_model = cli.module_cli(
        *head, "review-scratch", run, "--seat", "claude", "claude-sonnet-5-5", "high"
    )
    assert same_model.returncode and "independent" in same_model.stderr
    review = (*head, "review-scratch", run, "--seat", "codex", "gpt-6.1-terra", "high")
    before = cli.successful(*head, "show", run)
    assert not before.get("scratch_acceptance_sha256")
    assert not before.get("scratch_acceptance_problem")
    result = cli.successful(*review, code=0 if decision == "ready" else 1)
    shown = cli.successful(*head, "show", run)
    assert not shown["review_satisfied"] and not shown["tests_passed"]
    if decision != "ready":
        assert (
            not result["verified"]
            and result["review"]["verdict"]["decision"] == decision
        )
        failed = cli.module_cli(*head, "start", plan["plan_id"], "later", *flags)
        assert failed.returncode and "accepted scratch" in failed.stderr
        assert shown["scratch_acceptance_problem"] == "review_started"
        assert not shown.get("scratch_acceptance_sha256")
        repeat = cli.module_cli(*review)
        assert repeat.returncode == 2 and "already started" in repeat.stderr
        return
    assert cli.successful(*review) == result and result["baseline"] == workflow.baseline
    assert shown["scratch_acceptance_sha256"] == result["sha256"]
    assert len(result["files"]) == 2
    config = codex.with_suffix(".json")
    changed = json.loads(config.read_bytes())
    changed["split_cards"] = [{"id": "T-0220", "write_scope": ["frontend/**"]}]
    config.write_text(json.dumps(changed))
    child = cli.successful(*head, "start", plan["plan_id"], "later", *flags)
    (dep,) = child["dependencies"]
    assert dep["scratch"] == result["sha256"] and "candidate" not in dep
    (ctx,) = list(
        workflow.base.glob(
            f"{child['stage_run_id']}-planning-*/contexts/draft-*/stage-inputs/{run}"
        )
    )
    for name, expected in result["files"].items():
        assert (ctx / name).read_bytes() == b"observed\r\nvalue\n"
        assert (
            hashlib.sha256((ctx / name).read_bytes()).hexdigest() == expected["sha256"]
        )
    assert not cli.git(repo, "status", "--porcelain")
    touched = Path(leaf["scratch_delivery"]["root"]) / "observation.txt"
    touched.chmod(0o600)
    touched.write_bytes(b"changed")
    assert cli.module_cli(*review).returncode
    archived = cli.successful(*head, "show", run)
    assert archived["scratch_acceptance_sha256"] == result["sha256"]
    last = archived["leaves"][-1]
    assert last["scratch_delivery_unavailable"] and not last["scratch_delivery"]
