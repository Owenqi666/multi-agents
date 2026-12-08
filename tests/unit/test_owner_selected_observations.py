"""End-to-end measurement on committed sources with frozen public test inputs."""

import json
import sys
from copy import deepcopy

import test_project_cli as projects

from multi_agent.cli.owner_selected_review import expose_test_assertions
from multi_agent.cli.owner_selected_tests import run_selected_tests, selected_runtime
from multi_agent.cli.snapshot import freeze_repository, materialize_review_input
from multi_agent.core.integration import IntegrationCandidate


def test_selected_test_retains_first_candidate_input_across_repair(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return projects._git(repo, *args)

    def commit():
        git("add", ".")
        git(
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@example.com",
            "commit",
            "-qm",
            "update",
        )
        sha = git("rev-parse", "HEAD")
        return IntegrationCandidate(sha, sha, git("rev-parse", "HEAD^{tree}"))

    git("init", "-q")
    module = repo / "module.py"
    module.write_text("def value(): return 1\n")
    tests = repo / "test_public.py"
    tests.write_text("def test_baseline(): assert True\n")
    base = commit()
    original = (
        tests.read_text()
        + 'from module import value\nimport pytest\ndef test_feature(): assert value() == 2\ndef test_skip(): pytest.skip("missing public service")\n'
    )
    tests.write_text(original)
    first = commit()
    rt = selected_runtime([[sys.executable]], [])
    assert rt

    def run(sha, selection, origin=first):
        return run_selected_tests(
            repo=repo,
            baseline=base.commit,
            candidate=sha,
            selection=selection,
            runtime=rt,
            source_candidate=origin.commit,
            seconds=20,
        )

    selection = {
        "pytest": ["test_public.py::test_feature"],
        "candidate_tests": ["test_public.py"],
    }
    failure = run(first, selection)
    assert failure["status"] == "failed" and failure["exit_code"] == 1, failure
    phase = failure["checks"][0]["observation"]["phase_results"][0]
    assert (
        phase["nodeid"] == "test_public.py::test_feature" and phase["call"] == "failed"
    )
    assert phase["detail"]["call"]
    # Source selection is explicit: an original-file request cannot inherit candidate-authored tests.
    mismatch = run(first, {"pytest": ["test_public.py::test_feature"]})
    assert (
        mismatch["status"] == "unverified"
        and mismatch["test_sources"]["test_public.py"]["source_kind"] == "original"
    )
    skipped = run(
        first,
        {
            "pytest": ["test_public.py::test_skip"],
            "candidate_tests": ["test_public.py"],
        },
    )
    assert skipped["status"] == "unverified" and "missing public service" in json.dumps(
        skipped["checks"]
    )
    tests.write_text(original.replace("assert value() == 2", "assert True"))
    masked = commit()
    red = run(masked, selection)
    assert red["status"] == "failed", red
    source = red["test_sources"]["test_public.py"]
    assert source["test_input_restored"] and source["source_commit"] == first.commit
    assert source["candidate_file_sha256"] != source["file_sha256"]
    module.write_text("def value(): return 2\n")
    repaired = commit()
    good = run(repaired, selection)
    assert good["status"] == "passed" and good["exit_code"] == 0, good
    assert good["checks"][0]["observation"]["phase_results"][0]["call"] == "passed"
    assert tests.read_text() == original.replace("assert value() == 2", "assert True")
    assert not git("status", "--porcelain")

    review, archive = tmp_path / "review", tmp_path / "archive"
    archive.mkdir()
    materialize_review_input(
        freeze_repository(
            repo, base.commit, first.commit, "Check the value", ("Value is 2",)
        ),
        review,
    )
    legacy = deepcopy(failure)
    legacy["checks"][0]["observation"].pop("file_sha256")
    measured = {
        "runs": [{"result": result} for result in (failure, skipped, mismatch, legacy)]
    }
    expose_test_assertions(repo, measured, review, archive)
    assert (
        failure["test_sources"]["test_public.py"]["review_file"]
        == "source/candidate/test_public.py"
    )
    for result in (skipped, mismatch, legacy):
        assert "review_file" not in result["test_sources"]["test_public.py"]
    assert not list(archive.iterdir())
