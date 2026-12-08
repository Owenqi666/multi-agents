"""A native reviewer transport can request and read a host check without editing the delivery."""

import asyncio
import json
import shutil
import sys
import time
from importlib.util import find_spec
from pathlib import Path

import pytest
import test_owner_reviewer_gate as gate
import test_project_cli as projects
import test_project_owner as owners
import test_runtime as runtime

from multi_agent.cli import project_owner

project = projects.project
synthetic_codex_auth_and_fake_environment = (
    runtime.synthetic_codex_auth_and_fake_environment
)


@pytest.mark.parametrize(
    "registered", [False, True], ids=["project-rules", "benchmark-config"]
)
def test_reviewer_requests_and_reads_frozen_candidate_check(
    project, tmp_path, capsys, monkeypatch, registered
):
    repo, _, data, goals, capture = project
    command = [str(Path(sys.executable).resolve()), "-V"]
    # Grant this fixture's public pytest dependencies without granting the workbench environment.
    libraries = tmp_path / "public-libraries"
    libraries.mkdir()
    for name in ("pytest", "_pytest", "iniconfig", "packaging", "pluggy", "pygments"):
        source = Path(find_spec(name).origin).parent
        shutil.copytree(
            source, libraries / name, ignore=shutil.ignore_patterns("__pycache__")
        )
    shutil.copy(Path(find_spec("py").origin), libraries / "py.py")
    if not registered:
        directory = repo / ".multi-agent"
        directory.mkdir()
        (directory / "rules.yaml").write_text(
            json.dumps(
                {
                    "version": 1,
                    "commands": {
                        "python": {"executable": command[0], "args": command[1:]}
                    },
                    "protected_paths": [".multi-agent/**"],
                    "implementation": [],
                }
            )
        )
    (repo / "allocation.py").write_text("def remaining(n):\n    return n\n")
    (repo / "test_contract.py").write_text(
        "from allocation import remaining\ndef test_zero(): assert remaining(0) == 0\n"
    )
    projects._git(repo, "add", ".")
    projects._git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=t@localhost",
        "commit",
        "-qm",
        "register project",
    )
    baseline = projects._git(repo, "rev-parse", "HEAD")
    project = repo, baseline, data, goals, capture
    gid = projects._confirm(capsys, project)["goal_id"]
    finding = "A used portion must be excluded when computing the remaining allocation."
    cli = Path(runtime.fake(tmp_path, "codex"))
    marker = '    elif method == "turn/start":\n'
    behavior = {
        "python": "from allocation import remaining\ndef exercise():\n    remaining(2)",
        "observations": [
            {
                "id": "partial",
                "action": "exercise",
                "file": "allocation.py",
                "function": "remaining",
                "path": [],
                "select": "last",
                "expected_json": "1",
            }
        ],
    }
    wire = (
        """
        import hashlib
        text = params["input"][0]["text"]
        task = json.loads(text.rsplit("\\n", 1)[-1])
        assert task["revision_review"]["findings"] == [FINDING]
        assert "incremental diff" in text and "user-visible branches and combinations" in text
        assert "existing assertions have not established" in text and "concrete call path" in text
        assert "only what its assertions check" in text
        patch = Path(task["revision_review"]["diff"]["file"]).read_text()
        assert "return max(0, n)" in patch
        runs = json.loads(Path(task["selected_public_tests"]["file"]).read_bytes())["runs"]
        [evidence] = [run["result"] for run in runs]
        assert evidence["status"] == "passed" and evidence["candidate"] == task["candidate"]
        versions = evidence["test_sources"]
        for file, detail in versions.items():
            path = Path(detail["review_file"])
            assert hashlib.sha256(path.read_bytes()).hexdigest() == detail["file_sha256"]
            assert not (path.stat().st_mode & 0o222)
        assert versions["test_contract.py"]["review_file"] == "source/baseline/test_contract.py"
        early = Path(versions["test_routine.py"]["review_file"])
        assert early.parent.name == "selected-test-sources" and "assert remaining(3) == 3" in early.read_text()
        assert sorted(early.parent.iterdir()) == [early]
        assert "assert remaining(3) == 3" not in Path("source/candidate/test_routine.py").read_text()
        assert {phase["nodeid"] for c in evidence["checks"] for phase in c["observation"]["phase_results"]
                if phase.get("call") == "passed"} == {"test_contract.py::test_zero", "test_routine.py::test_routine", "test_routine.py::test_empty"}
        mailbox = Path("public-test-requests")
        policy = tomllib.loads((Path(os.environ["CODEX_HOME"]) / "config.toml").read_text())
        fs = policy["permissions"][policy["default_permissions"]]["filesystem"]
        assert fs[str(Path.cwd())] == "read"
        assert {p for p, access in fs.items() if access == "write"} == {str(mailbox.resolve())}
        assert fs[DB_PARENT] == "deny" and fs[SOURCE] == "deny"
        request = {"finding": 1, "boundary": "Two units allocated, one already used; expect one remaining.", "selection": DESIGN}
        (mailbox / ".workflow-public-test-selection-partial").write_text(json.dumps(request))
        (mailbox / ".workflow-public-test-request-partial").touch()
        result = mailbox / ".workflow-public-test-result-partial"
        until = time.monotonic() + 10
        while not result.exists() and time.monotonic() < until:
            time.sleep(0.01)
        observed = json.loads(result.read_bytes())
        assert observed["candidate"] == task["candidate"] and observed["exit_code"] == 1
        assert observed["checks"][0]["actual"] == 2 and observed["finding"] == FINDING
        assert "runtime" not in observed
        report = {"outcome":"needs_work","summary":"Read actual remaining: 2","findings":[FINDING]}
    """.replace("FINDING", repr(finding))
        .replace("DESIGN", repr(behavior))
        .replace("DB_PARENT", repr(str(data)))
        .replace("SOURCE", repr(str(repo)))
    )
    cli.write_text(cli.read_text().replace(marker, marker + wire.rstrip() + "\n"))
    native = project_owner._turn

    def provide(role, args, cwd, folder, prompt, schema, workspace=None):
        if workspace:
            (cwd / "allocation.py").write_text(
                "def remaining(n):\n    return n+1\n"
                if folder.name == "run-1"
                else "def remaining(n):\n    return max(0, n)\n"
            )
            if folder.name == "run-2":
                (cwd / "test_contract.py").write_text("# baseline case moved\n")
                source_test = cwd / "test_routine.py"
                source_test.write_text(
                    "from allocation import remaining\n"
                    "def test_routine(): assert remaining(3) == 3\n"
                    "def test_empty(): assert remaining(0) == 0\n"
                )
                observed = asyncio.run(
                    gate.request(
                        args._public_test_bridge,
                        "routine",
                        {
                            "pytest": [
                                "test_contract.py::test_zero",
                                "test_routine.py",
                            ],
                            "candidate_tests": ["test_routine.py"],
                        },
                        owner=True,
                    )
                )
                assert observed["status"] == "passed", observed
                source_test.write_text("# earlier assertions moved\n")
            return (
                {
                    "status": "delivered",
                    "summary": "Adjusted remaining",
                    "support_requests": [],
                },
                None,
                {},
            )
        if folder.name == "review-1":
            return (
                {"outcome": "needs_work", "summary": finding, "findings": [finding]},
                None,
                {},
            )
        return native(role, args, cwd, folder, prompt, schema, workspace)

    monkeypatch.setattr(project_owner, "_turn", provide)
    opts = [
        "--implementation",
        "codex",
        "model-1",
        "high",
        "--codex-bin",
        str(cli),
        "--runtime-read-path",
        str(libraries),
    ]
    if registered:
        policy = tmp_path / "registered.json"
        policy.write_text(
            json.dumps(
                {
                    "repo": str(repo),
                    "baseline": baseline,
                    "visible_command": command,
                    "runtime_read_paths": [str(libraries)],
                    "protected_paths": [],
                    "forbidden_runtime_paths": [],
                    "deadline_epoch": time.time() + 60,
                }
            )
        )
        opts += ["--public-test-config", str(policy)]
    review = [
        "--seat",
        "codex",
        "model-2",
        "high",
        "--codex-bin",
        str(cli),
        "--timeout",
        "20",
    ]
    owners.sh(project, capsys, gid, "run", *opts)
    assert owners.sh(project, capsys, gid, "review", *review)["status"] == "needs_work"
    revised = owners.sh(project, capsys, gid, "run", *opts)
    # A dirty operator checkout is never a source of behavior measurements.
    (repo / "allocation.py").write_text("def remaining(n):\n    return 1\n")
    verdict = owners.sh(project, capsys, gid, "review", *review)
    assert verdict["review"]["summary"] == "Read actual remaining: 2", verdict
    receipt = Path(verdict["review"]["receipt"]).parent / "public-tests/001.json"
    measured = json.loads(receipt.read_bytes())
    assert (
        measured["selection"] == behavior
        and measured["finding_review_id"] == "review-1"
    )
    assert (
        measured["candidate"] == revised["candidate"] and measured["runtime"]["python"]
    )
    assert measured["checks"][0]["actual"] == 2
