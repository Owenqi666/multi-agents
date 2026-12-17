"""The W final SHA binds its failed checkpoint, narrow repair, and resumed business stage."""

import json
import sys
import time
from copy import deepcopy
from pathlib import Path

import pytest
import test_task_workflow_cli as cli
from test_workflow_workbench_recovery import arm, delivered, finish_stage, split  # noqa: F401


@pytest.mark.parametrize(
    "fault",
    [
        "none",
        "plan",
        "failed-test",
        "repair-baseline",
        "resumed-baseline",
        "acceptance",
        "lost-review",
        "wrong-round",
    ],
)
def test_final_candidate_replays_effective_repair_chain(tmp_path, monkeypatch, fault):
    monkeypatch.syspath_prepend(str(cli.REPOSITORY / "scripts/workflow_benchmark"))
    import workbench as w

    repo = tmp_path / "repo"
    repo.mkdir()
    cli.git(repo, "init", "-q")
    commits = []
    for index in range(5):
        (repo / "field").write_text(str(index))
        cli.git(repo, "add", "field")
        cli.git(repo, "commit", "-qm", f"Snapshot {index}")
        commits.append(cli.git(repo, "rev-parse", "HEAD"))
    original, first, failed, corrected, final = commits

    def accepted(stage, parent, commit):
        return {
            "stage_id": stage,
            "baseline": parent,
            "integration_id": "iid-" + stage,
            "acceptance": {
                "candidate": {"commit": commit},
                "target_baseline": parent,
                "test_evidence_hash": "test-" + stage,
                "review_round_id": "round-" + stage,
            },
        }

    a = accepted("first", original, first)
    repair = accepted("repair", failed, corrected)
    b = accepted("second", corrected, final)
    b["upstream_corrections"] = [
        {
            "stage_entry": repair,
            "parent_failure": {
                "integration_id": "rejected",
                "candidate": failed,
                "baseline": first,
                "test_evidence_hash": "actual",
                "review_round_id": None,
            },
        }
    ]
    stored = {
        i["integration_id"]: {
            "acceptance": deepcopy(i["acceptance"]),
            "verification": "verified",
            "reviews": [
                {
                    "round_id": i["acceptance"]["review_round_id"],
                    "verification": "verified",
                }
            ],
        }
        for i in (a, repair, b)
    }
    stored["rejected"] = {
        "verification": "verified",
        "acceptance": None,
        "candidate": {"commit": failed},
        "test": {
            "candidate": {"commit": failed},
            "evidence_hash": "actual",
            "status": "failed",
        },
    }
    order = ["first", "repair", "second"]
    if fault == "plan":
        order.remove("repair")
    elif fault == "failed-test":
        stored["rejected"]["test"]["evidence_hash"] = "not-the-registered-check"
    elif fault == "repair-baseline":
        repair["baseline"] = first
    elif fault == "resumed-baseline":
        b["baseline"] = failed
    elif fault == "acceptance":
        stored["iid-repair"]["acceptance"]["review_round_id"] = "other"
    elif fault == "lost-review":
        del stored["iid-repair"]["reviews"]
    elif fault == "wrong-round":
        stored["iid-repair"]["reviews"][0]["round_id"] = "other"
    observed = []

    def read(label, *args):
        if label == "read-plan":
            assert args[-1] == "effective-plan"
            return {
                "document": {
                    "stages": [
                        {"stage_id": value, "depends_on": order[i - 1 : i] if i else []}
                        for i, value in enumerate(order)
                    ]
                }
            }
        observed.append(args[2])
        return stored[args[2]]

    bench = w.Workbench(
        {
            "repo": str(repo),
            "state_dir": str(tmp_path),
            "deadline_epoch": time.time() + 60,
            "codex_bin": "codex",
            "claude_bin": "claude",
        }
    )
    bench.stages = [a, b]
    monkeypatch.setattr(bench, "cli", read)
    if fault == "none":
        assert bench.final_candidate("effective-plan", original) == final
        assert observed == ["iid-first", "rejected", "iid-repair", "iid-second"]
    else:
        with pytest.raises(ValueError):
            bench.final_candidate("effective-plan", original)


@pytest.mark.parametrize(
    "fault", ["none", "initial-scope", "projected-scope", "multiple"]
)
def test_narrow_repair_stays_in_original_scope_through_review(arm, fault):  # noqa: F811
    bench, entry, replies = arm
    entry.update(recovery_write_paths=["lib/name.py"], disable_auto_rework=True)
    fixed = split("A", "B") if fault == "multiple" else split("A")
    for leaf in fixed["leaves"]:
        leaf["definition"]["write_scope"] = [
            "lib/**" if fault == "initial-scope" else "lib/name.py"
        ]
    projected = delivered("A")
    projected["planning"]["card"]["write_scope"] = [
        "other.py" if fault == "projected-scope" else "lib/name.py"
    ]
    replies.extend(
        [
            ("split", 0, fixed),
            ("leaf", 0, projected),
            ("perform-repair-leaf", 0, delivered("A")),
            *finish_stage(bench, "A"),
        ]
    )
    if fault == "none":
        assert bench.stage("plan", entry) == bench.job["baseline"]
        by = {row["label"]: row["argv"] for row in bench.calls}
        assert (
            "--review-only" in by["leaf"]
            and "--implementation-template" not in by["leaf"]
        )
        assert "--implementation-template" in by["perform-repair-leaf"]
        assert "--no-auto-rework" in by["review"]
    else:
        with pytest.raises(ValueError, match="correction"):
            bench.stage("plan", entry)
        assert all(row["label"] != "perform-repair-leaf" for row in bench.calls)


@pytest.mark.skipif(sys.platform != "darwin", reason="real macOS scratch sandbox")
def test_workbench_executes_original_read_only_stage_with_frozen_runtime(
    workflow, monkeypatch
):
    import workbench as w
    from public_runtime import clean_python
    from test_workflow_acceptance_closeout import flagship_project

    public = clean_python(workflow.base)
    monkeypatch.delenv("MULTI_AGENT_PROFILE", raising=False)
    library = workflow.base / "clean-libraries"
    library.mkdir()
    repo = workflow.repository
    workflow.rules["default_implementation"] = {
        "provider": "codex",
        "default_model": w.FLAGSHIP[1],
        "default_effort": "ultra",
    }
    workflow.rules["commands"]["public"] = {
        "executable": str(public),
        "args": ["-ISB", "-c", "print(42)"],
    }
    (repo / ".multi-agent/rules.yaml").write_text(json.dumps(workflow.rules))
    cli.git(repo, "commit", "-qam", "Bind the toy public interpreter")
    workflow.baseline = cli.git(repo, "rev-parse", "HEAD")
    plan = flagship_project(workflow)
    card = {
        "id": "T-0021",
        "goal": "Record source observation",
        "write_scope": ["check.py"],
        "write_scope_root": "stage_scratch",
        "test_refs": ["public"],
    }
    codex = cli.executable(
        workflow,
        "codex",
        "stage-delegate",
        split_cards=[card],
        scratch_response={
            "artifacts": [
                {"path": "check.py", "content": "print('plain text record')\n"}
            ],
            "run_scripts": ["check.py"],
        },
    )
    wrapper = codex.read_text()
    anchor = 'runpy.run_path(settings["transport"], run_name="__main__")'
    code = """
if Path('review-input.json').exists():
    raw = Path('review-input.json').read_bytes()
    assert Path('artifacts/T-0021/check.py').read_text().startswith('print')
    os.environ['FAKE_RUNTIME_REPORT'] = json.dumps(dict(input_hash=hashlib.sha256(raw).hexdigest(),decision='ready',reason='Read and checked',blocking_issues=[]))
"""
    assert anchor in wrapper
    codex.write_text(wrapper.replace(anchor, code + "\n" + anchor))
    bench = w.Workbench(
        {
            "python": sys.executable,
            "repo": repo,
            "state_dir": workflow.base,
            "codex_bin": str(codex),
            "workbench_src": str(cli.REPOSITORY),
            "deadline_epoch": time.time() + 75,
            "runtime_read_paths": [str(public.parent.parent), str(library)],
            "forbidden_runtime_paths": [str(workflow.base / "unreadable")],
            "visible_command": [],
        }
    )
    bench.data = workflow.base
    stage = {
        "stage_id": "write",
        "depends_on": [],
        "baseline": workflow.baseline,
        "leaves": [],
        "scratch": True,
    }
    bench.stages.append(stage)
    assert bench.stage(plan["plan_id"], stage) == workflow.baseline
    approved = stage["scratch_acceptance"]
    assert approved["verified"] and set(approved["files"]) == {"T-0021/check.py"}
    leaf = json.loads(
        Path(
            next(row["stdout"] for row in bench.calls if row["label"] == "scratch-leaf")
        ).read_bytes()
    )
    delivery = leaf["scratch_delivery"]
    assert delivery["verified"] and delivery["checks_passed"]
    assert [c["kind"] for c in delivery["checks"]] == ["registered", "artifact"]
    assert not cli.git(repo, "status", "--porcelain")
    assert all("integration" not in call["argv"] for call in bench.calls)


workflow = cli.workflow


@pytest.fixture(autouse=True)
def imports(monkeypatch):
    monkeypatch.syspath_prepend(str(cli.REPOSITORY / "scripts/workflow_benchmark"))
