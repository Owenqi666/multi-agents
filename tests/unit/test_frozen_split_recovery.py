"""Replay the sealed FeatureBench split outputs over the offline CLI transport."""

import json
from pathlib import Path

import pytest
import test_task_workflow_cli as helpers
from jsonschema import Draft7Validator
from test_project_delegation_dependencies import _start_stage

from multi_agent.core.planning_execution import prepared_for
from multi_agent.store.project_store import ProjectStore

workflow = helpers.workflow
FIXTURE = (
    Path(__file__).parents[1] / "fixtures/benchmark/stage-split-recovery/attempts.json"
)


@pytest.mark.parametrize(
    "sequence",
    [
        pytest.param(("p1-initial", "p1-retry"), id="p1-two-empty"),
        pytest.param(("p2-single",), id="p2-valid-first-single"),
        pytest.param(("p1-initial", "p2-single"), id="empty-then-valid-single"),
    ],
)
def test_frozen_replies_through_stage_cli(workflow, sequence):
    attempts = json.loads(FIXTURE.read_bytes())["attempts"]
    (original_card,) = attempts["p2-single"]["terminal_result"]["cards"]
    (path,) = original_card["write_scope"]
    # Rebind only the Git baseline of the archived response to the disposable repo.
    # Preserve the card's test references, scope and entire task contract.
    workflow.rules["commands"]["public"] = workflow.rules["commands"]["test"]
    workflow.rules["implementation"][0]["paths"].append(path)
    repo = workflow.repository
    (repo / ".multi-agent/rules.yaml").write_text(json.dumps(workflow.rules))
    (repo / path).parent.mkdir(parents=True)
    (repo / path).write_text('"""Offline split fixture."""\n')
    helpers.git(repo, "add", ".")
    helpers.git(repo, "commit", "--quiet", "-m", "Bind the archived single-card scope")
    workflow.baseline = helpers.git(repo, "rev-parse", "HEAD")
    replies = [
        {
            "cards": [
                {**card, "baseline_commit": workflow.baseline}
                for card in attempts[key]["terminal_result"]["cards"]
            ]
        }
        for key in sequence
    ]
    first = replies[0]["cards"]
    prefix, stage, _ = _start_stage(workflow, first, expected_exit=0 if first else 1)
    run_id = stage["stage_run_id"]
    plan_id = stage["planning_run_id"]
    resume = (*prefix, "resume", run_id)
    (reason,) = attempts["p1-initial"]["host_validation_errors"]
    with ProjectStore.open_readonly(workflow.database) as store:
        initial_state = store.load_planning(plan_id)
        initial = initial_state.draft_attempts[0]
        if not first:
            assert initial_state.validation_error == reason
            assert not stage["split_verified"] and stage["leaves"] == []
        initial_feedback = (
            Path(prepared_for(initial).attempt_context.path) / "revision-feedback.json"
        )
        assert json.loads(initial_feedback.read_bytes())["host_rejections"] == []
        assert reason not in initial.request.prompt
    if len(replies) > 1:
        program = workflow.base / "bin/codex-workflow-stage-delegate"
        helpers.configure(program, split_cards=replies[1]["cards"])
        stage = helpers.successful(*resume, code=0 if replies[1]["cards"] else 1)
        assert stage["stage_run_id"] == run_id and stage["planning_run_id"] == plan_id

    if not replies[-1]["cards"]:
        assert not stage["split_verified"] and stage["leaves"] == []
        assert helpers.successful(*resume, code=1) == stage  # budget exhausted
    else:
        assert stage["split_verified"]
        (leaf,) = stage["leaves"]
        assert leaf["card_id"] == original_card["id"]
        reviewed = helpers.successful(
            *prefix,
            "leaf",
            run_id,
            leaf["card_id"],
            "--implementation",
            "claude-code",
            "claude-sonnet-5-5",
            "high",
            "--review-only",
        )
        assert reviewed["review_ready"]
        assert reviewed["planning"]["card"] == replies[-1]["cards"][0]

    entries = helpers.records(workflow.base / "stage-delegate-wire.jsonl")
    turns = [
        row["message"]["params"]
        for row in entries
        if row.get("message", {}).get("method") == "turn/start"
    ]
    assert len(turns) == len(sequence)
    assert [row["report"] for row in entries if row["kind"] == "split"] == replies
    with ProjectStore.open_readonly(workflow.database) as store:
        drafts = store.load_planning(plan_id).draft_attempts
        assert len(drafts) == len(sequence)
        for draft, turn in zip(drafts, turns, strict=True):
            assert draft.request.prompt == turn["input"][0]["text"]
            assert (
                "The cards array must contain at least one task card."
                in draft.request.prompt
            )
            schema = Draft7Validator(turn["outputSchema"])
            assert not schema.is_valid({"cards": []})
            schema.validate(attempts["p2-single"]["terminal_result"])
        if len(drafts) == 2:
            assert reason in turns[1]["input"][0]["text"]
            assert turns[1]["input"] != turns[0]["input"]
            feedback = (
                Path(prepared_for(drafts[1]).attempt_context.path)
                / "revision-feedback.json"
            )
            (rejection,) = json.loads(feedback.read_bytes())["host_rejections"]
            assert rejection["detail"] == reason
            assert (rejection["stage"], rejection["attempt"]) == ("draft", 1)
