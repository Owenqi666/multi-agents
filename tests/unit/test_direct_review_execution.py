"""Interrupt direct review between the terminal event and its execution receipt."""

import json
import sys

import pytest
import test_task_review_workflow as reviews
import test_task_workflow_cli as cli
from test_workflow_acceptance_closeout import flagship_project

from multi_agent.cli.main import main
from multi_agent.cli.task_review_cli import view_task_review
from multi_agent.core.confirmation import confirmation_resolved
from multi_agent.core.events import AttemptStarted, Completed, Envelope, Error
from multi_agent.core.model_policy import FLAGSHIP
from multi_agent.core.state import RoundState, SeatConfig, SeatState
from multi_agent.store.task_review_store import TaskReviewStore
from multi_agent.web.attention import read_attention
from multi_agent.web.gate import ReadGate
from multi_agent.web.workspace import Workspace

workflow = cli.workflow


@pytest.mark.parametrize("answer", [None, "agree", "disagree", "uncertain", "omitted"])
def test_only_submitted_disputes_carry_over_from_a_partial_confirmation(answer):
    sha = "a" * 40
    source = {"task_run_id": "run", "implementation_attempt": 1}
    snapshot = {
        "kind": "executed_task_review",
        "source": {"candidate": sha},
        "executed_suite": {
            "test_attempt": 1,
            "prepared": {"checkout": {"input": source}},
        },
    }
    reports = {seat: cli.blocking_report() for seat in ("one", "two")}
    seats = tuple(SeatState(SeatConfig(key, *FLAGSHIP)) for key in reports)
    with TaskReviewStore(":memory:") as store:
        store.save_snapshot("snapshot", snapshot)
        for key, parent in (("review", None), ("confirmation", "review")):
            store.create_review(
                key,
                RoundState("snapshot", key, seats),
                {"kind": key},
                parent_round_id=parent,
            )
            for seat, report in reports.items():
                store.apply(key, Envelope(seat, 1, AttemptStarted()))
                if parent is None:
                    event = Completed(report)
                elif seat == "one" or answer is None:
                    event = Error("No report returned")
                else:
                    reply = {
                        "target_seat": "one",
                        "finding_id": "status-blocker",
                        "decision": answer,
                        "reason": "Checked the candidate.",
                    }
                    event = Completed(
                        {
                            "summary": "Cross-check",
                            "confirmations": [] if answer == "omitted" else [reply],
                        }
                    )
                store.apply(key, Envelope(seat, 1, event))
        blocked = store.unresolved_task_confirmation
        assert blocked("other", 1, sha) is None
        assert blocked("run", 2, sha) is None
        assert blocked("run", 1, "b" * 40) is None
        expected = "review" if answer in {"disagree", "uncertain", "omitted"} else None
        assert blocked("run", 1, sha) == expected
        # This incomplete round can never itself authorize anything.
        assert not confirmation_resolved(
            store.load_round("review"), store.load_round("confirmation"), reports
        )


def _interrupt_receipt(monkeypatch, arguments):
    original = TaskReviewStore.set_execution
    lost = []

    def interrupt(store, identifier, seat, attempt, evidence):
        # Interrupt the last writer regardless of the two reviewers' order.
        if len(store.load_execution(identifier)) + 1 == len(
            store.load_round(identifier).seats
        ):
            lost.append(identifier)
            raise OSError("synthetic execution receipt write failure")
        original(store, identifier, seat, attempt, evidence)

    with monkeypatch.context() as patch:
        patch.setattr(TaskReviewStore, "set_execution", interrupt)
        assert main(list(map(str, arguments))) == 2
    [identifier] = lost
    return identifier


def _stage(workflow, monkeypatch, *, weak_test=False):
    monkeypatch.delenv("MULTI_AGENT_PROFILE", raising=False)
    provider, model, effort = FLAGSHIP
    workflow.rules["implementation"][0].update(
        provider=provider,
        default_model=model,
        default_effort=effort,
        allowed_models=[model],
    )
    (workflow.repository / ".multi-agent/rules.yaml").write_text(
        json.dumps(workflow.rules)
    )
    if weak_test:
        (workflow.repository / "checks/test.py").write_text(
            "from pathlib import Path\n"
            f"assert Path('artifact.bin').read_bytes() in ({cli.FIRST_BYTES!r}, {cli.FIXED_BYTES!r})\n"
        )
    cli.git(workflow.repository, "commit", "-qam", "allow scripted stage")
    workflow.baseline = cli.git(workflow.repository, "rev-parse", "HEAD")
    workspace = Workspace.open(workflow.repository, workflow.base)
    workflow.database = workspace.database
    plan = flagship_project(workflow)
    program = cli.executable(
        workflow,
        "codex",
        "stage-direct",
        write_scope=["frontend/status.js"],
        writes={
            "frontend/status.js": (
                cli.FIRST_BYTES if weak_test else cli.FIXED_BYTES
            ).hex()
        },
    )
    stage = ("--data-dir", workflow.base, "project", "stage")
    start = (*stage, "start", plan["plan_id"])
    options = ("--codex-bin", program, "--timeout", "20", "--grace", "0.2")
    first = cli.successful(*start, "write", *options)
    task = first["task_run_id"]
    show = (*stage, "show", first["stage_run_id"])
    test_bin = workflow.base / "bin/codex-test"
    test_bin.write_text(
        f"#!{sys.executable}\n" + (cli.FAKES / "test_cli.py").read_text()
    )
    test_bin.chmod(0o755)
    test_bin.with_suffix(".json").write_text("{}")
    tested = cli.successful(*cli.suite_arguments(workflow, task, 1, test_bin))
    reviewer = cli.executable(workflow, "codex", "review")
    args = cli.review_arguments(workflow, task, 1, tested["test_attempt"], reviewer)
    seat = args.index("--seat") + 1
    args[seat : seat + 3] = FLAGSHIP
    return workspace, task, show, (*start, "later", *options), reviewer, args


def test_direct_stage_needs_a_receipt_and_can_recover_in_a_fresh_round(
    workflow, monkeypatch
):
    workspace, task, show, later, _, args = _stage(workflow, monkeypatch)
    lost = _interrupt_receipt(monkeypatch, args)
    before = workflow.database.read_bytes()
    old = view_task_review(workflow.database, lost, history=True)
    assert old["assessment"]["status"] == "ready" and not old["execution"]
    assert not old["current_eligible"] and old["verification"] == "unverified"
    assert not old["source_current"] and "fresh" in old["source_errors"][0]
    shown = cli.successful(*show)
    assert shown["tests_passed"] and not shown["review_satisfied"]
    action = shown["implementation"]["next_action"]
    assert action["kind"] == "task_review" and action["test_attempt"] == 1
    items = read_attention(workspace, ReadGate())["items"]
    assert [(item["reason"], item["href"]) for item in items] == [
        ("review_task", f"/tasks/{task}")
    ]
    assert items[0]["execution_incomplete"] is True
    assert workflow.database.read_bytes() == before
    assert cli.module_cli(*later).returncode == 2

    args[args.index("--directory") + 1] = workflow.base / "new-review"
    fresh = cli.successful(*args)
    assert fresh["snapshot_id"] == old["snapshot_id"] and fresh["round_id"] != lost
    assert fresh["current_eligible"] and fresh["execution"]
    assert cli.successful(*show)["review_round_id"] == fresh["round_id"]
    assert view_task_review(workflow.database, lost, history=True) == old


@pytest.mark.parametrize("decision", ["disagree", "uncertain", "unanswered"])
def test_clean_review_cannot_supersede_a_disputed_direct_candidate(
    workflow, monkeypatch, decision
):
    workspace, task, show, later, program, args = _stage(
        workflow, monkeypatch, weak_test=True
    )
    report = cli.blocking_report()
    report["findings"][0]["rationale"] = "Draft passes the test but misses the goal."
    cli.configure(program, report=report)
    parent = cli.successful(*args, "--seat", *FLAGSHIP, code=1)
    identifier = parent["round_id"]
    assert parent["assessment"]["status"] == "needs_rework"
    args[args.index("--directory") + 1] = workflow.base / "other-review"
    clean = {"summary": "Synthetic clean assessment", "findings": []}
    if decision == "uncertain":
        cli.configure(program, report=clean)
        fresh = cli.successful(*args)
        assert fresh["current_eligible"]
    if decision == "unanswered":
        cli.configure(program, report={"summary": "No answer", "confirmations": []})
    else:
        cli.configure(
            program, generate_confirmations=True, confirmation_decision=decision
        )
    child = cli.successful(
        *reviews.continue_arguments(
            workflow, "confirm", identifier, "--no-auto-rework"
        ),
        code=1,
    )
    assert child["assessment"]["status"] == "user_decision"
    if decision == "uncertain":
        fresh = view_task_review(workflow.database, fresh["round_id"])
    else:
        cli.configure(program, report=clean)
        fresh = cli.successful(*args, code=1)
    assert fresh["snapshot_id"] == parent["snapshot_id"]
    assert fresh["assessment"]["status"] == "ready" and fresh["source_current"]
    assert not fresh["current_eligible"]
    assert fresh["unresolved_confirmation_review_id"] == identifier

    shown = cli.successful(*show)
    assert shown["tests_passed"] and not shown["review_satisfied"]
    assert shown["implementation"]["next_action"]["kind"] == "user_decision"
    assert [
        (i["reason"], i["href"]) for i in read_attention(workspace, ReadGate())["items"]
    ] == [("review_decision", f"/tasks/{task}")]
    refused = cli.module_cli(*later)
    assert refused.returncode == 2 and "verified tests and review" in refused.stderr


def test_pending_confirmation_on_the_same_test_keeps_its_retry(workflow, monkeypatch):
    _, _, show, later, program, args = _stage(workflow, monkeypatch)
    concern = cli.blocking_report()
    concern["findings"][0].update(
        quote=cli.FIXED_BYTES.decode().strip(),
        title="Check status compatibility",
        impact="Existing status consumers could be affected.",
        rationale="The candidate changes a status value.",
    )
    cli.configure(program, report=concern)
    parent = cli.successful(*args, "--seat", *FLAGSHIP, code=1)
    assert parent["assessment"]["status"] == "needs_rework"
    args[args.index("--directory") + 1] = workflow.base / "clean"
    cli.configure(program, report={"summary": "No concerns", "findings": []})
    fresh = cli.successful(*args)
    assert fresh["current_eligible"] and fresh["snapshot_id"] == parent["snapshot_id"]
    cli.configure(program, mode="model-error")
    child = cli.successful(
        *reviews.continue_arguments(workflow, "confirm", parent["round_id"]),
        code=1,
    )
    assert child["status"] == "incomplete"
    pending = cli.successful(*show)
    assert pending["tests_passed"] and not pending["review_satisfied"]
    action = pending["implementation"]["next_action"]
    assert action["kind"] == "user_decision"
    assert action["review_round_id"] == parent["round_id"]
    assert cli.module_cli(*later).returncode == 2
    cli.configure(program, mode="success", generate_confirmations=True)
    completed = cli.successful(
        *reviews.continue_arguments(workflow, "retry", child["round_id"]),
        code=1,
    )
    assert completed["assessment"]["status"] == "needs_rework"
    resumed = cli.successful(*show)
    assert (
        resumed["review_satisfied"] and resumed["review_round_id"] == fresh["round_id"]
    )


def test_dispute_survives_retest_and_blocks_rework_from_a_different_round(workflow):
    reviews.prepare(workflow)
    args = reviews.review_arguments(workflow, dual=True)
    old = cli.successful(*args, "--no-auto-rework", code=1)
    identifier = old["round_id"]
    cli.configure(workflow.reviewers["claude"], confirmation_decision="disagree")
    child = cli.successful(
        *reviews.continue_arguments(
            workflow, "confirm", identifier, "--no-auto-rework"
        ),
        code=1,
    )
    assert child["assessment"]["status"] == "user_decision"
    tested = cli.successful(
        *cli.suite_arguments(
            workflow, old["task_run_id"], 1, workflow.test_bin, suffix="-retest"
        ),
        code=1,
    )
    assert tested["test_attempt"] == 2 and tested["candidate"] == old["candidate"]
    args[args.index("--test-attempt") + 1] = "2"
    args[args.index("--directory") + 1] = workflow.base / "different-review"
    new = cli.successful(*args, code=1)
    assert new["assessment"]["status"] == "needs_rework"
    assert new["snapshot_id"] != old["snapshot_id"]
    assert new["unresolved_confirmation_review_id"] == identifier
    assert new["workflow"]["outcome"] == "refused"
    manual = cli.successful(
        "task",
        "rework",
        new["round_id"],
        "--database",
        workflow.database,
        "--directory",
        workflow.base / "manual",
        code=1,
    )
    assert manual["next_action"]["kind"] == "user_decision"
    assert len(reviews.implementation_calls(workflow)) == 1


@pytest.mark.parametrize("confirmation", [False, True])
def test_missing_parent_or_confirmation_receipt_cannot_spend_rework(
    workflow, monkeypatch, confirmation
):
    reviews.prepare(workflow)
    arguments = [*reviews.review_arguments(workflow, dual=True), "--no-auto-rework"]
    if confirmation:
        parent = cli.successful(*arguments, code=1)["round_id"]
        arguments = reviews.continue_arguments(workflow, "confirm", parent)
    lost = _interrupt_receipt(monkeypatch, arguments)
    if not confirmation:
        parent = lost
    current = view_task_review(workflow.database, parent)
    assert current["assessment"]["status"] == "needs_rework"
    refused = cli.module_cli(
        "task",
        "rework",
        parent,
        "--database",
        workflow.database,
        "--directory",
        workflow.base / "rework",
    )
    assert refused.returncode == 2 and "execution" in refused.stderr
    assert not current["source_current"] and current["verification"] == "unverified"
    assert not view_task_review(workflow.database, lost)["source_current"]
    if not confirmation:
        refused = cli.module_cli(
            *reviews.continue_arguments(workflow, "confirm", parent)
        )
        assert refused.returncode == 2 and "execution" in refused.stderr
    reviews.assert_no_downstream(workflow, rounds=2 if confirmation else 1)


def test_failed_seat_retry_checks_only_the_successful_seats_it_keeps(
    workflow, monkeypatch, capsys
):
    reviews.prepare(workflow)
    cli.configure(workflow.reviewers["codex"], mode="model-error")
    first = cli.successful(
        *reviews.review_arguments(workflow, dual=True), "--no-auto-rework", code=1
    )
    parent = first["round_id"]
    assert first["source_current"] and first["assessment"]["status"] == "incomplete"
    cli.configure(workflow.reviewers["codex"], mode="success")
    retry = reviews.continue_arguments(
        workflow, "retry", parent, "--seat", "reviewer-1"
    )
    read = TaskReviewStore.load_execution

    def unconfirmed(store, identifier):
        receipts = read(store, identifier)
        receipts["reviewer-2"]["1"] = {
            "workspace_unchanged": True,
            "completion_unconfirmed": "unknown",
        }
        return receipts

    with monkeypatch.context() as patch:
        patch.setattr(TaskReviewStore, "load_execution", unconfirmed)
        assert main(list(map(str, retry))) == 2
        assert "execution" in capsys.readouterr().err
    assert len(reviews.reviews(workflow)) == 2
    retried = cli.successful(*retry, code=1)
    assert [seat["current_attempt"] for seat in retried["seats"]] == [2, 1]
    assert (
        retried["source_current"] and retried["assessment"]["status"] == "needs_rework"
    )


def test_only_a_complete_replacement_can_offer_rework(workflow, monkeypatch):
    reviews.prepare(workflow)
    args = [*reviews.review_arguments(workflow), "--no-auto-rework"]
    interrupted = _interrupt_receipt(monkeypatch, args)
    task = workflow.first["task_run_id"]

    def show():
        return cli.successful(
            "task", "show", "--task", task, "--database", workflow.database
        )

    assert show()["next_action"]["kind"] == "task_review"
    args[args.index("--directory") + 1] = workflow.base / "replacement"
    replacement = cli.successful(*args, code=1)
    assert replacement["assessment"]["status"] == "needs_rework"
    current = show()
    earlier, fresh = current["reviews"]
    assert earlier["round_id"] == interrupted and earlier["execution_incomplete"]
    assert fresh["source_current"] is True
    assert "execution_incomplete" not in fresh
    assert current["next_action"]["kind"] == "rework"
    assert current["next_action"]["review_round_id"] == replacement["round_id"]
    # Multiple complete opinions still need an explicit choice.
    args[args.index("--directory") + 1] = workflow.base / "another"
    cli.successful(*args, code=1)
    assert show()["next_action"]["kind"] == "user_decision"
