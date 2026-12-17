"""Exercise the gap between reading prerequisites and claiming a project stage."""

import json
import subprocess
import sys

import pytest
import test_task_workflow_cli as cli
from test_integration_verification_cli import (
    _arguments,
    _review_arguments,
    _test_arguments,
)
from test_project_delegation_dependencies import _start_stage

from multi_agent.cli.main import parser
from multi_agent.cli.project_cli import dispatch_project
from multi_agent.store.project_store import ProjectStore

workflow = cli.workflow


@pytest.fixture
def approved(workflow):
    card, path = "T-0299", "frontend/status.js"
    prefix, stage, claude = _start_stage(
        workflow, [{"id": card, "goal": "Ready the status", "write_scope": [path]}]
    )
    run = stage["stage_run_id"]
    leaf = cli.successful(
        *prefix,
        "leaf",
        run,
        card,
        "--implementation",
        "claude-code",
        "claude-sonnet-5-5",
        "high",
        "--review-only",
    )
    program = cli.executable(
        workflow,
        "claude",
        "implementation",
        task_hash=leaf["planning"]["draft_projection"]["card_hash"],
        writes={path: cli.FIXED_BYTES.hex()},
    )
    cli.successful(*cli.run_arguments(workflow, leaf["planning_run_id"], program))
    integration = cli.successful(*prefix, "integrate", run)
    binary = workflow.base / "bin" / "codex-stage-test"
    binary.write_text(f"#!{sys.executable}\n" + (cli.FAKES / "test_cli.py").read_text())
    binary.chmod(0o755)
    binary.with_suffix(".json").write_text("{}")
    cli.successful(*_test_arguments(workflow, integration, binary, "initial"))
    reviewers = {
        "codex": cli.executable(workflow, "codex", "review"),
        "claude": claude,
    }
    review = cli.successful(
        *_review_arguments(workflow, integration, reviewers, "review")
    )["review"]
    assert cli.successful(*prefix, "show", run)["review_satisfied"]
    start = (
        *prefix,
        "start",
        stage["plan_id"],
        "later",
        "--mode",
        "delegate",
        "--codex-bin",
        workflow.base / "bin" / "codex-workflow-stage-delegate",
        "--claude-bin",
        claude,
        "--timeout",
        "20",
        "--grace",
        "0.2",
    )
    return parser().parse_args(list(map(str, start))), integration, binary, review


@pytest.mark.parametrize("change", ["retest", "requirements", "target", "candidate"])
def test_stale_prerequisite_never_claims_or_prepares_stage(
    workflow, approved, monkeypatch, change
):
    args, integration, binary, _ = approved
    reserve = ProjectStore.reserve_stage
    candidate = integration["candidate"]
    intercepted = []

    def intervene(store, stage, planning, **kwargs):
        assert not store._connection.in_transaction
        intercepted.append(stage.planning_run_id)
        if change == "retest":
            suite = cli.successful(
                *_test_arguments(workflow, integration, binary, "second")
            )["test"]
            assert suite["attempt"] == 2 and suite["status"] == "succeeded"
        elif change == "requirements":
            path = workflow.base / "requirements.json"
            path.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "integration_id": integration["integration_id"],
                        "candidate": candidate["commit"],
                        "scenarios": [],
                        "rows": [],
                    }
                )
            )
            cli.successful(
                *_arguments(
                    workflow, "register-acceptance", integration, "--plan", path
                )
            )
        elif change == "target":
            cli.git(
                workflow.repository,
                "update-ref",
                integration["target_ref"],
                candidate["commit"],
                workflow.baseline,
            )
        else:
            cli.git(
                workflow.repository,
                "update-ref",
                candidate["ref"],
                workflow.baseline,
                candidate["commit"],
            )
        return reserve(store, stage, planning, **kwargs)

    wire = workflow.base / "stage-delegate-wire.jsonl"
    before = wire.read_bytes()
    monkeypatch.setattr(ProjectStore, "reserve_stage", intervene)
    with pytest.raises(ValueError, match="prerequisite|verified tests|reference"):
        dispatch_project(args)
    assert len(intercepted) == 1
    assert wire.read_bytes() == before
    with ProjectStore.open_readonly(workflow.database) as store:
        assert store.find_stage(args.plan_id, "later") is None
        with pytest.raises(KeyError):
            store.load_planning(intercepted[0])


@pytest.mark.parametrize("accepted", [False, True])
def test_reservation_holds_current_refs_and_keeps_independent_changes(
    workflow, approved, monkeypatch, accepted
):
    args, integration, _, review = approved
    repo = workflow.repository
    target = integration["target_ref"]
    candidate = integration["candidate"]
    previous = ProjectStore.reserve_stage
    insert = ProjectStore._insert_planning
    staged = repo / "frontend/status.js"
    staged.write_text("user index\n")
    cli.git(repo, "add", "frontend/status.js")
    staged.write_text("user worktree\n")
    index = (repo / ".git/index").read_bytes()
    checked = []

    def concurrent_write(store, stage, planning, **kwargs):
        if accepted:
            cli.successful(
                *_arguments(
                    workflow, "accept", integration, "--review", review["round_id"]
                )
            )
            cli.git(repo, "update-ref", target, candidate["commit"], workflow.baseline)
        else:
            with ProjectStore(workflow.database) as other:
                plan = other.show_plan(stage.plan_id)
                other.revise_plan("independent", stage.plan_id, plan["document"], "now")
        return previous(store, stage, planning, **kwargs)

    def during_write(store, *params):
        assert store._connection.in_transaction
        checked.append(candidate["ref"])
        refs = [(candidate["ref"], candidate["commit"], workflow.baseline)]
        if not accepted:
            refs.append((target, workflow.baseline, candidate["commit"]))
        for ref, old, new in refs:
            with pytest.raises(subprocess.CalledProcessError) as blocked:
                cli.git(repo, "update-ref", ref, new, old)
            assert b".lock" in blocked.value.stderr
        return insert(store, *params)

    monkeypatch.setattr(ProjectStore, "reserve_stage", concurrent_write)
    monkeypatch.setattr(ProjectStore, "_insert_planning", during_write)
    result = dispatch_project(args)
    assert checked == [candidate["ref"]]
    assert result["split_verified"]
    assert result["execution_baseline"] == candidate["commit"]
    assert result["dependencies"][0]["review_round_id"] == review["round_id"]
    assert (repo / ".git/index").read_bytes() == index
    assert staged.read_text() == "user worktree\n"
    cli.git(
        repo, "update-ref", candidate["ref"], workflow.baseline, candidate["commit"]
    )


def test_store_cannot_omit_a_planned_prerequisite(workflow):
    from test_project_stage import _planned_project

    from multi_agent.cli.task_inputs import freeze_project_rules
    from multi_agent.core.planning import PlanningInput, PlanningRequest
    from multi_agent.core.project_plan import StageRun

    plan = _planned_project(workflow)
    stage = StageRun(
        "later-run",
        plan["plan_id"],
        "later",
        "new-planning",
        "direct",
        workflow.baseline,
        (),
        "now",
    )
    value = PlanningInput(
        "Start a dependent stage",
        freeze_project_rules(workflow.repository, workflow.baseline),
        PlanningRequest("codex", "gpt-6.2-sol", "high"),
        PlanningRequest("claude", "claude-opus-5-5", "high"),
    )
    with ProjectStore(workflow.base / "reviews.sqlite3") as store:
        with pytest.raises(ValueError, match="prerequisites"):
            store.reserve_stage(stage, value)
        assert store.find_stage(stage.plan_id, "later") is None
        with pytest.raises(KeyError):
            store.load_planning(stage.planning_run_id)


@pytest.mark.parametrize("journal", ["delete", "wal"])
@pytest.mark.parametrize("writes", [1, 2])
def test_write_after_inspection_rechecks_before_any_insert(tmp_path, journal, writes):
    from contextlib import contextmanager, nullcontext

    from multi_agent.core.project_plan import ConfirmedGoal

    path = tmp_path / "project.sqlite"
    with ProjectStore(path) as store:
        db = store._connection
        assert db.execute(f"PRAGMA journal_mode={journal}").fetchone()[0] == journal
        attempts = []

        @contextmanager
        def verify():
            assert not db.in_transaction
            number = len(attempts) + 1
            attempts.append(number)
            if number <= writes:
                # Model an unrelated commit after reading the prerequisites.
                with ProjectStore(path, timeout=0) as other:
                    other.confirm_goal(
                        ConfirmedGoal(
                            "project",
                            str(number),
                            "/repo",
                            "/repo/.git",
                            "a" * 40,
                            "original",
                            "confirmed",
                            "now",
                        ),
                        new_project=number == 1,
                    )
            try:
                yield
            finally:
                # Ref locks must outlive commit or rollback.
                assert not db.in_transaction

        outcome = (
            nullcontext()
            if writes == 1
            else pytest.raises(ValueError, match="prerequisites changed")
        )
        with outcome, store._stage_write(verify):
            assert writes == 1 and db.in_transaction
            assert attempts == [1, 2]
        assert attempts == [1, 2]
