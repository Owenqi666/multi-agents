"""Resolve author checkout paths without changing real repository paths or frozen registrations."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_task_workflow_cli as cli


@pytest.fixture
def paths(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(cli.REPOSITORY / "scripts/workflow_benchmark"))
    repo = tmp_path / "repo"
    repo.mkdir()
    cli.git(repo, "init", "-q")
    (repo / "source").mkdir()
    for name in ("alias.py", "both.py", "source/both.py", "source/only.py", "link.py"):
        (repo / name).write_text("def observed(): return 1\n")
    (repo / "source/link.py").symlink_to("../link.py")
    cli.git(repo, "add", ".")
    cli.git(repo, "commit", "-qm", "candidate checkout")
    return repo, cli.git(repo, "rev-parse", "HEAD")


def test_checkout_alias_uses_exact_git_paths(paths):
    from workbench_acceptance_author import (
        FixtureSelectionRejected,
        _candidate_source_paths,
    )

    repo, candidate = paths
    names = ["alias.py", "both.py", "only.py"]
    rows = [{"id": name, "file": "source/" + name} for name in names]
    assert [r["file"] for r in _candidate_source_paths(repo, candidate, rows)] == [
        "alias.py",
        "source/both.py",
        "source/only.py",
    ]
    for path in ("source/missing.py", "source/link.py", "source/source/alias.py"):
        with pytest.raises(
            FixtureSelectionRejected, match="example.*repository-relative"
        ):
            _candidate_source_paths(repo, candidate, [{"id": "example", "file": path}])


def test_reopening_an_earlier_literal_registration_preserves_its_files(tmp_path, paths):
    from public_runtime import clean_python
    from workbench_acceptance_author import materialize_probe

    repo, candidate = paths
    python = clean_python(tmp_path)
    bench = SimpleNamespace(
        repo=repo,
        job={
            "python": sys.executable,
            "visible_command": [str(python), "-ISB"],
            "baseline": candidate,
            "runtime_read_paths": [str(python.parent.parent)],
            "forbidden_runtime_paths": [],
        },
    )
    entry = {"stage_id": "stage"}
    row = {
        "id": "call",
        "file": "source/alias.py",
        "action": "run",
        "function": "observed",
        "select": "last",
        "path": [],
        "expected_json": "1",
    }
    design = {
        "python": "def run():\n    from alias import observed\n    observed()\n",
        "observations": [row],
    }
    for name, old in (("earlier", True), ("new", False)):
        folder = tmp_path / name
        folder.mkdir()
        first = materialize_probe(
            bench, entry, folder, design, candidate=None if old else candidate
        )
        files = [Path(key) for key in first["files"]] + [Path(first["argv"][1])]
        original = [p.stat().st_mtime_ns for p in files]
        assert (
            materialize_probe(bench, entry, folder, design, candidate=candidate)
            == first
        )
        assert [p.stat().st_mtime_ns for p in files] == original
        assert json.loads((folder / "declarations.json").read_bytes())[0]["file"] == (
            "source/alias.py" if old else "alias.py"
        )
