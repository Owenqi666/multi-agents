"""Finding-scoped selections run against publicly exported, immutable candidate trees."""

import hashlib
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_task_workflow_cli as cli


@pytest.fixture(autouse=True)
def scripts(monkeypatch):
    monkeypatch.syspath_prepend(str(cli.REPOSITORY / "scripts/workflow_benchmark"))


def selection():
    return {
        "python": (
            "def example():\n    from service import total\n    total([2, 3])\n"
            "def empty():\n    from service import total\n    total([])\n"
        ),
        "observations": [
            {
                "id": key,
                "action": action,
                "file": "service.py",
                "function": "total",
                "path": [],
                "select": "first",
                "expected_json": expected,
            }
            for key, action, expected in (
                ("sum", "example", "5"),
                ("empty", "empty", "0"),
            )
        ],
        "finding_observations": {"bad-total": ["sum"]},
        "control_observations": ["empty"],
    }


@pytest.mark.parametrize(
    "incorrect",
    [
        {"finding_observations": {"another-finding": ["sum"]}},
        {"finding_observations": {"bad-total": []}},
        {"finding_observations": {"bad-total": ["unknown"]}},
        {"finding_observations": {"bad-total": ["sum", "sum"]}},
        {"control_observations": ["sum", "empty"]},
        {"control_observations": []},
        {"actual": 0},
    ],
)
def test_repair_selection_rejects_unregistered_targets_controls_and_answers(incorrect):
    from workbench_acceptance_author import _repair_selection

    with pytest.raises(ValueError):
        _repair_selection({**selection(), **incorrect}, ["bad-total"])


@pytest.mark.skipif(
    sys.platform != "darwin", reason="uses the benchmark public Seatbelt"
)
def test_one_readonly_selection_and_same_frozen_probe_before_after(
    tmp_path, monkeypatch
):
    from public_runtime import clean_python
    from workbench import Workbench
    from workbench_acceptance_author import authored_repair_probe
    from workbench_behavior import run_behavior

    from multi_agent.adapters import project_planner

    repo = tmp_path / "repo"
    repo.mkdir()
    cli.git(repo, "init", "-q")
    test = repo / "test_public.py"
    test.write_text("def test_total():\n    assert True\n")
    (repo / "fixture-link").symlink_to("service.py")
    (repo / "service.py").write_text("def total(items): return 0\n")
    cli.git(repo, "add", ".")
    cli.git(repo, "commit", "-qm", "original public contract")
    baseline = cli.git(repo, "rev-parse", "HEAD")
    original_test_hash = hashlib.sha256(test.read_bytes()).hexdigest()
    test.write_text("def test_total():\n    assert False\n")
    cli.git(repo, "commit", "-qam", "reviewed candidate")
    broken = cli.git(repo, "rev-parse", "HEAD")
    (repo / "service.py").write_text("def total(items): return sum(items)\n")
    cli.git(repo, "commit", "-qam", "repaired candidate")
    fixed = cli.git(repo, "rev-parse", "HEAD")

    runtime = clean_python(tmp_path)
    bench = Workbench(
        {
            "repo": repo,
            "state_dir": tmp_path,
            "deadline_epoch": time.time() + 600,
            "baseline": baseline,
            "python": sys.executable,
            "visible_command": [str(runtime), "-ISB"],
            "runtime_read_paths": [str(runtime.parent.parent)],
            "forbidden_runtime_paths": [],
            "claude_bin": "unused",
            "codex_bin": "unused",
        }
    )
    bench.data.mkdir()
    workflow = {"stage_id": "totals", "workflow": ["Use public service.total."]}
    entry = {"stage_id": "totals", "stage_workflow": workflow}
    member = {
        "task_input": {
            "card": {"write_scope": ["service.py"], "goal": "Sum supplied values."}
        }
    }
    findings = [{"id": "bad-total", "path": "service.py", "title": "Incorrect total"}]
    failure = SimpleNamespace(
        candidate=broken, integration_id="integration", review={"round_id": "round"}
    )
    calls = []

    async def select(request, **turn):
        calls.append(turn["role"])
        assert (request.provider, request.model, request.effort) == (
            "codex",
            "gpt-6.3-astra",
            "ultra",
        )
        assert 300 < turn["timeout"] <= 600
        ctx = turn["cwd"]
        facts = json.loads((ctx / "planning-input.json").read_bytes())
        assert (
            facts["original_card"],
            facts["current_findings"],
            facts["candidate"],
            facts["stage_workflow"],
        ) == (member["task_input"]["card"], findings, broken, workflow)
        assert (ctx / "source/service.py").read_text() == "def total(items): return 0\n"
        assert (
            not (ctx / "source/.git").exists()
            and not (ctx / "source/fixture-link").is_symlink()
        )
        schema = turn["output_schema"]["properties"]
        assert schema["finding_observations"]["required"] == ["bad-total"]
        assert "actual" not in schema["observations"]["items"]["properties"]
        design = selection()
        design["observations"].append(
            {
                "id": "original-node",
                "action": "",
                "file": "test_public.py",
                "function": "test_total",
                "path": [],
                "select": "pytest",
                "expected_json": '"passed"',
            }
        )
        design["control_observations"].append("original-node")
        return turn["parse_output"](design), None, {"session_id": "offline-adapter"}

    monkeypatch.setattr(project_planner, "_run_project_turn", select)
    spec = authored_repair_probe(bench, entry, failure, member, findings)
    assert spec["finding_ids"] == ["bad-total"] and spec["finding_observations"] == {
        "bad-total": ["sum"]
    }
    assert spec["control_observations"] == ["empty", "original-node"]
    declarations = json.loads(Path(spec["argv"][5]).read_bytes())
    assert declarations[-1]["public_test_sha256"] == original_test_hash
    for candidate, expected_pass, actual in ((broken, False, 0), (fixed, True, 5)):
        packet = run_behavior(bench, "totals", candidate, spec)
        checks = {
            r["name"]: r
            for r in json.loads(Path(packet["path"]).read_bytes())["checks"]
        }
        assert packet["passed"] is expected_pass
        assert (
            checks["sum"]["actual"] == actual
            and checks["sum"]["passed"] is expected_pass
        )
        assert checks["empty"]["actual"] == 0 and checks["empty"]["passed"] is True
        assert checks["original-node"]["kind"] == "unverified"
    assert authored_repair_probe(bench, entry, failure, member, findings) == spec
    with pytest.raises(ValueError, match="frozen selection inputs changed"):
        authored_repair_probe(
            bench, entry, failure, member, [{**findings[0], "title": "changed"}]
        )
    assert calls == ["targeted public regression"]


@pytest.mark.parametrize(
    "release", ["previous", "f09", "r01-r02", "r04", "rerun4", "pre-observer-fix"]
)
def test_selection_only_registers_current_observer_but_sealed_legacy_is_read_only(
    tmp_path, monkeypatch, release
):
    import workbench_acceptance_author as author
    from workbench_acceptance_author import (
        LEGACY_OBSERVER_SHA256,
        RETIRED_OBSERVERS,
        author_stage,
        observer_launcher,
    )
    from workbench_behavior import file_hash, run_behavior

    tag = "4" * 32
    root = tmp_path / ("behavior-author-" + tag)
    ctx = root / "context"
    ctx.mkdir(parents=True)
    card = {"id": "T-0001", "goal": "sum the public inputs"}
    candidate = "1" * 40
    inputs = {
        "candidate": candidate,
        "problem": "sum the inputs",
        "cards": [card],
        "criteria": [],
    }
    (ctx / "planning-input.json").write_text(json.dumps(inputs))
    design = selection()
    design = {
        "python": design["python"],
        "observations": design["observations"],
        "coverage": [],
    }
    (root / "selection.json").write_text(json.dumps(design))
    bench = SimpleNamespace(
        data=tmp_path,
        repo=tmp_path / "candidate-repository",
        job={"python": sys.executable, "problem_statement": inputs["problem"]},
    )
    integrated = {
        "candidate": {"commit": candidate},
        "integration_id": "total",
        "members": [{"task_input": {"card": card}}],
    }

    def read():
        return author_stage(bench, {"stage_id": "sum"}, integrated, [], tag=tag)[0]

    def once(bench, directory):
        runtime = directory / "runtime.json"
        with runtime.open("x") as f:
            f.write('{"neutral": true}')
        return runtime

    monkeypatch.setattr(author, "freeze_public_runtime", once)
    current = read()
    runner = Path(author.__file__).with_name("acceptance_observer.py")
    assert current["files"][str(runner)] == file_hash(runner) != LEGACY_OBSERVER_SHA256
    # The previous release wrote this launcher shape. Its observer path may have since been upgraded.
    retired = {
        "previous": LEGACY_OBSERVER_SHA256,
        "f09": "7961662187a4fd8825bf1012d7253719eaa72a553d15d0f5e0c6a07081353043",
        "r01-r02": "68a572a5e8c00a9725d1c595ff5a053a13bc80b89bbcc0bfb4c554b3a4a10434",
        "r04": "4efa9d543ed6839928ee17076ff969d238d0b33e3583fb93d29e36eb0df8a031",
        "rerun4": "0d99264d6f225edef6362eaf22dcf4b39c0f7e93ba244082c22cf8ae5cbd4b21",
        "pre-observer-fix": "5cf023d01b458b24f233f601b5462d1d810977f4a6aa176e2f5e999af74dbe76",
    }[release]
    assert retired in RETIRED_OBSERVERS
    legacy_files = {**current["files"], str(runner): retired}
    launcher = Path(current["argv"][1])
    launcher.write_text(observer_launcher(legacy_files, runner))
    expected = {**current, "files": legacy_files, "sha256": file_hash(launcher)}

    def files():
        return {
            p.name: (file_hash(p), p.stat().st_ino, p.stat().st_mtime_ns)
            for p in root.iterdir()
            if p.is_file()
        }

    before = files()
    assert read() == expected and files() == before
    with pytest.raises(
        ValueError,
        match="archived observer requires its original public process receipt",
    ):
        run_behavior(bench, "sum", candidate, expected)
    runtime = root / "runtime.json"
    runtime.write_text('{"neutral": false}')
    changed = files()
    with pytest.raises(ValueError, match="frozen public probe"):
        read()
    assert files() == changed
    launcher.unlink()
    partial = files()
    with pytest.raises(ValueError, match="incomplete frozen public probe"):
        read()
    assert files() == partial
