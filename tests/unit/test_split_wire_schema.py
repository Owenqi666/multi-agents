"""Inspect the provider wire and cold-read the sealed split from the normal CLI."""

import hashlib
import json
from copy import deepcopy
from pathlib import Path

import pytest
import test_project_stage as stages
import test_task_workflow_cli as helpers
from jsonschema import Draft7Validator, Draft202012Validator

from multi_agent.adapters.project_card_schema import codex_task_card_schema
from multi_agent.cli.planning_evidence import inspect_project_split
from multi_agent.cli.planning_prompt import planning_output_schema
from multi_agent.core.planning import planning_json
from multi_agent.core.planning_execution import prepared_for
from multi_agent.store.project_store import ProjectStore

workflow = helpers.workflow


@pytest.mark.parametrize(
    "version", ["planning-draft-v4", "planning-draft-v5", "planning-draft-v6"]
)
def test_old_split_schema_preserves_original_frozen_bytes(version):
    schema = planning_output_schema("draft", split=True, template_version=version)
    raw = (planning_json(schema) + "\n").encode()
    # Actual output-schema.json SHA from both P1 v6 split attempts.
    assert (
        hashlib.sha256(raw).hexdigest()
        == "fe4619dc3eddd02da8d3ae58a680a8a8925b6ff0d4b1d04bb8db91344984de6b"
    )


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_split_wire_schema_matches_validated_cards_and_sealed_context(
    workflow, provider
):
    project = stages._planned_project(workflow)
    if provider == "codex":
        # Register Sol in the fixture's model list for the historical default.
        stages._direct_inputs(workflow)
    definitions = [
        {"id": "T-0211", "write_scope": ["frontend/left.js"]},
        {"id": "T-0212", "write_scope": ["frontend/right.js"]},
    ]
    codex = helpers.executable(
        workflow, "codex", "stage-delegate", split_cards=definitions
    )
    claude = helpers.executable(
        workflow, "claude", "stage-delegate", split_cards=definitions
    )
    roles = (
        ("--splitter", "claude", "claude-opus-5-5", "high")
        if provider == "claude"
        else ()
    )
    result = helpers.successful(
        "--data-dir",
        workflow.base,
        "project",
        "stage",
        "start",
        project["plan_id"],
        "write",
        "--mode",
        "delegate",
        *roles,
        "--claude-bin",
        claude,
        "--codex-bin",
        codex,
        "--timeout",
        "20",
        "--grace",
        "0.2",
    )
    assert result["split_verified"]
    with ProjectStore.open_readonly(workflow.base / "reviews.sqlite3") as store:
        attempt, cards, manifest = inspect_project_split(
            store, result["planning_run_id"]
        )
    assert (
        manifest.qualified
        and manifest.sha256
        == hashlib.sha256(Path(manifest.path).read_bytes()).hexdigest()
    )
    assert len(cards) == 2
    context = Path(prepared_for(attempt).attempt_context.path)
    frozen = json.loads((context / "output-schema.json").read_bytes())
    assert frozen == planning_output_schema("draft", split=True)
    entries = helpers.records(workflow.base / "stage-delegate-wire.jsonl")
    output = {"cards": [card.to_dict() for card in cards]}
    canonical = Draft202012Validator(frozen)
    canonical.validate(output)
    canonical.validate({"cards": output["cards"][:1]})
    assert not canonical.is_valid({"cards": []})
    if provider == "claude":
        (argv,) = [row["argv"] for row in entries if row.get("argv", [])[:1] == ["-p"]]
        assert argv[1] == attempt.request.prompt
        wire = json.loads(argv[argv.index("--json-schema") + 1])
        assert "$schema" not in json.dumps(wire)
        assert wire["$defs"] == frozen["$defs"]
        validator = Draft7Validator(wire)
        for change in (
            {"id": "invalid"},
            {"write_scope": ["../outside"]},
            {"interface_contracts": [{"name": "export", "definition": 7}]},
            {"test_refs": ["test", "test"]},
            {"extra": True},
        ):
            assert not validator.is_valid(
                {"cards": [output["cards"][0], output["cards"][1] | change]}
            )
    else:
        (params,) = [
            row["message"]["params"]
            for row in entries
            if row.get("message", {}).get("method") == "turn/start"
        ]
        assert params["input"][0]["text"] == attempt.request.prompt
        expected = deepcopy(frozen)
        expected.pop("$schema")
        item = expected["properties"]["cards"]["items"]
        expected["properties"]["cards"]["items"] = codex_task_card_schema(
            {**item, "$defs": expected.pop("$defs")}
        )
        wire = params["outputSchema"]
        assert wire == expected
        validator = Draft7Validator(wire)
    validator.validate(output)
    validator.validate({"cards": output["cards"][:1]})
    assert not validator.is_valid({"cards": []})
