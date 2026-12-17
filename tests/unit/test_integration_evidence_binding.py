"""Exercise the same current evidence at review, stage selection and acceptance."""

import hashlib
import json
import subprocess
import sys
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path

import pytest
import test_task_workflow_cli as helpers
from test_integration_cli import show
from test_integration_verification_cli import (
    _arguments,
    _integration,
    _review_arguments,
    _test_arguments,
)

from multi_agent.cli import integration_verification, runner
from multi_agent.cli.behavior_evidence import decode_behavior_evidence
from multi_agent.cli.integration_cli import inspect_delegated_prerequisite_integration
from multi_agent.cli.main import parser
from multi_agent.cli.project_integration import view_delegated_integration
from multi_agent.cli.project_stage import _integrated_prerequisites
from multi_agent.cli.review_inputs import load_review_input
from multi_agent.cli.workspaces import executor_lock
from multi_agent.core.task_execution import task_execution_hash, task_execution_json
from multi_agent.store.integration_store import IntegrationStore

workflow = helpers.workflow


@pytest.fixture
def tested_candidate(workflow):
    integration = _integration(workflow)
    binary = workflow.base / "bin" / "test-runner"
    binary.write_text(
        f"#!{sys.executable}\n" + (helpers.FAKES / "test_cli.py").read_text()
    )
    binary.chmod(0o755)
    tested = helpers.successful(
        *_test_arguments(workflow, integration, binary, "suite")
    )["test"]
    reviewers = {
        p: helpers.executable(workflow, p, "review") for p in ("codex", "claude")
    }
    return integration, tested, reviewers


def _stage_proofs(workflow, integration, *, locked=False, missing_manifest=None):
    iid = integration["integration_id"]
    with IntegrationStore.open_readonly(workflow.database) as store:
        record = store.load_integration(iid)
    common = Path(record.repository)
    members = tuple(
        (m.task_run_id, m.attempt, m.delivery.candidate) for m in record.members
    )
    candidate = integration["candidate"]["commit"]
    view = view_delegated_integration(
        workflow.database, common, record.target_baseline, members
    )
    assert view["tests_passed"] is (missing_manifest is None)
    missing = tuple(
        {
            "stage_id": run,
            "task_run_id": run,
            "implementation_attempt": attempt,
            "candidate": head,
        }
        for run, attempt, head in members
    )
    included = _integrated_prerequisites(
        workflow.repository, common, workflow.database, candidate, missing
    )
    try:
        with (
            executor_lock(workflow.repository) if locked else nullcontext(None)
        ) as lease:
            inspect_delegated_prerequisite_integration(
                workflow.database,
                common,
                record.target_baseline,
                members,
                iid,
                candidate,
                lease=lease,
            )
    except FileNotFoundError as error:
        assert error.filename == str(missing_manifest)
        reopened = False
    except ValueError:
        reopened = False
    else:
        reopened = True
    return view["review_satisfied"], bool(included), reopened


def test_stage_reuses_only_substantively_qualified_reviews(workflow, tested_candidate):
    integration, tested, reviewers = tested_candidate
    packet = {
        "candidate": integration["candidate"]["commit"],
        "probe_sha256": "a" * 64,
        "checks": [{"kind": "behavior", "name": "status", "passed": False}],
        "passed": False,
        "exit_code": 1,
    }
    path = workflow.base / "evidence.json"

    def review(label, *args, code):
        path.write_text(json.dumps(packet))
        return helpers.successful(
            *_review_arguments(workflow, integration, reviewers, label),
            "--no-auto-rework",
            "--behavior-evidence",
            path,
            *args,
            code=code,
        )["review"]

    failed = review("red", code=1)
    assert failed["assessment"]["status"] == "ready"
    assert _stage_proofs(workflow, integration) == (False, False, False)
    packet.update(
        passed=True,
        exit_code=0,
        checks=[
            {
                "kind": "behavior",
                "name": "status",
                "expected": True,
                "actual": True,
                "passed": True,
            },
            {
                "kind": "unverified",
                "name": "extra",
                "reason": "optional fixture missing",
            },
        ],
        amendment={
            "prior_round": failed["round_id"],
            "prior_snapshot": failed["snapshot_id"],
            "reason": "Use the original public contract.",
            "sources": [{"label": "card", "quote": "ready", "sha256": "b" * 64}],
        },
    )
    passed = review(
        "corrected", "--supersede-behavior-evidence", failed["round_id"], code=0
    )
    assert _stage_proofs(workflow, integration, locked=True) == (True, True, True)
    target = integration["target_ref"]
    candidate = integration["candidate"]["commit"]
    helpers.git(workflow.repository, "update-ref", target, candidate, workflow.baseline)
    assert _stage_proofs(workflow, integration, locked=True) == (False, False, False)
    helpers.git(workflow.repository, "update-ref", target, workflow.baseline, candidate)
    helpers.successful(
        *_arguments(workflow, "accept", integration, "--review", passed["round_id"])
    )
    assert not show(workflow, integration)["current_eligible"]
    assert _stage_proofs(workflow, integration) == (True, True, True)
    helpers.git(workflow.repository, "update-ref", target, candidate, workflow.baseline)
    assert _stage_proofs(workflow, integration) == (True, True, True)

    # Acceptance is permanent, while downstream use still needs intact sources.
    manifest = Path(tested["result"]["commands"][0]["manifest_path"])
    moved = manifest.with_name("unavailable")
    manifest.rename(moved)
    assert _stage_proofs(
        workflow, integration, locked=True, missing_manifest=manifest
    ) == (
        False,
        False,
        False,
    )
    missing = show(workflow, integration)
    assert missing["acceptance"]["snapshot_id"] == passed["snapshot_id"]
    assert "unresolved_behavior_round_id" not in missing["reviews"][-1]
    moved.rename(manifest)
    assert _stage_proofs(workflow, integration) == (True, True, True)


def test_missing_registration_is_not_a_stage_prerequisite(workflow, tested_candidate):
    integration, _, reviewers = tested_candidate
    helpers.configure(
        reviewers["codex"],
        report={"summary": "Ready", "findings": [], "criterion_assessments": []},
    )
    result = helpers.successful(
        *_review_arguments(workflow, integration, reviewers, "missing"),
        "--require-acceptance-evidence",
        "--no-auto-rework",
        code=1,
    )["review"]
    assert result["assessment"]["status"] == "ready"
    assert not result["acceptance_evidence"]["passed"]
    assert _stage_proofs(workflow, integration) == (False, False, False)


def test_same_candidate_cannot_replace_frozen_json_types(workflow, tested_candidate):
    integration, _, reviewers = tested_candidate
    iid = integration["integration_id"]
    path = workflow.base / "packet.json"
    candidate = integration["candidate"]["commit"]
    packet = {
        "candidate": candidate,
        "probe_sha256": "a" * 64,
        "passed": True,
        "exit_code": 0,
        "checks": [
            {
                "kind": "behavior",
                "name": "value",
                "expected": [True],
                "actual": [True],
                "passed": True,
            }
        ],
    }

    def submit(value, label):
        path.write_text(json.dumps(value))
        return helpers.module_cli(
            *_review_arguments(workflow, integration, reviewers, label),
            "--no-auto-rework",
            "--behavior-evidence",
            path,
        )

    assert submit(packet, "boolean").returncode == 0
    changed = deepcopy(packet)
    changed["checks"][0].update(expected=[1], actual=[1])
    refusal = submit(changed, "integer")
    assert (
        refusal.returncode == 2
        and "different frozen behavior evidence" in refusal.stderr
    )
    with IntegrationStore.open_readonly(workflow.database) as store:
        (link,) = store.integration_reviews(iid)
        assert (
            load_review_input(store, link.snapshot_id).to_dict()["behavior_evidence"]
            == packet
        )
    assert submit(dict(reversed(packet.items())), "same-packet").returncode == 0


def test_registration_rejects_typed_replacements_even_alongside_additions(
    workflow, tested_candidate
):
    integration, _, _ = tested_candidate
    iid = integration["integration_id"]
    path = workflow.base / "registration.json"
    rows = show(workflow, integration)["acceptance_criteria"]

    def submit(value, extra=False):
        cases = [{"id": "flag", "probe_sha256": "a" * 64, "expected": value}]
        if extra:
            cases.append({"id": "other", "probe_sha256": "b" * 64, "expected": "ready"})
        obligation = {
            "id": "api",
            "text": "Check the typed result",
            "scenarios": [c["id"] for c in cases],
        }
        plan = {
            "version": 1,
            "candidate": integration["candidate"]["commit"],
            "integration_id": iid,
            "scenarios": cases,
            "rows": [
                {**row, "coverage": "complete", "obligations": [obligation]}
                for row in rows
            ],
        }
        path.write_text(json.dumps(plan))
        result = helpers.module_cli(
            *_arguments(workflow, "register-acceptance", integration, "--plan", path)
        )
        with IntegrationStore.open_readonly(workflow.database) as store:
            stored = store.acceptance_plan(iid)
        if not result.returncode:
            assert json.loads(result.stdout)["plan_sha256"] == task_execution_hash(
                stored["plan"]
            )
        return result.returncode, task_execution_json(stored)

    original = submit({"flag": True, "status": "ready"})
    assert original[0] == 0 and submit({"status": "ready", "flag": True}) == original
    for extra in (False, True):
        assert submit({"flag": 1, "status": "ready"}, extra) == (2, original[1])
    assert submit({"flag": True, "status": "ready"}, True)[0] == 0


def test_dispatch_rechecks_pinned_ref_before_returning(
    workflow, tested_candidate, monkeypatch
):
    integration, _, reviewers = tested_candidate
    candidate = integration["candidate"]
    execute = runner.execute_round

    async def move_pin(*args, **kwargs):
        await execute(*args, **kwargs)
        helpers.git(
            workflow.repository,
            "update-ref",
            candidate["ref"],
            workflow.baseline,
            candidate["commit"],
        )

    monkeypatch.setattr(runner, "execute_round", move_pin)
    args = _review_arguments(workflow, integration, reviewers, "moved")
    result, code = integration_verification.run_operation(
        parser().parse_args(list(map(str, args)))
    )
    review = result["review"]
    assert review["assessment"]["status"] == "ready"
    assert not review["source_current"] and not review["current_eligible"] and code == 1
    assert review["verification"] == "unverified" and review["source_errors"]
    assert not show(workflow, integration)["current_eligible"]
    helpers.git(
        workflow.repository,
        "update-ref",
        candidate["ref"],
        candidate["commit"],
        workflow.baseline,
    )
    restored = show(workflow, integration)["reviews"][-1]
    assert (
        restored["snapshot_id"] == review["snapshot_id"]
        and restored["current_eligible"]
    )


@pytest.mark.parametrize("optional", [False, True], ids=["legacy", "unverified"])
def test_ready_review_cannot_accept_a_failed_pytest_call_in_an_old_check(
    workflow, tested_candidate, optional
):
    integration, _, reviewers = tested_candidate
    observation = {
        "public_test": "test_value.py::test_case",
        "phase_results": [{"setup": "passed", "call": "failed", "teardown": "passed"}],
        "pytest_exit": 1,
    }
    packet = {
        "candidate": integration["candidate"]["commit"],
        "probe_sha256": "d" * 64,
        "passed": True,
        "exit_code": 0,
        "checks": [
            {
                "kind": "behavior",
                "name": "old",
                "passed": True,
                "observation": observation,
            }
        ],
    }
    if optional:
        observation["phase_results"][0]["teardown"] = "failed"
        packet["checks"] = [
            {"kind": "behavior", "name": "other", "passed": True},
            {
                "kind": "unverified",
                "name": "old",
                "reason": "public node did not complete",
                "observation": observation,
            },
        ]
    path = workflow.base / "legacy.json"
    path.write_text(json.dumps(packet))
    result = helpers.module_cli(
        *_review_arguments(workflow, integration, reviewers, "legacy"),
        "--behavior-evidence",
        path,
        "--no-auto-rework",
    )
    review = json.loads(result.stdout)["review"]
    assert review["assessment"]["status"] == "ready"
    assert review["behavior_evidence"] == packet
    visible = show(workflow, integration)
    accept = helpers.module_cli(
        *_arguments(workflow, "accept", integration, "--review", review["round_id"])
    )
    assert (
        result.returncode,
        review["current_eligible"],
        visible["current_eligible"],
        accept.returncode,
    ) == (1, False, False, 2)
    assert "unverified" in accept.stderr


def test_bad_repair_is_refused_locally_but_old_rounds_can_be_corrected(
    workflow, tested_candidate, monkeypatch
):
    integration, _, reviewers = tested_candidate
    path = workflow.base / "malformed.json"
    path.write_text(
        json.dumps(
            {
                "candidate": integration["candidate"]["commit"],
                "probe_sha256": "d" * 64,
                "passed": True,
                "exit_code": 0,
                "repair_obligations": {
                    "findings": {"issue": ["target"]},
                    "controls": ["control"],
                },
                "checks": [
                    {
                        "kind": "behavior",
                        "passed": True,
                        "expected": True,
                        "actual": True,
                    },
                    {
                        "kind": "behavior",
                        "name": "control",
                        "passed": True,
                        "expected": 1,
                        "actual": 1,
                    },
                ],
            }
        )
    )
    result = helpers.module_cli(
        *_review_arguments(workflow, integration, reviewers, "invalid"),
        "--behavior-evidence",
        path,
        "--no-auto-rework",
    )
    assert result.returncode == 2
    with IntegrationStore.open_readonly(workflow.database) as store:
        assert not store.integration_reviews(integration["integration_id"])
    assert not (workflow.base / "invalid").exists()
    assert not show(workflow, integration)["current_eligible"]

    # Reproduce a previously enrolled malformed snapshot through the legacy
    # decoder. All qualification and correction paths use the current code.
    args = (
        *_review_arguments(workflow, integration, reviewers, "old"),
        "--behavior-evidence",
        path,
        "--no-auto-rework",
    )
    with monkeypatch.context() as patch:
        patch.setattr(
            integration_verification,
            "read_behavior_evidence",
            lambda file, candidate: decode_behavior_evidence(
                json.loads(file.read_bytes()), candidate
            ),
        )
        historical, code = integration_verification.run_operation(
            parser().parse_args(list(map(str, args)))
        )
    old = historical["review"]
    assert code == 1 and not old["current_eligible"]
    original = json.loads(path.read_bytes())
    assert show(workflow, integration)["reviews"][-1]["behavior_evidence"] == original
    assert (
        helpers.module_cli(
            *_arguments(workflow, "accept", integration, "--review", old["round_id"])
        ).returncode
        == 2
    )
    packet = deepcopy(original)
    packet["checks"][0]["name"] = "target"
    packet["amendment"] = {
        "prior_round": old["round_id"],
        "prior_snapshot": old["snapshot_id"],
        "reason": "Supply the missing observation name.",
        "sources": [{"label": "contract", "quote": "target", "sha256": "f" * 64}],
    }
    path.write_text(json.dumps(packet))
    amended = helpers.successful(
        *_review_arguments(workflow, integration, reviewers, "amended"),
        "--behavior-evidence",
        path,
        "--no-auto-rework",
        "--supersede-behavior-evidence",
        old["round_id"],
    )["review"]
    assert amended["current_eligible"] and amended["snapshot_id"] != old["snapshot_id"]
    with IntegrationStore.open_readonly(workflow.database) as store:
        assert (
            load_review_input(store, old["snapshot_id"]).to_dict()["behavior_evidence"]
            == original
        )


def test_registration_race_preserves_review_without_signing_stale_acceptance(
    workflow, tested_candidate, monkeypatch
):
    integration, _, reviewers = tested_candidate
    iid = integration["integration_id"]
    review = helpers.successful(
        *_review_arguments(workflow, integration, reviewers, "before-registration")
    )["review"]
    original = IntegrationStore.accept_integration

    def require_observations(store, record, receipt):
        # A second connection changes the required coverage after the outer
        # review check but before the acceptance transaction acquires its lock.
        with IntegrationStore(workflow.database) as other:
            other.register_acceptance_plan(
                iid, integration_verification._empty_plan(record, other), None
            )
        original(store, record, receipt)

    monkeypatch.setattr(IntegrationStore, "accept_integration", require_observations)
    args = _arguments(workflow, "accept", integration, "--review", review["round_id"])
    with pytest.raises(ValueError, match="current registered and verified"):
        integration_verification.run_operation(
            parser().parse_args(list(map(str, args)))
        )
    with IntegrationStore.open_readonly(workflow.database) as store:
        assert store.load_integration_acceptance(iid) is None
        (link,) = store.integration_reviews(iid)
        assert link.snapshot_id == review["snapshot_id"]
        assert link.round_id == review["round_id"]
        assert (
            load_review_input(store, link.snapshot_id).snapshot_id == link.snapshot_id
        )
    assert not show(workflow, integration)["current_eligible"]


def _registered_result(candidate, test):
    result = test["result"]["commands"][0]
    command = result["command"]
    manifest = Path(result["manifest_path"])
    stdout = hashlib.sha256((manifest.parent / "stdout.bin").read_bytes()).hexdigest()
    observation = {
        "mode": "verified_registered_receipt",
        "registered_command": command["name"],
        "argv": [command["executable"], *command["args"]],
        "exit_code": result["exit_code"],
        "workbench_stdout_sha256": stdout,
        "stdout_sha256": stdout,
        "test_evidence_hash": test["evidence_hash"],
        "manifest_sha256": result["manifest_sha256"],
    }
    return {
        "kind": "behavior",
        "candidate": candidate,
        "passed": True,
        "checks": [
            {
                "name": "command",
                "expected": 0,
                "actual": 0,
                "passed": True,
                "observation": observation,
            }
        ],
    }


def test_stale_optional_command_cannot_silently_replace_a_frozen_packet(
    workflow, tested_candidate
):
    integration, tested, reviewers = tested_candidate
    candidate = integration["candidate"]["commit"]
    path = workflow.base / "observed.json"

    def packet(test):
        return {
            **_registered_result(candidate, test),
            "probe_sha256": "e" * 64,
            "exit_code": 0,
        }

    def review(label, *flags):
        return (
            *_review_arguments(workflow, integration, reviewers, label),
            "--no-auto-rework",
            *flags,
        )

    original = packet(tested)
    path.write_text(json.dumps(original))
    flags = ("--behavior-evidence", path)
    first = helpers.successful(*review("original", *flags))["review"]
    assert first["current_eligible"]
    binary = workflow.base / "bin" / "test-runner"
    retested = helpers.successful(
        *_test_arguments(workflow, integration, binary, "again")
    )["test"]
    path.write_text(json.dumps({**original, "checks": ["unrelated"]}))
    replacement = helpers.module_cli(*review("replacement", *flags))
    assert replacement.returncode == 2 and "different frozen" in replacement.stderr
    stale = helpers.successful(*review("stale"), code=1)["review"]
    assert not stale["current_eligible"] and stale["behavior_evidence"] == original
    correction = packet(retested)
    correction["amendment"] = {
        "prior_round": stale["round_id"],
        "prior_snapshot": stale["snapshot_id"],
        "reason": "Refresh the registered output for this test attempt.",
        "sources": [{"label": "card", "quote": "build", "sha256": "a" * 64}],
    }
    path.write_text(json.dumps(correction))
    corrected = helpers.successful(
        *review("corrected", *flags, "--supersede-behavior-evidence", stale["round_id"])
    )["review"]
    assert (
        corrected["current_eligible"] and corrected["behavior_evidence"] == correction
    )
    with IntegrationStore.open_readonly(workflow.database) as store:
        prior = load_review_input(store, first["snapshot_id"])
        assert prior.to_dict()["behavior_evidence"] == original


def _register_command(workflow, tested_candidate):
    integration, _, reviewers = tested_candidate
    iid = integration["integration_id"]
    candidate = integration["candidate"]["commit"]
    criteria = show(workflow, integration)["acceptance_criteria"]
    probe = "e" * 64
    obligation = {
        "id": "build",
        "text": "The registered build command succeeds.",
        "kind": "registered_command",
        "command": "build",
        "scenarios": ["command"],
    }
    plan = {
        "version": 1,
        "integration_id": iid,
        "candidate": candidate,
        "scenarios": [{"id": "command", "probe_sha256": probe, "expected": 0}],
        "rows": [
            {**r, "coverage": "complete", "obligations": [obligation]} for r in criteria
        ],
        "required_probes": [probe],
    }
    path = workflow.base / "packet.json"
    path.write_text(json.dumps(plan))
    helpers.successful(
        *_arguments(workflow, "register-acceptance", integration, "--plan", path)
    )
    judgments = [
        {
            **{k: c[k] for k in ("task_run_id", "task_hash", "ordinal")},
            "coverage": "complete",
            "covered": "Observed the registered build exit.",
            "missing": [],
            "scenarios": ["command"],
        }
        for c in criteria
    ]
    helpers.configure(
        reviewers["codex"],
        report={"summary": "Ready", "findings": [], "criterion_assessments": judgments},
    )

    def observe(test):
        raw = _registered_result(candidate, test)
        output = workflow.base / "observation.json"
        output.write_text(json.dumps(raw))
        digest = hashlib.sha256(output.read_bytes()).hexdigest()
        packet = {
            **raw,
            "probe_sha256": probe,
            "result_sha256": digest,
            "exit_code": 0,
            "acceptance_coverage": {
                "version": 1,
                "integration_id": iid,
                "plan_sha256": task_execution_hash(plan),
                "executions": [
                    {"probe_sha256": probe, "sha256": digest, "path": str(output)}
                ],
            },
        }
        path.write_text(json.dumps(packet))
        return output

    def review(label, *flags, code=0):
        return helpers.successful(
            *_review_arguments(workflow, integration, reviewers, label),
            "--no-auto-rework",
            *flags,
            code=code,
        )["review"]

    return path, observe, review


def test_plan_change_does_not_relabel_the_latest_review(workflow, tested_candidate):
    integration, tested, _ = tested_candidate
    path, observe, review = _register_command(workflow, tested_candidate)
    plan = json.loads(path.read_bytes())
    pending = show(workflow, integration)
    assert not pending["reviews"] and not pending["current_eligible"]
    assert pending["acceptance_evidence"]["plan"] == plan
    assert not pending["acceptance_evidence"]["observations"]
    assert not pending["acceptance_evidence"]["passed"]
    assert {p["status"] for p in pending["acceptance_evidence"]["required_probes"]} == {
        "unverified"
    }
    observe(tested)
    prior = review("approved", "--behavior-evidence", path)
    assert prior["current_eligible"]
    assert prior["acceptance_evidence"]["plan"] == plan

    plan["rows"].reverse()
    path.write_text(json.dumps(plan))
    helpers.successful(
        *_arguments(workflow, "register-acceptance", integration, "--plan", path)
    )
    shown = show(workflow, integration)
    [old] = shown["reviews"]
    assert not old["source_current"] and not old["current_eligible"]
    assert old["snapshot_id"] == prior["snapshot_id"]
    assert shown["acceptance_evidence"]["plan"] == plan
    assert not shown["acceptance_evidence"]["observations"]
    assert old["acceptance_evidence"]["plan"] == prior["acceptance_evidence"]["plan"]
    assert (
        old["acceptance_evidence"]["observations"]
        == prior["acceptance_evidence"]["observations"]
    )
    assert old["behavior_evidence"] == prior["behavior_evidence"]
    assert not shown["current_eligible"]


@pytest.mark.parametrize("retest", [False, True])
def test_changed_registration_cannot_drop_a_frozen_failure(
    workflow, tested_candidate, retest
):
    integration, tested, reviewers = tested_candidate
    path, observe, review = _register_command(workflow, tested_candidate)
    plan = json.loads(path.read_bytes())
    observe(tested)
    command = json.loads(path.read_bytes())
    failed = {
        "candidate": command["candidate"],
        "probe_sha256": "b" * 64,
        "exit_code": 1,
        "passed": False,
        "checks": [
            {"name": "banner", "expected": "ready", "actual": "draft", "passed": False}
        ],
    }
    packet = {
        **failed,
        "checks": command["checks"] + failed["checks"],
        "component_evidence": [
            {k: v for k, v in command.items() if k != "acceptance_coverage"},
            failed,
        ],
        "probe_sha256": task_execution_hash(
            [command["probe_sha256"], failed["probe_sha256"]]
        ),
        "acceptance_coverage": command["acceptance_coverage"],
    }
    path.write_text(json.dumps(packet))
    flags = ("--behavior-evidence", path)
    first = review("red", *flags, code=1)
    assert first["acceptance_evidence"]["passed"] and not first["current_eligible"]

    assert len(plan["rows"]) == 2
    plan["rows"].reverse()
    path.write_text(json.dumps(plan))
    registration = helpers.successful(
        *_arguments(workflow, "register-acceptance", integration, "--plan", path)
    )
    if retest:
        binary = workflow.base / "bin" / "test-runner"
        tested = helpers.successful(
            *_test_arguments(workflow, integration, binary, "second")
        )["test"]
    observe(tested)
    fresh = json.loads(path.read_bytes())
    fresh["acceptance_coverage"]["plan_sha256"] = registration["plan_sha256"]
    path.write_text(json.dumps(fresh))
    refused = helpers.module_cli(
        *_review_arguments(workflow, integration, reviewers, "omit"), *flags
    )
    assert refused.returncode == 2 and "different frozen behavior" in refused.stderr
    assert _stage_proofs(workflow, integration) == (False, False, False)
    fresh["amendment"] = {
        "prior_round": first["round_id"],
        "prior_snapshot": first["snapshot_id"],
        "reason": "The banner belongs to another card. Use the registered build.",
        "sources": [{"label": "card", "quote": "build", "sha256": "d" * 64}],
    }
    path.write_text(json.dumps(fresh))
    correction = (*flags, "--supersede-behavior-evidence", first["round_id"])
    if retest:
        stale = helpers.module_cli(
            *_review_arguments(workflow, integration, reviewers, "stale"), *correction
        )
        assert (
            stale.returncode == 2
            and "current integration test evidence" in stale.stderr
        )
        current = review("refresh", code=1)
        assert (
            current["behavior_evidence"] == packet and not current["current_eligible"]
        )
        assert not current["acceptance_evidence"]["observations"]
    else:
        wrong = deepcopy(fresh)
        wrong["amendment"]["prior_snapshot"] = registration["plan_sha256"]
        path.write_text(json.dumps(wrong))
        stale = helpers.module_cli(
            *_review_arguments(workflow, integration, reviewers, "wrong-binding"),
            *correction,
        )
        assert stale.returncode == 2 and "identify the prior review" in stale.stderr
        path.write_text(json.dumps(fresh))
        corrected = review("corrected", *correction)
        assert corrected["snapshot_id"] != first["snapshot_id"]
        assert corrected["current_eligible"] and corrected["behavior_evidence"] == fresh
        assert corrected["acceptance_evidence"]["plan"] == plan
        assert _stage_proofs(workflow, integration) == (True, True, True)
    with IntegrationStore.open_readonly(workflow.database) as store:
        prior = load_review_input(store, first["snapshot_id"])
        assert prior.to_dict()["behavior_evidence"] == packet


@pytest.mark.parametrize("passed,amend", [(True, False), (True, True), (None, False)])
def test_first_registration_carries_an_unresolved_behavior(
    workflow, tested_candidate, passed, amend
):
    integration, tested, reviewers = tested_candidate
    packet = {
        "candidate": integration["candidate"]["commit"],
        "probe_sha256": "c" * 64,
        "exit_code": 0 if passed else 2,
        "passed": passed,
        "checks": [
            {"name": "banner", "expected": "ready", "actual": "ready", "passed": True}
            if passed
            else {"kind": "unverified", "name": "banner", "reason": "No observation"}
        ],
    }
    if passed is None:
        packet.update(
            result_sha256="d" * 64,
            declarations_sha256="e" * 64,
            observer_execution_sha256="f" * 64,
        )
    path = workflow.base / "before-registration.json"
    path.write_text(json.dumps(packet))
    initial = helpers.successful(
        *_review_arguments(workflow, integration, reviewers, "optional"),
        "--no-auto-rework",
        "--behavior-evidence",
        path,
        code=0 if passed else 1,
    )["review"]
    assert initial["behavior_evidence"] == packet
    path, observe, review = _register_command(workflow, tested_candidate)
    observe(tested)
    if amend:
        fresh = json.loads(path.read_bytes())
        fresh["amendment"] = {
            "prior_round": initial["round_id"],
            "prior_snapshot": initial["snapshot_id"],
            "reason": "The passing banner check did not observe the required build.",
            "sources": [{"label": "card", "quote": "build", "sha256": "d" * 64}],
        }
        path.write_text(json.dumps(fresh))
        corrected = review(
            "corrected",
            "--behavior-evidence",
            path,
            "--supersede-behavior-evidence",
            initial["round_id"],
        )
        assert corrected["current_eligible"] and corrected["behavior_evidence"] == fresh
    elif passed:
        assert review("registered", "--behavior-evidence", path)["current_eligible"]
    else:
        blocked = review("no-packet", code=1)
        assert blocked["behavior_evidence"] == packet
        refused = helpers.module_cli(
            *_review_arguments(workflow, integration, reviewers, "command-only"),
            "--behavior-evidence",
            path,
        )
        assert refused.returncode == 2 and "different frozen behavior" in refused.stderr
        assert not show(workflow, integration)["current_eligible"]


def test_supplement_cannot_discard_a_failed_nested_receipt(workflow, tested_candidate):
    integration, tested, reviewers = tested_candidate
    path, observe, review = _register_command(workflow, tested_candidate)
    observe(tested)
    original = json.loads(path.read_bytes())
    component = {
        key: value
        for key, value in original.items()
        if key not in ("checks", "acceptance_coverage")
    }
    component["component_evidence"] = [
        {
            "candidate": original["candidate"],
            "probe_sha256": "d" * 64,
            "passed": False,
            "exit_code": 1,
        }
    ]
    path.write_text(json.dumps({**original, "component_evidence": [component]}))
    first = review("conflict", "--behavior-evidence", path, code=1)
    assert first["acceptance_evidence"]["passed"] and not first["current_eligible"]
    attempt = helpers.module_cli(
        *_review_arguments(workflow, integration, reviewers, "carry"),
        "--no-auto-rework",
        "--supplement-acceptance",
        first["round_id"],
    )
    history = show(workflow, integration)["reviews"]
    refused = helpers.module_cli(
        *_arguments(
            workflow, "accept", integration, "--review", history[-1]["round_id"]
        )
    )
    assert refused.returncode == 2
    assert attempt.returncode == 2 and "inconsistent" in attempt.stderr
    (retained,) = history
    assert retained["snapshot_id"] == first["snapshot_id"]

    # An explicit correction can be reviewed and then supplemented normally.
    original["amendment"] = {
        "prior_round": first["round_id"],
        "prior_snapshot": first["snapshot_id"],
        "reason": "Use the registered observation without the unrelated nested receipt.",
        "sources": [{"label": "card", "quote": "build", "sha256": "b" * 64}],
    }
    path.write_text(json.dumps(original))
    corrected = review(
        "corrected",
        "--behavior-evidence",
        path,
        "--supersede-behavior-evidence",
        first["round_id"],
    )
    assert corrected["current_eligible"]
    carried = review("reviewed-again", "--supplement-acceptance", corrected["round_id"])
    assert carried["current_eligible"]
    assert (
        carried["behavior_evidence"]["prior_criterion_review"]["snapshot_id"]
        == corrected["snapshot_id"]
    )


def test_retest_requires_fresh_command_observations_and_a_new_signature(
    workflow, tested_candidate, monkeypatch
):
    integration, tested, _ = tested_candidate
    candidate = integration["candidate"]["commit"]
    path, observe, review = _register_command(workflow, tested_candidate)
    output = observe(tested)
    first = review("original", "--behavior-evidence", path)
    output.unlink()
    assert review("replay")["snapshot_id"] == first["snapshot_id"]
    binary = workflow.base / "bin" / "test-runner"
    retested = helpers.successful(
        *_test_arguments(workflow, integration, binary, "again")
    )["test"]
    assert retested["evidence_hash"] != tested["evidence_hash"]
    pending = show(workflow, integration)
    assert not pending["current_eligible"]
    original, old = pending["reviews"]
    assert original["round_id"] == first["round_id"] != old["round_id"]
    assert original["snapshot_id"] == old["snapshot_id"]
    assert not original["current_eligible"]
    assert not old["source_current"] and not old["current_eligible"]
    with IntegrationStore.open_readonly(workflow.database) as store:
        frozen = load_review_input(store, first["snapshot_id"]).to_dict()
    assert old["snapshot_id"] == first["snapshot_id"]
    assert old["acceptance_evidence"] == frozen["acceptance_evidence"]
    assert (
        old["acceptance_evidence"]["observations"]
        == first["acceptance_evidence"]["observations"]
    )
    assert not old["acceptance_evidence"].get("independently_reviewed")
    assert old["behavior_evidence"] == first["behavior_evidence"]
    assert (
        pending["acceptance_evidence"]["plan"] == first["acceptance_evidence"]["plan"]
    )
    assert not pending["acceptance_evidence"]["observations"]
    assert not pending["acceptance_evidence"]["passed"]
    stale = review("stale", code=1)
    assert not stale["current_eligible"] and not stale["acceptance_evidence"]["passed"]
    assert not stale["acceptance_evidence"]["observations"]
    history = helpers.successful(
        "integration",
        "show",
        integration["integration_id"],
        "--database",
        workflow.database,
        "--history",
    )
    archived, replay, latest = history["reviews"]
    assert [r["round_id"] for r in history["reviews"]] == [
        first["round_id"],
        old["round_id"],
        stale["round_id"],
    ]
    assert replay["acceptance_evidence"] == archived["acceptance_evidence"]
    assert archived["acceptance_evidence"] == frozen["acceptance_evidence"]
    assert archived["behavior_evidence"] == first["behavior_evidence"]
    assert not archived["current_eligible"] and not history["current_eligible"]
    assert not latest["acceptance_evidence"]["observations"]
    assert _stage_proofs(workflow, integration) == (False, False, False)
    assert (
        helpers.module_cli(
            *_arguments(workflow, "accept", integration, "--review", stale["round_id"])
        ).returncode
        == 2
    )
    observe(retested)
    fresh = review("fresh", "--behavior-evidence", path)
    assert fresh["current_eligible"] and fresh["snapshot_id"] != first["snapshot_id"]
    original = IntegrationStore.accept_integration
    pinned = integration["candidate"]["ref"]

    def check_locks():
        for ref, old, new in (
            (integration["target_ref"], workflow.baseline, candidate),
            (pinned, candidate, workflow.baseline),
        ):
            with pytest.raises(subprocess.CalledProcessError) as blocked:
                helpers.git(
                    workflow.repository, "update-ref", "--no-deref", ref, new, old
                )
            assert b".lock" in blocked.value.stderr

    def sign(store, record, receipt):
        check_locks()
        original(store, record, receipt)
        check_locks()

    monkeypatch.setattr(IntegrationStore, "accept_integration", sign)
    args = _arguments(workflow, "accept", integration, "--review", fresh["round_id"])
    response, code = integration_verification.run_operation(
        parser().parse_args(list(map(str, args)))
    )
    assert code == 0
    accepted = response["acceptance"]
    assert accepted["test_evidence_hash"] == retested["evidence_hash"]
    with IntegrationStore.open_readonly(workflow.database) as store:
        source = load_review_input(store, first["snapshot_id"])
    assert source.to_dict()["behavior_evidence"] == first["behavior_evidence"]


def test_retry_and_confirmation_reopen_sources_before_auto_rework(
    workflow, tested_candidate, monkeypatch
):
    integration, tested, reviewers = tested_candidate
    blocker = helpers.blocking_report()
    blocker["findings"][0]["quote"] = helpers.FIXED_BYTES.decode().strip()
    helpers.configure(reviewers["codex"], report=blocker)
    helpers.configure(reviewers["claude"], mode="model-error")
    incomplete = helpers.successful(
        *_review_arguments(workflow, integration, reviewers, "dual", dual=True), code=1
    )["review"]
    assert incomplete["assessment"]["status"] == "incomplete"
    execute = runner.execute_round

    def dispatch(operation, invalidate):
        async def run(*args, **kwargs):
            await execute(*args, **kwargs)
            invalidate()

        monkeypatch.setattr(runner, "execute_round", run)
        args = _arguments(
            workflow, operation, integration, "--review", incomplete["round_id"]
        )
        result, code = integration_verification.run_operation(
            parser().parse_args(list(map(str, args)))
        )
        review = result["review"]
        assert code == 1 and "rework" not in result
        assert not review["source_current"] and not review["current_eligible"]
        assert review["verification"] == "unverified" and review["source_errors"]
        return result

    helpers.configure(reviewers["claude"], mode="success")
    target = integration["target_ref"]
    candidate = integration["candidate"]["commit"]
    retry = dispatch(
        "retry-review",
        lambda: helpers.git(
            workflow.repository, "update-ref", target, candidate, workflow.baseline
        ),
    )
    assert retry["review"]["assessment"]["status"] == "needs_rework"
    helpers.git(workflow.repository, "update-ref", target, workflow.baseline, candidate)
    assert show(workflow, integration)["reviews"][-1]["source_current"]
    helpers.configure(
        reviewers["claude"],
        report={
            "summary": "Reproduced the finding",
            "confirmations": [
                {
                    "target_seat": "seat-1",
                    "finding_id": "status-blocker",
                    "decision": "agree",
                    "reason": "Confirmed the exact candidate.",
                }
            ],
        },
    )
    manifest = Path(tested["result"]["commands"][0]["manifest_path"])
    moved = manifest.with_name("moved")
    confirmed = dispatch("confirm", lambda: manifest.rename(moved))
    assert confirmed["confirmation"]["seats"][0]["attempts"][0]["status"] == "succeeded"
    moved.rename(manifest)
    restored = show(workflow, integration)
    assert restored["reviews"][-1]["verification"] == "verified"
    assert not restored["rework"]
