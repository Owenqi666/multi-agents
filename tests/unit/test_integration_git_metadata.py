"""Check metadata on every entry to the isolated Git integration context."""

from pathlib import Path

import pytest
import test_project_integration_evidence as evidence

from multi_agent.cli import integration_git
from multi_agent.cli.integration_cli import inspect_integration_candidate

stage = evidence.stage


@pytest.mark.parametrize("object_format", ["sha1", "sha256"])
@pytest.mark.parametrize("bare", [False, True])
def test_entry_reads_metadata_once_without_splitting_paths(
    tmp_path, monkeypatch, object_format, bare
):
    repo = tmp_path / " 空 格\t\r\nnext\u2028line "
    repo.mkdir()
    git = integration_git._git
    git(
        repo,
        "init",
        "--quiet",
        "--template=",
        f"--object-format={object_format}",
        *(["--bare"] if bare else []),
    )
    expected = git(repo, "rev-parse", "--path-format=absolute", "--git-path", "objects")
    calls = []

    def traced(repository, *args, **kwargs):
        calls.append(args[0])
        return git(repository, *args, **kwargs)

    monkeypatch.setattr(integration_git, "_git", traced)
    with integration_git.IntegrationGit(repo) as context:
        directory = Path(context._temporary.name)
        assert bytes(context._objects) + b"\n" == expected.stdout
        assert git(directory, "rev-parse", "--show-object-format").stdout == (
            object_format.encode() + b"\n"
        )
        with pytest.raises(ValueError, match="already active"):
            context.__enter__()
    assert not directory.exists()
    assert calls == ["rev-parse", "init"]


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"sha1\n",
        b"sha1\n\n",
        b"\n/path\n",
        b"sha1\n/path",
        b"sha1\nrelative\n",
        b"\xff\n/path\n",
        b"sha1\n/\xff\n",
    ],
)
def test_incomplete_metadata_stops_before_init(tmp_path, monkeypatch, raw):
    git = integration_git._git
    git(tmp_path, "init", "--quiet", "--template=")

    def incomplete(repository, *args):
        assert args[0] == "rev-parse"
        result = git(repository, *args)
        result.stdout = raw
        return result

    monkeypatch.setattr(integration_git, "_git", incomplete)
    with pytest.raises(ValueError), integration_git.IntegrationGit(tmp_path):
        pytest.fail("accepted malformed metadata")


def test_entry_after_exception_reloads_the_object_store(tmp_path):
    repo = tmp_path / "repository"
    repo.mkdir()
    git = integration_git._git
    git(repo, "init", "--quiet", "--template=", "--object-format=sha1")
    context = integration_git.IntegrationGit(repo)
    with pytest.raises(RuntimeError, match="interrupted"), context:
        previous = Path(context._temporary.name)
        raise RuntimeError("interrupted")
    assert not previous.exists()
    repo.rename(tmp_path / "previous")
    with pytest.raises(ValueError, match="Git rev-parse exited"):
        context.__enter__()
    repo.mkdir()
    git(repo, "init", "--quiet", "--template=", "--bare", "--object-format=sha256")
    with context:
        assert context._objects == repo.resolve() / "objects"
        assert context._run("rev-parse", "--show-object-format").stdout == b"sha256\n"


def test_candidate_checks_reopen_metadata_and_notice_a_moved_ref(stage, monkeypatch):
    repo, baseline, _, _, create, _ = stage
    record = create("entry")
    git = integration_git._git
    reads = []

    def traced(repository, *args, **kwargs):
        if "--show-object-format" in args:
            reads.append(repository)
        return git(repository, *args, **kwargs)

    monkeypatch.setattr(integration_git, "_git", traced)
    for _ in range(2):
        assert inspect_integration_candidate(record) == record.result
    assert reads == [Path(record.repository)] * 2
    git(repo, "update-ref", record.result.ref, baseline, record.result.commit)
    with pytest.raises(ValueError, match="candidate binding changed"):
        inspect_integration_candidate(record)
    assert len(reads) == 2
