"""Host-selected observations use committed bytes, independent of Git packaging rules."""

import os
import sys
from pathlib import Path

import pytest
import test_project_cli as projects
import test_task_workflow_cli as cli

from multi_agent.cli.owner_selected_tests import run_selected_tests, selected_runtime
from multi_agent.core.integration import IntegrationCandidate


def commit(repo: Path, **files: str) -> IntegrationCandidate:
    for name, text in files.items():
        target = repo / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    projects._git(repo, "add", ".")
    projects._git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.com",
        "commit",
        "-qm",
        "Update public inputs",
    )
    sha = projects._git(repo, "rev-parse", "HEAD")
    return IntegrationCandidate(
        sha, sha, projects._git(repo, "rev-parse", "HEAD^{tree}")
    )


@pytest.fixture
def repository(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    projects._git(repo, "init", "-q")
    return repo


@pytest.mark.parametrize("attribute", ["export-ignore", "export-subst"])
def test_packing_attributes_cannot_change_selected_results(repository, attribute):
    repo = repository
    initial = commit(
        repo,
        **{
            "test_status.py": (
                "from pathlib import Path\n"
                "def test_status():\n"
                "    file = Path('status.txt')\n"
                "    assert not file.exists() or file.read_text() == 'ready'\n"
            ),
            ".gitattributes": f"status.txt {attribute}\n",
        },
    )
    runtime = selected_runtime([[sys.executable]], [])
    assert runtime

    def check(value):
        version = commit(repo, **{"status.txt": value})
        result = run_selected_tests(
            repo=repo,
            baseline=initial.commit,
            candidate=version,
            selection={"pytest": ["test_status.py::test_status"]},
            runtime=runtime,
            seconds=20,
        )
        return result["status"]

    assert check("ready") == "passed"
    assert (
        check("draft" if attribute == "export-ignore" else "$Format:ready$") == "failed"
    )


def test_benchmark_tree_preserves_raw_blobs_modes_and_public_scope(
    repository, tmp_path, monkeypatch
):
    monkeypatch.syspath_prepend(str(cli.REPOSITORY / "scripts/workflow_benchmark"))
    from workbench_probe_author import export_source

    repo = repository
    (repo / "run").write_text("run\n")
    (repo / "run").chmod(0o755)
    (repo / "link").symlink_to("run")
    head = commit(
        repo,
        **{
            ".multi-agent/rules.yaml": "version: 1\n",
            "tests/.gitattributes": "data.txt export-ignore\n",
            "tests/data.txt": "pinned\n",
            "release": "$Format:%h$",
            ".gitattributes": "release export-subst\n",
        },
    )
    (repo / ".git/info/attributes").write_text("run export-ignore\n")
    (repo / "release").write_text("local")
    for public in (True, False):
        dest = tmp_path / str(public)
        export_source(repo, head.commit, dest, public_only=public)
        assert (dest / "release").read_text() == "$Format:%h$"
        assert (dest / "tests/data.txt").read_bytes() == b"pinned\n"
        assert os.access(dest / "run", os.X_OK)
        assert (dest / "link").is_symlink() is not public
        assert (dest / ".multi-agent").exists() is not public
        assert not (dest / ".git").exists()
