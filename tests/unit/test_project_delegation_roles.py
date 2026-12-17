"""Exercise stage role selection, frozen projections and implementation through the CLI."""

import json
from dataclasses import asdict, replace

import pytest
import test_task_workflow_cli as helpers
from test_project_stage import _planned_project

from multi_agent.cli.planning_evidence import inspect_projected_draft
from multi_agent.core.dispatch import ImplementationChoice
from multi_agent.core.handoff_routing import (
    TASK_HANDOFF_VERSION,
    TASK_IMPLEMENTATION_VERSION,
)
from multi_agent.core.planning import PlanningRequest
from multi_agent.core.project_roles import stage_roles
from multi_agent.store.project_store import ProjectStore

workflow = helpers.workflow
SOL = PlanningRequest("codex", "gpt-6.2-sol", "high")
OPUS = PlanningRequest("claude", "claude-opus-5-5", "high")
ASTRA = PlanningRequest("codex", "gpt-6.2-astra", "high")
FABLE = PlanningRequest("claude", "claude-fable-5-2", "high")


@pytest.mark.parametrize(
    ("topology", "splitter", "flags"),
    [
        ("three-tier", SOL, ["--sol", SOL.model, "high"]),
        ("three-tier", OPUS, ["--splitter", "claude", OPUS.model, "high"]),
        ("two-tier", FABLE, ["--topology", "two-tier"]),
        (
            "two-tier",
            ASTRA,
            ["--topology", "two-tier", "--splitter", "codex", ASTRA.model, "high"],
        ),
    ],
)
def test_each_splitter_projects_both_leaf_families(workflow, topology, splitter, flags):
    workflow.database = workflow.base / "reviews.sqlite3"
    codex_executor = SOL.model if topology == "two-tier" else "gpt-6.1-terra"
    claude_executor = OPUS.model if topology == "two-tier" else "claude-sonnet-5-5"
    reviewer = SOL if splitter.provider == "claude" else OPUS
    leaves = [
        ("T-0401", "frontend/status.js", "codex", codex_executor),
        ("T-0402", "frontend/label.js", "claude-code", claude_executor),
    ]
    definitions = []
    workflow.rules["implementation"] = []
    for card, path, provider, model in leaves:
        workflow.rules["implementation"].append(
            {
                "paths": [path],
                "provider": provider,
                "default_model": model,
                "default_effort": "high",
                "allowed_models": [model],
            }
        )
        definitions.append(
            {"id": card, "goal": f"Implement {path}", "write_scope": [path]}
        )
    (workflow.repository / ".multi-agent/rules.yaml").write_text(
        json.dumps(workflow.rules)
    )
    helpers.git(
        workflow.repository,
        "commit",
        "--quiet",
        "-am",
        "select independent leaf providers",
    )
    workflow.baseline = helpers.git(workflow.repository, "rev-parse", "HEAD")
    planned = _planned_project(workflow, planner_model=FABLE.model)
    assert planned["planner_request"] == asdict(FABLE)
    assert planned["evidence"]["exit_code"] == 0
    transport = workflow.base / "bin/codex-transport.py"
    other_codex = ASTRA.model if splitter == ASTRA else "gpt-6.1-terra"
    transport.write_text(
        transport.read_text().replace(
            'name = "model-2" if "cursor" in params else "model-1"',
            f'name = "{other_codex}" if "cursor" in params else "{SOL.model}"',
        )
    )
    workers = {
        provider: helpers.executable(
            workflow, provider, "stage-delegate", split_cards=definitions
        )
        for provider in ("codex", "claude")
    }
    prefix = ("--data-dir", workflow.base, "project", "stage")
    start = (*prefix, "start", planned["plan_id"], "write", "--mode", "delegate")
    stage = helpers.successful(
        *start,
        *flags,
        "--codex-bin",
        workers["codex"],
        "--claude-bin",
        workers["claude"],
        "--timeout",
        "20",
        "--grace",
        "0.2",
    )
    assert stage["topology"] == topology and stage["split_verified"]
    assert helpers.successful(*start) == stage
    other = FABLE if topology == "three-tier" else SOL
    refused = helpers.module_cli(
        *start, "--splitter", other.provider, other.model, other.effort
    )
    assert refused.returncode == 2
    assert (
        len(
            [
                item
                for item in helpers.records(workflow.base / "stage-delegate-wire.jsonl")
                if item["kind"] == "split"
            ]
        )
        == 1
    )

    launch = (*prefix, "leaf", stage["stage_run_id"])
    wrong_family = OPUS.model if topology == "three-tier" else "claude-sonnet-5-5"
    invalid = helpers.module_cli(
        *launch, leaves[1][0], "--implementation", "claude-code", wrong_family, "high"
    )
    assert (
        invalid.returncode == 2 and f"{topology} delegated execution" in invalid.stderr
    )
    disallowed = helpers.module_cli(
        *launch, leaves[1][0], "--implementation", "codex", codex_executor, "high"
    )
    assert disallowed.returncode == 2 and "disallowed" in disallowed.stderr
    assert ".multi-agent/rules.yaml" in disallowed.stderr
    assert leaves[1][1] in disallowed.stderr and codex_executor in disallowed.stderr
    assert helpers.successful(*prefix, "show", stage["stage_run_id"]) == stage

    for card, path, provider, model in leaves:
        chosen = {"provider": provider, "model": model, "effort": "high"}
        reviewed = helpers.successful(
            *launch, card, "--implementation", provider, model, "high", "--review-only"
        )
        assert reviewed["review_ready"]
        identifier = reviewed["planning_run_id"]
        with ProjectStore.open_readonly(workflow.database) as store:
            frozen = store.load_planning(identifier)
            assert not frozen.draft_attempts
            assert frozen.projection.split_run_id == stage["planning_run_id"]
            assert frozen.planning_input.draft_request == splitter
            assert frozen.planning_input.review_request == reviewer
            assert asdict(frozen.projection.executor) == chosen
            if splitter == FABLE and provider == "claude-code":
                altered_input = replace(frozen.planning_input, draft_request=OPUS)
                with pytest.raises(ValueError, match="frozen parent splitter"):
                    inspect_projected_draft(
                        store, identifier, replace(frozen, planning_input=altered_input)
                    )
                wrong_executor = ImplementationChoice(
                    "claude-code", wrong_family, "high"
                )
                with pytest.raises(ValueError, match="two-tier delegated execution"):
                    inspect_projected_draft(
                        store,
                        identifier,
                        replace(
                            frozen,
                            projection=replace(
                                frozen.projection, executor=wrong_executor
                            ),
                        ),
                    )
        binary_provider = "codex" if provider == "codex" else "claude"
        retry = splitter == FABLE and provider == "claude-code"
        binary = helpers.executable(
            workflow,
            binary_provider,
            "implementation",
            task_hash=reviewed["planning"]["draft_projection"]["card_hash"],
            writes={path: helpers.FIXED_BYTES.hex()},
            mode="bad-result" if retry else "success",
        )
        run = [
            "task",
            "run",
            identifier,
            "--repository",
            workflow.repository,
            "--database",
            workflow.database,
            "--directory",
            workflow.base / card,
        ]
        refused = helpers.module_cli(*run, "--implementation", provider, model, "low")
        assert refused.returncode == 2 and "frozen executor" in refused.stderr
        task = helpers.successful(
            *run, f"--{binary_provider}-bin", binary, code=1 if retry else 0
        )
        first = task["attempts"][0]["request"]
        short = (splitter, model) in ((FABLE, SOL.model), (ASTRA, OPUS.model))
        assert first["prompt_template_version"] == (
            TASK_HANDOFF_VERSION if short else TASK_IMPLEMENTATION_VERSION
        )
        selection = first["template_selection"]
        assert (
            selection["source_kind"] == "delegated"
            and selection["planner_model"] == splitter.model
        )
        assert selection["reason"] == (
            "auto_single_card_v2" if short else "auto_conservative"
        )
        if retry:
            retry_args = (*run[:-1], workflow.base / "retry", "--retry")
            refused = helpers.module_cli(
                *retry_args, "--implementation", provider, model, "low"
            )
            assert refused.returncode == 2 and "retry cannot change" in refused.stderr
            helpers.configure(binary, mode="success")
            task = helpers.successful(*retry_args)
        assert task["candidate"] and task["verification"] == "verified"
        assert [
            attempt["request"]["decision"]["choice"] for attempt in task["attempts"]
        ] == ([chosen, chosen] if retry else [chosen])


def test_delegated_roles_reject_mode_provider_family_and_identity_mismatches():
    for args in (
        {"mode": "direct", "splitter": SOL},
        {"mode": "direct", "topology": "three-tier"},
        {"mode": "delegate", "sol": SOL, "splitter": OPUS},
        {"mode": "delegate", "splitter": PlanningRequest("codex", OPUS.model, "high")},
        {"mode": "delegate", "topology": "two-tier", "sol": SOL},
        {
            "mode": "delegate",
            "splitter": OPUS,
            "reviewer": PlanningRequest("claude", OPUS.model, "low"),
        },
    ):
        with pytest.raises(ValueError):
            stage_roles(**args)
    flagship = PlanningRequest("codex", "gpt-6.3-astra", "ultra")
    assert stage_roles("direct") == stage_roles("delegate") == (flagship, flagship)


def test_reported_top_level_splitter_rejects_before_new_leaf_or_review(workflow):
    from test_web_project_flow import _get, _request
    from test_web_workspace import _serve

    workflow.database = workflow.base / "reviews.sqlite3"
    project = _planned_project(workflow, planner_model=FABLE.model)
    claude = workflow.base / "bin/claude-transport.py"
    claude.write_text(claude.read_text().replace("actual-claude", FABLE.model))
    definitions = [
        {
            "id": "T-0461",
            "goal": "Ready the status",
            "write_scope": ["frontend/status.js"],
        },
        {"id": "T-0462", "goal": "Add a label", "write_scope": ["frontend/label.js"]},
    ]
    workers = {
        p: helpers.executable(workflow, p, "stage-delegate", split_cards=definitions)
        for p in ("claude", "codex")
    }
    prefix = ("--data-dir", workflow.base, "project", "stage")
    stage = helpers.successful(
        *prefix,
        "start",
        project["plan_id"],
        "write",
        "--mode",
        "delegate",
        "--splitter",
        "claude",
        OPUS.model,
        "high",
        "--codex-bin",
        workers["codex"],
        "--claude-bin",
        workers["claude"],
        "--timeout",
        "20",
    )
    assert stage["split_verified"]
    stage_id = stage["stage_run_id"]
    wire = workflow.base / "stage-delegate-wire.jsonl"
    before = wire.read_bytes()
    for option in ([], ["--review-only"]):
        result = helpers.module_cli(
            *prefix,
            "leaf",
            stage_id,
            "T-0461",
            "--implementation",
            "claude-code",
            "claude-sonnet-5-5",
            "high",
            *option,
        )
        assert result.returncode == 2 and f"{FABLE.model} directly to" in result.stderr
    with ProjectStore.open_readonly(workflow.database) as store:
        assert not store.leaf_runs(stage_id)
        parent = store.load_planning(stage["planning_run_id"])
        assert parent.planning_input.draft_request == OPUS
        assert parent.current("draft").runtime.reported_model == FABLE.model
    with _serve(
        workflow.repository, workflow.base, {k: str(v) for k, v in workers.items()}
    ) as service:
        notice = _get(service, f"resources/stage/{stage_id}")["data"]
        assert notice["leaf_dispatch_blocked"] and notice["topology"] == "three-tier"
        status, _ = _request(
            service,
            "POST",
            "/api/jobs",
            {
                "action": "project.stage.leaf",
                "args": {
                    "stage_run_id": stage_id,
                    "card_id": "T-0461",
                    "review_only": True,
                    "implementation": {
                        "provider": "claude-code",
                        "model": "claude-sonnet-5-5",
                        "effort": "high",
                    },
                },
            },
        )
        assert status == 409 and _get(service, "jobs")["items"] == []
    assert wire.read_bytes() == before
