"""A native owner transport requests real, registered commands while its edits are pending."""

import hashlib
import json
import sys
import time
from pathlib import Path

import pytest
import test_project_cli as projects
import test_project_owner as owners
import test_runtime as runtime

from multi_agent.cli import project_owner
from multi_agent.cli.project_owner_work import _suite_feedback

project = projects.project
synthetic_codex_auth_and_fake_environment = (
    runtime.synthetic_codex_auth_and_fake_environment
)


def _owner_transport(tmp_path):
    cli = Path(runtime.fake(tmp_path, "codex"))
    wire = cli.read_text()
    before_turn = '    elif method == "turn/start":\n'
    write_and_read = """
        assert ".workflow-public-test-request-" in str(params["input"])
        work = Path("feature.txt")
        repair = work.exists()
        work.write_text("fixed" if repair else "broken")
        Path(".workflow-public-test-request-current").write_text("current")
        result = Path(".workflow-public-test-result-current")
        until = time.monotonic() + 12
        while not result.exists() and time.monotonic() < until:
            time.sleep(0.02)
        check = json.loads(result.read_text())
        assert check["exit_code"] == (0 if repair else 1), check
        assert ("checked fixed" if repair else "checked broken") in check["output"], check
"""
    selected = {
        "python": "from feature import value\ndef exercise():\n    value()",
        "observations": [
            {
                "id": "live-value",
                "file": "feature.py",
                "action": "exercise",
                "function": "value",
                "path": [],
                "select": "last",
                "expected_json": '"fixed"',
            }
        ],
    }
    write_and_read += f"""
        assert ".workflow-public-test-selection-" in str(params["input"])
        proposal = '{{"pytest": ["missing_test.py::test_value"]}}'
        Path(".workflow-public-test-selection-missing").write_text(proposal)
        Path(".workflow-public-test-request-missing").write_text("missing")
        denied = Path(".workflow-public-test-result-missing")
        until = time.monotonic() + 12
        while not denied.exists() and time.monotonic() < until:
            time.sleep(0.02)
        rejected = json.loads(denied.read_text())
        assert rejected["kind"] == "rejected_public_selection" and rejected["exit_code"] is None
        assert rejected["selection"] == json.loads(proposal) and "not present" in rejected["output"]
        plan = {selected!r}
        plan["replaces_unverified"] = {{"attempt": (2 if repair else 1), "request_id": "missing",
                                       "reason": "Use the public value directly because the proposed file does not exist"}}
        Path(".workflow-public-test-selection-behavior").write_text(json.dumps(plan))
        Path(".workflow-public-test-request-behavior").write_text("behavior")
        result = Path(".workflow-public-test-result-behavior")
        until = time.monotonic() + 12
        while not result.exists() and time.monotonic() < until:
            time.sleep(0.02)
        check = json.loads(result.read_text())
        assert check["exit_code"] == (0 if repair else 1), check
        assert check["checks"][0]["actual"] == ("fixed" if repair else "broken"), check
"""
    # Use the suite transport when the host opens an independent command/exec
    # checkout. It really executes argv and streams the child's output.
    tests_cli = Path(runtime.__file__).parent / "runtime_fakes" / "test_cli.py"
    select_transport = f"""
import runpy
if "app-server" in sys.argv and Path(os.environ["CODEX_HOME"], "config.toml").exists():
    policy = tomllib.loads(Path(os.environ["CODEX_HOME"], "config.toml").read_text())
    if policy.get("default_permissions") == "multi-agent-independent-tests":
        runpy.run_path({str(tests_cli)!r}, run_name="__main__")
"""
    cli.write_text(
        wire.replace(
            "args = sys.argv[1:]", select_transport + "\nargs = sys.argv[1:]"
        ).replace(before_turn, before_turn + write_and_read)
    )
    return cli


@pytest.mark.parametrize(
    "benchmark", [False, True], ids=["ordinary-owner-work", "registered-benchmark"]
)
def test_owner_requests_real_checks_on_initial_and_repair_turns(
    tmp_path, project, capsys, monkeypatch, benchmark
):
    scripts = Path(__file__).resolve().parents[2] / "scripts/workflow_benchmark"
    monkeypatch.syspath_prepend(str(scripts))
    from direct import public_test_config
    from public_runtime import clean_python

    repo, _, data, goals, capture = project
    executable = clean_python(tmp_path) if benchmark else Path(sys.executable).resolve()
    folder = repo / ".multi-agent"
    folder.mkdir()
    program = folder / "check.py"
    program.write_text(
        'from pathlib import Path\nprint("checked", value := Path("feature.txt").read_text())\nraise SystemExit(0 if value == "fixed" else 1)\n'
    )
    visible = [str(executable), "-ISB", ".multi-agent/check.py"]
    commands = {"first": {"executable": visible[0], "args": visible[1:]}}
    if not benchmark:
        commands["second"] = {"executable": "owner-tool", "args": ["example"]}
    (folder / "rules.yaml").write_text(
        json.dumps(
            {
                "version": 1,
                "commands": commands,
                "protected_paths": [".multi-agent/**"],
                "implementation": [],
            }
        )
    )
    (repo / "feature.py").write_text(
        'from pathlib import Path\ndef value(): return Path("feature.txt").read_text()\n'
    )
    projects._git(repo, "add", ".multi-agent", "feature.py")
    projects._git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=t@localhost",
        "commit",
        "-qm",
        "register checks",
    )
    baseline = projects._git(repo, "rev-parse", "HEAD")
    project = repo, baseline, data, goals, capture
    goal = projects._confirm(capsys, project)["goal_id"]
    tool_dir = tmp_path / "tool-bin"
    tool_dir.mkdir()
    (tool_dir / "owner-tool").write_text('#!/bin/sh\necho "second $1"\n')
    (tool_dir / "owner-tool").chmod(0o755)
    cli = _owner_transport(tmp_path)
    opts = [
        "--implementation",
        "codex",
        "model-1",
        "high",
        "--codex-bin",
        str(cli),
        "--timeout",
        "45",
    ]
    monkeypatch.setenv("FAKE_IMPLEMENTATION", "1")
    monkeypatch.setenv(
        "FAKE_RUNTIME_REPORT",
        json.dumps(
            {
                "status": "delivered",
                "summary": "Implemented the feature",
                "support_requests": [],
            }
        ),
    )
    if benchmark:
        job = {
            "repo": str(repo),
            "baseline": baseline,
            "visible_command": visible,
            "deadline_epoch": time.time() + 60,
            "runtime_read_paths": [str(executable.parent.parent)],
        }
        path = tmp_path / "registered.json"
        path.write_text(json.dumps(public_test_config(job)))
        opts.extend(["--public-test-config", str(path)])
        initial = owners.sh(project, capsys, goal, "run", *opts)
        assert initial["status"] == "candidate_ready", initial
        feedback = tmp_path / "feedback.json"
        feedback.write_text(
            json.dumps(
                {
                    "candidate": initial["candidate"],
                    "finding": "Correct the public behavior",
                }
            )
        )
        result = owners.sh(
            project,
            capsys,
            goal,
            "run",
            *opts,
            "--candidate",
            initial["candidate"],
            "--feedback",
            str(feedback),
        )
    else:
        original = project_owner._turn

        def native_owner(role, args, cwd, folder, prompt, schema, workspace=None):
            if workspace:
                return original(role, args, cwd, folder, prompt, schema, workspace)
            host = json.loads((cwd / "selected-public-tests.json").read_bytes())
            denied = host["rejected_requests"][-1]
            assert denied["selection"] == {"pytest": ["missing_test.py::test_value"]}
            assert denied["executed"] is False and "not present" in denied["reason"]
            assert (
                denied["request_file_sha256"]
                == hashlib.sha256(
                    b'{"pytest": ["missing_test.py::test_value"]}'
                ).hexdigest()
            )
            assert (
                denied["selection_sha256"]
                == hashlib.sha256(
                    b'{"pytest":["missing_test.py::test_value"]}'
                ).hexdigest()
            )
            correction = host["replacement_requests"][-1]
            assert (
                correction["target_kind"] == "rejected_public_selection"
                and correction["applied"]
            )
            assert correction["target"]["attempt"] == denied["owner_attempt"]
            assert correction["target"]["request_id"] == denied["request_id"]
            assert len(host["runs"]) == 1 and host["runs"][0]["result"]["checks"]
            assert host["runs"][0]["result"]["status"] == (
                "failed" if folder.name == "review-1" else "passed"
            )
            passed = (
                json.loads(prompt.rsplit("\n", 1)[1])["public_verification"]["status"]
                == "passed"
            )
            return (
                {
                    "outcome": "approved" if passed else "needs_work",
                    "summary": "Verified public command output",
                    **(
                        {
                            "finding_dispositions": [
                                {
                                    "finding": 1,
                                    "kind": "direct",
                                    "rationale": "The registered public value check reads the requested file and expects its corrected contents.",
                                    "evidence": [
                                        f"owner/{host['runs'][0]['owner_attempt']}/{host['runs'][0]['registered_request']['request_id']}/live-value"
                                    ],
                                    "contrasts": [],
                                }
                            ]
                        }
                        if folder.name != "review-1"
                        else {}
                    ),
                    "findings": [] if passed else ["Fix feature.txt"],
                },
                None,
                {},
            )

        monkeypatch.setattr(project_owner, "_turn", native_owner)
        result = owners.sh(
            project,
            capsys,
            goal,
            "work",
            *opts,
            "--seat",
            "claude",
            "reviewer",
            "high",
            "--tool-directory",
            str(tool_dir),
        )
        assert result["status"] == "approved", result
    assert result["candidate"]
    declared = [visible] if benchmark else [visible, ["owner-tool", "example"]]
    for attempt in result["attempts"]:
        inputs = json.loads(Path(attempt["receipt"]).read_bytes())["inputs"]
        assert inputs["registered_public_commands"] == declared
    checks = [
        json.loads((Path(row["receipt"]).parent / "public-tests/001.json").read_text())
        for row in result["attempts"]
    ]
    assert [(r["exit_code"], r["output"].strip().splitlines()[0]) for r in checks] == [
        (1, "checked broken"),
        (0, "checked fixed"),
    ]
    selected = [
        json.loads((Path(row["receipt"]).parent / "public-tests/003.json").read_bytes())
        for row in result["attempts"]
    ]
    assert [r["checks"][0]["actual"] for r in selected] == ["broken", "fixed"]
    assert all(
        projects._git(repo, "rev-parse", r["source_ref"]) == r["candidate"]
        for r in selected
    )
    if not benchmark:
        assert [(r["name"], r["exit_code"]) for r in checks[1]["commands"]] == [
            ("first", 0),
            ("second", 0),
        ]
        assert checks[1]["commands"][1]["stdout"] == "second example\n"
        assert all(
            json.loads(Path(r["manifest"]).read_text()) for r in checks[1]["commands"]
        )
    assert projects._git(repo, "show", result["candidate"] + ":feature.txt") == "fixed"
    assert not any(
        ".workflow-public-test-" in p
        for p in projects._git(
            repo, "ls-tree", "-r", "--name-only", result["candidate"]
        ).splitlines()
    )


def test_interrupted_suite_keeps_first_command_but_has_no_success_code():
    first = {"name": "first", "qualified": True, "exit_code": 0, "stdout": "first ran"}
    partial = _suite_feedback(
        {
            "commands": [first],
            "status": "unverified",
            "reason": "Stopped between test commands",
        }
    )
    assert partial["commands"] == [first] and partial["output"] == "first ran"
    assert partial["exit_code"] is None
