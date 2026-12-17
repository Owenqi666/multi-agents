"""Exercise frozen delegated policy and dependencies through the public CLIs."""

import json
import sys
from dataclasses import replace

import pytest
import test_task_workflow_cli as helpers
from test_integration_verification_cli import (
    _arguments,
    _review_arguments,
    _test_arguments,
)
from test_project_stage import _planned_project
from test_task_batch import batch_arguments
from test_task_batch import plan as standalone_plan

from multi_agent.cli.task_context import inspect_task_context
from multi_agent.cli.task_prompt import TASK_HANDOFF_VERSION
from multi_agent.cli.workspaces import executor_lock
from multi_agent.core.task_execution import task_execution_hash
from multi_agent.store.planning_store import PlanningStore
from multi_agent.store.project_store import ProjectStore

workflow = helpers.workflow


def _start_stage(workflow, definitions, *, topology="three-tier", expected_exit=0):
    workflow.database = workflow.base / "reviews.sqlite3"
    plan = _planned_project(workflow)
    transport = workflow.base / "bin" / "codex-transport.py"
    splitter_model = "gpt-6.2-astra" if topology == "two-tier" else "gpt-6.2-sol"
    transport.write_text(
        transport.read_text().replace(
            'name = "model-2" if "cursor" in params else "model-1"',
            f'name = "model-1" if "cursor" in params else "{splitter_model}"',
        )
    )
    splitter = helpers.executable(
        workflow, "codex", "stage-delegate", split_cards=definitions
    )
    card_reviewer = helpers.executable(workflow, "claude", "stage-delegate")
    prefix = ("--data-dir", workflow.base, "project", "stage")
    stage = helpers.successful(
        *prefix,
        "start",
        plan["plan_id"],
        "write",
        "--mode",
        "delegate",
        *(
            ("--topology", topology, "--splitter", "codex", splitter_model, "high")
            if topology == "two-tier"
            else ()
        ),
        "--codex-bin",
        splitter,
        "--claude-bin",
        card_reviewer,
        "--timeout",
        "20",
        "--grace",
        "0.2",
        code=expected_exit,
    )
    return prefix, stage, card_reviewer


def _deadlines(task):
    return [
        (event["policy"]["timeout"], event["policy"]["grace"])
        for attempt in task["attempts"]
        for event in attempt["events"]
        if "policy" in event
    ]


def _tested_stage(workflow, *, additional_writes=None):
    card_id, path = "T-0288", "frontend/status.js"
    writes = {path: helpers.FIXED_BYTES.hex(), **(additional_writes or {})}
    prefix, stage, claude = _start_stage(
        workflow,
        [{"id": card_id, "goal": "Ready the status", "write_scope": list(writes)}],
    )
    stage_id = stage["stage_run_id"]
    show = (*prefix, "show", stage_id)
    assert stage["split_verified"] and not stage["can_integrate"]
    (leaf,) = stage["leaves"]
    assert leaf["card_id"] == card_id and leaf["planning_run_id"] is None
    reviewed = helpers.successful(
        *prefix,
        "leaf",
        stage_id,
        card_id,
        "--implementation",
        "claude-code",
        "claude-sonnet-5-5",
        "high",
        "--review-only",
    )
    assert reviewed["review_ready"] and reviewed["task_run_id"] is None
    program = helpers.executable(
        workflow,
        "claude",
        "implementation",
        task_hash=reviewed["planning"]["draft_projection"]["card_hash"],
        writes=writes,
    )
    run = helpers.run_arguments(workflow, reviewed["planning_run_id"], program)
    batch = helpers.module_cli("task", "run-batch", *run[2:])
    assert (
        batch.returncode == 2
        and "at least two distinct planning run IDs" in batch.stderr
    )
    task = helpers.successful(*run)
    assert task["verification"] == "verified"
    assert helpers.successful(*show)["can_integrate"]
    integration = helpers.successful(*prefix, "integrate", stage_id)
    assert not helpers.successful(*show)["review_satisfied"]
    test_bin = workflow.base / "bin" / "codex-stage-test"
    test_bin.write_text(
        f"#!{sys.executable}\n" + (helpers.FAKES / "test_cli.py").read_text()
    )
    test_bin.chmod(0o755)
    test_bin.with_suffix(".json").write_text("{}")
    tested = helpers.successful(
        *_test_arguments(workflow, integration, test_bin, "stage-tests")
    )["test"]
    reviewers = {
        "codex": helpers.executable(workflow, "codex", "review"),
        "claude": claude,
    }
    return prefix, stage_id, integration, tested, test_bin, reviewers


def test_one_delegated_leaf_reaches_acceptance_through_normal_reviews(workflow):
    prefix, stage_id, integration, tested, _, reviewers = _tested_stage(workflow)
    show = (*prefix, "show", stage_id)
    candidate = integration["candidate"]["commit"]
    review = helpers.successful(
        *_review_arguments(workflow, integration, reviewers, "stage-review")
    )["review"]
    ready = helpers.successful(*show)
    assert ready["tests_passed"] and ready["review_satisfied"]
    accepted = helpers.successful(
        *_arguments(workflow, "accept", integration, "--review", review["round_id"])
    )["acceptance"]
    assert accepted["candidate"]["commit"] == tested["candidate"]["commit"] == candidate
    assert accepted["test_evidence_hash"] == tested["evidence_hash"]


@pytest.mark.parametrize(
    "late", [False, True], ids=["repeat", "pending-on-another-branch"]
)
def test_reintegrating_the_stage_still_requires_its_missing_check(workflow, late):
    prefix, stage_id, original, _, runner, reviewers = _tested_stage(workflow)
    stage = (*prefix, "show", stage_id)
    path = workflow.base / "observed.json"

    def observe(target, label, passed):
        path.write_text(
            json.dumps(
                {
                    "candidate": target["candidate"]["commit"],
                    "probe_sha256": "a" * 64,
                    "checks": [
                        {"kind": "behavior", "name": "status", "passed": passed}
                    ],
                    "passed": passed,
                    "exit_code": int(not passed),
                }
            )
        )
        return helpers.successful(
            *_review_arguments(workflow, target, reviewers, label),
            "--no-auto-rework",
            "--behavior-evidence",
            path,
            code=int(not passed),
        )["review"]

    if late:
        helpers.git(workflow.repository, "branch", "also", original["target_baseline"])
    else:
        failure = observe(original, "failed", False)
    current = helpers.successful(
        *prefix, "integrate", stage_id, *(("--target", "also") if late else ())
    )
    assert current["integration_id"] != original["integration_id"]
    assert current["members"] == original["members"]
    assert current["candidate"]["tree"] == original["candidate"]["tree"]
    helpers.successful(*_test_arguments(workflow, current, runner, "new-suite"))
    ordinary = helpers.successful(
        *_review_arguments(workflow, current, reviewers, "ordinary"),
        "--no-auto-rework",
        code=0 if late else 1,
    )["review"]
    assert ordinary["assessment"]["status"] == "ready"
    if late:
        assert ordinary["current_eligible"]
        failure = observe(original, "failed", False)

    blocked = helpers.successful(*stage)
    assert blocked["tests_passed"] and not blocked["review_satisfied"]
    review = blocked["integration"]["evidence"]["reviews"][-1]
    assert review["unresolved_behavior_integration_id"] == original["integration_id"]
    assert review["unresolved_behavior_round_id"] == failure["round_id"]
    assert not review["current_eligible"] and review.get("behavior_evidence") is None
    refused = helpers.module_cli(
        *_arguments(workflow, "accept", current, "--review", ordinary["round_id"])
    )
    assert refused.returncode == 2 and failure["round_id"] in refused.stderr
    fresh = observe(current, "remeasured", True)
    assert fresh["current_eligible"] and helpers.successful(*stage)["review_satisfied"]
    accepted = helpers.successful(
        *_arguments(workflow, "accept", current, "--review", fresh["round_id"])
    )["acceptance"]
    assert accepted["candidate"] == current["candidate"]
    assert accepted["review_round_id"] == fresh["round_id"]


@pytest.mark.parametrize("timing", ["before", "reviewed", "accepted"])
def test_repeated_stage_keeps_an_unresolved_cross_confirmation(workflow, timing):
    from test_integration_cli import show
    from test_integration_evidence_binding import _stage_proofs
    from test_integration_lineage_eligibility import _assert_blocked, _receipt

    prefix, stage_id, original, _, runner, reviewers = _tested_stage(workflow)
    reviewers["claude"] = helpers.executable(workflow, "claude", "review")
    blocker = helpers.blocking_report()
    blocker["findings"][0]["quote"] = helpers.FIXED_BYTES.decode().strip()
    helpers.configure(reviewers["codex"], report=blocker)
    review = helpers.successful(
        *_review_arguments(workflow, original, reviewers, "original", dual=True),
        "--no-auto-rework",
        code=1,
    )["review"]
    helpers.configure(reviewers["codex"], report={"summary": "Ready", "findings": []})
    repeat = helpers.successful(*prefix, "integrate", stage_id)
    assert repeat["integration_id"] != original["integration_id"]
    assert repeat["candidate"]["tree"] == original["candidate"]["tree"]
    helpers.successful(*_test_arguments(workflow, repeat, runner, "repeat-test"))
    if timing != "before":
        ready = helpers.successful(
            *_review_arguments(workflow, repeat, reviewers, "early")
        )["review"]
        pinned = _receipt(workflow, repeat)
    if timing == "accepted":
        receipt = helpers.successful(
            *_arguments(workflow, "accept", repeat, "--review", ready["round_id"])
        )["acceptance"]
        assert _stage_proofs(workflow, repeat) == (True, True, True)
    _dispute(workflow, original, reviewers, review)
    if timing == "accepted":
        assert show(workflow, repeat)["acceptance"] == receipt
        assert _stage_proofs(workflow, repeat) == (False, False, False)
        return
    if timing == "reviewed":
        _assert_blocked(workflow, repeat, pinned)
        assert not helpers.successful(*prefix, "show", stage_id)["review_satisfied"]
    fresh = helpers.module_cli(*_review_arguments(workflow, repeat, reviewers, "fresh"))
    assert fresh.returncode == 2 and review["round_id"] in fresh.stderr


@pytest.mark.parametrize("converge", [False, True])
def test_rebased_stage_repetitions_recheck_outstanding_work_at_acceptance(
    workflow, converge
):
    from test_integration_lineage_eligibility import (
        _assert_blocked,
        _observe_status,
        _receipt,
    )

    prefix, stage_id, first, _, runner, reviewers = _tested_stage(workflow)
    other = helpers.successful(*prefix, "integrate", stage_id)
    repo = workflow.repository

    def advance(base):
        marker = helpers.git(
            repo, "commit-tree", base + "^{tree}", "-p", base, "-m", "Marker"
        )
        helpers.git(repo, "update-ref", first["target_ref"], marker, base)

    def rebase(item):
        child = helpers.successful(*_arguments(workflow, "rebase", item))
        assert child["rebased_from"] == item["integration_id"]
        assert child["candidate"]["tree"] == first["candidate"]["tree"]
        return child

    def fail(item):
        review = helpers.successful(
            *_observe_status(workflow, item, reviewers, "failed", False), code=1
        )["review"]
        assert not review["current_eligible"]

    advance(first["target_baseline"])
    a = rebase(first)
    helpers.successful(*_test_arguments(workflow, a, runner, "first-test"))
    if converge:
        fail(a)
        advance(a["target_baseline"])
    b = rebase(other)
    helpers.successful(*_test_arguments(workflow, b, runner, "second-test"))
    approval = helpers.successful(
        *_review_arguments(workflow, b, reviewers, "ordinary"),
        "--no-auto-rework",
    )["review"]
    assert approval["current_eligible"]
    pinned = _receipt(workflow, b)
    if converge:
        # This path skipped A's intermediate baseline. Repeating A on B's
        # baseline brings the earlier unresolved measurement into scope.
        joined = rebase(a)
        assert joined["target_baseline"] == b["target_baseline"]
        helpers.successful(*_test_arguments(workflow, joined, runner, "joined-test"))
    else:
        assert a["target_baseline"] == b["target_baseline"]
        fail(a)
    _assert_blocked(workflow, b, pinned)
    fresh = helpers.successful(
        *_observe_status(workflow, b, reviewers, "retested", True)
    )["review"]
    assert fresh["current_eligible"] and fresh["round_id"] != approval["round_id"]


def _split_repair_paths(workflow):
    from test_integration_cli import create_args

    repo = workflow.repository
    git = helpers.git
    git(repo, "branch", "other", workflow.baseline)
    git(repo, "commit", "--allow-empty", "-qm", "Stage baseline")
    base = workflow.baseline = git(repo, "rev-parse", "HEAD")
    head = git(repo, "commit-tree", base + "^{tree}", "-p", base, "-m", "Advance")
    banner = "frontend/banner.js"
    prefix, sid, original, _, binary, reviewers = _tested_stage(
        workflow, additional_writes={banner: b'export const banner = "draft";\n'.hex()}
    )
    other = helpers.successful(
        *create_args(workflow, *original["members"])[:-1], "other"
    )
    helpers.configure(
        workflow.base / "bin/claude-workflow-implementation",
        writes={banner: b'export const banner = "READY";\n'.hex()},
    )

    def rebase(item, commit=head):
        git(repo, "update-ref", item["target_ref"], commit, item["target_baseline"])
        return helpers.successful(*_arguments(workflow, "rebase", item))

    def repair(item, name):
        helpers.successful(*_test_arguments(workflow, item, binary, name + "-test"))
        blocker = helpers.blocking_report()
        blocker["findings"][0].update(
            path=banner, quote='export const banner = "draft";'
        )
        helpers.configure(reviewers["codex"], report=blocker)
        review = helpers.successful(
            *_review_arguments(workflow, item, reviewers, name),
            "--no-auto-rework",
            code=1,
        )["review"]
        return helpers.successful(
            *_arguments(workflow, "rework", item, "--review", review["round_id"]),
            "--defer-verification",
        )["revision"]

    # At the stage baseline these had different trees. Their first exact
    # match is on the new baseline, after opposite orders of operations.
    first = rebase(repair(other, "early"), base)
    assert (
        helpers.successful(*prefix, "show", sid)["integration"]["integration_id"]
        == first["integration_id"]
    )
    assert original["candidate"]["tree"] != first["candidate"]["tree"]
    return original, first, rebase, repair, binary, reviewers


def test_repair_and_rebase_order_cannot_hide_a_repeated_stage(workflow):
    from test_integration_lineage_eligibility import _observe_status

    from multi_agent.store.integration_store import IntegrationStore
    from multi_agent.store.stage_behavior import stage_peers

    original, first, rebase, repair, binary, reviewers = _split_repair_paths(workflow)
    left = rebase(first)
    right = repair(rebase(original), "late")
    assert left["members"] == right["members"]
    assert left["candidate"]["tree"] == right["candidate"]["tree"]
    helpers.successful(*_test_arguments(workflow, left, binary, "left-test"))
    helpers.configure(reviewers["codex"], report={"summary": "Ready", "findings": []})
    prior = helpers.successful(
        *_observe_status(workflow, left, reviewers, "failure", False), code=1
    )["review"]
    fresh = helpers.successful(
        *_review_arguments(workflow, right, reviewers, "ordinary"), code=1
    )["review"]
    assert not fresh["current_eligible"]
    assert fresh["unresolved_behavior_round_id"] == prior["round_id"]
    with IntegrationStore.open_readonly(workflow.database) as store:
        for a, b in ((left, right), (right, left)):
            assert a["integration_id"] in stage_peers(store, b["integration_id"])


def _dispute(workflow, original, reviewers, review):
    helpers.configure(
        reviewers["claude"],
        report={
            "summary": "Disputed",
            "confirmations": [
                {
                    "target_seat": "seat-1",
                    "finding_id": "status-blocker",
                    "decision": "disagree",
                    "reason": "The submitted value matches the card.",
                }
            ],
        },
    )
    confirmed = helpers.successful(
        *_arguments(workflow, "confirm", original, "--review", review["round_id"]),
        code=1,
    )
    assert (
        "blocking_confirmation_unresolved"
        in confirmed["review"]["assessment"]["reasons"]
    )


def test_new_dependency_rechecks_a_match_after_acceptance(workflow):
    from pathlib import Path

    from test_integration_cli import show
    from test_integration_evidence_binding import _stage_proofs

    original, first, rebase, repair, binary, reviewers = _split_repair_paths(workflow)
    tested = helpers.successful(
        *_test_arguments(workflow, first, binary, "before-match")
    )["test"]
    helpers.configure(reviewers["codex"], report={"summary": "Ready", "findings": []})
    approved = helpers.successful(
        *_review_arguments(workflow, first, reviewers, "early-approval")
    )["review"]
    receipt = helpers.successful(
        *_arguments(workflow, "accept", first, "--review", approved["round_id"])
    )["acceptance"]
    assert _stage_proofs(workflow, first) == (True, True, True)

    def handoff():
        from test_web_workspace import _request, _serve

        with _serve(workflow.repository, workflow.base, {}) as service:
            status, result = _request(
                service, "GET", f"/api/integrations/{first['integration_id']}/delivery"
            )
        assert status == 200 and result["receipt"] == receipt
        return result["markdown"]

    def without_test_log(pending):
        from test_web_workspace import _request, _serve

        manifest = Path(tested["result"]["commands"][0]["manifest_path"])
        moved = manifest.with_name("unavailable")
        manifest.rename(moved)
        try:
            cli = show(workflow, first)
            with _serve(workflow.repository, workflow.base, {}) as service:
                status, resource = _request(
                    service,
                    "GET",
                    f"/api/resources/integration/{first['integration_id']}",
                )
            assert status == 200
            for view in (cli, resource["data"]):
                assert view["test_evidence_verification"] == "unverified"
                assert view["acceptance"] == receipt and not view["current_eligible"]
                assert view.get("unresolved_confirmation_round_id") == pending
        finally:
            moved.rename(manifest)
        assert show(workflow, first).get("unresolved_confirmation_round_id") == pending

    assert "通过的审核轮" in handoff()
    without_test_log(None)
    right = repair(rebase(original), "late")
    reviewers["claude"] = helpers.executable(workflow, "claude", "review")
    report = helpers.blocking_report()
    report["findings"][0]["quote"] = helpers.FIXED_BYTES.decode().strip()
    helpers.configure(reviewers["codex"], report=report)
    review = helpers.successful(
        *_review_arguments(workflow, right, reviewers, "later", dual=True),
        "--no-auto-rework",
        code=1,
    )["review"]
    _dispute(workflow, right, reviewers, review)
    # Same tree, but these two histories have never shared the same
    # baseline and files at the same time. The original remains usable.
    assert first["candidate"]["tree"] == right["candidate"]["tree"]
    assert _stage_proofs(workflow, first) == (True, True, True)

    left = rebase(first)
    assert left["target_baseline"] == right["target_baseline"]
    assert left["candidate"]["tree"] == right["candidate"]["tree"]
    accepted = show(workflow, first)
    assert accepted["acceptance"] == receipt
    assert _stage_proofs(workflow, first) == (False, False, False)
    child = show(workflow, right)["reviews"][-1]["confirmation_round_id"]
    assert child and accepted["unresolved_confirmation_round_id"] == child
    warning = handoff()
    assert child in warning and "交叉确认" in warning
    assert "通过的审核轮" not in warning and "后续阶段" in warning
    assert receipt["review_round_id"] in warning
    without_test_log(child)


def test_repeated_stage_rechecks_the_original_files_after_a_temporary_change(workflow):
    from test_integration_lineage_eligibility import _observe_status

    prefix, stage_id, first, _, runner, reviewers = _tested_stage(workflow)
    other = helpers.successful(*prefix, "integrate", stage_id)
    repo = workflow.repository

    def rebuild(item):
        return helpers.successful(*_arguments(workflow, "rebase", item))

    def advance():
        helpers.git(repo, "update-ref", first["target_ref"], "HEAD")

    helpers.git(repo, "commit", "--allow-empty", "-qm", "Advance the target")
    advance()
    earlier = rebuild(first)
    helpers.successful(*_test_arguments(workflow, earlier, runner, "first-test"))
    failed = helpers.successful(
        *_observe_status(workflow, earlier, reviewers, "failed", False), code=1
    )["review"]

    # The two paths meet only on a different tree.
    (repo / "note").write_text("Temporary note.\n")
    helpers.git(repo, "add", "note")
    helpers.git(repo, "commit", "-qm", "Add note")
    advance()
    left, right = rebuild(earlier), rebuild(other)
    assert left["target_baseline"] == right["target_baseline"]
    assert (
        left["candidate"]["tree"]
        == right["candidate"]["tree"]
        != earlier["candidate"]["tree"]
    )
    helpers.git(repo, "revert", "--no-edit", "HEAD")
    advance()
    restored = rebuild(right)
    assert restored["candidate"]["tree"] == earlier["candidate"]["tree"]
    helpers.successful(*_test_arguments(workflow, restored, runner, "restored-test"))
    review = helpers.successful(
        *_review_arguments(workflow, restored, reviewers, "ordinary"),
        "--no-auto-rework",
        code=1,
    )["review"]
    assert review["unresolved_behavior_integration_id"] == earlier["integration_id"]
    assert review["unresolved_behavior_round_id"] == failed["round_id"]


def test_rebasing_a_repeated_stage_keeps_explicit_probe_requirements(workflow):
    from test_integration_cli import create_args, show
    from test_integration_lineage_eligibility import (
        _assert_blocked,
        _receipt,
        _register,
    )

    from multi_agent.store.integration_store import IntegrationStore

    prefix, stage_id, source, _, runner, reviewers = _tested_stage(workflow)
    repo = workflow.repository
    helpers.git(repo, "branch", "also", source["target_baseline"])
    repeated = helpers.successful(*prefix, "integrate", stage_id, "--target", "also")
    (repo / "note").write_text("A new file on the target.\n")
    helpers.git(repo, "add", "note")
    helpers.git(repo, "commit", "-qm", "Advance the target")
    advanced = helpers.git(repo, "rev-parse", "HEAD")
    helpers.git(
        repo, "update-ref", repeated["target_ref"], advanced, source["target_baseline"]
    )
    child = helpers.successful(*_arguments(workflow, "rebase", repeated))
    assert child["candidate"]["tree"] != source["candidate"]["tree"]
    helpers.successful(*_test_arguments(workflow, child, runner, "rebuilt"))
    approval = helpers.successful(
        *_review_arguments(workflow, child, reviewers, "prior"),
        "--no-auto-rework",
    )["review"]
    assert approval["current_eligible"]
    pinned = _receipt(workflow, child)

    _register(workflow, source, {"scenarios": [], "rows": []})
    prior = show(workflow, child)["reviews"][-1]
    assert not prior["current_eligible"]
    assert any("register-acceptance" in note for note in prior["source_errors"])

    probe = "e" * 64
    _register(
        workflow, source, {"scenarios": [], "rows": [], "required_probes": [probe]}
    )
    _assert_blocked(workflow, child, pinned)
    latest = show(workflow, child)["reviews"][-1]
    assert any(probe in message for message in latest["source_errors"])

    # Same tasks on another baseline, without an explicit rebase from the stage.
    separate = helpers.successful(*create_args(workflow, *source["members"]))
    assert separate["target_baseline"] == child["target_baseline"]
    assert separate["candidate"]["tree"] == child["candidate"]["tree"]
    with IntegrationStore.open_readonly(workflow.database) as store:
        assert not store.acceptance_required(separate["integration_id"])
        assert store.inherited_acceptance_probes(repeated["integration_id"]) == [probe]
        assert store.inherited_acceptance_probes(child["integration_id"]) == [probe]


@pytest.mark.parametrize("topology", ["three-tier", "two-tier"])
def test_delegated_dependency_must_refreeze_after_upstream_rework(
    workflow, monkeypatch, topology
):
    upstream_id, downstream_id = "T-0291", "T-0292"
    status, banner = "frontend/status.js", "frontend/banner.js"
    prefix, stage, _ = _start_stage(
        workflow,
        [
            {"id": upstream_id, "goal": "Ready the status", "write_scope": [status]},
            {
                "id": downstream_id,
                "goal": "Read the status from a banner",
                "write_scope": [banner],
                "depends_on": [upstream_id],
            },
        ],
        topology=topology,
    )
    stage_id = stage["stage_run_id"]
    show = (*prefix, "show", stage_id)
    leaf = (*prefix, "leaf", stage_id)
    model = "claude-opus-5-5" if topology == "two-tier" else "claude-sonnet-5-5"
    executor = ("--implementation", "claude-code", model, "high")
    refused = helpers.module_cli(*leaf, downstream_id, *executor, "--review-only")
    assert refused.returncode == 2 and "no verified candidate" in refused.stderr
    assert helpers.successful(*show) == stage
    assert stage["leaves"][1]["unmet_dependencies"] == [upstream_id]
    assert stage["leaves"][1]["planning_run_id"] is None

    upstream = helpers.successful(*leaf, upstream_id, *executor, "--review-only")
    implementation = helpers.executable(
        workflow,
        "claude",
        "implementation",
        task_hash=upstream["planning"]["draft_projection"]["card_hash"],
        writes={status: helpers.FIRST_BYTES.hex()},
    )

    def run_args(planning_id, **options):
        args = helpers.run_arguments(workflow, planning_id, implementation, **options)
        offset = args.index("--implementation")
        del args[offset : offset + 4]
        return args

    first = helpers.successful(
        *run_args(upstream["planning_run_id"], timeout=52, grace=None)
    )
    assert _deadlines(first) == [(52, 0.2)]
    first_sha, task_id = first["candidate"], first["task_run_id"]
    old_leaf = helpers.successful(
        *leaf,
        downstream_id,
        *executor,
        "--card-review",
        "claude",
        "claude-fable-5-2",
        "high",
        "--review-only",
    )
    old_id = old_leaf["planning_run_id"]
    old_projection = old_leaf["planning"]["draft_projection"]
    assert old_leaf["review_ready"] and old_leaf["task_run_id"] is None
    assert old_leaf["planning"]["card"]["baseline_commit"] == first_sha
    assert old_projection["dependencies"] == [
        {
            "card_id": upstream_id,
            "planning_run_id": upstream["planning_run_id"],
            "task_run_id": task_id,
            "implementation_attempt": 1,
            "candidate": first_sha,
        }
    ]

    test_bin = workflow.base / "bin" / "codex-workflow-test"
    test_bin.write_text(
        f"#!{sys.executable}\n" + (helpers.FAKES / "test_cli.py").read_text()
    )
    test_bin.chmod(0o755)
    test_bin.with_suffix(".json").write_text("{}")
    tested = helpers.successful(
        *helpers.suite_arguments(workflow, task_id, 1, test_bin), code=1
    )
    reviewer = helpers.executable(
        workflow, "codex", "review", report=helpers.blocking_report()
    )
    blocking = helpers.successful(
        *helpers.review_arguments(
            workflow, task_id, 1, tested["test_attempt"], reviewer
        ),
        code=1,
    )
    assert blocking["assessment"]["status"] == "needs_rework"
    helpers.configure(implementation, writes={status: helpers.FIXED_BYTES.hex()})
    repaired = helpers.successful(
        "task",
        "rework",
        blocking["round_id"],
        "--database",
        workflow.database,
        "--directory",
        workflow.base / "rework",
    )
    repaired_sha = repaired["candidate"]
    assert repaired["implementation_attempt"] == 2 and repaired_sha != first_sha
    assert _deadlines(repaired) == [(52, 0.2), (52, 0.2)]

    stale = helpers.successful(*show)
    assert stale["leaves"][0]["candidate"] == repaired_sha
    assert stale["leaves"][1]["planning_run_id"] == old_id
    assert not stale["leaves"][1]["review_ready"] and not stale["can_integrate"]
    assert "changed after review" in stale["leaves"][1]["blocked_reason"]
    for command in (
        (*leaf, downstream_id),
        run_args(old_id, directory="stale"),
    ):
        rejected = helpers.module_cli(*command)
        assert rejected.returncode == 2 and "changed after review" in rejected.stderr
    assert helpers.successful(*show) == stale

    for override, reason in (
        (("--card-review", "claude", "claude-opus-5-5", "high"), "exact card reviewer"),
        (
            ("--implementation", "claude-code", model, "medium"),
            "exact executor",
        ),
    ):
        refused = helpers.module_cli(
            *leaf, downstream_id, "--refreeze", "--review-only", *override
        )
        assert refused.returncode == 2 and reason in refused.stderr
        assert helpers.successful(*show) == stale

    refrozen = helpers.successful(*leaf, downstream_id, "--refreeze", "--review-only")
    new_id = refrozen["planning_run_id"]
    new_projection = refrozen["planning"]["draft_projection"]
    assert refrozen["review_ready"] and new_id != old_id
    assert refrozen["task_run_id"] is None
    assert new_projection["executor"] == old_projection["executor"]
    assert (
        refrozen["planning"]["details"]["input"]["review_request"]
        == old_leaf["planning"]["details"]["input"]["review_request"]
        == {"provider": "claude", "model": "claude-fable-5-2", "effort": "high"}
    )
    assert refrozen["planning"]["card"]["baseline_commit"] == repaired_sha
    assert new_projection["dependencies"] == [
        {
            **old_projection["dependencies"][0],
            "candidate": repaired_sha,
            "implementation_attempt": 2,
        }
    ]
    assert new_projection["card_hash"] != old_projection["card_hash"]
    assert new_projection["entry_hash"] == old_projection["entry_hash"]
    assert helpers.successful(*show)["leaves"][1]["prior_planning_run_ids"] == [old_id]
    with ProjectStore.open_readonly(workflow.database) as store:
        history = store.load_planning(old_id)
        assert history.bound_task_run_id is None
        assert history.provenance().card.baseline_commit == first_sha
        assert history.provenance().card.task_hash == old_projection["card_hash"]

    helpers.configure(
        implementation,
        task_hash=new_projection["card_hash"],
        writes={banner: b'export { status } from "./status.js";\n'.hex()},
    )
    delivered = helpers.successful(
        *run_args(
            new_id,
            directory="downstream",
            timeout=None,
            grace=0.8,
        ),
        "--implementation-template",
        TASK_HANDOFF_VERSION,
    )
    prompt = next(
        event["prompt"]
        for event in delivered["attempts"][0]["events"]
        if "prompt" in event
    )
    assert repaired_sha in prompt and first_sha not in prompt
    assert _deadlines(delivered) == [(20, 0.8)]
    assert helpers.git(
        workflow.repository, "rev-parse", f"{delivered['candidate']}^"
    ) == (repaired_sha)
    assert helpers.successful(*show)["can_integrate"]

    # A JSON-equivalent rewrite of the parent's stage text is still a different
    # frozen source. Reopening a v2 context must detect it.
    original_input = PlanningStore.load_planning_input

    def altered_parent(store, planning_id):
        value = original_input(store, planning_id)
        if planning_id == new_projection["split_run_id"]:
            return replace(value, requirements=value.requirements + " ")
        return value

    monkeypatch.setattr(PlanningStore, "load_planning_input", altered_parent)
    with (
        ProjectStore.open_readonly(workflow.database) as store,
        executor_lock(workflow.repository) as lease,
        pytest.raises(ValueError, match="differs from its frozen split input"),
    ):
        inspect_task_context(store, delivered["task_run_id"], 1, lease)


def test_delegated_deadlines_for_one_click_single_retry_and_mixed_batch(workflow):
    one_click, legacy, batched, single = "T-0390", "T-0391", "T-0392", "T-0394"
    paths = {
        card: f"frontend/{card}.js" for card in (one_click, legacy, batched, single)
    }
    prefix, stage, stage_claude = _start_stage(
        workflow,
        [
            {"id": card, "goal": f"Deliver {path}", "write_scope": [path]}
            for card, path in paths.items()
        ],
    )
    leaf = (*prefix, "leaf", stage["stage_run_id"])
    executor = ("--implementation", "claude-code", "claude-sonnet-5-5", "high")
    hashes = {
        row["card_id"]: task_execution_hash(row["definition"])
        for row in stage["leaves"]
    }
    helpers.configure(
        stage_claude,
        role="implementation",
        task_hash=hashes[one_click],
        writes={paths[one_click]: helpers.FIXED_BYTES.hex()},
    )
    clicked = helpers.successful(
        *leaf,
        one_click,
        *executor,
        "--card-review",
        "codex",
        "model-1",
        "high",
        "--implementation-template",
        TASK_HANDOFF_VERSION,
    )
    assert clicked["candidate_verified"]
    task = clicked["implementation"]
    assert _deadlines(task) == [(20, 0.2)]
    assert (
        task["attempts"][0]["request"]["prompt_template_version"]
        == TASK_HANDOFF_VERSION
    )

    helpers.configure(stage_claude, role="stage-delegate")
    ready = helpers.successful(*leaf, single, *executor, "--review-only")
    implementation = helpers.executable(
        workflow,
        "claude",
        "implementation",
        task_hash=hashes[single],
        writes={paths[single]: helpers.FIXED_BYTES.hex()},
    )
    delivered = helpers.successful(
        *helpers.run_arguments(
            workflow,
            ready["planning_run_id"],
            implementation,
            directory="single",
            timeout=None,
            grace=None,
        )
    )
    assert _deadlines(delivered) == [(20, 0.2)]

    old = helpers.successful(*leaf, legacy, *executor, "--review-only")
    helpers.configure(
        implementation,
        task_hash=hashes[legacy],
        mode="bad-result",
        writes={paths[legacy]: helpers.FIXED_BYTES.hex()},
    )
    # Reproduce the pre-change 180/2 preparation on a leaf whose review used 20/0.2.
    failed = helpers.successful(
        *helpers.run_arguments(
            workflow, old["planning_run_id"], implementation, timeout=180, grace=2
        ),
        code=1,
    )
    assert _deadlines(failed) == [(180, 2)]
    helpers.configure(implementation, mode="success")
    retried = helpers.successful(
        *helpers.run_arguments(
            workflow,
            old["planning_run_id"],
            implementation,
            directory="retry",
            retry=True,
        )
    )
    assert _deadlines(retried) == [(180, 2), (180, 2)]

    projected = helpers.successful(*leaf, batched, *executor, "--review-only")
    other_path = "frontend/standalone.js"
    ordinary = standalone_plan(workflow, "T-0393", other_path)
    barrier = workflow.base / "mixed-batch-barrier"
    barrier.mkdir()
    helpers.configure(
        implementation,
        barrier=str(barrier),
        dispatches={
            hashes[batched]: {paths[batched]: helpers.FIXED_BYTES.hex()},
            task_execution_hash(ordinary["card"]): {
                other_path: helpers.FIXED_BYTES.hex()
            },
        },
    )
    args = batch_arguments(
        workflow, ordinary, projected, implementation, timeout=None, grace=None
    )
    option = args.index("--implementation")
    del args[option : option + 4]
    rejected = helpers.module_cli(*args, *executor[:-1], "medium")
    assert rejected.returncode == 2 and "frozen executor" in rejected.stderr
    run = helpers.successful(*args)
    assert [_deadlines(task) for task in run["tasks"]] == [[(180, 2)], [(20, 0.2)]]
    assert [
        task["attempts"][0]["request"]["template_selection"]["source_kind"]
        for task in run["tasks"]
    ] == ["ordinary", "delegated"]
    assert [
        task["attempts"][0]["request"]["prompt_template_version"]
        for task in run["tasks"]
    ] == [TASK_HANDOFF_VERSION, "implementation-managed-v1"]
