"""Exercise frozen delegated policy and dependencies through the public CLIs."""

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


def test_one_delegated_leaf_reaches_acceptance_through_normal_reviews(workflow):
    card_id, path = "T-0288", "frontend/status.js"
    prefix, stage, claude = _start_stage(
        workflow, [{"id": card_id, "goal": "Ready the status", "write_scope": [path]}]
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
        writes={path: helpers.FIXED_BYTES.hex()},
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
    candidate = integration["candidate"]["commit"]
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
