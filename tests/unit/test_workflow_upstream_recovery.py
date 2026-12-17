"""Blind W cross-stage correction on a synthetic project and real Git/PM receipts."""

import hashlib
import json
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_project_cli as project_cli

synthetic_codex_auth_and_fake_environment = (
    project_cli.synthetic_codex_auth_and_fake_environment
)
document = project_cli.document
project = project_cli.project


@pytest.fixture
def recovery(monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[2] / "scripts/workflow_benchmark")
    )
    import workbench_recovery

    return workbench_recovery


def member(run, scope):
    return {
        "task_run_id": run,
        "task_input": {
            "card": {
                "id": "T-0001",
                "goal": "Parse the public scalar",
                "write_scope": scope,
                "acceptance_criteria": ["Return the same public types"],
                "deliverables": ["parser"],
            }
        },
    }


def review(path="core/parser.py"):
    return {
        "round_id": "review-2",
        "verification": "verified",
        "source_current": True,
        "assessment": {
            "status": "needs_rework",
            "groups": [
                {
                    "blocking": True,
                    "members": [
                        {
                            "finding": {
                                "side": "candidate",
                                "reference_status": "verified",
                                "severity": "P1",
                                "path": path,
                                "id": "public-example",
                                "line_start": 1,
                                "line_end": 1,
                                "title": "Wrong scalar",
                                "quote": "value = 2",
                                "impact": "Wrong output",
                                "rationale": "The public example needs one.",
                            }
                        }
                    ],
                }
            ],
        },
    }


@pytest.mark.parametrize(
    "path,overlap",
    [
        ("core/parser.py", True),
        ("ui/app.py", False),
        ("../core/parser.py", False),
        ("misc/unknown", False),
    ],
)
def test_unique_frozen_owner_required(recovery, path, overlap):
    upstream = member("source", ["core/**"])
    current = member("display", ["ui/app.py", *(["core/parser.py"] if overlap else [])])
    records = [("ingest", {"members": [upstream]}), ("report", {"members": [current]})]
    with pytest.raises(ValueError):
        recovery.unique_owner(records, "report", [path])


def test_blocking_findings_must_all_bind_one_current_candidate_owner(recovery):
    parents = [{"members": [member("a", ["core/**"]), member("b", ["ui/**"])]}]
    with pytest.raises(ValueError, match="multiple leaves"):
        recovery.unique_owner(
            [("upstream", parents[0])], "report", ["core/a.py", "ui/b.py"]
        )
    rejected = review()
    rejected["assessment"]["groups"][0]["members"][0]["finding"]["side"] = "baseline"
    with pytest.raises(ValueError, match="verified candidate"):
        recovery.review_evidence(rejected)
    rejected = review()
    rejected["source_current"] = False
    with pytest.raises(ValueError, match="current"):
        recovery.review_evidence(rejected)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def write_bound(path, value):
    data = json.dumps(value).encode() if not isinstance(value, bytes) else value
    path.write_bytes(data)
    return sha(data)


def failed_test(tmp_path):
    data = tmp_path / "data"
    root = data / "registered-test"
    logs = root / "logs" / "command-1"
    logs.mkdir(parents=True)
    checkout = root / "checkout"
    prep = root / "preparation.json"
    commit = "c" * 40
    preparation = write_bound(
        prep,
        {
            "candidate": {"commit": commit},
            "integration_id": "iid",
            "test_attempt": 1,
            "checkout": {"root": str(checkout)},
        },
    )
    stdout = logs / "stdout.bin"
    output = (
        f'  File "{checkout}/.multi-agent/public_check.py", line 20, in check\n'
        "tests/test_parser.py:23: in test_fixture\n"
        "core/parser.py:4: in parse\n"
        '  File "/outside/elsewhere.py", line 1, in unrelated\n'
        "  AssertionError: invalid scalar\n"
    ).encode()
    command = {"name": "registered", "executable": "python", "args": ["check.py"]}
    manifest = logs / "execution.json"
    file_hash = write_bound(
        manifest,
        {
            "candidate": commit,
            "integration_id": "iid",
            "test_attempt": 1,
            "preparation_sha256": preparation,
            "process_stopped": True,
            "command": command,
            "qualified": True,
            "actual_result": {"exit_code": 1},
            "logs": [{"path": str(stdout), "sha256": write_bound(stdout, output)}],
        },
    )
    result = {
        "preparation_path": str(prep),
        "preparation_sha256": preparation,
        "commands": [
            {
                "command": command,
                "exit_code": 1,
                "reported_exit_code": 1,
                "qualified": True,
                "process_stopped": True,
                "request_attempted": True,
                "request_settled": True,
                "manifest_path": str(manifest),
                "manifest_sha256": file_hash,
            }
        ],
    }
    test = {
        "status": "failed",
        "directory": str(root),
        "result": result,
        "attempt": 1,
        "candidate": {"commit": commit},
        "evidence_hash": "test-hash",
    }
    return (
        SimpleNamespace(data=data, job={"visible_command": ["python", "check.py"]}),
        SimpleNamespace(test=test, candidate=commit, integration_id="iid"),
        stdout,
    )


@pytest.mark.parametrize(
    "changed", ["none", "log", "command", "provider", "candidate", "checkout"]
)
def test_only_bound_public_failure_supplies_ownership(recovery, tmp_path, changed):
    bench, failure, stdout = failed_test(tmp_path)
    command = failure.test["result"]["commands"][0]
    if changed == "log":
        stdout.write_text("core/parser.py:1: in fake")
    elif changed == "command":
        bench.job["visible_command"] = ["different-command"]
    elif changed == "provider":
        command["request_settled"] = False
    elif changed == "candidate":
        failure.candidate = "stale"
    elif changed == "checkout":
        failure.test["directory"] = str(tmp_path)
    if changed != "none":
        with pytest.raises(ValueError):
            recovery.failed_command_evidence(bench, failure)
        return
    facts = recovery.failed_command_evidence(bench, failure)
    assert [row["path"] for row in facts] == ["core/parser.py"]
    assert facts[0]["log_sha256"] == sha(stdout.read_bytes())


def test_real_project_revise_preserves_failed_parent_and_rebinds_downstream(
    recovery, project, document, capsys, tmp_path, monkeypatch
):
    from workbench import Workbench

    monkeypatch.delenv("MULTI_AGENT_PROFILE", raising=False)
    repo, initial, data, _, _ = project
    document["stages"] = document["stages"][:2]
    goal = project_cli._confirm(capsys, project)
    monkeypatch.setenv("FAKE_RUNTIME_REPORT", json.dumps(document))
    plan = project_cli._invoke(
        capsys,
        data,
        "plan",
        goal["goal_id"],
        "--planner",
        "codex",
        "gpt-6.3-astra",
        "ultra",
        "--codex-bin",
        project_cli._planner(tmp_path, "codex"),
    )

    def commit(path, content):
        target = repo / path
        target.parent.mkdir(exist_ok=True)
        target.write_text(content)
        project_cli._git(repo, "add", path)
        project_cli._git(
            repo,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.org",
            "commit",
            "-qm",
            path,
            "--",
            path,
        )
        return project_cli._git(repo, "rev-parse", "HEAD")

    accepted = commit("core/parser.py", "value = 2\n")
    failed = commit("ui/display.py", "import core.parser\n")
    upstream = {
        "stage_id": "ingest",
        "baseline": initial,
        "integration_id": "accepted-parent",
        "acceptance": {
            "candidate": {"commit": accepted},
            "target_baseline": initial,
            "review_round_id": "upstream-round",
        },
    }
    downstream = {
        "stage_id": "classify",
        "stage_run_id": "first-stage-record",
        "baseline": accepted,
        "depends_on": ["ingest"],
        "leaves": [{"task_run_id": "first-downstream-run"}],
    }
    review_record = review()
    test = {"evidence_hash": "immutable-test", "candidate": {"commit": failed}}
    failure = SimpleNamespace(
        stage_id="classify",
        candidate=failed,
        integration_id="failed-integration",
        review=review_record,
        test=test,
    )
    stage_calls = []
    accepted_records = {}

    def cli(label, command, action, value, *options):
        if command == "project":
            return project_cli._invoke(capsys, data, action, value, *map(str, options))
        assert (command, action) == ("integration", "show")
        if value in accepted_records:
            return accepted_records[value]
        if value == "accepted-parent":
            return {
                "integration_id": value,
                "verification": "verified",
                "acceptance": upstream["acceptance"],
                "reviews": [{"round_id": "upstream-round", "verification": "verified"}],
                "candidate": {"commit": accepted},
                "members": [member("first-parser", ["core/**"])],
            }
        assert value == failure.integration_id
        return {
            "integration_id": value,
            "target_is_current": True,
            "verification": "verified",
            "acceptance": None,
            "superseded_by": None,
            "candidate": {"commit": failed},
            "test": test,
            "reviews": [review_record],
            "members": [member("display", ["ui/display.py"])],
        }

    def stage(revised_id, entry):
        # Synthetic implementations only. The PM graph, persisted revisions and Git parents are real.
        revised = project_cli._invoke(capsys, data, "show", revised_id)
        current = next(
            row
            for row in revised["document"]["stages"]
            if row["stage_id"] == entry["stage_id"]
        )
        assert current["depends_on"] == entry["depends_on"]
        assert entry["disable_auto_rework"]
        assert project_cli._git(repo, "rev-parse", "HEAD") == entry["baseline"]
        if not stage_calls:
            assert entry["baseline"] == failed
            assert entry["recovery_write_paths"] == ["core/parser.py"]
            assert (
                "first-parser" in current["approach"]
                and "Wrong scalar" in current["approach"]
            )
            result = commit("core/parser.py", "value = 1\n")
        else:
            assert entry["baseline"] == stage_calls[0][1]
            assert entry["depends_on"][-1] == stage_calls[0][0]
            result = commit("ui/display.py", "from core.parser import value\n")
        entry.update(
            integration_id=f"accepted-{len(stage_calls)}",
            acceptance={
                "candidate": {"commit": result},
                "target_baseline": entry["baseline"],
                "review_round_id": f"review-{len(stage_calls)}",
            },
        )
        accepted_records[entry["integration_id"]] = {
            "verification": "verified",
            "acceptance": entry["acceptance"],
            "reviews": [
                {
                    "round_id": entry["acceptance"]["review_round_id"],
                    "verification": "verified",
                }
            ],
        }
        stage_calls.append((entry["stage_id"], result))
        return result

    bench = Workbench.__new__(Workbench)
    bench.repo = repo
    bench.root = tmp_path
    bench.data = data
    bench.deadline = time.time() + 3600
    bench.stages = [upstream, downstream]
    bench.cli = cli
    bench.stage = stage
    bench.db = []
    upstream["rework"] = {"parent_integration": "budget-already-used"}
    with pytest.raises(ValueError, match="spent"):
        recovery.recover_stage(bench, plan["plan_id"], downstream, failure)
    assert stage_calls == []
    del upstream["rework"]
    revised_id, result = recovery.recover_stage(
        bench, plan["plan_id"], downstream, failure
    )
    assert (
        project_cli._invoke(capsys, data, "show", plan["plan_id"])["document"]
        == document
    )
    assert revised_id != plan["plan_id"] and result == stage_calls[1][1]
    assert stage_calls[1][0] == "classify" and len(stage_calls) == 2
    note = downstream["upstream_corrections"][0]
    assert note["parent_failure"]["leaves"] == [{"task_run_id": "first-downstream-run"}]
    assert note["parent_failure"]["candidate"] == failed
    assert note["parent_failure"]["review_round_id"] == "review-2"
    assert note["parent_failure"]["owner_task_run_id"] == "first-parser"
    assert upstream["upstream_recovery_for"] == stage_calls[0][0]
    assert bench.final_candidate(revised_id, initial) == result
    assert (repo / "README.md").read_text() == "different working-tree text\n"
    with pytest.raises(ValueError, match="already used"):
        recovery.recover_stage(bench, revised_id, downstream, failure)


def test_current_delivery_is_not_hidden_by_broad_earlier_permission(recovery):
    path = "core/parser.py"
    current = member("fixed", [path]) | {"delivery": {"changed_paths": [path]}}
    broad = member("broad", ["core/**"])
    records = [("down", {"members": [current]}), ("up", {"members": [broad]})]
    assert recovery.unique_owner(records, "down", [path], include_current=True) == (
        "down",
        current,
    )
    current["delivery"]["changed_paths"] = []
    with pytest.raises(ValueError):
        recovery.unique_owner(records, "down", [path], include_current=True)
    current["delivery"]["changed_paths"] = [path]
    records[0][1]["members"].append(member("overlap", [path]))
    with pytest.raises(ValueError):
        recovery.unique_owner(records, "down", [path], include_current=True)
