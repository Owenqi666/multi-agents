"""A ready review can lose authority before acceptance without losing its history."""

import hashlib
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

import pytest
import test_integration_evidence_binding as binding
import test_project_integration_evidence as project
import test_task_workflow_cli as helpers
from test_integration_cli import create_args, show
from test_integration_verification_cli import (
    _arguments,
    _review_arguments,
    _test_arguments,
)

from multi_agent.cli.integration_verification import verification_view
from multi_agent.core.integration_verification import IntegrationAcceptance
from multi_agent.store.integration_store import IntegrationStore

workflow = helpers.workflow
tested_candidate = binding.tested_candidate
stage = project.stage


def _receipt(workflow, integration):
    iid = integration["integration_id"]
    with IntegrationStore.open_readonly(workflow.database) as store:
        record = store.load_integration(iid)
        test = store.current_integration_test(iid)
        review = store.integration_reviews(iid)[-1]
        return record, IntegrationAcceptance(
            "receipt",
            iid,
            record.target_ref,
            record.target_baseline,
            record.result,
            test.number,
            test.evidence_hash,
            review.round_id,
            review.snapshot_id,
            store.integration_review_checkpoint(review.round_id),
            "now",
        )


def _assert_blocked(workflow, integration, pinned):
    record, receipt = pinned
    current = show(workflow, integration)
    stages = binding._stage_proofs(workflow, integration, locked=True)
    with IntegrationStore(workflow.database) as store:
        with pytest.raises(ValueError):
            store.accept_integration(record, receipt)
        assert store.load_integration_acceptance(record.integration_id) is None
    denied = helpers.module_cli(
        *_arguments(
            workflow, "accept", integration, "--review", receipt.review_round_id
        )
    )
    assert denied.returncode == 2
    assert (
        not current["current_eligible"]
        and not current["reviews"][-1]["current_eligible"]
    )
    assert current["reviews"][-1]["source_errors"]
    assert current["reviews"][-1]["verification"] == "unverified"
    assert current["test_evidence_verification"] == "verified"
    assert stages == (False, False, False)


def _rebase(workflow, parent):
    repo, base = workflow.repository, workflow.baseline
    advanced = helpers.git(
        repo, "commit-tree", base + "^{tree}", "-p", base, "-m", "Move target"
    )
    helpers.git(repo, "update-ref", parent["target_ref"], advanced, base)
    child = helpers.successful(*_arguments(workflow, "rebase", parent))
    assert child["candidate"]["tree"] == parent["candidate"]["tree"]
    assert child["candidate"]["commit"] != parent["candidate"]["commit"]
    test = helpers.successful(
        *_test_arguments(
            workflow, child, workflow.base / "bin" / "test-runner", "retest"
        )
    )["test"]
    return child, test


def _register(workflow, integration, plan):
    path = workflow.base / "plan.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "integration_id": integration["integration_id"],
                "candidate": integration["candidate"]["commit"],
                **plan,
            }
        )
    )
    return helpers.successful(
        *_arguments(workflow, "register-acceptance", integration, "--plan", path)
    )


def test_new_ancestor_probe_requires_registration_observation_and_review(
    workflow, tested_candidate
):
    parent, _, reviewers = tested_candidate
    child, test = _rebase(workflow, parent)
    path, observe, review = binding._register_command(
        workflow, (child, test, reviewers)
    )
    plan = json.loads(path.read_text())
    observe(test)
    first = review("initial", "--behavior-evidence", path)
    assert first["current_eligible"]
    pinned = _receipt(workflow, child)
    ref = parent["target_ref"]
    helpers.git(
        workflow.repository,
        "update-ref",
        ref,
        workflow.baseline,
        child["target_baseline"],
    )
    script = workflow.base / "check-ready.py"
    script.write_text(
        "import json, sys\n"
        f"ready = sys.stdin.buffer.read().strip() == {helpers.FIXED_BYTES.strip()!r}\n"
        "print(json.dumps(dict(candidate=sys.argv[1], passed=ready, "
        "checks=[dict(name='status', passed=ready)])))\n"
        "sys.exit(0 if ready else 1)\n"
    )
    probe = hashlib.sha256(script.read_bytes()).hexdigest()
    _register(
        workflow, parent, {"scenarios": [], "rows": [], "required_probes": [probe]}
    )
    helpers.git(
        workflow.repository,
        "update-ref",
        ref,
        child["target_baseline"],
        workflow.baseline,
    )
    _assert_blocked(workflow, child, pinned)

    # Replaying a once valid plan cannot silently acknowledge a new obligation.
    with IntegrationStore(workflow.database) as store:
        iid = child["integration_id"]
        with pytest.raises(ValueError, match=probe):
            store.register_acceptance_plan(iid, plan, store.acceptance_plan(iid))
    denied = helpers.module_cli(*_review_arguments(workflow, child, reviewers, "stale"))
    assert denied.returncode == 2 and probe in denied.stderr
    assert not (workflow.base / "stale").exists()

    plan["required_probes"].append(probe)
    registration = _register(workflow, child, plan)
    pending = review("pending", "--supplement-acceptance", first["round_id"], code=1)
    assert (
        pending["acceptance_evidence"]["required_probes"][-1]["status"] == "unverified"
    )
    assert not pending["current_eligible"]
    candidate = child["candidate"]["commit"]
    status = helpers.git(workflow.repository, "show", candidate + ":frontend/status.js")
    raw = workflow.base / "additional.json"
    raw.write_bytes(
        subprocess.check_output(
            [sys.executable, script, candidate], input=status.encode()
        )
    )
    digest = hashlib.sha256(raw.read_bytes()).hexdigest()
    path.write_text(
        json.dumps(
            {
                **json.loads(raw.read_bytes()),
                "probe_sha256": probe,
                "result_sha256": digest,
                "exit_code": 0,
                "acceptance_coverage": {
                    "version": 1,
                    "integration_id": child["integration_id"],
                    "plan_sha256": registration["plan_sha256"],
                    "executions": [
                        {"probe_sha256": probe, "sha256": digest, "path": str(raw)}
                    ],
                },
            }
        )
    )
    final = review(
        "complete",
        "--supplement-acceptance",
        pending["round_id"],
        "--behavior-evidence",
        path,
    )
    assert final["current_eligible"] and final["snapshot_id"] != first["snapshot_id"]
    assert binding._stage_proofs(workflow, child) == (True, True, True)
    record, fresh = _receipt(workflow, child)
    with IntegrationStore(workflow.database) as store:
        with pytest.raises(ValueError, match="changed before acceptance"):
            store.accept_integration(
                record,
                replace(fresh, review_checkpoint_hash=pinned[1].review_checkpoint_hash),
            )
        store.accept_integration(record, fresh)


def test_same_tree_confirmation_blocks_a_different_sha_in_the_same_lineage(
    workflow, tested_candidate
):
    parent, _, reviewers = tested_candidate
    helpers.successful(*_review_arguments(workflow, parent, reviewers, "original"))
    pinned = _receipt(workflow, parent)
    child, _ = _rebase(workflow, parent)
    blocker = helpers.blocking_report()
    blocker["findings"][0]["quote"] = helpers.FIXED_BYTES.decode().strip()
    helpers.configure(reviewers["codex"], report=blocker)
    review = helpers.successful(
        *_review_arguments(workflow, child, reviewers, "dispute", dual=True),
        "--no-auto-rework",
        code=1,
    )["review"]
    helpers.configure(
        reviewers["claude"],
        report={
            "summary": "Disputed",
            "confirmations": [
                {
                    "target_seat": "seat-1",
                    "finding_id": "status-blocker",
                    "decision": "disagree",
                    "reason": "The contract permits this value.",
                }
            ],
        },
    )
    confirmed = helpers.successful(
        *_arguments(workflow, "confirm", child, "--review", review["round_id"]),
        code=1,
    )
    assert (
        "blocking_confirmation_unresolved"
        in confirmed["review"]["assessment"]["reasons"]
    )
    helpers.git(
        workflow.repository,
        "update-ref",
        parent["target_ref"],
        workflow.baseline,
        child["target_baseline"],
    )
    _assert_blocked(workflow, parent, pinned)

    unrelated = helpers.successful(*create_args(workflow, *parent["members"]))
    assert unrelated["candidate"]["tree"] == child["candidate"]["tree"]
    with IntegrationStore.open_readonly(workflow.database) as store:
        store.require_confirmation_decisions(
            store.load_integration(unrelated["integration_id"])
        )


@pytest.mark.parametrize(
    "change", ["retest", "register", "dispute", "moved-target", "older-command"]
)
def test_finish_prior_confirmation_without_reusing_its_review(
    workflow, tested_candidate, change
):
    item, test, reviewers = tested_candidate
    if change == "older-command":
        packet = {
            **binding._registered_result(item["candidate"]["commit"], test),
            "probe_sha256": "e" * 64,
            "exit_code": 0,
        }
        path = workflow.base / "initial.json"
        path.write_text(json.dumps(packet))
        helpers.successful(
            *_review_arguments(workflow, item, reviewers, "initial"),
            "--behavior-evidence",
            path,
        )
        test = helpers.successful(
            *_test_arguments(
                workflow, item, workflow.base / "bin/test-runner", "second"
            )
        )["test"]
    blocker = helpers.blocking_report()
    blocker["findings"][0]["quote"] = helpers.FIXED_BYTES.decode().strip()
    for program in reviewers.values():
        helpers.configure(program, report=blocker)
    parent = helpers.successful(
        *_review_arguments(workflow, item, reviewers, "prior", dual=True),
        "--no-auto-rework",
        code=1,
    )["review"]
    if change == "older-command":
        assert parent["behavior_evidence"] == packet and not parent["current_eligible"]
    for provider, target in (("codex", "seat-2"), ("claude", "seat-1")):
        helpers.configure(
            reviewers[provider],
            report={
                "summary": "Independent cross-check",
                "confirmations": [
                    {
                        "target_seat": target,
                        "finding_id": "status-blocker",
                        "decision": "disagree"
                        if change == "dispute" and provider == "claude"
                        else "agree",
                        "reason": "Checked against the original card.",
                    }
                ],
            },
            mode="model-error" if provider == "claude" else "success",
        )
    child = helpers.successful(
        *_arguments(workflow, "confirm", item, "--review", parent["round_id"]),
        code=1,
    )["confirmation"]
    assert [s["attempts"][-1]["status"] for s in child["seats"]] == [
        "succeeded",
        "failed",
    ]
    helpers.configure(reviewers["claude"], mode="success")
    retry = _arguments(workflow, "retry-review", item, "--review", child["round_id"])
    seat = ("--seat", "seat-2", "--expected-attempt", "1")
    historical = (*retry, "--historical-confirmation")
    wire = workflow.base / "review-wire.jsonl"
    before = helpers.records(wire)
    assert helpers.module_cli(*historical, *seat).returncode == 2
    active = item
    if change == "moved-target":
        active, _ = _rebase(workflow, item)
    elif change == "register":
        _register(workflow, item, {"rows": [], "scenarios": [], "required_probes": []})
    else:
        retest = helpers.successful(
            *_test_arguments(
                workflow, item, workflow.base / "bin/test-runner", "retest"
            )
        )["test"]
        assert retest["attempt"] == test["attempt"] + 1
    fresh = _review_arguments(workflow, active, reviewers, "fresh")
    assert helpers.module_cli(*retry, *seat).returncode == 2
    assert "complete executed confirmation" in helpers.module_cli(*fresh).stderr
    assert helpers.module_cli(*historical, *seat[:-1], "0").returncode == 2
    assert (
        helpers.module_cli(
            *historical, "--seat", "seat-1", "--expected-attempt", 1
        ).returncode
        == 2
    )
    assert helpers.module_cli(*historical).returncode == 2
    if change == "moved-target":
        manifest = Path(test["result"]["commands"][0]["manifest_path"])
        moved = manifest.rename(manifest.with_name("moved"))
        assert helpers.module_cli(*historical, *seat).returncode == 2
        moved.rename(manifest)
    assert helpers.records(wire) == before

    result = helpers.successful(*historical, *seat, code=1)
    assert result["historical_confirmation"] is True and "rework" not in result
    assert not result["review"]["source_current"]
    assert not result["review"]["current_eligible"]
    assert result["review"]["verification"] == "unverified"
    completed = result["confirmation"]
    assert completed["round_id"] == child["round_id"]
    assert completed["snapshot_id"] == child["snapshot_id"] == parent["snapshot_id"]
    assert completed["seats"][0] == child["seats"][0]
    assert completed["seats"][1]["current_attempt"] == 2
    assert completed["seats"][1]["attempts"][-1]["status"] == "succeeded"
    [launch] = [
        e for e in helpers.records(wire)[len(before) :] if e["kind"] == "review-input"
    ]
    assert (
        launch["provider"] == "claude"
        and launch["payload"]["snapshot_id"] == parent["snapshot_id"]
    )
    assert (
        helpers.module_cli(
            *_arguments(workflow, "accept", item, "--review", parent["round_id"])
        ).returncode
        == 2
    )
    assert show(workflow, item)["acceptance"] is None

    if change == "dispute":
        assert "still requires resolution" in helpers.module_cli(*fresh).stderr
    else:
        report = {"summary": "Independently verified", "findings": []}
        if change == "register":
            report["criterion_assessments"] = []
        helpers.configure(reviewers["codex"], report=report)
        if change == "older-command":
            stale = helpers.successful(*fresh, code=1)["review"]
            assert (
                stale["behavior_evidence"] == packet and not stale["current_eligible"]
            )
            assert stale["verification"] == "unverified"
            return
        current = helpers.successful(*fresh, code=1 if change == "register" else 0)[
            "review"
        ]
        assert current["snapshot_id"] != parent["snapshot_id"]
        assert current["source_current"] and current["verification"] == "verified"
        assert current["current_eligible"] is (change in {"retest", "moved-target"})


def test_review_directory_can_be_restored_but_not_replaced(workflow, tested_candidate):
    integration, _, reviewers = tested_candidate
    helpers.successful(*_review_arguments(workflow, integration, reviewers, "original"))
    pinned = _receipt(workflow, integration)
    root = workflow.base / "original"
    archived = root.rename(workflow.base / "archived")
    _assert_blocked(workflow, integration, pinned)
    root.mkdir(mode=0o700)
    _assert_blocked(workflow, integration, pinned)
    root.rmdir()
    archived.rename(root)
    assert binding._stage_proofs(workflow, integration) == (True, True, True)
    accepted = helpers.successful(
        *_arguments(
            workflow, "accept", integration, "--review", pinned[1].review_round_id
        )
    )["acceptance"]
    root.rename(archived)
    assert show(workflow, integration)["acceptance"] == accepted
    assert binding._stage_proofs(workflow, integration) == (True, True, True)


def test_accepted_child_keeps_original_contract_if_parent_registers_later(
    workflow, tested_candidate
):
    parent, _, reviewers = tested_candidate
    child, _ = _rebase(workflow, parent)
    review = helpers.successful(
        *_review_arguments(workflow, child, reviewers, "approved")
    )["review"]
    receipt = helpers.successful(
        *_arguments(workflow, "accept", child, "--review", review["round_id"])
    )["acceptance"]
    helpers.git(
        workflow.repository,
        "update-ref",
        parent["target_ref"],
        workflow.baseline,
        child["target_baseline"],
    )
    _register(
        workflow, parent, {"scenarios": [], "rows": [], "required_probes": ["b" * 64]}
    )
    assert show(workflow, child)["acceptance"] == receipt
    assert binding._stage_proofs(workflow, child) == (True, True, True)


def test_rebase_ancestry_in_a_read_only_pre_rework_archive(tmp_path, stage):
    import sqlite3
    from contextlib import closing

    from test_web_archive import _schema

    from multi_agent.core.task_execution import task_execution_json

    _, _, members, *_ = stage
    archive = tmp_path.resolve() / "before-rework.sqlite3"
    with closing(sqlite3.connect(archive)) as db, db:
        _schema(db, 7)
        db.execute("PRAGMA foreign_keys = ON")
        for iid in ("parent", "child"):
            db.execute(
                "INSERT INTO integrations VALUES (?, 'repo', 'target', 'base', ?, ?, ?, 'sha', 'tree', NULL)",
                (
                    iid,
                    task_execution_json(members),
                    len(members),
                    f"refs/integrations/{iid}",
                ),
            )
        db.execute("INSERT INTO integration_rebases VALUES ('child', 'parent')")
    original = archive.read_bytes()
    with IntegrationStore.open_readonly(archive) as store:
        assert store.integration_ancestry("child") == ("child", "parent")
        assert store.candidate_confirmed_reviews(store.load_integration("child")) == ()
        evidence = verification_view(
            store, store.load_integration("child"), target_current=False
        )
    assert archive.read_bytes() == original
    assert evidence["rebased_from"] == "parent"
    assert evidence["rework"] is None and evidence["rework_parent_id"] is None


def test_cross_confirmation_requires_every_target_from_the_original_seat():
    from test_reports import finding, report

    from multi_agent.core.confirmation import confirmation_resolved
    from multi_agent.core.state import (
        AttemptState,
        AttemptStatus,
        RoundState,
        SeatConfig,
        SeatState,
    )

    def seat(key, result):
        return SeatState(
            SeatConfig(key, "codex", "one", "high"),
            (AttemptState(1, AttemptStatus.SUCCEEDED, result=result),),
        )

    reports = {
        "one": report(
            finding(id="first"), finding(id="second"), finding(severity="P2")
        ),
        "two": report(),
    }
    review = RoundState(
        "snapshot", "review", tuple(seat(k, v) for k, v in reports.items())
    )
    first = {
        "target_seat": "one",
        "finding_id": "first",
        "decision": "agree",
        "reason": "Reproduced.",
    }
    second = {**first, "finding_id": "second"}

    def resolved(*answers, key="two", snapshot="snapshot"):
        current = seat(key, {"summary": "Cross-check", "confirmations": answers})
        child = RoundState(snapshot, "confirmation", (current,))
        return confirmation_resolved(review, child, reports)

    assert resolved(second, first)
    assert not resolved(first)
    assert not resolved(first, {**second, "decision": "uncertain"})
    assert not resolved(first, second, key="one")
    assert not resolved(first, second, snapshot="prior")
    with pytest.raises(ValueError, match="repeated"):
        resolved(first, first)


def _observe_status(
    workflow,
    integration,
    reviewers,
    label,
    passed,
    *,
    check="status",
    value=1,
    amendment=None,
    probe="a",
):
    evidence = workflow.base / (label + ".json")
    packet = {
        "candidate": integration["candidate"]["commit"],
        "probe_sha256": probe * 64,
        "exit_code": 0 if passed else 1,
        "passed": passed,
        "checks": [{"name": check, "input": value, "passed": passed}],
    }
    args = []
    if amendment:
        packet["amendment"] = {
            "prior_round": amendment["round_id"],
            "prior_snapshot": amendment["snapshot_id"],
            "reason": "The old expectation did not match the card",
            "sources": [
                {
                    "label": "card",
                    "quote": "ready",
                    "sha256": hashlib.sha256(b"ready").hexdigest(),
                }
            ],
        }
        args = ["--supersede-behavior-evidence", amendment["round_id"]]
    evidence.write_text(json.dumps(packet))
    return (
        *_review_arguments(workflow, integration, reviewers, label),
        "--no-auto-rework",
        "--behavior-evidence",
        evidence,
        *args,
    )


@pytest.mark.parametrize(
    "scenario", ["omitted", "different-probe", "different-check", "different-input"]
)
def test_same_tree_rebase_does_not_erase_a_failed_observation(
    workflow, tested_candidate, scenario
):
    parent, _, reviewers = tested_candidate
    prior = helpers.successful(
        *_observe_status(workflow, parent, reviewers, "failure", False), code=1
    )["review"]
    child, _ = _rebase(workflow, parent)
    if scenario == "omitted":
        args = (
            *_review_arguments(workflow, child, reviewers, "ordinary"),
            "--no-auto-rework",
        )
    else:
        args = _observe_status(
            workflow,
            child,
            reviewers,
            "unrelated",
            True,
            check="another" if scenario == "different-check" else "status",
            value=2 if scenario == "different-input" else 1,
            probe="b" if scenario == "different-probe" else "a",
        )
    review = helpers.successful(*args, code=1)["review"]
    assert review["assessment"]["status"] == "ready"
    assert review["unresolved_behavior_round_id"] == prior["round_id"]
    assert review["unresolved_behavior_integration_id"] == parent["integration_id"]
    assert review["snapshot_id"] != prior["snapshot_id"]
    assert review.get("behavior_evidence") != prior["behavior_evidence"]
    _assert_blocked(workflow, child, _receipt(workflow, child))
    if scenario == "different-probe":
        # Correct the local packet, retaining the obligation from the parent.
        fresh = helpers.successful(
            *_observe_status(
                workflow, child, reviewers, "resolved", True, amendment=review
            )
        )["review"]
        assert fresh["current_eligible"]


@pytest.mark.parametrize("correction", [False, True])
def test_same_tree_child_can_remeasure_or_correct_a_repeated_failure(
    workflow, tested_candidate, correction
):
    parent, _, reviewers = tested_candidate
    original = helpers.successful(
        *_observe_status(workflow, parent, reviewers, "mistaken", False), code=1
    )["review"]
    child, _ = _rebase(workflow, parent)
    current = None
    if correction:
        current = helpers.successful(
            *_observe_status(workflow, child, reviewers, "repeated", False), code=1
        )["review"]
        assert not current["current_eligible"]
    result = helpers.successful(
        *_observe_status(
            workflow,
            child,
            reviewers,
            "fresh",
            True,
            amendment=current,
            probe="b" if correction else "a",
        )
    )["review"]
    assert (
        result["current_eligible"] and result["snapshot_id"] != original["snapshot_id"]
    )
    assert result["behavior_evidence"]["candidate"] == child["candidate"]["commit"]
    record, accepted = _receipt(workflow, child)
    with IntegrationStore(workflow.database) as store:
        store.accept_integration(record, accepted)
        assert store.load_integration_acceptance(parent["integration_id"]) is None
        old = store.unresolved_behavior(parent["integration_id"], original["round_id"])
        assert old.packet == original["behavior_evidence"]


def test_same_tree_repeated_registration_uses_probe_identity_not_result_hash(
    workflow, tested_candidate
):
    parent, test, reviewers = tested_candidate

    def measure(integration, attempt, label, ready):
        path, observe, review = binding._register_command(
            workflow, (integration, attempt, reviewers)
        )
        output = observe(attempt)
        packet = json.loads(path.read_bytes())
        raw = json.loads(output.read_bytes())
        raw["checks"].append(
            {"name": "ready", "expected": True, "actual": ready, "passed": ready}
        )
        raw["passed"] = ready
        output.write_text(json.dumps(raw))
        digest = hashlib.sha256(output.read_bytes()).hexdigest()
        packet.update(**raw, result_sha256=digest, exit_code=int(not ready))
        packet["acceptance_coverage"]["executions"][0]["sha256"] = digest
        path.write_text(json.dumps(packet))
        first = review(label, "--behavior-evidence", path, code=int(not ready))
        combined = review(
            label + "-combined",
            "--supplement-acceptance",
            first["round_id"],
            code=int(not ready),
        )
        assert first["current_eligible"] is combined["current_eligible"] is ready
        return combined

    failed = measure(parent, test, "original", False)
    child, retest = _rebase(workflow, parent)
    passed = measure(child, retest, "new", True)
    assert (
        passed["behavior_evidence"]["probe_sha256"]
        != failed["behavior_evidence"]["probe_sha256"]
    )
    receipt = helpers.successful(
        *_arguments(workflow, "accept", child, "--review", passed["round_id"])
    )["acceptance"]
    assert receipt["review_round_id"] == passed["round_id"]


@pytest.mark.parametrize("measured", [False, True])
def test_same_tree_rebase_does_not_drop_a_required_probe_unmeasured_row(
    workflow, tested_candidate, measured
):
    parent, test, reviewers = tested_candidate

    def observe(integration, attempt, label, row, code):
        path, run, review = binding._register_command(
            workflow, (integration, attempt, reviewers)
        )
        output = run(attempt)
        packet = json.loads(path.read_bytes())
        raw = json.loads(output.read_bytes())
        if row:
            raw["checks"].append({"name": "status", **row})
        output.write_text(json.dumps(raw))
        digest = hashlib.sha256(output.read_bytes()).hexdigest()
        packet.update(**raw, result_sha256=digest)
        packet["acceptance_coverage"]["executions"][0]["sha256"] = digest
        path.write_text(json.dumps(packet))
        return review(label, "--behavior-evidence", path, code=code)

    gap = {"kind": "unverified", "reason": "fixture not ready"}
    prior = observe(parent, test, "missing", gap, 1)
    assert prior["behavior_evidence"]["passed"] is True
    assert prior["acceptance_evidence"]["required_probes"][0]["status"] == "unverified"
    child, retest = _rebase(workflow, parent)
    actual = {
        "kind": "behavior",
        "expected": "ready",
        "actual": "ready",
        "passed": True,
    }
    current = observe(
        child, retest, "repeat", actual if measured else None, int(not measured)
    )
    assert current["acceptance_evidence"]["passed"]
    assert current["current_eligible"] is measured
    if not measured:
        assert current["unresolved_behavior_round_id"] == prior["round_id"]
        _assert_blocked(workflow, child, _receipt(workflow, child))


def _mixed_receipt(path, observe, test, extra, **metadata):
    output = observe(test)
    original = json.loads(path.read_bytes())
    result = json.loads(output.read_bytes())
    result["checks"].extend(extra)
    output.write_text(json.dumps(result))
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    original.update(**result, result_sha256=digest, **metadata)
    original["acceptance_coverage"]["executions"][0]["sha256"] = digest
    path.write_text(json.dumps(original))
    return original


def test_same_tree_retest_can_correct_an_explicit_gap_without_reusing_the_old_command(
    workflow, tested_candidate
):
    parent, test, reviewers = tested_candidate
    gap = {"name": "status", "kind": "unverified", "reason": "no fixture"}
    path, observe, review = binding._register_command(workflow, tested_candidate)
    _mixed_receipt(path, observe, test, [gap])
    prior = review("missing", "--behavior-evidence", path, code=1)
    assert not prior["current_eligible"]

    child, test = _rebase(workflow, parent)
    path, observe, review = binding._register_command(
        workflow, (child, test, reviewers)
    )
    old_packet = _mixed_receipt(path, observe, test, [gap])
    initial = review("reproduced", "--behavior-evidence", path, code=1)
    assert not initial["current_eligible"]
    again = helpers.successful(
        *_test_arguments(
            workflow, child, workflow.base / "bin" / "test-runner", "again"
        )
    )["test"]
    assert test["evidence_hash"] != again["evidence_hash"]
    restored = review("repeat", code=1)
    current = show(workflow, child)["reviews"][-1]
    assert restored["source_current"] and current["source_current"]
    assert restored["test_attempt"] == again["attempt"]
    assert restored["behavior_evidence"] == old_packet
    assert not restored["acceptance_evidence"]["observations"]
    assert restored["snapshot_id"] != initial["snapshot_id"]
    _assert_blocked(workflow, child, _receipt(workflow, child))

    _mixed_receipt(
        path,
        observe,
        again,
        [
            {
                "name": "status",
                "kind": "behavior",
                "actual": "ready",
                "expected": "ready",
                "passed": True,
            }
        ],
        amendment={
            "prior_round": restored["round_id"],
            "prior_snapshot": restored["snapshot_id"],
            "reason": "Measure the original display requirement with the fixture now available.",
            "sources": [
                {
                    "label": "card",
                    "quote": "ready",
                    "sha256": hashlib.sha256(b"ready").hexdigest(),
                }
            ],
        },
    )
    result = review(
        "corrected",
        "--behavior-evidence",
        path,
        "--supersede-behavior-evidence",
        restored["round_id"],
    )
    assert result["current_eligible"] and result["test_attempt"] == again["attempt"]
    assert binding._stage_proofs(workflow, child, locked=True) == (True, True, True)
    accepted = helpers.successful(
        *_arguments(workflow, "accept", child, "--review", result["round_id"])
    )["acceptance"]
    assert accepted["test_evidence_hash"] == again["evidence_hash"]
    assert accepted["snapshot_id"] == result["snapshot_id"]


@pytest.mark.parametrize(
    ("registered", "listed"), [(False, True), (True, True), (True, False)]
)
def test_same_tree_unmeasured_scenario_is_mandatory_only_if_registered(
    workflow, tested_candidate, registered, listed
):
    from multi_agent.core.task_execution import task_execution_hash

    parent, test, reviewers = tested_candidate
    path, observe, review = binding._register_command(workflow, tested_candidate)
    # The second probe is optional unless explicitly named in the plan.
    plan = json.loads(path.read_bytes())
    if registered:
        plan["scenarios"].append(
            {"id": "status", "expected": "ready", "probe_sha256": "c" * 64}
        )
        for row in plan["rows"]:
            row["obligations"].append(
                {"id": "display", "text": "Status is ready.", "scenarios": ["status"]}
            )
        _register(workflow, parent, plan)
    gap = {"name": "status", "kind": "unverified", "reason": "no display fixture"}
    public = {
        "name": "extra",
        "kind": "behavior",
        "actual": 1,
        "expected": 1,
        "passed": True,
    }
    data = json.loads(observe(test).read_bytes())
    step = json.loads(path.read_bytes())
    extras = [public, gap] if listed else [public]
    observation = {
        "candidate": data["candidate"],
        "checks": extras,
        "passed": True,
    }
    output = workflow.base / "public.json"
    output.write_text(json.dumps(observation))
    digest = hashlib.sha256(output.read_bytes()).hexdigest()
    part = {
        **observation,
        "result_sha256": digest,
        "exit_code": 0,
        "probe_sha256": "c" * 64,
    }
    scope = step.pop("acceptance_coverage")
    scope["plan_sha256"] = task_execution_hash(plan)
    if registered:
        scope["executions"].append(
            {"probe_sha256": "c" * 64, "sha256": digest, "path": str(output)}
        )
    packet = {
        **step,
        "component_evidence": [step, part],
        "checks": data["checks"] + extras,
        "acceptance_coverage": scope,
        "probe_sha256": task_execution_hash(
            [step["probe_sha256"], part["probe_sha256"]]
        ),
    }
    path.write_text(json.dumps(packet))
    initial = review("prior", "--behavior-evidence", path, code=int(registered))
    assert initial["behavior_evidence"]["passed"]
    assert initial["acceptance_evidence"]["passed"] is not registered
    child, again = _rebase(workflow, parent)
    path, observe, review = binding._register_command(
        workflow, (child, again, reviewers)
    )
    observe(again)
    current = review("limited", "--behavior-evidence", path, code=int(registered))
    assert current["current_eligible"] is not registered
    if registered:
        assert current["unresolved_behavior_round_id"] == initial["round_id"]
        _assert_blocked(workflow, child, _receipt(workflow, child))


@pytest.mark.parametrize("parent_reviewed", [False, True])
def test_same_tree_must_cover_new_scenarios_registered_before_next_review(
    workflow, tested_candidate, parent_reviewed
):
    parent, test, reviewers = tested_candidate
    path, observe, review = binding._register_command(workflow, tested_candidate)
    plan = json.loads(path.read_bytes())
    if parent_reviewed:
        observe(test)
        assert review("initial", "--behavior-evidence", path)["current_eligible"]
    plan["scenarios"].append(
        {"id": "status", "expected": "ready", "probe_sha256": "c" * 64}
    )
    for row in plan["rows"]:
        row["obligations"].append(
            {"id": "display", "text": "Status is ready.", "scenarios": ["status"]}
        )
    _register(workflow, parent, plan)
    assert not show(workflow, parent)["current_eligible"]
    child, again = _rebase(workflow, parent)
    path, observe, review = binding._register_command(
        workflow, (child, again, reviewers)
    )
    observe(again)
    limited = review("limited", "--behavior-evidence", path, code=1)
    assert limited["acceptance_evidence"]["passed"]
    assert not limited["current_eligible"]
    assert any(
        parent["integration_id"] in message and "status" in message
        for message in limited["source_errors"]
    )
    _assert_blocked(workflow, child, _receipt(workflow, child))
