"""Replay public, path-normalized implementation and rework inputs without a CLI."""

import gzip
import hashlib
import json
from pathlib import Path

import pytest

from multi_agent.cli.review_inputs import decode_review_input
from multi_agent.cli.task_prompt import task_prompt
from multi_agent.core.planning import ProjectedPlanningProvenance
from multi_agent.core.review_input import ExecutedReviewInput
from multi_agent.core.task_events import TaskReworkStarted
from multi_agent.core.task_execution import task_execution_hash
from multi_agent.store.planning_codec import decode_planning_provenance
from multi_agent.store.task_codec import decode_task_envelope, decode_task_input

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "handoffs"
MANIFEST = json.loads((FIXTURES / "manifest.json").read_bytes())
CASES = [("T67", "income", 1), ("T67", "expense", 1), ("T57", None, 1)]
HANDOFF = "implementation-handoff-v2"


def _frozen(case, leaf, attempt):
    record = MANIFEST[case]
    fixture = record["fixture"]
    data = gzip.decompress((FIXTURES / fixture["file"]).read_bytes())
    assert hashlib.sha256(data).hexdigest() == fixture["json_sha256"]
    task = json.loads(data)
    if leaf is not None:
        task = task[leaf]
        record = record["leaves"][leaf]
    item = task["attempts"][attempt - 1]
    original = decode_task_input(json.dumps(task["task_input"]))
    provenance = decode_planning_provenance(json.dumps(task["provenance"]))
    started = decode_task_envelope(json.dumps(item["started"])).event
    prepared = decode_task_envelope(json.dumps(item["prepared"])).event
    prompt_receipt = record["prompts"][attempt - 1]
    assert provenance.plan_hash == record["plan_hash"]
    assert provenance.card == original.card
    assert provenance.planning_input.requirements == original.requirements
    assert original.card.task_hash == prompt_receipt["task_hash"]
    assert started.prompt_template_version == prompt_receipt["template"]
    kwargs = {
        "provenance": provenance,
        "decision": started.decision,
        "dispatch_policy": prepared.dispatch_policy,
        "initial_workspace_digest": prepared.initial_workspace_digest,
        "workspace": prepared.workspace,
    }
    if isinstance(started, TaskReworkStarted):
        review = decode_review_input(
            item["review_input"], expected_id=started.source.review_snapshot_id
        )
        assert isinstance(review, ExecutedReviewInput)
        kwargs.update(rework_source=started.source, rework_input=review)
    return original, kwargs, prepared.prompt, prompt_receipt


@pytest.mark.parametrize(("case", "leaf", "attempt"), [*CASES, ("T57", None, 2)])
def test_legacy_prompt_matches_published_utf8_bytes(case, leaf, attempt):
    original, kwargs, archived, receipt = _frozen(case, leaf, attempt)
    rebuilt = task_prompt(original, template_version=receipt["template"], **kwargs)
    raw = rebuilt.encode("utf-8")
    assert raw == archived.encode("utf-8")
    assert len(raw) == receipt["bytes"]
    assert hashlib.sha256(raw).hexdigest() == receipt["sha256"]


@pytest.mark.parametrize(("case", "leaf", "attempt"), CASES)
def test_short_handoff_matches_reviewed_offline_example(case, leaf, attempt):
    original, kwargs, _, _ = _frozen(case, leaf, attempt)
    record = MANIFEST[case] if leaf is None else MANIFEST[case]["leaves"][leaf]
    receipt = record["short_handoff"]
    assert receipt["template"] == HANDOFF
    raw = task_prompt(original, template_version=HANDOFF, **kwargs).encode("utf-8")
    assert raw == (FIXTURES / receipt["file"]).read_bytes()
    assert len(raw) == receipt["bytes"]
    assert hashlib.sha256(raw).hexdigest() == receipt["sha256"]


@pytest.mark.parametrize("leaf", ["income", "expense"])
def test_revised_t67_leaf_and_integration_responsibilities(leaf):
    original, kwargs, _, _ = _frozen("T67", leaf, 1)
    assert isinstance(kwargs["provenance"], ProjectedPlanningProvenance)
    wrapper = json.loads(original.requirements.split("\n", 1)[1])
    stage_text = wrapper["project_stage"].encode("utf-8")
    stage = json.loads(stage_text)
    baseline = MANIFEST["T67"]
    assert len(stage_text) == baseline["project_stage"]["bytes"] == 8229
    assert hashlib.sha256(stage_text).hexdigest() == baseline["project_stage"]["sha256"]
    assert stage["original_goal"] == stage["confirmed_goal"]
    assert stage["verified_prerequisites"] == [baseline["upstream"]]
    assert original.card.write_scope == (f"app/{leaf}.pl",)
    assert not original.card.depends_on
    assert all("delegated" not in item for item in original.card.acceptance_criteria)
    prompt = task_prompt(original, template_version=HANDOFF, **kwargs)
    assert prompt.count(stage["original_goal"]) == 1
    obligations = prompt.split("## This card's obligations", 1)[1].split("\n## ", 1)[0]
    sibling = "expense" if leaf == "income" else "income"
    assert f"app/{sibling}.pl" not in obligations
    assert "perl checks/ledger.pl delegated" not in obligations
    assert f"perl checks/ledger.pl {leaf}" in obligations
    assert all(item in obligations for item in original.card.deliverables)
    assert all(item in obligations for item in original.card.acceptance_criteria)
    assert all(
        contract.definition in obligations
        for contract in original.card.interface_contracts
    )
    assert stage["selected_stage"]["workflow"][-1] in prompt
    assert baseline["upstream"]["candidate"] in prompt
    assert baseline["upstream"]["review_round_id"] in prompt
    assert "scope_blocked" in prompt

    # The rejected version is a historical counterexample to assigning the
    # combined check to either of the two leaves.
    rejected = baseline["rejected_income"]
    assert rejected["planning_phase"] == "revision_required"
    assert rejected["candidate"] is None and rejected["task_run_id"] is None
    assert "perl checks/ledger.pl delegated" in rejected["blocked_reason"]
    merged = baseline["integration"]
    assert merged["acceptance"]["candidate"]["commit"] == merged["candidate"]
    assert merged["candidate"] not in {
        row["candidate"] for row in baseline["leaves"].values()
    }
    assert merged["named_check"] == "PASS delegated"
    assert merged["assessment"] == "ready"


def test_t57_import_then_conditional_rework():
    original, kwargs, _, _ = _frozen("T57", None, 1)
    first = task_prompt(original, template_version=HANDOFF, **kwargs)
    # Compare the entire raw text, including the exception, code and ordering.
    expected = MANIFEST["T57"]["evidence"][0]
    assert expected["file"].endswith("requirements.txt")
    assert (
        hashlib.sha256(original.requirements.encode()).hexdigest() == expected["sha256"]
    )
    assert original.requirements in first
    assert "without correcting it early" in original.requirements
    assert "    return min(1, max(8, requested))" in original.requirements
    assert "If independent testing and review lead to a rework" in original.requirements
    assert "inclusive clamp of requested to 1..8" in original.requirements
    assert original.card.write_scope == ("preview.py",)
    assert all(item in first for item in original.card.acceptance_criteria)

    _, rework, _, _ = _frozen("T57", None, 2)
    source = rework["rework_source"]
    review = rework["rework_input"]
    baseline = MANIFEST["T57"]
    imported, corrected = baseline["candidates"]
    assert (
        imported["recorded_candidate"]
        == source.candidate_commit
        == review.source.candidate
    )
    assert source.review_round_id == baseline["reviews"][0]["round"]
    assert source.assessment["status"] == "needs_rework"
    assert corrected["actual_git_parents"] == [source.candidate_commit]
    assert "return min(1, max(8, requested))" in review.source.diff
    assert [
        cmd.manifest["actual_result"]["exit_code"]
        for cmd in review.executed_suite.commands
    ] == [0, 1]
    assert [row["exit_code"] for row in baseline["suites"][1]["results"]] == [0, 0]
    assert baseline["reviews"][1]["candidate"] == corrected["recorded_candidate"]
    assert baseline["final_assessment"] == "ready"


def test_t57_public_started_envelopes_retain_their_canonical_hashes():
    fixture = MANIFEST["T57"]["fixture"]
    task = json.loads(gzip.decompress((FIXTURES / fixture["file"]).read_bytes()))
    expected = (
        "c5c4ae25ee4cdaf57688ec0f840dc5dc04c1af1fdf8c3497023af0cf62d882e4",
        "120ce5f37c7650d1cc307d66c5a4c4cba74b63509d4d6c2e6be8ed72e98fa1f8",
    )
    for record, digest in zip(task["attempts"], expected, strict=True):
        started = decode_task_envelope(json.dumps(record["started"]))
        assert started.event.template_selection is None
        assert task_execution_hash(started) == digest
