"""Expose original uncited words without changing the registered evidence or eligibility."""

import json
from types import SimpleNamespace

import pytest
import test_task_workflow_cli as cli


@pytest.fixture(autouse=True)
def scripts(monkeypatch):
    monkeypatch.syspath_prepend(str(cli.REPOSITORY / "scripts/workflow_benchmark"))


def test_uncited_original_text_uses_the_same_rule_as_complete_registration():
    from workbench_acceptance import full_text_cited, uncited_passages

    text = "Given input X, return α; then return α."
    assert uncited_passages(text, ["return α"]) == ["Given input X,", "; then"]
    assert not full_text_cited(text, ["return α"])
    # Both occurrences of an identical literal count. Punctuation alone is immaterial.
    assert uncited_passages("X", [""]) == ["X"]
    quotes = ["Given input X", "return α", "then"]
    assert uncited_passages(text, quotes) == [] and full_text_cited(text, quotes)


def test_supplement_explains_omitted_input_condition_and_reopens_original_bytes(
    tmp_path, monkeypatch
):
    import workbench_acceptance_author as author

    card = {"id": "T-0001"}
    entry = {"stage_id": "transform"}
    bench = SimpleNamespace(
        data=tmp_path, job={"problem_statement": "Transform input."}
    )
    integrated = {
        "integration_id": "i",
        "candidate": {"commit": "a" * 40},
        "members": [{"task_input": {"card": card}}],
    }
    catalog = [{"key": "criterion-1", "text": "Given mixed input, return both modes."}]
    supplement = {
        "criteria": [
            {
                "task_run_id": "task",
                "ordinal": 2,
                "text": catalog[0]["text"],
                "obligations": [{"text": "return both modes.", "scenarios": []}],
            }
        ]
    }
    captured = []

    class Seen(Exception):
        pass

    def capture(bench, root, iid, inputs, prompt, *args, **kwargs):
        captured.append((inputs, prompt))
        raise Seen

    monkeypatch.setattr(author, "_select_once", capture)
    monkeypatch.setattr(author, "_referenced_public_tests", lambda *args: [])
    with pytest.raises(Seen):
        author.author_stage(
            bench, entry, integrated, catalog, supplement=supplement, tag="case"
        )
    inputs, prompt = captured[0]
    assert inputs["uncited_passages"] == [
        {"task_run_id": "task", "ordinal": 2, "passages": ["Given mixed input,"]}
    ]
    assert inputs["supplement"] == supplement and "every word" in prompt
    assert "helper classes inside" in prompt and "uncited_passages" in prompt
    assert "separately observable outcome" in prompt
    legacy = {k: v for k, v in inputs.items() if k != "uncited_passages"}
    path = tmp_path / "behavior-author-case" / "context" / "planning-input.json"
    path.parent.mkdir()
    raw = json.dumps(legacy, indent=4).encode()
    path.write_bytes(raw)
    with pytest.raises(Seen):
        author.author_stage(
            bench, entry, integrated, catalog, supplement=supplement, tag="case"
        )
    assert captured[1][0] == legacy and path.read_bytes() == raw
