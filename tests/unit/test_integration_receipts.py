"""An integration receipt must describe the review that the store can still verify."""

import json
from dataclasses import replace

import pytest
import test_task_workflow_cli as helpers
from test_integration_cli import create_args
from test_integration_rework_cli import _reviewers, _structural_suite
from test_integration_verification_cli import _review_arguments, _test_arguments

from multi_agent.cli.review_inputs import load_review_input
from multi_agent.core.integration_rework import IntegrationReworkRequest
from multi_agent.core.integration_verification import IntegrationAcceptance
from multi_agent.core.task_execution import task_execution_hash
from multi_agent.store.integration_store import IntegrationStore

workflow = helpers.workflow


@pytest.mark.parametrize("blocking", [False, True])
def test_direct_acceptance_rechecks_the_bound_review(workflow, monkeypatch, blocking):
    program = _structural_suite(workflow)
    program.with_suffix(".json").write_text("{}")
    declarations = workflow.base / "declarations.json"
    declarations.write_text(
        json.dumps(
            {
                "dependencies": [
                    {
                        "task_id": "T-0009",
                        "baseline_commit": workflow.baseline,
                        "source": "user_declared",
                        "detail": "Notification consumer",
                    }
                ],
                "decisions": [
                    {
                        "question": "Which status?",
                        "resolution": "ready",
                        "source": "user_declared",
                        "detail": "Required for the notification",
                    }
                ],
            }
        )
    )
    plan = helpers.successful(
        *helpers.plan_arguments(workflow), "--declarations", declarations
    )
    writer = helpers.executable(
        workflow,
        "claude",
        "implementation",
        task_hash=task_execution_hash(plan["card"]),
        writes={
            "frontend/status.js": (
                helpers.FIRST_BYTES if blocking else helpers.FIXED_BYTES
            ).hex(),
            "frontend/other.js": helpers.RETAINED_BYTES.hex(),
        },
    )
    task = helpers.successful(
        *helpers.run_arguments(workflow, plan["planning_run_id"], writer)
    )
    integration = helpers.successful(*create_args(workflow, task))
    identifier = integration["integration_id"]
    helpers.successful(*_test_arguments(workflow, integration, program, "checks"))
    reviewers = _reviewers(
        workflow, integration["candidate"]["commit"] if blocking else "0" * 40
    )
    review = helpers.successful(
        *_review_arguments(workflow, integration, reviewers, "review"),
        "--no-auto-rework",
        code=1 if blocking else 0,
    )["review"]
    assert review["assessment"]["status"] == ("needs_rework" if blocking else "ready")
    with IntegrationStore(workflow.database) as store:
        record = store.load_integration(identifier)
        link = store.integration_reviews(identifier)[-1]
        snapshot = load_review_input(store, link.snapshot_id)
        assert snapshot.user_declarations and snapshot.behavior_passed
        receipt = IntegrationAcceptance(
            "receipt",
            identifier,
            record.target_ref,
            record.target_baseline,
            record.result,
            link.test_attempt,
            snapshot.test_evidence_hash,
            link.round_id,
            link.snapshot_id,
            store.integration_review_checkpoint(link.round_id),
            "now",
        )
        if blocking:
            with pytest.raises(ValueError, match="ready review"):
                store.accept_integration(record, receipt)
            assert store.load_integration_acceptance(identifier) is None
            return
        (original,) = snapshot.user_declarations
        for other in (None, (replace(original, decisions=()),)):
            with monkeypatch.context() as patch:
                patch.setattr(
                    store, "_read_review_declarations", lambda _, items=other: items
                )
                with pytest.raises(ValueError, match="declarations"):
                    store.accept_integration(record, receipt)
                assert store.load_integration_acceptance(identifier) is None
                with pytest.raises(ValueError, match="declarations"):
                    store.link_integration_review(
                        identifier, link, snapshot.test_evidence_hash
                    )
                request = IntegrationReworkRequest(
                    "rework",
                    identifier,
                    link.round_id,
                    link.snapshot_id,
                    receipt.review_checkpoint_hash,
                    link.test_attempt,
                    receipt.test_evidence_hash,
                    record.members[0],
                    "directory",
                    None,
                    (),
                )
                with pytest.raises(ValueError, match="declarations"):
                    store.reserve_integration_rework(record, request)
        store.accept_integration(record, receipt)
        assert store.load_integration_acceptance(identifier) == receipt
