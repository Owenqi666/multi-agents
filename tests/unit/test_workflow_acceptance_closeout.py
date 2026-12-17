"""Use the normal W stage and native product CLI to close a real observation gap."""

import json
import subprocess
import sys
import time
from pathlib import Path
from shutil import copytree

import pytest
import test_task_workflow_cli as cli
from test_project_stage import _model_card

from multi_agent.core.model_policy import FLAGSHIP

workflow = cli.workflow

CRITERION = "Uppercase a nonempty name and preserve an empty name."


pytestmark = pytest.mark.skipif(
    sys.platform != "darwin", reason="uses the registered public Seatbelt"
)
FIXED = b"def upper(name):\n    return name.upper()\n"


def flagship_project(workflow, stages=None):
    document = {
        "title": "Project",
        "architecture": "One code path",
        "shared_interfaces": ["Shared status field"],
        "stages": stages or [_model_card("write", []), _model_card("later", ["write"])],
    }
    planner = cli.executable(workflow, "codex", "review", report=document)
    project = ("--data-dir", workflow.base, "project")
    goal = cli.successful(
        *project,
        "confirm",
        "--repo",
        workflow.repository,
        "--baseline",
        workflow.baseline,
        "--original-goal",
        workflow.requirements,
        "--confirmed-goal",
        workflow.requirements,
    )
    return cli.successful(
        *project,
        "plan",
        goal["goal_id"],
        "--planner",
        *FLAGSHIP,
        "--codex-bin",
        planner,
        "--timeout",
        "20",
        "--grace",
        "0.2",
    )


def setup_case(workflow, monkeypatch, scenario):
    monkeypatch.delenv("MULTI_AGENT_PROFILE", raising=False)
    monkeypatch.syspath_prepend(str(cli.REPOSITORY / "scripts/workflow_benchmark"))
    from public_runtime import clean_python
    from workbench import Workbench

    from multi_agent.adapters import project_planner

    base = workflow.base
    repo = workflow.repository
    runtime = clean_python(base)
    cmd = [str(runtime), "-ISB", "checks/test.py"]
    (repo / "checks/test.py").write_text(
        "from pathlib import Path\nassert Path('frontend/names.py').is_file()\n"
    )
    (repo / "frontend/names.py").write_text("def upper(name):\n    return name\n")
    workflow.rules["implementation"][0].update(
        provider="codex",
        default_model="gpt-6.3-astra",
        default_effort="ultra",
        allowed_models=["gpt-6.3-astra"],
    )
    workflow.rules["commands"] = {"test": {"executable": cmd[0], "args": cmd[1:]}}
    (repo / ".multi-agent/rules.yaml").write_text(json.dumps(workflow.rules))
    cli.git(repo, "add", ".")
    cli.git(repo, "commit", "-qm", "public name contract baseline")
    workflow.baseline = cli.git(repo, "rev-parse", "HEAD")
    workflow.database = base / "reviews.sqlite3"
    workflow.requirements.write_text(CRITERION)
    stages = [_model_card("names", []), _model_card("consume", ["names"])]
    stages[0].update(
        goal=CRITERION,
        approach="Implement the name normalization in frontend/names.py",
        acceptance_criteria=[CRITERION],
        deliverables=["A callable name normalizer"],
    )
    stages[1].update(
        goal="Consume the verified name normalizer",
        approach="Build on the previously accepted name behavior",
    )
    plan = flagship_project(workflow, stages)
    broken = b"def upper(name):\n    return name.lower()\n"
    source_finding = cli.blocking_report()["findings"][0] | {
        "path": "frontend/names.py",
        "line_start": 2,
        "line_end": 2,
        "quote": "    return name.lower()",
        "title": "Nonempty name returns lowercase",
        "impact": "A nonempty name is not uppercased.",
        "rationale": "The real call upper('bob') returned 'bob' instead of 'BOB'.",
    }
    initial = broken if scenario == "after-repair" else FIXED
    if scenario == "supplement-found-defect":
        source_finding.update(
            quote='    return name.upper() or "unknown"',
            title="Empty name is replaced",
            impact="The empty string is lost.",
            rationale="The call returned unknown for empty input.",
        )
        initial = b'def upper(name):\n    return name.upper() or "unknown"\n'
    codex = cli.executable(
        workflow,
        "codex",
        "acceptance-control",
        split_cards=[
            {
                "id": "T-0391",
                "goal": "Normalize names",
                "write_scope": ["frontend/names.py"],
                "test_refs": ["test"],
                "acceptance_criteria": [CRITERION],
            }
        ],
        test_transport=str(cli.FAKES / "test_cli.py"),
        writes={"frontend/names.py": initial.hex()},
        failure_findings=[source_finding],
    )
    bench = Workbench(
        {
            "python": sys.executable,
            "state_dir": str(base),
            "repo": str(repo),
            "baseline": workflow.baseline,
            "codex_bin": str(codex),
            "visible_command": cmd,
            "workbench_src": str(cli.REPOSITORY),
            "problem_statement": CRITERION,
            "runtime_read_paths": [str(runtime.parent.parent)],
            "forbidden_runtime_paths": [],
            "deadline_epoch": time.time() + 160,
        }
    )
    bench.data = base
    bench.db = ["--database", workflow.database]
    bench.registry = [*bench.db, "--repository", repo]

    choices = []

    async def select(req, **kwargs):
        frozen_input = json.loads((kwargs["cwd"] / "planning-input.json").read_bytes())
        if "current_findings" in frozen_input:
            assert scenario in {"after-repair", "supplement-found-defect"}
            (finding,) = frozen_input["current_findings"]
            assert (finding["id"], finding["quote"]) == (
                source_finding["id"],
                source_finding["quote"],
            )
            if scenario == "after-repair":
                target, expected, control, unchanged = "bob", "BOB", "123", "123"
            else:
                target, expected, control, unchanged = "", "", "bob", "BOB"
            observations = [
                {
                    "id": role,
                    "action": "exercise",
                    "file": "frontend/names.py",
                    "function": "upper",
                    "path": [],
                    "select": occurrence,
                    "expected_json": json.dumps(value),
                }
                for role, occurrence, value in (
                    ("finding-target", "first", expected),
                    ("unchanged-control", "last", unchanged),
                )
            ]
            proposal = {
                "python": (
                    "def exercise():\n    from frontend.names import upper\n"
                    f"    upper({target!r})\n    upper({control!r})\n"
                ),
                "observations": observations,
                "finding_observations": {finding["id"]: ["finding-target"]},
                "control_observations": ["unchanged-control"],
            }
            choices.append({"case": "targeted-repair", "input": frozen_input})
            return kwargs["parse_output"](proposal), None, {"fixture_provider": True}

        case = sum(item["case"] != "targeted-repair" for item in choices)
        assert case in (0, 1)
        selections = [
            ("upper-value", "bob", "BOB", "Uppercase a nonempty name"),
            ("empty-value", "", "", "preserve an empty name"),
        ]
        if scenario == "still-missing":
            selections[1] = (
                "second-nonempty",
                "ann",
                "ANN",
                "Uppercase a nonempty name",
            )
        name, argument, expected, clause = selections[case]
        if case:
            assert "No empty-input return was observed." in json.dumps(frozen_input)
        choices.append({"case": name, "input": frozen_input})
        proposal = {
            "python": f"def exercise():\n    from frontend.names import upper\n    upper({argument!r})\n",
            "observations": [
                {
                    "id": name,
                    "action": "exercise",
                    "file": "frontend/names.py",
                    "function": "upper",
                    "path": [],
                    "select": "first",
                    "expected_json": json.dumps(expected),
                }
            ],
            "coverage": [
                {
                    "criterion": "criterion-1",
                    "extent": "partial",
                    "parts": [{"part": clause, "observations": [name]}],
                }
            ],
        }
        if scenario == "unreached":
            base_observation = proposal["observations"][0]
            if not case:
                proposal["python"] += "\ndef no_invocation():\n    pass\n"
                proposal["observations"].append(
                    {
                        **base_observation,
                        "id": "prior-unreached",
                        "action": "no_invocation",
                    }
                )
            else:
                proposal["python"] = (
                    "def exercise():\n    from frontend.names import upper\n    upper(missing_input)\n"
                )
                proposal["observations"].append(
                    {**base_observation, "id": "empty-last", "select": "last"}
                )
                proposal["coverage"][0]["parts"][0]["observations"].append("empty-last")
        return kwargs["parse_output"](proposal), None, {"fixture_provider": True}

    monkeypatch.setattr(project_planner, "_run_project_turn", select)
    entry = {
        "stage_id": "names",
        "depends_on": [],
        "baseline": workflow.baseline,
        "leaves": [],
    }
    bench.stages.append(entry)
    return bench, plan["plan_id"], entry, choices


@pytest.mark.parametrize(
    "scenario", ["first", "after-repair", "supplement-found-defect"]
)
def test_incremental_evidence_accepts_and_unlocks_a_real_downstream_stage(
    workflow, monkeypatch, scenario
):
    bench, plan_id, entry, choices = setup_case(workflow, monkeypatch, scenario)
    from workbench import StageFailure

    if scenario != "first":
        with pytest.raises(StageFailure) as stopped:
            bench.stage(plan_id, entry)
        failure = stopped.value
        assert failure.review["acceptance_evidence"]["rows"][0]["status"] == "failed"
        if scenario == "after-repair":
            assert len(choices) == 1 and not entry.get("acceptance_supplements")
        else:
            assert len(choices) == 2 and len(entry["acceptance_supplements"]) == 1
            failed_probe = entry["supplemental_probes"][0]["sha256"]
            assert any(
                r["probe_sha256"] == failed_probe and r["status"] == "failed"
                for r in failure.review["acceptance_evidence"]["required_probes"]
            )
        cli.configure(
            Path(bench.job["codex_bin"]), writes={"frontend/names.py": FIXED.hex()}
        )
        effective_plan, candidate = bench.resume_rejected(plan_id, entry, failure)
        assert effective_plan == plan_id and candidate != failure.candidate
        assert len(entry["current_repairs"]) == 1
    else:
        candidate = bench.stage(plan_id, entry)
    orders = {
        "first": ["upper-value", "empty-value"],
        "after-repair": ["upper-value", "targeted-repair", "empty-value"],
        "supplement-found-defect": ["upper-value", "empty-value", "targeted-repair"],
    }
    assert [c["case"] for c in choices] == orders[scenario]
    if scenario != "first":
        (repair,) = entry["current_repairs"]
        before = json.loads(Path(repair["before"]["path"]).read_bytes())
        assert before["candidate"] == failure.candidate
        target, control = before["checks"]
        assert before["repair_obligations"] == {
            "findings": {repair["findings"][0]["id"]: ["finding-target"]},
            "controls": ["unchanged-control"],
        }
        assert target["name"] == "finding-target" and target["passed"] is False
        assert target["actual"] == ("bob" if scenario == "after-repair" else "unknown")
        assert control["name"] == "unchanged-control" and control["passed"] is True
        assert control["actual"] == ("123" if scenario == "after-repair" else "BOB")
        assert repair["owner_task_run_id"] == entry["leaves"][0]["task_run_id"]
    iid = entry["integration_id"]
    shown = bench.cli("verify-first", "integration", "show", iid, *bench.db)
    assert (
        shown["candidate"]["commit"]
        == candidate
        == shown["acceptance"]["candidate"]["commit"]
    )
    if scenario == "supplement-found-defect":
        assert len(shown["reviews"]) == 1
        assert any(
            r["probe_sha256"] == failed_probe and r["status"] == "passed"
            for r in shown["reviews"][0]["acceptance_evidence"]["required_probes"]
        )
        note = entry["current_repairs"][0]
        assert (
            note["before"]["candidate"] == failure.candidate
            and not note["before"]["passed"]
        )
        assert note["after"]["candidate"] == candidate and note["after"]["passed"]
    else:
        assert len(shown["reviews"]) == 2
        first_label = "current-rereview" if scenario == "after-repair" else "review"
        first_call = next(call for call in bench.calls if call["label"] == first_label)
        first = json.loads(Path(first_call["stdout"]).read_bytes())["review"]
        assert first["round_id"] == shown["reviews"][0]["round_id"]
        assert first["acceptance_evidence"]["rows"][0]["status"] == "unverified"
    signed = shown["reviews"][-1]
    assert (
        signed["acceptance_evidence"]["passed"]
        and shown["acceptance"]["review_round_id"] == signed["round_id"]
    )
    assert signed["test_attempt"] == shown["reviews"][0]["test_attempt"]
    values = {
        r["id"]: r["actual"]
        for r in signed["acceptance_evidence"]["observations"]
        if "actual" in r
    }
    (criterion,) = signed["acceptance_evidence"]["rows"]
    assert {
        obligation["text"]: [values[s["id"]] for s in obligation["scenarios"]]
        for obligation in criterion["obligations"]
    } == {"Uppercase a nonempty name": ["BOB"], "preserve an empty name": [""]}
    if scenario == "supplement-found-defect":
        assert values["finding-target"] == "" and values["unchanged-control"] == "BOB"
    downstream = bench.cli(
        "downstream-start",
        "project",
        "stage",
        "start",
        plan_id,
        "consume",
        "--mode",
        "delegate",
        "--topology",
        "two-tier",
        "--splitter",
        *FLAGSHIP,
        "--card-review",
        *FLAGSHIP,
        "--baseline",
        candidate,
        *bench.bins,
        *bench.limits(),
    )
    assert (
        downstream["split_verified"] and downstream["execution_baseline"] == candidate
    )
    (proof,) = downstream["dependencies"]
    assert proof["stage_id"] == "names" and proof["candidate"] == candidate
    assert proof["integration"]["review_round_id"] == signed["round_id"]
    assert (
        proof["integration"]["test_evidence_hash"]
        == shown["acceptance"]["test_evidence_hash"]
    )
    # The run itself is retained by pytest --basetemp for an auditable positive control.
    (bench.root / "control-result.json").write_text(
        json.dumps(
            {
                "mode": "offline provider fixtures",
                "scenario": scenario,
                "plan_id": plan_id,
                "baseline": workflow.baseline,
                "candidate": candidate,
                "integration_id": iid,
                "selection_calls": choices,
                "stage": entry,
                "observed_values": values,
                "downstream_stage_run": downstream["stage_run_id"],
                "downstream_dependency": proof,
                "calls": bench.calls,
                "deadline": bench.deadline,
            },
            default=str,
            indent=2,
        )
    )


@pytest.mark.parametrize("stop", ["recover", "wrong-plan", "deadline", "still-missing"])
def test_supplement_checkpoint_preserves_budget_and_classifies_the_stop(
    workflow, monkeypatch, stop
):
    """Crash at real durable boundaries. Attempts cannot grant a fresh clock or native round."""
    bench, plan_id, entry, choices = setup_case(workflow, monkeypatch, stop)
    import workbench_supplement as supplement

    def checkpoint():
        (path,) = (bench.root / "acceptance-supplements").glob("*/attempt.json")
        return path, json.loads(path.read_bytes())

    if stop == "still-missing":
        with pytest.raises(ValueError, match="unverified|incomplete|missing|evidence"):
            bench.stage(plan_id, entry)
        path, state = checkpoint()
        assert state["phase"] == "completed"
        assert len(choices) == 2
        row = entry["acceptance_evaluations"][-1]["criterion_results"][0]
        assert row["status"] == "unverified" and row["missing"] and not row["failed"]
        with pytest.raises(ValueError, match="unverified|incomplete|missing|evidence"):
            supplement.resume_stage_review(bench, entry, path)
        assert (
            len(choices) == 2
            and [r["label"] for r in bench.calls].count("supplement-acceptance") == 1
        )
        return

    original_cli = bench.cli

    class ProcessStopped(BaseException):
        """Uncatchable by the normal soft-error reporting path, like a process exit."""

    def stop_at_registration_or_review(label, *args, **kwargs):
        result = original_cli(label, *args, **kwargs)
        if label in {"register-supplement", "supplement-acceptance"}:
            raise ProcessStopped(label)
        return result

    monkeypatch.setattr(bench, "cli", stop_at_registration_or_review)
    with pytest.raises(ProcessStopped, match="register-supplement"):
        bench.stage(plan_id, entry)
    path, state = checkpoint()
    assert len(choices) == 2 and not (path.parent / "measurement/process.json").exists()
    assert state["deadline_epoch"] == bench.deadline
    monkeypatch.setattr(bench, "cli", original_cli)

    if stop == "deadline":
        # Freeze the clock immediately beyond the original deadline, then attempt a restart.
        monkeypatch.setattr(time, "time", lambda: state["deadline_epoch"] + 1)
        bench.deadline = state["deadline_epoch"] + 3600
        with pytest.raises(ValueError, match="deadline"):
            supplement.resume_stage_review(bench, entry, path)
        assert bench.deadline == state["deadline_epoch"] and len(choices) == 2
        assert "supplement-acceptance" not in [r["label"] for r in bench.calls]
        return

    if stop == "wrong-plan":
        changed = json.loads(path.with_name("plan.json").read_bytes())
        changed["required_probes"].append("a" * 64)
        another = path.with_name("other-registration.json")
        another.write_text(json.dumps(changed))
        registered = bench.cli(
            "other-registration",
            "integration",
            "register-acceptance",
            state["integration_id"],
            *bench.registry,
            "--plan",
            another,
        )
        assert registered["plan_sha256"] != state["plan_sha256"]
        with pytest.raises(ValueError, match="no longer current|registration"):
            supplement.resume_stage_review(bench, entry, path)
        assert len(choices) == 2 and "supplement-acceptance" not in [
            r["label"] for r in bench.calls
        ]
        assert not (path.parent / "measurement/process.json").exists()
        return

    # The observer finishes, then the supervisor exits before recording its output.
    runner = supplement.run_behavior

    def cut_after_measurement(*args, **kwargs):
        runner(*args, **kwargs)
        raise ProcessStopped("measurement")

    with monkeypatch.context() as patch:
        patch.setattr(supplement, "run_behavior", cut_after_measurement)
        with pytest.raises(ProcessStopped, match="measurement"):
            supplement.resume_stage_review(bench, entry, path)
    process = path.parent / "measurement/process.json"
    verified_measurement = (process.read_bytes(), process.stat().st_mtime_ns)

    def stop_after_review(label, *args, **kwargs):
        result = original_cli(label, *args, **kwargs)
        if label == "supplement-acceptance":
            raise ProcessStopped(label)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(bench, "cli", stop_after_review)
        with pytest.raises(ProcessStopped, match="supplement-acceptance"):
            supplement.resume_stage_review(bench, entry, path)
    job = path.parent / "original-job.json"
    job.write_text(json.dumps(bench.job))
    program = cli.REPOSITORY / "scripts/workflow_benchmark/workbench.py"
    seen_outputs = set()
    for number in (1, 2):
        resumed = subprocess.run(
            [sys.executable, str(program), str(job), "--resume-acceptance", str(path)],
            capture_output=True,
            text=True,
            check=True,
            timeout=60,
        )
        (bench.root / f"recovered-command-{number}.json").write_text(resumed.stdout)
        result = json.loads(resumed.stdout)
        assert (
            result["current_eligible"]
            and result["round_id"] == checkpoint()[1]["review_round"]
        )
        assert all(
            row["label"] in {"resume-supplement", "read-supplement-anchor"}
            for row in result["calls"]
        )
        outputs = {row["stdout"] for row in result["calls"]}
        assert outputs and outputs.isdisjoint(seen_outputs)
        seen_outputs.update(outputs)
    assert verified_measurement == (process.read_bytes(), process.stat().st_mtime_ns)
    assert [r["label"] for r in bench.calls].count("supplement-acceptance") == 1
    assert len(choices) == 2 and state["deadline_epoch"] == bench.deadline


def test_unreached_supplement_is_reviewed_once_from_its_existing_process(
    workflow, monkeypatch
):
    """A real, complete observer run can end with no measured assertion."""
    bench, plan_id, entry, choices = setup_case(workflow, monkeypatch, "unreached")
    import workbench_supplement as supplement
    from workbench_behavior import file_hash, run_behavior

    old_rejection = "public behavior probe failed to return evidence"

    def legacy_boundary(*args, **kwargs):
        run_behavior(*args, **kwargs)
        # Preserve the old supervisor's refusal even when using the repaired observer wrapper.
        raise ValueError(old_rejection)

    with monkeypatch.context() as patch:
        patch.setattr(supplement, "run_behavior", legacy_boundary)
        with pytest.raises(ValueError, match=old_rejection):
            bench.stage(plan_id, entry)
    path = Path(entry["acceptance_supplements"][0]["attempt"])
    state = json.loads(path.read_bytes())
    assert state["phase"] == "incomplete" and state["reason"] == old_rejection
    directory = path.parent / "measurement"
    process, raw, execution = (
        directory / f for f in ("process.json", "probe.json", "execution.json")
    )
    record, result = (json.loads(f.read_bytes()) for f in (process, raw))
    assert record["exit_code"] == 2 and record["raw_sha256"] == file_hash(raw)
    assert result["candidate"] == state["candidate"] and result["passed"] is None
    assert len(result["checks"]) == 2 and all(
        c["kind"] == "unverified" and c["reason"] == "NameError"
        for c in result["checks"]
    )
    files = {f: (file_hash(f), f.stat().st_mtime_ns) for f in (raw, process, execution)}

    # Isolate damaged copies of the terminal evidence. The replay-only entry
    # must neither run the fixture again nor send bad rows to the reviewer.
    for damage in ("missing-process", "bad-execution", "missing-row"):
        clone = directory.with_name("control-" + damage)
        copytree(directory, clone)
        copied_process, copied_raw, copied_execution = (
            clone / f.name for f in (process, raw, execution)
        )
        command = dict(record, argv=[*record["argv"][:-1], str(copied_raw)])
        observed = json.loads(copied_execution.read_bytes())
        if damage == "bad-execution":
            observed.update(exit_code=7, output="")
        if damage == "missing-row":
            incomplete = result["checks"][:-1]
            copied_raw.write_text(json.dumps({**result, "checks": incomplete}))
            command["raw_sha256"] = file_hash(copied_raw)
            observed["output"] = "PUBLIC_OBSERVATIONS=" + json.dumps(incomplete) + "\n"
            observed["output_bytes"] = len(observed["output"].encode())
        copied_execution.write_text(json.dumps(observed))
        copied_process.write_text(json.dumps(command))
        if damage == "missing-process":
            copied_process.unlink()
        calls_before = len(bench.calls)
        with pytest.raises(ValueError):
            run_behavior(
                bench,
                entry["stage_id"],
                state["candidate"],
                state["spec"],
                receipt_dir=clone,
                replay_only=True,
            )
        assert len(bench.calls) == calls_before
    with pytest.raises(ValueError, match="incomplete|unverified|missing|not verified"):
        supplement.resume_stage_review(bench, entry, path)
    updated = json.loads(path.read_bytes())
    assert updated["phase"] == "completed" and not entry.get("acceptance")
    (review_call,) = (r for r in bench.calls if r["label"] == "supplement-acceptance")
    signed = json.loads(Path(review_call["stdout"]).read_bytes())["review"]
    assert signed["round_id"] == updated["review_round"]
    ledger = signed["acceptance_evidence"]
    assert not ledger["passed"] and not signed["current_eligible"]
    by_hash = {r["probe_sha256"]: r for r in ledger["required_probes"]}
    assert by_hash[state["spec"]["sha256"]]["status"] == "unverified"
    old_hash = entry["stage_acceptance_probe"]["sha256"]
    assert by_hash[old_hash]["status"] == "unverified"
    (criterion,) = ledger["rows"]
    assert criterion["status"] == "unverified" and not criterion["failed"]
    seen = [
        r["payload"]
        for r in cli.records(workflow.base / "acceptance-control-wire.jsonl")
        if r["kind"] == "review-input"
    ]
    assert len(seen) == 2
    evidence = seen[-1]["behavior_evidence"]
    assert evidence["prior_criterion_review"]["round_id"] == state["parent_round"]
    assert "No empty-input return was observed." in json.dumps(
        evidence["prior_criterion_review"]
    )
    assert all(c["name"] in json.dumps(seen[-1]) for c in result["checks"])
    assert "NameError" in json.dumps(seen[-1]["acceptance_evidence"])
    assert len(choices) == 2
    assert all(
        (file_hash(f), f.stat().st_mtime_ns) == original
        for f, original in files.items()
    )
    with pytest.raises(ValueError, match="incomplete|unverified|missing|not verified"):
        supplement.resume_stage_review(bench, entry, path)
    assert sum(c["label"] == "supplement-acceptance" for c in bench.calls) == 1
    assert sum(c["label"] == "behavior" for c in bench.calls) == 2
