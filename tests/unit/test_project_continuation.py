"""A continuation uses a distinct Git checkout and the original frozen planning evidence."""

import copy
import json
import sqlite3
import subprocess
from contextlib import closing

import pytest
import test_stage_reservation as reservations
import test_task_workflow_cli as cli
from test_integration_verification_cli import _arguments
from test_project_stage import _planned_project
from test_web_project_flow import _request
from test_web_workspace import _serve

from multi_agent.cli import project_continuation
from multi_agent.cli.project_cli import dispatch_project
from multi_agent.cli.project_stage import StageClaimConflict, _prerequisites
from multi_agent.store.integration_store import IntegrationStore
from multi_agent.store.project_store import ProjectStore
from multi_agent.web.attention import read_attention
from multi_agent.web.gate import ReadGate
from multi_agent.web.resources import read_resource
from multi_agent.web.workspace import Workspace

workflow = cli.workflow
approved = reservations.approved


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


def test_continued_claim_uses_only_the_current_project_receipt(
    workflow, approved, monkeypatch
):
    args, integration, _, review = approved
    accepted = cli.successful(
        *_arguments(workflow, "accept", integration, "--review", review["round_id"])
    )["acceptance"]
    checkout = workflow.base / "second"
    cli.git(
        workflow.base,
        "clone",
        "--quiet",
        "--no-hardlinks",
        str(workflow.repository),
        str(checkout),
    )
    destination = workflow.base / "continued"
    destination.mkdir(mode=0o700)
    db = destination / "reviews.sqlite3"
    with (
        closing(
            sqlite3.connect(f"{workflow.database.as_uri()}?mode=ro", uri=True)
        ) as original,
        closing(sqlite3.connect(db)) as archive,
    ):
        original.backup(archive)
    command = ("--data-dir", destination, "project")
    plan = cli.successful(*command, "continue", args.plan_id, "--repo", checkout)
    workspace = Workspace.open(checkout, destination)
    plan_id = plan["plan_id"]
    with pytest.raises(KeyError):
        read_resource(workspace, "project-plan", args.plan_id, {})
    later = next(s for s in plan["document"]["stages"] if s["stage_id"] == "later")

    def carried():
        data = read_resource(workspace, "project-stages", plan_id, {})["data"]
        assert data["plan_id"] == plan_id and data["stages"] == []
        return data.get("continued_prerequisites", [])

    def available():
        return any(
            row["id"] == plan_id and row["href"].endswith("?stage=later")
            for row in read_attention(workspace, ReadGate())["items"]
        )

    assert not carried()
    with monkeypatch.context() as changes, ProjectStore(db) as store:
        changes.setattr(
            project_continuation, "_resolve_commit", lambda *_: workflow.baseline
        )
        with pytest.raises(ValueError, match="accepted tree"):
            project_continuation.inherit_acceptance(
                store, db, plan_id, "write", workflow.database
            )
        assert (
            store._connection.execute(
                "SELECT count(*) FROM continued_stage_acceptances"
            ).fetchone()[0]
            == 0
        )
    proof = cli.successful(
        *command,
        "stage",
        "inherit-acceptance",
        plan_id,
        "write",
        "--source-database",
        workflow.database,
    )
    assert proof["acceptance"] == accepted
    with ProjectStore.open_readonly(db) as store:
        (dependency,) = _prerequisites(store, db, plan_id, later)
    assert dependency["candidate"] == integration["candidate"]["commit"]
    assert dependency["review_round_id"] == review["round_id"]
    assert carried() == [dependency]
    assert available()
    gate = ReadGate()
    gate.begin_job("busy")
    try:
        with monkeypatch.context() as changes:
            changes.setattr(
                project_continuation,
                "_resolve_commit",
                lambda *_: pytest.fail("busy Git read"),
            )
            partial = read_attention(workspace, gate)
        assert not partial["complete"]
        assert not any(row["id"] == plan_id for row in partial["items"])
    finally:
        gate.finish_job()
    assert available()

    def put(value):
        with closing(sqlite3.connect(db)) as connection, connection:
            connection.execute(
                "UPDATE continued_stage_acceptances SET proof=?", (json.dumps(value),)
            )

    for key in ("stage_run_id", "review_round_id", "test_attempt", "candidate"):
        changed = copy.deepcopy(proof)
        if key == "stage_run_id":
            changed[key] = "unrelated"
        elif key == "candidate":
            changed["acceptance"][key]["commit"] = workflow.baseline
        else:
            changed["acceptance"][key] = True if key == "test_attempt" else "other"
        put(changed)
        with (
            ProjectStore.open_readonly(db) as store,
            pytest.raises(ValueError, match="acceptance"),
        ):
            _prerequisites(store, db, plan_id, later)
        assert not carried()
        assert not available()
    put(proof)
    assert carried() == [dependency] and available()
    with closing(sqlite3.connect(db)) as connection:
        for field in ("test_evidence_hash", "review_checkpoint_hash"):
            changed = copy.deepcopy(proof)
            changed["acceptance"][field] = "a" * 64
            put(changed)
            with connection:
                connection.execute(
                    "UPDATE integration_acceptances SET payload=?",
                    (json.dumps(changed["acceptance"]),),
                )
            assert not carried() and not available()
            with connection:
                connection.execute(
                    "UPDATE integration_acceptances SET payload=?",
                    (json.dumps(accepted),),
                )
    put(proof)
    assert carried() == [dependency] and available()
    args.data_dir = destination
    args.plan_id = plan_id
    result = dispatch_project(args)
    assert result["execution_baseline"] == dependency["candidate"]
    assert list(result["dependencies"]) == [dependency]
    assert dispatch_project(args)["stage_run_id"] == result["stage_run_id"]
    assert not available()
    cli.git(checkout, "branch", "copied-base", dependency["candidate"])
    args.baseline = "copied-base"
    assert dispatch_project(args)["stage_run_id"] == result["stage_run_id"]
    args.baseline = workflow.baseline
    with pytest.raises(StageClaimConflict, match="frozen execution baseline"):
        dispatch_project(args)
    binaries = {"codex": str(args.codex_bin), "claude": str(args.claude_bin)}
    with _serve(checkout, destination, binaries) as service:
        status, body = _request(
            service,
            "POST",
            "/api/jobs",
            {
                "action": "project.stage.start",
                "args": {
                    "plan_id": plan_id,
                    "stage_id": "later",
                    "mode": "delegate",
                    "baseline": workflow.baseline,
                },
            },
        )
        assert status == 409 and "frozen execution baseline" in body["error"]["message"]
    args.baseline = None
    assert dispatch_project(args)["stage_run_id"] == result["stage_run_id"]


def test_continuation_requires_the_members_and_test_seen_by_the_reviewer(
    workflow, approved
):
    args, integration, _, review = approved
    accepted = cli.successful(
        *_arguments(workflow, "accept", integration, "--review", review["round_id"])
    )["acceptance"]
    checkout = workflow.base / "clone"
    cli.git(
        workflow.base,
        "clone",
        "--quiet",
        "--no-hardlinks",
        workflow.repository,
        checkout,
    )
    db = workflow.base / "copy.sqlite3"
    with (
        closing(sqlite3.connect(workflow.database)) as source,
        closing(sqlite3.connect(db)) as archive,
    ):
        source.backup(archive)
    with ProjectStore(db) as store:
        plan = store.continue_plan(
            args.plan_id, str(checkout), str(checkout / ".git"), "now"
        )
        stages = store.show_plan(plan)["document"]["stages"]
        later = next(s for s in stages if s["stage_id"] == "later")
        connection = store._connection

        def inherit():
            return project_continuation.inherit_acceptance(
                store, db, plan, "write", workflow.database
            )

        def put(members):
            with connection:
                connection.execute(
                    "UPDATE integrations SET members_payload=?", (json.dumps(members),)
                )

        members = integration["members"]
        changed = copy.deepcopy(members)
        changed[0]["attempt"] += 1
        put(changed)
        with pytest.raises(ValueError, match="acceptance"):
            inherit()
        assert not connection.execute(
            "SELECT 1 FROM continued_stage_acceptances"
        ).fetchone()

        put([dict(reversed(list(members[0].items())))])
        assert inherit()["acceptance"] == accepted
        changed = copy.deepcopy(members)
        changed[0]["delivery"]["candidate"] = workflow.baseline
        put(changed)
        with pytest.raises(ValueError, match="acceptance"):
            _prerequisites(store, db, plan, later)
        put(members)
        (dependency,) = _prerequisites(store, db, plan, later)
        assert dependency["candidate"] == accepted["candidate"]["commit"]

        # Even consistent copies of a replacement test cannot change the review.
        with connection:
            connection.execute(
                """UPDATE integration_test_attempts
                   SET request_payload=json_set(request_payload, '$.directory', 'other')"""
            )
        with IntegrationStore.open_readonly(db) as tests:
            test = tests.current_integration_test(accepted["integration_id"])
        assert test.evidence_hash != accepted["test_evidence_hash"]
        with connection:
            connection.execute(
                """UPDATE integration_acceptances
                   SET payload=json_set(payload, '$.test_evidence_hash', ?)""",
                (test.evidence_hash,),
            )
            connection.execute(
                """UPDATE continued_stage_acceptances
                   SET proof=json_set(proof, '$.acceptance.test_evidence_hash', ?)""",
                (test.evidence_hash,),
            )
        with pytest.raises(ValueError, match="acceptance"):
            _prerequisites(store, db, plan, later)


def test_continuation_back_to_live_checkout_checks_original_stage(workflow, approved):
    args, integration, _, _ = approved
    original = args.plan_id
    checkout = workflow.base / "other"
    cli.git(
        workflow.base,
        "clone",
        "--quiet",
        "--no-hardlinks",
        str(workflow.repository),
        str(checkout),
    )
    prefix = ("--data-dir", workflow.base, "project", "continue")
    clone = cli.successful(*prefix, original, "--repo", checkout)
    plan = cli.successful(*prefix, clone["plan_id"], "--repo", workflow.repository)
    assert plan["plan_id"] != original
    workspace = Workspace.open(workflow.repository, workflow.base)
    args.plan_id = plan["plan_id"]
    data = read_resource(workspace, "project-stages", args.plan_id, {})["data"]
    assert data["continued_prerequisites"] == []
    (live,) = data["local_stage_sources"]
    assert live["plan_id"] == original and live["stage_id"] == "write"
    assert live["goal_id"] != plan["goal"]["goal_id"]
    assert [
        item["href"]
        for item in read_attention(workspace, ReadGate())["items"]
        if item["id"] == args.plan_id
    ] == [f"/plans/{args.plan_id}?stage=later"]
    result = dispatch_project(args)
    assert result["execution_baseline"] == integration["candidate"]["commit"]
    assert result["dependencies"][0]["stage_run_id"] == live["stage_run_id"]
