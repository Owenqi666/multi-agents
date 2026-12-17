"""A later confirmation needs execution evidence to release an earlier approval."""

import test_direct_review_execution as direct

from multi_agent.cli import task_cli
from multi_agent.cli.task_review_cli import view_task_review
from multi_agent.core.model_policy import FLAGSHIP
from multi_agent.web.attention import read_attention
from multi_agent.web.gate import ReadGate

workflow = direct.workflow
cli = direct.cli


def _blocking_review(database, review):
    with direct.TaskReviewStore.open_readonly(database) as store:
        return store.unresolved_task_confirmation(
            review["task_run_id"],
            review["implementation_attempt"],
            review["candidate"],
            review_round_id=review["round_id"],
        )


def test_missing_confirmation_receipt_keeps_a_previous_review_suspended(
    workflow, monkeypatch
):
    workspace, task, show, later, program, args = direct._stage(workflow, monkeypatch)
    concern = cli.blocking_report()
    concern["findings"][0].update(
        quote=cli.FIXED_BYTES.decode().strip(),
        title="Check status compatibility",
        impact="Existing status consumers could be affected.",
        rationale="The candidate changes a status value.",
    )
    cli.configure(program, report=concern)
    parent = cli.successful(*args, "--seat", *FLAGSHIP, code=1)
    clean = {"summary": "No concerns", "findings": []}
    cli.configure(program, report=clean)
    args[args.index("--directory") + 1] = workflow.base / "independent"
    earlier = cli.successful(*args)
    assert earlier["current_eligible"]
    assert earlier["snapshot_id"] == parent["snapshot_id"]
    cli.configure(program, generate_confirmations=True)
    lost = direct._interrupt_receipt(
        monkeypatch,
        direct.reviews.continue_arguments(
            workflow, "confirm", parent["round_id"], "--no-auto-rework"
        ),
    )
    interrupted = view_task_review(workflow.database, lost, history=True)
    assert interrupted["status"] == "ready_for_assessment"
    assert interrupted["execution_incomplete"] and not interrupted["current_eligible"]

    # The independent review still has its own complete execution evidence.
    held = view_task_review(workflow.database, earlier["round_id"])
    assert held["source_current"] and held["verification"] == "verified"
    assert held["execution"] == earlier["execution"]
    assert not held["current_eligible"]
    assert held["unresolved_confirmation_review_id"] == parent["round_id"]
    assert held["confirmation_execution_incomplete"] is True
    assert "execution_incomplete" not in held
    assert _blocking_review(workflow.database, held) == parent["round_id"]
    stage = cli.successful(*show)
    assert stage["tests_passed"] and not stage["review_satisfied"]
    action = stage["implementation"]["next_action"]
    assert action["kind"] == "task_review" and action["test_attempt"] == 1
    (item,) = read_attention(workspace, ReadGate())["items"]
    assert item["href"] == f"/tasks/{task}" and item["reason"] == "review_task"
    assert item["execution_incomplete"] is True
    assert cli.module_cli(*later).returncode == 2

    args[args.index("--directory") + 1] = workflow.base / "after-confirmation"
    cli.configure(program, report=clean)
    fresh = cli.successful(*args)
    assert fresh["current_eligible"] and fresh["snapshot_id"] == earlier["snapshot_id"]
    assert "confirmation_execution_incomplete" not in fresh
    assert _blocking_review(workflow.database, fresh) is None
    assert cli.successful(*show)["review_round_id"] == fresh["round_id"]
    assert view_task_review(workflow.database, lost, history=True) == interrupted


def test_confirmation_dispute_precedes_a_lost_execution_receipt(workflow, monkeypatch):
    _dispute(workflow, monkeypatch, failed_peer=False)


def test_an_incomplete_review_cannot_redirect_a_confirmation_dispute(
    workflow, monkeypatch
):
    _dispute(workflow, monkeypatch, failed_peer=True)


def _dispute(workflow, monkeypatch, *, failed_peer):
    workspace, task, show, later, program, args = direct._stage(
        workflow, monkeypatch, weak_test=True
    )
    report = cli.blocking_report()
    report["findings"][0]["rationale"] = "Draft passes the test but misses the goal."
    cli.configure(program, report=report)
    parent = cli.successful(*args, "--seat", *FLAGSHIP, code=1)
    peer = None
    if failed_peer:
        args[args.index("--directory") + 1] = workflow.base / "failed-round"
        cli.configure(program, mode="model-error")
        peer = cli.successful(*args, code=1)
        assert peer["status"] == "incomplete"
        assert peer["snapshot_id"] == parent["snapshot_id"]
    cli.configure(
        program,
        mode="success",
        generate_confirmations=True,
        confirmation_decision="disagree",
    )
    lost = direct._interrupt_receipt(
        monkeypatch,
        direct.reviews.continue_arguments(
            workflow, "confirm", parent["round_id"], "--no-auto-rework"
        ),
    )
    interrupted = view_task_review(workflow.database, lost, history=True)
    assert interrupted["assessment"]["status"] == "user_decision"
    assert interrupted["execution_incomplete"] and not interrupted["current_eligible"]

    assert interrupted["unresolved_confirmation_review_id"] == parent["round_id"]
    assert "confirmation_execution_incomplete" not in interrupted
    assert _blocking_review(workflow.database, parent) == parent["round_id"]
    # A fresh review cannot resolve a dispute on this same delivery.
    stage = cli.successful(*show)
    assert stage["tests_passed"] and not stage["review_satisfied"]
    action = stage["implementation"]["next_action"]
    assert action["kind"] == "user_decision"
    assert action["review_round_id"] == parent["round_id"]
    if peer is not None:
        held = view_task_review(workflow.database, peer["round_id"])
        assert held["source_current"] and not held["current_eligible"]
        assert held["unresolved_confirmation_review_id"] == parent["round_id"]
    (item,) = read_attention(workspace, ReadGate())["items"]
    assert item["href"] == f"/tasks/{task}" and item["reason"] == "review_decision"
    assert item["unresolved_confirmation_review_id"] == parent["round_id"]
    assert cli.module_cli(*later).returncode == 2


def test_task_read_does_not_mix_an_approval_with_a_new_dispute(workflow, monkeypatch):
    _, task, show, later, program, args = direct._stage(
        workflow, monkeypatch, weak_test=True
    )
    report = cli.blocking_report()
    report["findings"][0]["rationale"] = "Draft passes the test but misses the goal."
    cli.configure(program, report=report, generate_confirmations=True)
    first = cli.successful(*args, "--seat", *FLAGSHIP, code=1)
    args[args.index("--directory") + 1] = workflow.base / "second"
    second = cli.successful(*args, "--seat", *FLAGSHIP, code=1)
    cli.configure(program, report={"summary": "No concerns", "findings": []})
    args[args.index("--directory") + 1] = workflow.base / "clean"
    clean = cli.successful(*args)
    assert clean["current_eligible"]

    def confirm(parent, answer):
        cli.configure(program, confirmation_decision=answer)
        return cli.successful(
            *direct.reviews.continue_arguments(
                workflow, "confirm", parent["round_id"], "--no-auto-rework"
            ),
            code=1,
        )

    child = confirm(first, "agree")
    assert cli.successful(*show)["review_round_id"] == clean["round_id"]
    committed = []

    def interleave(database, round_id, *, history):
        value = view_task_review(database, round_id, history=history)
        if round_id == clean["round_id"] and not committed:
            assert value["current_eligible"]
            committed.append(confirm(second, "disagree"))
        return value

    with monkeypatch.context() as patch:
        patch.setattr(task_cli, "view_task_review", interleave)
        result = task_cli.view_task(workflow.database, task_run_id=task, history=True)
    [disputed] = committed
    blocked = second["round_id"]
    assert disputed["unresolved_confirmation_review_id"] == blocked
    assert all(not row["current_eligible"] for row in result["reviews"])
    assert [row["round_id"] for row in result["reviews"]] == [
        row["round_id"] for row in (first, second, clean, child, disputed)
    ]
    assert all(
        row["unresolved_confirmation_review_id"] == blocked for row in result["reviews"]
    )
    assert result["next_action"]["review_round_id"] == blocked
    assert result == task_cli.view_task(
        workflow.database, task_run_id=task, history=True
    )
    assert not cli.successful(*show)["review_satisfied"]
    assert cli.module_cli(*later).returncode == 2
