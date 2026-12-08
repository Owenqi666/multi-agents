"""Exercise candidate-bound behavioral evidence at the integration CLI boundary."""

import json
import sys

import pytest
import test_task_workflow_cli as helpers
from test_integration_cli import show
from test_integration_verification_cli import (
    _arguments,
    _integration,
    _review_arguments,
    _test_arguments,
)

from multi_agent.cli.behavior_evidence import (
    decode_behavior_evidence,
    verdict_exit_code,
)
from multi_agent.cli.review_inputs import load_review_input
from multi_agent.cli.snapshot import materialize_review_input
from multi_agent.store.integration_store import IntegrationStore

workflow = helpers.workflow


@pytest.mark.parametrize(
    ("passed", "pending_repair"),
    [
        (True, False),
        (False, False),
        (None, False),
        (True, True),
    ],
)
def test_behavior_gate_survives_show_and_accept(workflow, passed, pending_repair):
    integration = _integration(workflow)
    candidate = integration["candidate"]["commit"]
    test_bin = workflow.base / "bin" / "codex-behavior-test"
    test_bin.write_text(
        f"#!{sys.executable}\n" + (helpers.FAKES / "test_cli.py").read_text()
    )
    test_bin.chmod(0o755)
    helpers.successful(*_test_arguments(workflow, integration, test_bin, "tests"))
    packet = {
        "candidate": candidate,
        "probe_sha256": "a" * 64,
        "exit_code": verdict_exit_code(passed),
        "passed": passed,
        "checks": [{"case": "current review reproducer", "passed": passed}],
    }
    if passed is None:
        packet.update(
            result_sha256="b" * 64,
            declarations_sha256="c" * 64,
            observer_execution_sha256="d" * 64,
            checks=[{"kind": "unverified", "name": "open", "reason": "NameError"}],
        )
    if pending_repair:
        packet.update(
            repair_obligations={
                "findings": {"public-return": ["open"]},
                "controls": ["empty"],
            },
            checks=[
                {"kind": "unverified", "name": "open", "reason": "KeyError"},
                {"kind": "behavior", "name": "empty", "passed": True},
            ],
        )
    evidence = workflow.base / "behavior.json"
    evidence.write_text(json.dumps(packet))
    reviewers = {
        provider: helpers.executable(workflow, provider, "review")
        for provider in ("codex", "claude")
    }
    review = helpers.successful(
        *_review_arguments(workflow, integration, reviewers, "review"),
        "--behavior-evidence",
        evidence,
        "--no-auto-rework",
        code=0 if passed and not pending_repair else 1,
    )["review"]
    evidence.unlink()
    saved = show(workflow, integration)["reviews"][-1]
    assert saved["behavior_evidence"] == packet == review["behavior_evidence"]
    assert saved["current_eligible"] is (passed is True and not pending_repair)
    with IntegrationStore.open_readonly(workflow.database) as store:
        frozen = load_review_input(
            store, store.load_round(review["round_id"]).snapshot_id
        )
    workspace = workflow.base / "replayed-review"
    materialize_review_input(frozen, workspace)
    assert (
        json.loads((workspace / "review-input.json").read_bytes())["behavior_evidence"]
        == packet
    )
    accept = _arguments(workflow, "accept", integration, "--review", review["round_id"])
    if passed and not pending_repair:
        receipt = helpers.successful(*accept)["acceptance"]
        assert receipt["candidate"]["commit"] == candidate
        assert (
            show(workflow, integration)["acceptance"]["snapshot_id"]
            == receipt["snapshot_id"]
        )
    elif passed is None or pending_repair:
        result = helpers.module_cli(*accept)
        assert result.returncode and "unverified observations" in result.stderr
    else:
        result = helpers.module_cli(*accept)
        assert (
            result.returncode and "failed the frozen behavioral test" in result.stderr
        )

        corrected = {
            **packet,
            "checks": [{"case": "original contract", "passed": False}],
            "amendment": {
                "prior_round": review["round_id"],
                "prior_snapshot": review["snapshot_id"],
                "reason": "earlier expectation differed from the original card",
                "sources": [
                    {
                        "label": "original specification",
                        "sha256": "c" * 64,
                        "quote": "preserve the return value",
                    }
                ],
            },
        }
        evidence.write_text(json.dumps(corrected))
        updated_args = _review_arguments(
            workflow, integration, reviewers, "updated-review"
        )
        refused = helpers.module_cli(*updated_args, "--behavior-evidence", evidence)
        assert (
            refused.returncode
            and "different frozen behavior evidence" in refused.stderr
        )
        assert not (workflow.base / "updated-review").exists()
        updated = helpers.successful(
            *updated_args,
            "--behavior-evidence",
            evidence,
            "--supersede-behavior-evidence",
            review["round_id"],
            "--no-auto-rework",
            code=1,
        )["review"]
        assert (
            updated["round_id"] != review["round_id"]
            and updated["snapshot_id"] != review["snapshot_id"]
        )
        assert not updated["current_eligible"]
        with IntegrationStore.open_readonly(workflow.database) as store:
            previous = load_review_input(store, review["snapshot_id"])
            assert previous.to_dict()["behavior_evidence"] == packet
        assert (
            show(workflow, integration)["reviews"][-1]["behavior_evidence"] == corrected
        )


def test_rejects_wrong_candidate_and_inconsistent_exit():
    packet = {
        "candidate": "a" * 40,
        "probe_sha256": "b" * 64,
        "exit_code": 0,
        "passed": True,
        "checks": ["observed"],
    }
    with pytest.raises(ValueError, match="different candidate"):
        decode_behavior_evidence(packet, "c" * 40)
    with pytest.raises(ValueError, match="exit status"):
        decode_behavior_evidence({**packet, "exit_code": 1}, "a" * 40)


def test_combined_repair_does_not_borrow_rows_from_another_probe():
    from multi_agent.cli.behavior_evidence import repair_component_summaries
    from multi_agent.core.review_input import has_measured_counterexample

    def leaf(target, control, *, bound):
        return {
            "passed": target and control,
            "checks": [
                {
                    "kind": "behavior",
                    "name": "target",
                    "expected": True,
                    "actual": target,
                    "passed": target,
                },
                {
                    "kind": "behavior",
                    "name": "control",
                    "expected": True,
                    "actual": control,
                    "passed": control,
                },
            ],
            **(
                {
                    "repair_obligations": {
                        "findings": {"f": ["target"]},
                        "controls": ["control"],
                    }
                }
                if bound
                else {}
            ),
        }

    def combine(*packets):
        return {
            "passed": all(p["passed"] for p in packets),
            "checks": [r for p in packets for r in p["checks"]],
            "component_evidence": repair_component_summaries(list(packets)),
        }

    good = leaf(True, True, bound=False)
    only_control = leaf(True, False, bound=True)
    defect = leaf(False, True, bound=True)
    assert not has_measured_counterexample(combine(good, only_control))
    assert not has_measured_counterexample(
        combine(leaf(False, True, bound=False), only_control)
    )
    assert has_measured_counterexample(combine(good, combine(defect, only_control)))
