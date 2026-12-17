"""Model-authored behavior observations run only inside the frozen public sandbox."""

import hashlib
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_task_workflow_cli as cli


@pytest.mark.skipif(
    sys.platform != "darwin", reason="exercises real macOS Seatbelt read isolation"
)
def test_authored_probe_fails_and_passes_on_immutable_trees(tmp_path, monkeypatch):
    from multi_agent.adapters import project_planner

    monkeypatch.syspath_prepend(str(cli.REPOSITORY / "scripts/workflow_benchmark"))
    from public_runtime import clean_python
    from workbench import Workbench
    from workbench_behavior import run_behavior
    from workbench_probe_author import authored_probe

    runtime = clean_python(tmp_path)
    lib = tmp_path / "public-libraries"
    lib.mkdir()
    extra = tmp_path / "behavior-libraries"
    extra.mkdir()
    (extra / "public_dependency.py").write_text("EXPECTED=42\n")
    canary = tmp_path / "private-canary"
    canary.write_bytes(b"RESTRICTED")
    repo = tmp_path / "repo"
    repo.mkdir()
    cli.git(repo, "init", "-q")

    def commit(value):
        (repo / "service.py").write_text("def observed(): return " + str(value) + "\n")
        cli.git(repo, "add", "service.py")
        cli.git(repo, "commit", "-qm", "change observable")
        return cli.git(repo, "rev-parse", "HEAD")

    old = commit(31)
    new = commit(42)
    bench = Workbench(
        {
            "repo": repo,
            "state_dir": tmp_path,
            "deadline_epoch": time.time() + 30,
            "python": sys.executable,
            "visible_command": [str(runtime), "-ISB"],
            "runtime_read_paths": [str(runtime.parent.parent), str(lib)],
            "behavior_runtime_read_paths": [
                str(runtime.parent.parent),
                str(lib),
                str(extra),
            ],
            "forbidden_runtime_paths": [str(canary)],
            "claude_bin": "unused",
            "codex_bin": "unused",
        }
    )
    bench.data.mkdir()
    text = (
        "def observe():\n    import service,public_dependency\n    denied=False\n    try:\n        open("
        + repr(str(canary))
        + ").read()\n"
        "    except PermissionError: denied=True\n    return [dict(name='actual API',expected=public_dependency.EXPECTED,actual=service.observed()), "
        "dict(name='cannot read host',expected=True,actual=denied)]\n"
    )

    async def fake(req, **values):
        assert (req.provider, req.model, req.effort) == (
            "codex",
            "gpt-6.3-astra",
            "ultra",
        )
        assert (
            values["cwd"] / "source/service.py"
        ).read_text().strip() == "def observed(): return 31"
        # Retain coverage for the historical read-only Claude wrapper as well.
        import isolation

        context = values["cwd"]
        marker = context / "planning-input.json"
        assert json.loads(marker.read_bytes())["candidate"] == old
        assert marker.name in values["prompt"]
        config = {
            "provider": "claude",
            "binary": "/bin/echo",
            "state": str(tmp_path),
            "protected": [".git", ".multi-agent"],
            "forbidden": [str(canary)],
        }
        args = [
            "claude",
            "-p",
            values["prompt"],
            "--tools",
            "Read,Grep,Glob",
            "--safe-mode",
            "--no-session-persistence",
            "--permission-prompts",
            "none",
        ]
        launches = []
        with monkeypatch.context() as patch:
            patch.chdir(context)
            patch.setattr(sys, "argv", args)
            patch.setattr(
                isolation.os, "execv", lambda path, argv: launches.append((path, argv))
            )
            marker.rename(context / "input.json")
            with pytest.raises(SystemExit, match="individual workbench workspace"):
                isolation.provider_exec(config)
            (context / "input.json").rename(marker)
            isolation.provider_exec(config)
        assert len(launches) == 1 and launches[0][0] == "/usr/bin/sandbox-exec"
        return values["parse_output"]({"python": text}), None, {}

    monkeypatch.setattr(project_planner, "_run_project_turn", fake)
    item = authored_probe(
        bench,
        {"stage_id": "stage"},
        SimpleNamespace(candidate=old, integration_id="iid", review={"round_id": "r"}),
        {"task_input": {"card": {"write_scope": ["service.py"]}}},
        [{"id": "f", "path": "service.py"}],
    )
    for cand, passed in [(old, False), (new, True)]:
        record = run_behavior(bench, "stage", cand, item)
        packet = json.loads(Path(record["path"]).read_bytes())
        assert record["passed"] is passed and packet["candidate"] == cand
        assert [c["passed"] for c in packet["checks"]] == [passed, True]
        assert (
            packet["public_probe_source_sha256"]
            == hashlib.sha256(text.encode()).hexdigest()
        )
    Path(item["review_program"]).write_text("def observe(): return []")
    with pytest.raises(ValueError, match="differs from registration"):
        run_behavior(bench, "stage", new, item)
