"""Bind a portable repair to the rejected archive's actual command output."""

import hashlib
import json
import sqlite3
from contextlib import closing

import test_integration_rework_cli as rework
import test_task_workflow_cli as cli
from test_integration_evidence_binding import _registered_result
from test_integration_verification_cli import (
    _arguments,
    _review_arguments,
    _test_arguments,
)
from test_project_delegation_dependencies import _start_stage

from multi_agent.core.review_input import repair_finding_hash
from multi_agent.store.project_store import ProjectStore

workflow = cli.workflow


def _rejected_revision(workflow):
    # The structural checks pass for both implementations. The independent
    # reviewer rejects the original draft and its equally incomplete repair.
    status = "frontend/status.js"
    other = "frontend/other.js"
    (workflow.repository / other).write_bytes(cli.RETAINED_BYTES)
    cli.git(workflow.repository, "add", other)
    binary = rework._structural_suite(workflow)
    card = "T-0288"
    prefix, stage, claude = _start_stage(
        workflow,
        [{"id": card, "goal": "Ready the status", "write_scope": [status]}],
    )
    stage_id = stage["stage_run_id"]
    leaf = cli.successful(
        *prefix,
        "leaf",
        stage_id,
        card,
        "--implementation",
        "claude-code",
        "claude-sonnet-5-5",
        "high",
        "--review-only",
    )
    writer = cli.executable(
        workflow,
        "claude",
        "implementation",
        task_hash=leaf["planning"]["draft_projection"]["card_hash"],
        writes={status: cli.FIRST_BYTES.hex()},
    )
    task = cli.successful(*cli.run_arguments(workflow, leaf["planning_run_id"], writer))
    original = cli.successful(*prefix, "integrate", stage_id)
    first = cli.successful(*_test_arguments(workflow, original, binary, "suite"))[
        "test"
    ]
    reviewers = rework._reviewers(workflow, original["candidate"]["commit"])
    rejected = cli.successful(
        *_review_arguments(workflow, original, reviewers, "before"),
        "--no-auto-rework",
        code=1,
    )["review"]
    change = b'export const status = "waiting";\n'
    cli.configure(writer, writes={status: change.hex()})
    repaired = cli.successful(
        *_arguments(
            workflow,
            "rework",
            original,
            "--review",
            rejected["round_id"],
            "--defer-verification",
        )
    )
    revision = repaired["revision"]
    candidate = revision["candidate"]["commit"]
    issue = cli.blocking_report()
    issue["findings"][0].update(quote=change.decode().strip(), title="Not ready yet")
    cli.configure(reviewers["codex"], reports_by_candidate={candidate: issue})
    review = cli.successful(
        *_review_arguments(workflow, revision, reviewers, "after"),
        "--no-auto-rework",
        code=1,
    )["review"]
    assert review["assessment"]["status"] == "needs_rework"
    request = {
        "source_database": str(workflow.database),
        "integration_id": revision["integration_id"],
        "round_id": review["round_id"],
        "task_run_id": task["task_run_id"],
        "behavior_evidence": str(workflow.base / "evidence.json"),
    }
    (group,) = review["assessment"]["groups"]
    (item,) = group["members"]
    return stage, request, item["finding"], first, repaired["retest"]["test"], claude


def test_continued_member_verifies_claimed_command_against_rejected_child(workflow):
    stage, request, finding, first, current, claude = _rejected_revision(workflow)
    candidate = current["candidate"]["commit"]
    assert current["evidence_hash"] != first["evidence_hash"]
    source = workflow.base / "source.json"
    source.write_text(json.dumps(request))
    clone = workflow.base / "continued-repo"
    cli.git(
        workflow.base,
        "clone",
        "--quiet",
        "--no-hardlinks",
        str(workflow.repository),
        str(clone),
    )
    assert cli.git(clone, "rev-parse", f"{candidate}^{{commit}}") == candidate
    target = {
        "kind": "behavior",
        "name": "public-status",
        "expected": "ready",
        "actual": "waiting",
        "passed": False,
    }

    def control(test):
        commit = test["candidate"]["commit"]
        (check,) = _registered_result(commit, test)["checks"]
        return {**check, "kind": "behavior"}

    def continue_stage(name, command, expected):
        root = workflow.base / name
        root.mkdir(mode=0o700)
        database = root / "reviews.sqlite3"
        with (
            closing(
                sqlite3.connect(f"{workflow.database.as_uri()}?mode=ro", uri=True)
            ) as old,
            closing(sqlite3.connect(database)) as copy,
        ):
            old.backup(copy)
        prefix = ("--data-dir", root, "project")
        plan = cli.successful(*prefix, "continue", stage["plan_id"], "--repo", clone)
        identifier = finding["id"]
        receipt = {
            "candidate": candidate,
            "probe_sha256": "d" * 64,
            "passed": False,
            "exit_code": 1,
            "checks": [target, command],
            "finding_source_sha256": {identifier: repair_finding_hash(finding)},
            "repair_obligations": {
                "findings": {identifier: [target["name"]]},
                "controls": [command["name"]],
            },
        }
        (workflow.base / "evidence.json").write_text(json.dumps(receipt))
        outcome = cli.module_cli(
            *prefix,
            "stage",
            "start",
            plan["plan_id"],
            "write",
            "--mode",
            "delegate",
            "--baseline",
            candidate,
            "--continue-member",
            source,
            "--codex-bin",
            workflow.base / "bin" / "codex-workflow-stage-delegate",
            "--claude-bin",
            claude,
            "--timeout",
            "20",
            "--grace",
            "0.2",
        )
        with ProjectStore.open_readonly(database) as store:
            continued = store.find_stage(plan["plan_id"], "write")
            if expected:
                assert outcome.returncode == 0, outcome.stderr
                assert continued and json.loads(outcome.stdout)["continued_member"]
                proof = store.continued_member(continued.stage_run_id)
                assert proof["test_evidence_hash"] == current["evidence_hash"]
                assert proof["repair_checks"] == [target, command]
            else:
                assert continued is None, continued
                assert (
                    outcome.returncode == 2
                    and "current test commands" in outcome.stderr
                )

    archived = hashlib.sha256(workflow.database.read_bytes()).hexdigest()
    recent, old = control(current), control(first)
    for key in ("registered_command", "exit_code", "stdout_sha256"):
        assert recent["observation"][key] == old["observation"][key]
    assert (
        recent["observation"]["manifest_sha256"]
        != old["observation"]["manifest_sha256"]
    )
    continue_stage("fresh", recent, True)
    continue_stage(
        "ordinary",
        {k: v for k, v in recent.items() if k != "observation"},
        True,
    )
    continue_stage("stale", old, False)
    assert hashlib.sha256(workflow.database.read_bytes()).hexdigest() == archived
