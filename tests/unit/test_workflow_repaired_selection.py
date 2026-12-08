"""Carry only applicable fixture validation feedback into the repaired card's selector."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import test_task_workflow_cli as cli
from test_workflow_stage_acceptance import criterion, scripts  # noqa: F401

from multi_agent.adapters import project_planner
from multi_agent.core.task_execution import task_execution_hash


def test_repaired_selector_uses_its_parent_and_frozen_criteria(tmp_path, monkeypatch):
    from workbench_acceptance import prepare_stage_acceptance

    repo = tmp_path / "repo"
    repo.mkdir()
    cli.git(repo, "init", "-q")
    (repo / "transform.py").write_text("def double(x): return x\n")
    cli.git(repo, "add", "transform.py")
    cli.git(repo, "commit", "-qm", "original")
    old = cli.git(repo, "rev-parse", "HEAD")
    (repo / "transform.py").write_text("def double(x): return x * 2\n")
    cli.git(repo, "add", "transform.py")
    cli.git(repo, "commit", "-qm", "repair")
    new = cli.git(repo, "rev-parse", "HEAD")
    card = criterion()
    inputs = []
    rejection = []

    async def select(request, **kwargs):
        inputs.append(json.loads((kwargs["cwd"] / "planning-input.json").read_bytes()))
        if len(inputs) == 1:
            try:
                kwargs["parse_output"](
                    {
                        "python": "class Instrument: pass",
                        "observations": [],
                        "coverage": [],
                    }
                )
            except ValueError as exc:
                rejection.append(str(exc))
                return None, {"raw_type": "project.validation", "detail": str(exc)}, {}
        return (
            kwargs["parse_output"]({"python": "", "observations": [], "coverage": []}),
            None,
            {},
        )

    def register(label, *args):
        assert label == "register-acceptance"
        plan = json.loads(Path(args[-1]).read_bytes())
        calls.append(label)
        return {"plan_sha256": task_execution_hash(plan), "acceptance_criteria": [card]}

    monkeypatch.setattr(project_planner, "_run_project_turn", select)
    calls = []
    bench = SimpleNamespace(
        root=tmp_path / "workbench-run",
        data=tmp_path / "product",
        repo=repo,
        calls=calls,
        registry=[],
        cli=register,
        remaining=lambda: 60,
        job={
            "problem_statement": "Double a number.",
            "claude_bin": "unused",
            "visible_command": [sys.executable, "-V"],
        },
    )
    bench.data.mkdir()
    entry = {"stage_id": "transform"}

    def prepare(iid, commit, parent=None):
        integrated = {
            "integration_id": iid,
            "candidate": {"commit": commit},
            "acceptance_criteria": [card],
            "members": [
                {
                    "task_input": {
                        "card": {"id": "T-0001", "acceptance_criteria": [card["text"]]}
                    }
                }
            ],
        }
        test = {
            "candidate": {"commit": commit},
            "status": "succeeded",
            "required_commands": [
                {"name": "public", "executable": sys.executable, "args": ["-V"]}
            ],
            "evidence_hash": "e" * 64,
            "unconfirmed_commands": [],
            "unexecuted_commands": [],
        }
        return prepare_stage_acceptance(
            bench, entry, integrated, test, repair_parent=parent
        )

    prepare("original", old)
    prepare("original", old)  # Recover the rejection from the frozen author receipt.
    assert len(inputs) == 1
    prepare("repaired", new, parent="original")
    assert inputs[-1]["selection_rejection"] == rejection[0]
    assert "ClassDef" in rejection[0] and "line 1" in rejection[0]
    prepare("different-parent", new, parent="unrelated")
    assert "selection_rejection" not in inputs[-1]
    card = {**card, "task_hash": "c" * 64}
    prepare("different-card", new, parent="original")
    assert "selection_rejection" not in inputs[-1]
