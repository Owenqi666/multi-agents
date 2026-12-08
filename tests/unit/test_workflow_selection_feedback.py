"""Exercise a rejected first selection and the existing single supplement through W and the real CLI."""

import json
import sys
from pathlib import Path

import pytest
import test_task_workflow_cli as cli
from test_workflow_acceptance_closeout import setup_case

from multi_agent.adapters import project_planner

workflow = cli.workflow
pytestmark = pytest.mark.skipif(
    sys.platform != "darwin", reason="uses the registered public Seatbelt"
)

# This selection intentionally exercises only the nonempty part of the card.
ACTION = """def exercise():
    from typing import TypeVar
    from frontend.names import upper
    T = TypeVar('T')
    class Samples:
        values = ('bob',)
    for name in Samples.values:
        upper(name)
"""


def proposal(source):
    return {
        "python": source,
        "observations": [
            {
                "id": "nonempty",
                "action": "exercise",
                "file": "frontend/names.py",
                "function": "upper",
                "select": "first",
                "path": [],
                "expected_json": json.dumps("BOB"),
            }
        ],
        "coverage": [
            {
                "criterion": "criterion-1",
                "extent": "partial",
                "parts": [
                    {"part": "Uppercase a nonempty name", "observations": ["nonempty"]}
                ],
            }
        ],
    }


def offline_selector(workflow, invalid):
    """Use the actual adapter/validation path; replace only the external Claude program."""
    provider = workflow.base / "bin" / "claude-selection-fixture"
    state = provider.with_suffix(".json")
    state.write_text(
        json.dumps(
            {
                "first": proposal(invalid + ACTION),
                "next": proposal(ACTION),
                "transport": str(workflow.base / "bin/claude-transport.py"),
                "capture": str(workflow.base / "selector-inputs.jsonl"),
            }
        )
    )
    provider.write_text(
        f"#!{sys.executable}\n"
        + """import json, os, runpy, sys
from pathlib import Path
settings = json.loads(Path(sys.argv[0]).with_suffix('.json').read_bytes())
if sys.argv[1:2] == ['-p']:
    visible = json.loads(Path('planning-input.json').read_bytes())
    with Path(settings['capture']).open('a') as stream:
        stream.write(json.dumps(visible) + '\\n')
    role = 'next' if 'supplement' in visible else 'first'
    os.environ['FAKE_RUNTIME_REPORT'] = json.dumps(settings[role])
runpy.run_path(settings['transport'], run_name='__main__')
"""
    )
    provider.chmod(0o755)
    return str(provider)


@pytest.mark.parametrize(
    ("invalid", "interrupted"),
    [
        ("from typing import TypeVar\nT = TypeVar('T')\n", False),
        ("class ModuleSamples:\n    pass\n", True),
    ],
    ids=["module-typevar", "module-class-resume"],
)
def test_original_validation_reaches_one_same_candidate_supplement(
    workflow, monkeypatch, invalid, interrupted
):
    real_turn = project_planner._run_project_turn
    bench, plan_id, entry, _ = setup_case(workflow, monkeypatch, "first")
    monkeypatch.setattr(project_planner, "_run_project_turn", real_turn)
    bench.job["claude_bin"] = offline_selector(workflow, invalid)
    original_deadline = bench.deadline
    import workbench_supplement as supplement

    if interrupted:

        class SupervisorStopped(BaseException):
            pass

        def stop_before_selection(*args, **kwargs):
            raise SupervisorStopped

        with monkeypatch.context() as patch:
            patch.setattr(supplement, "author_stage", stop_before_selection)
            with pytest.raises(SupervisorStopped):
                bench.stage(plan_id, entry)
        attempt_path = Path(entry["acceptance_supplements"][0]["attempt"])
        assert json.loads(attempt_path.read_bytes())["phase"] == "reserved"
        assert len(cli.records(workflow.base / "selector-inputs.jsonl")) == 1
        # Lose all in-memory evaluation data. Resume from the immutable parent checkpoint.
        with pytest.raises(ValueError, match="stage acceptance evidence is incomplete"):
            supplement.resume_stage_review(
                bench, {"stage_id": entry["stage_id"]}, attempt_path
            )
    else:
        with pytest.raises(ValueError, match="stage acceptance evidence is incomplete"):
            bench.stage(plan_id, entry)
        attempt_path = Path(entry["acceptance_supplements"][0]["attempt"])
    state = json.loads(attempt_path.read_bytes())
    candidate = state["candidate"]

    assert len(entry["acceptance_supplements"]) == 1
    first, again = cli.records(workflow.base / "selector-inputs.jsonl")
    assert (
        "supplement" not in first
        and first["candidate"] == again["candidate"] == candidate == state["candidate"]
    )
    assert first["cards"] == again["cards"] and first["criteria"] == again["criteria"]
    (first_receipt,) = [
        json.loads(p.read_bytes())
        for p in workflow.base.glob("behavior-author-*/author.json")
        if json.loads(p.read_bytes())["error"]
    ]
    error = first_receipt["error"]
    assert error["raw_type"] == "project.validation"
    feedback = again["supplement"]["selection_rejection"]
    assert isinstance(feedback, str) and error["detail"] in feedback
    site = (
        ("line 1", "ClassDef", "ModuleSamples")
        if interrupted
        else ("line 2", "Assign", "TypeVar")
    )
    assert all(term in feedback for term in site) and "action" in feedback
    assert len(feedback) <= 512 and str(workflow.base) not in feedback
    assert (
        state["phase"] == "completed"
        and state["deadline_epoch"] == original_deadline == bench.deadline
    )
    assert [c["label"] for c in bench.calls].count("supplement-acceptance") == 1
    (final_review,) = (
        json.loads(Path(c["stdout"]).read_bytes())["review"]
        for c in bench.calls
        if c["label"] == "supplement-acceptance"
    )
    assert (
        not final_review["current_eligible"]
        and final_review["round_id"] == state["review_round"]
    )
    assert final_review["acceptance_evidence"]["rows"][0]["status"] == "unverified"
    observed = final_review["acceptance_evidence"]["observations"]
    assert sorted(row["actual"] for row in observed if "actual" in row) == ["BOB"]
