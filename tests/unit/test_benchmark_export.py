"""FeatureBench predictions exported from committed candidates through the public CLI."""

import json
import subprocess
import sys

import pytest
from test_snapshot import git
from test_snapshot import repository as snapshot_repository

from multi_agent.cli.main import main

repository = snapshot_repository


def export_args(directory, instances, results):
    instances_file = directory / "instances.json"
    results_file = directory / "results.json"
    instances_file.write_text(json.dumps(instances), encoding="utf-8")
    results_file.write_text(json.dumps(results), encoding="utf-8")
    return [
        "benchmark",
        "export-featurebench",
        "--instances",
        str(instances_file),
        "--results",
        str(results_file),
    ]


def test_export_applies_exact_commits_and_retains_every_instance(repository, tmp_path):
    repo, baseline, _ = repository
    (repo / "binary.dat").write_bytes(b"new\x00binary\xffcontent")
    git(repo, "commit", "--quiet", "-am", "update binary")
    candidate = git(repo, "rev-parse", "HEAD")
    no_change = git(
        repo, "commit-tree", f"{baseline}^{{tree}}", "-p", baseline, "-m", "no change"
    )
    (repo / "source.py").write_text("dirty working tree\n")
    (repo / "staged.txt").write_text("only in the index\n")
    git(repo, "add", "staged.txt")
    instances = [
        {
            "instance_id": name,
            "repository": repo.name,
            "baseline": baseline,
        }
        for name in ("missing", "implemented", "failed", "no-changes")
    ]
    results = [
        {"instance_id": "failed", "candidate": None},
        {"instance_id": "no-changes", "candidate": no_change},
        {"instance_id": "implemented", "candidate": candidate},
    ]
    status = git(repo, "status", "--porcelain")
    exported = subprocess.run(
        [
            sys.executable,
            "-m",
            "multi_agent",
            *export_args(tmp_path, instances, results),
        ],
        capture_output=True,
        check=False,
    )
    assert exported.returncode == 0, exported.stderr.decode()
    rows = [json.loads(line) for line in exported.stdout.splitlines()]
    assert [row["instance_id"] for row in rows] == [
        "missing",
        "implemented",
        "failed",
        "no-changes",
    ]
    assert [row["success"] for row in rows] == [False, True, False, False]
    assert (
        rows[0]["model_patch"] == rows[2]["model_patch"] == rows[3]["model_patch"] == ""
    )

    checkout = tmp_path / "grader"
    git(repo, "worktree", "add", "--quiet", "--detach", str(checkout), baseline)
    git(checkout, "apply", "--index", "-", data=rows[1]["model_patch"].encode())
    assert git(checkout, "write-tree") == git(
        repo, "rev-parse", f"{candidate}^{{tree}}"
    )
    assert git(repo, "status", "--porcelain") == status


@pytest.mark.parametrize(
    "invalid", ["duplicate instance", "duplicate result", "unknown id"]
)
def test_export_rejects_ambiguous_instances_without_output(
    repository, tmp_path, invalid, capsys
):
    repo, baseline, candidate = repository
    case = {"instance_id": "original", "repository": repo.name, "baseline": baseline}
    result = {"instance_id": "original", "candidate": candidate}
    instances = [case, case] if invalid == "duplicate instance" else [case]
    results = [result]
    if invalid == "duplicate result":
        results.append(result)
    elif invalid == "unknown id":
        results.append({"instance_id": "unregistered", "candidate": None})
    assert main(export_args(tmp_path, instances, results)) != 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "invalid", ["symbolic candidate", "abbreviated baseline", "tree", "ancestor"]
)
def test_export_checks_every_commit_before_emitting_rows(
    repository, tmp_path, invalid, capsys
):
    repo, baseline, candidate = repository
    bad_base, bad_candidate = {
        "symbolic candidate": (baseline, "HEAD"),
        "abbreviated baseline": (baseline[:8], candidate),
        "tree": (baseline, git(repo, "rev-parse", f"{candidate}^{{tree}}")),
        "ancestor": (candidate, baseline),
    }[invalid]
    instances = [
        {"instance_id": "valid", "repository": repo.name, "baseline": baseline},
        {"instance_id": "invalid", "repository": repo.name, "baseline": bad_base},
    ]
    results = [
        {"instance_id": "valid", "candidate": candidate},
        {"instance_id": "invalid", "candidate": bad_candidate},
    ]
    assert main(export_args(tmp_path, instances, results)) != 0
    assert capsys.readouterr().out == ""
