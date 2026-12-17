"""Whole-task approval must use the same selected inputs as the reviewer."""

import asyncio
import json

import pytest
import test_owner_recovery as recovery

from multi_agent.cli import owner_selected_review, project_owner
from multi_agent.core.whole_task_flow import selected_evidence_key

project = recovery.project
ledger = recovery.ledger
synthetic_codex_auth_and_fake_environment = (
    recovery.synthetic_codex_auth_and_fake_environment
)


@pytest.mark.parametrize("correct", [False, True])
def test_legacy_selection_uses_every_source_without_rewriting_the_delivery(
    ledger, monkeypatch, correct
):
    original = project_owner._turn

    def turn(role, args, cwd, folder, prompt, schema, workspace=None):
        if workspace:
            (cwd / "feature.py").write_text(f"value = {2 if correct else 1}\n")
            archive = folder / "public-tests"
            archive.mkdir(exist_ok=True)
            for index, (name, assertion) in enumerate(
                (("weak", "> 0"), ("strong", "== 2"))
            ):
                if folder.name != "run-1" and name == "weak":
                    continue
                (cwd / "test_value.py").write_text(
                    "from feature import value\n"
                    f"def test_value(): assert value {assertion}\n"
                )
                selected = asyncio.run(
                    args._public_test_bridge.selected_measure(
                        {"pytest": ["test_value.py::test_value"]}, 20
                    )
                )
                expected = "passed" if correct or name == "weak" else "failed"
                assert selected["status"] == expected, selected
                if folder.name == "run-1":
                    selected.pop("test_context_sha256", None)
                selected["request_id"] = name
                (archive / f"{index}-{name}.json").write_text(json.dumps(selected))
        return original(role, args, cwd, folder, prompt, schema, workspace)

    def legacy(folder):
        return [
            owner_selected_review._registration(
                p.name, p.read_bytes(), json.loads(p.read_bytes()), legacy=True
            )
            for p in sorted((folder / "public-tests").glob("*.json"))
        ]

    ledger.change = False
    monkeypatch.setattr(project_owner, "_turn", turn)
    with monkeypatch.context() as old:
        old.setattr(project_owner, "selected_requests", legacy)
        delivered = ledger.run("run")
    (entry,) = delivered["attempts"]
    before = entry["selected_requests"]
    assert before[0]["plan"] == before[1]["plan"]
    frozen = (ledger.root / "run-1" / "receipt.json").read_bytes()
    derived = owner_selected_review.registered_attempts(
        ledger.root, [entry], ledger.repo
    )
    current = selected_evidence_key(derived)
    reviewed = ledger.run("review")
    result = reviewed["review"]
    assert result["request"]["selected_public_plans"] == current
    assert len(result["selected_public_tests"]["plan_statuses"]) == 2
    assert result["selected_public_tests"]["status"] == (
        "passed" if correct else "failed"
    )
    assert reviewed["independently_reviewed"] is True
    assert ledger.run("review") == reviewed
    assert len(ledger.turns) == 2
    work = ledger.run("work")
    assert work["workflow_outcome"] == (
        "checks_and_review_passed" if correct else "open"
    )
    assert work["attempts"][0] == entry
    assert len(work["reviews"]) == 2
    assert (ledger.root / "run-1" / "receipt.json").read_bytes() == frozen
