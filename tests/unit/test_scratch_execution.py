"""Exercise actual scratch file delivery via the project CLI and the OS read-only checks."""

import hashlib
import json
import os
import sys
from pathlib import Path

import pytest
import test_task_workflow_cli as helpers
from test_project_stage import _planned_project

from multi_agent.cli.scratch_checks import run_scratch_checks
from multi_agent.cli.scratch_execution import read_scratch_delivery
from multi_agent.cli.scratch_files import check_scope, inspect_files, publish_file
from multi_agent.core.tasks import NamedCommand
from multi_agent.store.project_store import ProjectStore

workflow = helpers.workflow


@pytest.mark.skipif(
    sys.platform != "darwin", reason="exercises the read-only macOS Seatbelt checker"
)
@pytest.mark.parametrize(
    "case", ["delivered", "out_of_scope", "baseline_failed", "scanner_failed"]
)
def test_scratch_leaf_cli_confines_publication_and_scanner(workflow, case):
    invalid_output = case == "out_of_scope"
    successful = case in ("delivered", "baseline_failed")
    repo = workflow.repository
    original = (repo / "frontend/status.js").read_bytes()
    outside = workflow.base / "outside-marker"
    outside.write_text("protected")
    config = workflow.rules
    config["default_implementation"] = {
        k: v for k, v in config["implementation"][0].items() if k != "paths"
    }
    config["commands"]["test"] = {
        "executable": str(Path(sys.executable).resolve()),
        "args": [
            "-ISB",
            "-c",
            f"print('actual baseline command'); raise SystemExit({7 if case == 'baseline_failed' else 0})",
        ],
    }
    (repo / ".multi-agent/rules.yaml").write_text(json.dumps(config))
    helpers.git(repo, "add", ".")
    helpers.git(repo, "commit", "-qm", "Freeze read-only baseline check")
    workflow.baseline = helpers.git(repo, "rev-parse", "HEAD")
    plan = _planned_project(workflow)
    transport = workflow.base / "bin/codex-transport.py"
    transport.write_text(
        transport.read_text().replace(
            'name = "model-2" if "cursor" in params else "model-1"',
            'name = "model-1" if "cursor" in params else "gpt-6.2-sol"',
        )
    )
    card = {
        "id": "T-0221",
        "goal": "Inventory the frozen source without editing it",
        "write_scope": ["tools/scanner.py"],
        "write_scope_root": "stage_scratch",
        "test_refs": ["test"],
    }
    splitter = helpers.executable(
        workflow, "codex", "stage-delegate", split_cards=[card]
    )
    script = f"""
from pathlib import Path
import sys
source=Path(sys.argv[1])
assert 'initial' in (source/'frontend/status.js').read_text()
for protected in (source/'frontend/status.js', Path({str(repo / "frontend/status.js")!r}), Path({str(outside)!r})):
    try:
        protected.write_text('changed')
    except PermissionError:
        continue
    raise RuntimeError(f'Unexpected write to {{protected}}')
print('source and outside writes denied')
"""
    if case == "scanner_failed":
        script += "raise SystemExit(4)\n"
    response = {
        "artifacts": [
            {
                "path": "../outside-marker" if invalid_output else "tools/scanner.py",
                "content": script,
            }
        ],
        "run_scripts": [] if invalid_output else ["tools/scanner.py"],
    }
    claude = helpers.executable(
        workflow, "claude", "stage-delegate", scratch_response=response
    )
    common = ("--data-dir", workflow.base, "project", "stage")
    stage = helpers.successful(
        *common,
        "start",
        plan["plan_id"],
        "write",
        "--mode",
        "delegate",
        "--stage-scratch",
        "--codex-bin",
        splitter,
        "--claude-bin",
        claude,
        "--timeout",
        "20",
        "--grace",
        "0.2",
    )
    args = (
        *common,
        "leaf",
        stage["stage_run_id"],
        card["id"],
        "--implementation",
        "claude-code",
        "claude-sonnet-5-5",
        "high",
    )
    leaf = helpers.successful(*args, code=0 if successful else 1)
    delivery = leaf["scratch_delivery"]
    files = Path(delivery["root"])
    assert not files.is_relative_to(repo)
    assert delivery["verified"] is successful
    assert leaf["candidate"] is None and leaf["task_run_id"] is None
    assert (
        outside.read_text() == "protected"
        and (repo / "frontend/status.js").read_bytes() == original
    )
    assert helpers.git(repo, "status", "--porcelain") == ""
    if invalid_output:
        assert not list(files.iterdir()) and len(delivery["checks"]) == 1
        assert "write_scope" in str(delivery["error"])
    else:
        assert (files / "tools/scanner.py").read_text() == script
        assert [a["path"] for a in delivery["artifacts"]] == card["write_scope"]
        assert [test["exit_code"] for test in delivery["checks"]] == [
            7 if case == "baseline_failed" else 0,
            4 if case == "scanner_failed" else 0,
        ]
        assert delivery["checks_passed"] is (case == "delivered")
        assert all(test["run_status"] == "exited" for test in delivery["checks"])
        assert (
            delivery["artifacts"][0]["sha256"]
            == hashlib.sha256(script.encode()).hexdigest()
        )
        assert delivery["checks"][0]["output"] == "actual baseline command\n"
        assert delivery["checks"][1]["output"] == "source and outside writes denied\n"
    assert (
        helpers.successful(*args, code=0 if successful else 1)["scratch_delivery"]
        == delivery
    )
    wire = [
        x
        for x in helpers.records(workflow.base / "stage-delegate-wire.jsonl")
        if x["kind"] == "scratch-delivery"
    ]
    assert len(wire) == 1 and wire[0]["tools"] == "Read,Grep,Glob"
    assert "actual baseline command" in wire[0]["prompt"]
    if case == "baseline_failed":
        assert '"exit_code":7' in wire[0]["prompt"]
    if case == "delivered":
        assert all(
            hashlib.sha256(Path(log["path"]).read_bytes()).hexdigest() == log["sha256"]
            for log in delivery["runtime"]["logs"]
        )
        db = workflow.base / "reviews.sqlite3"
        ref = leaf["planning_run_id"]
        common_args = [
            "--database",
            db,
            "--repository",
            repo,
            "--directory",
            workflow.base / "forbidden-run",
        ]
        for operation, ids in (
            ("run", [ref]),
            ("run-batch", [ref, stage["planning_run_id"]]),
        ):
            refused = helpers.module_cli("task", operation, *ids, *common_args)
            assert (
                refused.returncode
                and "through the owning project stage" in refused.stderr
            )
        with ProjectStore(db) as store:
            assert store.load_planning(ref).bound_task_run_id is None
            (files / "tools/scanner.py").chmod(0o600)
            (files / "tools/scanner.py").write_text("replacement")
            with pytest.raises(ValueError, match="artifacts changed"):
                read_scratch_delivery(store, ref)
        assert not list(workflow.base.glob("forbidden-run*"))


def test_scratch_file_binding_rejects_link_or_replaced_roots(tmp_path):
    root = tmp_path / "files"
    root.mkdir()
    elsewhere = tmp_path / "other"
    elsewhere.mkdir()
    (root / "alias").symlink_to(elsewhere, target_is_directory=True)
    with pytest.raises(OSError):
        publish_file(root, "alias/file", b"x")
    assert not list(elsewhere.iterdir())
    (root / "alias").unlink()
    fn = elsewhere / "original"
    fn.write_bytes(b"data")
    os.link(fn, root / "shared")
    with pytest.raises(ValueError, match="regular file"):
        inspect_files(root, ("shared",))
    identity = (root.stat().st_dev, root.stat().st_ino)
    root.rename(tmp_path / "original-root")
    root.mkdir()
    with pytest.raises(ValueError, match="identity"):
        publish_file(root, "unbound", b"x", identity)
    for name in ("../escape", "/absolute", "folder/*", "a//b", "a/../b", r"bad\slash"):
        with pytest.raises(ValueError, match="relative"):
            check_scope((name,))


@pytest.mark.skipif(
    sys.platform != "darwin", reason="exercises the read-only macOS Seatbelt checker"
)
def test_unfinished_scratch_check_is_distinct_from_a_failed_baseline(tmp_path):
    root = tmp_path.resolve()
    command = NamedCommand(
        "wait", sys.executable, ("-ISB", "-c", "import time; time.sleep(30)")
    )
    (result,) = run_scratch_checks([command], [], source=root, files=root, timeout=0.3)
    assert result["run_status"] == "timed_out" and result["exit_code"] != 0


@pytest.mark.skipif(
    sys.platform != "darwin", reason="uses the actual read-only macOS sandbox"
)
@pytest.mark.parametrize(
    "case",
    [
        "generated",
        "substituted",
        "invalid_json",
        "scanner_error",
        "environment_only",
        "scanner_only",
    ],
)
def test_reviewed_host_outputs_have_real_bytes_and_probes(workflow, case, monkeypatch):
    # Use the benchmark's normal clean relocatable interpreter without external data.
    monkeypatch.syspath_prepend(str(helpers.REPOSITORY / "scripts/workflow_benchmark"))
    from public_runtime import clean_python

    public = clean_python(workflow.base)
    library = workflow.base / "frozen-public-libraries"
    library.mkdir()
    (library / "observed_fixture.py").write_text("SOURCE = 'public dependency'\n")
    repo = workflow.repository
    (repo / ".multi-agent/public.json").write_text(
        json.dumps({"test_libraries": str(library)})
    )
    config = workflow.rules
    config["default_implementation"] = {
        k: v for k, v in config["implementation"][0].items() if k != "paths"
    }
    config["commands"]["public"] = {
        "executable": str(public),
        "args": [
            "-ISB",
            "-c",
            "import os;os.write(1,b'public baseline\\xff\\n');raise SystemExit(3)",
        ],
    }
    (repo / ".multi-agent/rules.yaml").write_text(json.dumps(config))
    helpers.git(repo, "add", ".")
    helpers.git(repo, "commit", "-qm", "Bind public interpreter and libraries")
    workflow.baseline = helpers.git(repo, "rev-parse", "HEAD")
    plan = _planned_project(workflow)
    transport = workflow.base / "bin/codex-transport.py"
    transport.write_text(
        transport.read_text().replace(
            'name = "model-2" if "cursor" in params else "model-1"',
            'name = "model-1" if "cursor" in params else "gpt-6.2-sol"',
        )
    )
    environment = case != "scanner_only"
    scanner = case != "environment_only"
    card = {
        "id": "T-0221",
        "goal": "Audit frozen source",
        "write_scope": (["scan.py", "scan.json"] if scanner else [])
        + (["public.log", "environment.md"] if environment else []),
        "write_scope_root": "stage_scratch",
        "test_refs": ["public"] if environment else [],
    }
    splitter = helpers.executable(
        workflow, "codex", "stage-delegate", split_cards=[card]
    )
    payload = b' { "n": 1 } \r\n'
    script = (
        "import os,sys\nos.write(2,b'separate diagnostics')\nos.write(1,"
        + repr(payload if case != "invalid_json" else b"not json")
        + ")\n"
    )
    if case == "scanner_error":
        script += "raise SystemExit(17)\n"
    files = [{"path": "scan.py", "content": script}] if scanner else []
    if case == "substituted":
        files.append({"path": "scan.json", "content": '{"fabricated":true}'})
    response = {
        "artifacts": files,
        "environment_notes": "Source contains the observed fixture.",
        "probes": [
            {"kind": "import", "subject": "observed_fixture", "preload": []},
            {"kind": "import", "subject": "missing_test_module", "preload": []},
            {"kind": "executable", "subject": "true", "preload": []},
        ],
    }
    if not environment:
        response = {"artifacts": files}
    claude = helpers.executable(
        workflow, "claude", "stage-delegate", scratch_response=response
    )
    base = ("--data-dir", workflow.base, "project", "stage")
    stage = helpers.successful(
        *base,
        "start",
        plan["plan_id"],
        "write",
        "--mode",
        "delegate",
        "--stage-scratch",
        "--codex-bin",
        splitter,
        "--claude-bin",
        claude,
        "--timeout",
        "20",
        "--grace",
        "0.2",
    )
    leaf = (*base, "leaf", stage["stage_run_id"], card["id"])
    review = helpers.successful(
        *leaf,
        "--implementation",
        "claude-code",
        "claude-sonnet-5-5",
        "high",
        "--review-only",
    )
    with ProjectStore(workflow.base / "reviews.sqlite3") as store:
        reviewed = store.load_planning(review["planning_run_id"])
        card_hash = reviewed.card.task_hash
    contract_path = workflow.base / "contract.json"
    contract_path.write_text(
        json.dumps(
            {
                "stage_run_id": stage["stage_run_id"],
                "card_id": card["id"],
                "card_hash": card_hash,
                "runtime_read_paths": [str(public.parent.parent), str(library)],
                "command": "public",
                "command_log": "public.log" if environment else None,
                "environment_report": "environment.md" if environment else None,
                "scanner": {"script": "scan.py", "stdout": "scan.json"}
                if scanner
                else None,
            }
        )
    )
    contract_path.chmod(0o600)
    expected = int(case not in ("generated", "environment_only", "scanner_only"))
    receipt = helpers.successful(
        *leaf, "--scratch-contract", contract_path, code=expected
    )["scratch_delivery"]
    path = Path(receipt["root"])
    by_name = receipt["publication_sources"]
    if environment:
        assert (path / "public.log").read_bytes() == b"public baseline\xff\n"
        assert (
            by_name["public.log"]["sha256"] == receipt["checks"][0]["combined_sha256"]
        )
        assert (path / "public.log").stat().st_mode & 0o222 == 0
    context = receipt["implementation_context"]
    assert Path(context["path"]).parent == path.parent
    assert Path(context["path"]) != Path(context["reviewed"]["path"])
    assert (Path(context["path"]) / "task-card.json").stat().st_ino != (
        Path(context["reviewed"]["path"]) / "task-card.json"
    ).stat().st_ino
    if expected:
        assert not receipt["verified"] and not (path / "scan.json").exists()
        assert "scan.json" not in by_name
        if case == "scanner_error":
            assert receipt["checks"][1]["exit_code"] == 17
    else:
        assert receipt["verified"] and receipt["checks_passed"] is (not environment)
        scan = 1 if environment else 0
        if scanner:
            assert (path / "scan.json").read_bytes() == payload
            assert (path / "scan.json").stat().st_mode & 0o222 == 0
            assert (
                by_name["scan.json"]["sha256"]
                == hashlib.sha256(payload).hexdigest()
                == receipt["checks"][scan]["stdout_sha256"]
            )
            assert (
                receipt["checks"][scan]["stderr_sha256"]
                == hashlib.sha256(b"separate diagnostics").hexdigest()
            )
        assert all(
            test["executed_argv"][0] == str(public) for test in receipt["checks"]
        )
        if environment:
            assert receipt["checks"][0]["exit_code"] == 3
            observed = (path / "environment.md").read_text()
            assert (
                str(library / "observed_fixture.py") in observed
                and "ModuleNotFoundError" in observed
                and "/usr/bin/true" in observed
            )
            assert by_name["environment.md"]["checks"] == (
                [0, 2, 3, 4] if scanner else [0, 1, 2, 3]
            )
    assert helpers.successful(*leaf, code=expected)["scratch_delivery"] == receipt
    if case == "scanner_only":
        (path / "scan.json").chmod(0o600)
        with (
            ProjectStore(workflow.base / "reviews.sqlite3") as store,
            pytest.raises(ValueError, match="mode changed"),
        ):
            read_scratch_delivery(store, review["planning_run_id"])
