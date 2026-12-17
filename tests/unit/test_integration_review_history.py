"""A later review must account for failures lost by earlier workbench versions."""

import hashlib
import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_integration_evidence_binding as binding
import test_task_workflow_cli as helpers
from test_integration_cli import show
from test_integration_evidence_binding import (
    _register_command,
    _stage_proofs,
)
from test_integration_verification_cli import (
    _arguments,
    _review_arguments,
    _test_arguments,
)
from test_web_workspace import _request, _serve

from multi_agent.cli import integration_verification as verification
from multi_agent.cli.main import parser
from multi_agent.core import review_input
from multi_agent.store.integration_store import IntegrationStore

workflow = helpers.workflow
tested_candidate = binding.tested_candidate


@pytest.fixture(autouse=True)
def _web_database(workflow):
    workflow.database = workflow.base / "reviews.sqlite3"


def _local(*args):
    result, code = verification.run_operation(parser().parse_args(list(map(str, args))))
    assert code == 0, result
    return result


def _wrong_expectation(workflow, tested_candidate):
    integration, _, reviewers = tested_candidate
    old = {
        "candidate": integration["candidate"]["commit"],
        "probe_sha256": "c" * 64,
        "exit_code": 1,
        "passed": False,
        "checks": [
            {
                "name": "banner",
                "expected": "welcome!",
                "actual": "welcome",
                "passed": False,
            }
        ],
    }
    path = workflow.base / "before.json"
    path.write_text(json.dumps(old))
    red = helpers.successful(
        *_review_arguments(workflow, integration, reviewers, "old"),
        "--no-auto-rework",
        "--behavior-evidence",
        path,
        code=1,
    )["review"]
    assert red["behavior_evidence"] == old and not red["current_eligible"]
    return red


def _amend(path, prior):
    packet = json.loads(path.read_bytes())
    packet["amendment"] = {
        "prior_round": prior["round_id"],
        "prior_snapshot": prior["snapshot_id"],
        "reason": "Wrong expectation for a card that specifies the build.",
        "sources": [{"label": "card", "quote": "build", "sha256": "d" * 64}],
    }
    path.write_text(json.dumps(packet))


def _legacy(workflow, tested_candidate, monkeypatch, *, accept):
    integration, tested, reviewers = tested_candidate
    red = _wrong_expectation(workflow, tested_candidate)
    old = red["behavior_evidence"]
    path, observe, review = _register_command(workflow, tested_candidate)
    observe(tested)
    original = verification._with_linked_behavior

    def omit(store, record, fresh):
        source = original(store, record, fresh)
        if source.to_dict().get("behavior_evidence") == old:
            return replace(source, behavior_evidence=None)
        return source

    # Only the fixture emulates the old first-registration omission and
    # last-round-only decision. All snapshots, executions and links are real.
    with monkeypatch.context() as patch:
        patch.setattr(verification, "_with_linked_behavior", omit)
        patch.setattr(
            IntegrationStore, "unresolved_behavior", lambda *a: None, raising=False
        )
        for run in ("missed", "repeated"):
            green = _local(
                *_review_arguments(workflow, integration, reviewers, run),
                "--no-auto-rework",
                "--behavior-evidence",
                path,
            )["review"]
            assert green["current_eligible"]
        args = _arguments(
            workflow, "accept", integration, "--review", green["round_id"]
        )
        captured = []
        if not accept:
            patch.setattr(
                IntegrationStore,
                "accept_integration",
                lambda store, record, receipt: captured.append((record, receipt)),
            )
        result = _local(*args)["acceptance"]
    return red, green, result if accept else None, path, review, captured


@pytest.mark.parametrize("conflict", [False, True])
def test_readback_of_an_accepted_legacy_call_rechecks_the_measured_outcome(
    workflow, tested_candidate, monkeypatch, conflict
):
    integration, _, reviewers = tested_candidate
    sha = integration["candidate"]["commit"]
    check = {"kind": "behavior", "name": "case", "passed": True}
    if conflict:
        check["observation"] = {
            "public_test": "test_value.py::test_value",
            "phase_results": [
                {"setup": "passed", "call": "failed", "teardown": "passed"}
            ],
            "pytest_exit": 1,
        }
    packet = {
        "candidate": sha,
        "probe_sha256": "d" * 64,
        "passed": True,
        "exit_code": 0,
        "checks": [check],
    }
    path = workflow.base / "legacy-check.json"
    path.write_text(json.dumps(packet))
    with monkeypatch.context() as old:
        # The earlier reader ignored phase results in checks without expected and actual.
        old.setattr(review_input, "_reports_pytest", lambda row: False)
        approved = _local(
            *_review_arguments(workflow, integration, reviewers, "legacy-call"),
            "--no-auto-rework",
            "--behavior-evidence",
            path,
        )["review"]
        assert approved["current_eligible"]
        receipt = _local(
            *_arguments(
                workflow, "accept", integration, "--review", approved["round_id"]
            )
        )["acceptance"]
    current = show(workflow, integration)
    latest = current["reviews"][-1]
    assert current["acceptance"] == receipt
    assert latest["assessment"]["status"] == "ready"
    assert latest["behavior_evidence"] == packet
    assert _stage_proofs(workflow, integration) == (not conflict,) * 3

    monkeypatch.syspath_prepend(str(helpers.REPOSITORY / "scripts/workflow_benchmark"))
    from workbench import Workbench

    observation = {
        "candidate": sha,
        "passed": True,
        "path": str(path),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
    }
    entry = {
        "acceptance": receipt,
        "baseline": receipt["target_baseline"],
        "integration_id": integration["integration_id"],
        "behavior_checks": [observation],
    }
    bench = SimpleNamespace(
        cli=lambda *args: current, db=[], verify_ancestor=lambda base, head: None
    )
    if conflict:
        assert (latest["verification"], latest.get("unresolved_behavior_round_id")) == (
            "unverified",
            approved["round_id"],
        )
        with pytest.raises(ValueError, match="acceptance"):
            Workbench.read_code_acceptance(bench, entry, entry["baseline"])
        assert "reviewed_behavior" not in entry
    else:
        assert latest["verification"] == "verified"
        assert "unresolved_behavior_round_id" not in latest
        assert Workbench.read_code_acceptance(bench, entry, entry["baseline"]) == sha
        assert entry["reviewed_behavior"] == observation


@pytest.mark.parametrize("accepted", [False, True])
def test_repeated_green_reviews_do_not_resolve_a_lost_failure(
    workflow, tested_candidate, monkeypatch, accepted
):
    integration, _, _ = tested_candidate
    identifier = integration["integration_id"]
    red, green, receipt, path, review, captured = _legacy(
        workflow, tested_candidate, monkeypatch, accept=accepted
    )
    current = show(workflow, integration)
    assert current["acceptance"] == receipt
    latest = current["reviews"][-1]
    assert latest["snapshot_id"] == green["snapshot_id"]
    assert latest["behavior_evidence"] == green["behavior_evidence"]
    assert not current["current_eligible"]
    assert latest["verification"] == "unverified"
    assert latest["unresolved_behavior_round_id"] == red["round_id"]
    assert any(red["round_id"] in message for message in latest["source_errors"])
    assert _stage_proofs(workflow, integration) == (False, False, False)
    with _serve(workflow.repository, workflow.base, {}) as server:
        status, resource = _request(
            server, "GET", f"/api/resources/integration/{identifier}"
        )
        assert status == 200 and resource["data"]["acceptance"] == receipt
        assert not resource["data"]["current_eligible"]
        assert (
            resource["data"]["reviews"][-1]["unresolved_behavior_round_id"]
            == red["round_id"]
        )
        if accepted:
            status, result = _request(
                server, "GET", f"/api/integrations/{identifier}/delivery"
            )
    if accepted:
        assert status == 200 and result["receipt"] == receipt
        assert red["round_id"] in result["markdown"]
        assert "通过的审核轮" not in result["markdown"]
        assert show(workflow, integration)["acceptance"] == receipt
        return
    rejected = helpers.module_cli(
        *_arguments(workflow, "accept", integration, "--review", green["round_id"])
    )
    assert rejected.returncode == 2 and red["round_id"] in rejected.stderr
    # Even an already prepared receipt must be checked inside the write.
    with IntegrationStore(workflow.database) as store:
        (proposal,) = captured
        with pytest.raises(ValueError, match=red["round_id"]):
            store.accept_integration(*proposal)
    assert show(workflow, integration)["acceptance"] is None
    restored = review("restore", code=1)
    assert restored["behavior_evidence"] == red["behavior_evidence"]
    assert not restored["acceptance_evidence"]["observations"]
    _amend(path, restored)
    fixed = review(
        "correct",
        "--behavior-evidence",
        path,
        "--supersede-behavior-evidence",
        restored["round_id"],
    )
    assert fixed["current_eligible"]
    assert "unresolved_behavior_round_id" not in fixed
    assert _stage_proofs(workflow, integration) == (True, True, True)
    accepted_now = helpers.successful(
        *_arguments(workflow, "accept", integration, "--review", fixed["round_id"])
    )["acceptance"]
    assert accepted_now["snapshot_id"] == fixed["snapshot_id"]
    assert _stage_proofs(workflow, integration) == (True, True, True)


def test_restore_after_retest_cannot_trigger_an_automatic_rework(
    workflow, tested_candidate, monkeypatch
):
    integration, _, reviewers = tested_candidate
    identifier = integration["integration_id"]
    red, _, _, path, _, _ = _legacy(
        workflow, tested_candidate, monkeypatch, accept=False
    )
    refused = helpers.module_cli(
        *_review_arguments(workflow, integration, reviewers, "replay-positive"),
        "--behavior-evidence",
        path,
    )
    assert refused.returncode == 2 and red["round_id"] in refused.stderr
    second = helpers.successful(
        *_test_arguments(
            workflow, integration, workflow.base / "bin" / "test-runner", "second"
        )
    )["test"]
    restored = helpers.successful(
        *_review_arguments(workflow, integration, reviewers, "restore-after-test"),
        code=1,
    )["review"]
    assert restored["behavior_evidence"] == red["behavior_evidence"]
    assert restored["test_attempt"] == second["attempt"]
    assert not restored["acceptance_evidence"]["observations"]
    with IntegrationStore.open_readonly(workflow.database) as store:
        latest = store.integration_reviews(identifier)[-1]
        assert latest.round_id == restored["round_id"] and not latest.auto_rework


@pytest.mark.parametrize(
    ("retest", "status"),
    [
        (False, "ready"),
        (True, "ready"),
        (False, "needs_rework"),
        (False, "user_decision"),
    ],
)
def test_interrupted_amendment_can_only_be_reviewed_on_the_same_input(
    workflow, tested_candidate, monkeypatch, retest, status
):
    integration, tested, reviewers = tested_candidate
    red = _wrong_expectation(workflow, tested_candidate)
    path, observe, _ = _register_command(workflow, tested_candidate)
    observe(tested)
    _amend(path, red)
    if status != "ready":
        codex = reviewers["codex"]
        report = json.loads(codex.with_suffix(".json").read_bytes())["report"]
        report["findings"] = helpers.blocking_report()["findings"]
        if status == "needs_rework":
            report["findings"][0]["quote"] = helpers.FIXED_BYTES.decode().strip()
        helpers.configure(codex, report=report)

    def stop_before_receipt(*args):
        raise RuntimeError("interrupted before execution record")

    with monkeypatch.context() as patch:
        patch.setattr(IntegrationStore, "set_execution", stop_before_receipt)
        with pytest.raises(RuntimeError, match="interrupted before execution"):
            _local(
                *_review_arguments(workflow, integration, reviewers, "interrupted"),
                "--no-auto-rework",
                "--behavior-evidence",
                path,
                "--supersede-behavior-evidence",
                red["round_id"],
            )
    pending = show(workflow, integration)
    assert not pending["current_eligible"] and pending["acceptance"] is None
    aborted = pending["reviews"][-1]
    assert aborted["assessment"]["status"] == status
    assert aborted["verification"] == "unverified"
    assert aborted["behavior_evidence"]["passed"] is True
    assert _stage_proofs(workflow, integration) == (False, False, False)
    if retest:
        helpers.successful(
            *_test_arguments(
                workflow, integration, workflow.base / "bin" / "test-runner", "second"
            )
        )
    result = helpers.module_cli(
        *_review_arguments(workflow, integration, reviewers, "repeated"),
    )
    fresh = json.loads(result.stdout)["review"]
    assert fresh["round_id"] != aborted["round_id"]
    assert (
        fresh["behavior_evidence"] == (red if retest else aborted)["behavior_evidence"]
    )
    assert result.returncode == (1 if retest or status != "ready" else 0)
    assert aborted["unresolved_behavior_round_id"] == red["round_id"]
    assert aborted["repeat_amendment"] is True
    with IntegrationStore.open_readonly(workflow.database) as store:
        latest = store.integration_reviews(integration["integration_id"])[-1]
        assert latest.round_id == fresh["round_id"] and not latest.auto_rework
        assert not store.load_execution(aborted["round_id"])
    if retest:
        assert not fresh["current_eligible"]
        assert fresh["snapshot_id"] != aborted["snapshot_id"]
        assert _stage_proofs(workflow, integration) == (False, False, False)
        return
    assert fresh["snapshot_id"] == aborted["snapshot_id"]
    assert "repeat_amendment" not in fresh
    assert fresh["assessment"]["status"] == status
    if status != "ready":
        assert not fresh["current_eligible"]
        assert _stage_proofs(workflow, integration) == (False, False, False)
        return
    assert fresh["current_eligible"]
    receipt = helpers.successful(
        *_arguments(workflow, "accept", integration, "--review", fresh["round_id"])
    )["acceptance"]
    assert receipt["review_round_id"] == fresh["round_id"]
    assert receipt["snapshot_id"] == aborted["snapshot_id"]
    assert _stage_proofs(workflow, integration) == (True, True, True)


def test_lost_test_artifact_does_not_hide_a_conflict_on_an_accepted_round(
    workflow, tested_candidate, monkeypatch
):
    integration, tested, _ = tested_candidate
    red, green, receipt, *_ = _legacy(
        workflow, tested_candidate, monkeypatch, accept=True
    )
    manifest = Path(tested["result"]["commands"][0]["manifest_path"])
    moved = manifest.with_name("unavailable")
    manifest.rename(moved)
    try:
        current = show(workflow, integration)
        assert current["test_evidence_verification"] == "unverified"
        assert current["acceptance"] == receipt and not current["current_eligible"]
        latest = current["reviews"][-1]
        assert latest["round_id"] == green["round_id"]
        assert not latest["source_current"] and not latest["current_eligible"]
        assert latest["verification"] == "unverified"
        assert latest["unresolved_behavior_round_id"] == red["round_id"]
        assert any(red["round_id"] in error for error in latest["source_errors"])
    finally:
        moved.rename(manifest)
    reread = show(workflow, integration)
    assert reread["acceptance"] == receipt and not reread["current_eligible"]
    assert reread["reviews"][-1]["unresolved_behavior_round_id"] == red["round_id"]


def test_eligibility_needs_the_candidate_in_the_same_read(
    workflow, tested_candidate, monkeypatch, capsys
):
    from multi_agent.cli import integration_cli
    from multi_agent.web.resources import read_resource
    from multi_agent.web.workspace import Workspace

    integration, _, reviewers = tested_candidate
    identifier = integration["integration_id"]
    candidate = integration["candidate"]
    ref, sha = candidate["ref"], candidate["commit"]
    ready = helpers.successful(
        *_review_arguments(workflow, integration, reviewers, "ready"),
        "--no-auto-rework",
    )["review"]
    assert ready["current_eligible"]
    workspace = Workspace.open(workflow.repository, workflow.base)
    inspect = integration_cli.inspect_integration_candidate

    def web():
        return read_resource(workspace, "integration", identifier, {})["data"]

    def cli():
        args = parser().parse_args(
            ["integration", "show", identifier, "--database", str(workflow.database)]
        )
        assert integration_cli.main(args) == 0
        return json.loads(capsys.readouterr().out)

    def restore_after_inspection(record):
        try:
            return inspect(record)
        except ValueError:
            helpers.git(workflow.repository, "update-ref", ref, sha, "0" * len(sha))
            raise

    for read in (web, cli):
        helpers.git(workflow.repository, "update-ref", "-d", ref, sha)
        with monkeypatch.context() as local:
            local.setattr(
                integration_cli,
                "inspect_integration_candidate",
                restore_after_inspection,
            )
            mixed = read()
        assert mixed["verification"] == "unverified"
        assert mixed["test_evidence_verification"] == "verified"
        latest = mixed["reviews"][-1]
        assert latest["round_id"] == ready["round_id"]
        assert latest["verification"] == "verified" and latest["source_current"]
        assert not mixed["current_eligible"] and not latest["current_eligible"]
        restored = read()
        assert restored["verification"] == "verified" and restored["current_eligible"]
        assert restored["reviews"][-1]["current_eligible"]
