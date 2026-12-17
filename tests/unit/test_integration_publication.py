"""Retry only the exact interrupted integration, through real Git and SQLite."""

import json
import sqlite3
import subprocess
import sys
import time
from contextlib import ExitStack

import pytest
import test_task_workflow_cli as helpers
from test_integration_cli import create_args, implement, show
from test_integration_verification_cli import _arguments

from multi_agent.cli import workspaces
from multi_agent.cli.errors import CLIRefusal
from multi_agent.cli.integration_git import IntegrationGit
from multi_agent.cli.main import main
from multi_agent.store.integration_store import IntegrationStore

workflow = helpers.workflow


@pytest.fixture
def request_args(workflow):
    task, _ = implement(
        workflow,
        "T-0823",
        "frontend/status.js",
        {"frontend/status.js": helpers.FIXED_BYTES},
    )
    return create_args(workflow, task)


def _refs(workflow):
    return helpers.git(
        workflow.repository,
        "for-each-ref",
        "--format=%(refname)",
        "refs/multi-agent/integrations",
    ).splitlines()


@pytest.mark.parametrize("release_after", [1.5, None])
def test_creation_waits_for_verification_but_remains_bounded(
    workflow, request_args, monkeypatch, capsys, release_after
):
    # Use a real contended descriptor and advance only the lock retry clock.
    elapsed = 0.0
    repo = workflow.repository
    with ExitStack() as reader:
        lease = reader.enter_context(
            workspaces.existing_executor_lease(repo / ".git", source=repo)
        )

        def tick(seconds):
            nonlocal elapsed
            assert 0 < seconds <= 0.02
            elapsed += seconds
            assert elapsed <= 4.0
            if release_after is not None and elapsed >= release_after:
                reader.close()

        monkeypatch.setattr(workspaces, "monotonic", lambda: elapsed)
        monkeypatch.setattr(workspaces, "sleep", tick)
        status = main(list(map(str, request_args)))
        logs = capsys.readouterr()
        if release_after is not None:
            assert status == 0, logs.err
            assert not lease.active
            result = json.loads(logs.out)
            assert result["verification"] == "verified"
            assert _refs(workflow) == [result["candidate"]["ref"]]
        else:
            assert status == 2 and not logs.out
            assert "already has an implementation executor" in logs.err
            assert lease.active and not _refs(workflow)
            assert 1.5 < elapsed <= 4.0
            elapsed = 0.0
            with pytest.raises(CLIRefusal) as blocked, workspaces.executor_lock(repo):
                pytest.fail("another executor entered while verification was running")
            assert blocked.value.code == "repository_busy"
            assert elapsed == pytest.approx(1.0)


def _interrupt(workflow, monkeypatch, capsys, args, point):
    saved = {}
    if point in ("before_pin", "after_pin"):
        original_pin = IntegrationGit.pin

        def pin(git, ref, commit):
            saved.update(ref=ref, commit=commit)
            if point == "after_pin":
                original_pin(git, ref, commit)
            raise KeyboardInterrupt

        monkeypatch.setattr(IntegrationGit, "pin", pin)
    else:
        method = "create_integration" if point == "committed" else "_insert_integration"
        original = getattr(IntegrationStore, method)

        def write(store, record, **options):
            saved.update(ref=record.result.ref, commit=record.result.commit)
            original(store, record, **options)
            if point == "database":
                raise sqlite3.OperationalError("injected transaction failure")
            raise KeyboardInterrupt

        monkeypatch.setattr(IntegrationStore, method, write)
    status = main(["--data-dir", str(workflow.base / "control"), *map(str, args)])
    logs = capsys.readouterr()
    assert status == (2 if point == "database" else 130)
    assert not logs.out
    return saved, logs.err


@pytest.mark.parametrize(
    "point", ["before_pin", "after_pin", "database", "interrupt", "committed"]
)
def test_retry_publication_window(workflow, request_args, monkeypatch, capsys, point):
    with monkeypatch.context() as local:
        prior, message = _interrupt(workflow, local, capsys, request_args, point)
    identifier = prior["ref"].rsplit("/", 1)[1]
    assert _refs(workflow) == ([] if point == "before_pin" else [prior["ref"]])
    with IntegrationStore.open_readonly(workflow.database) as store:
        if point == "committed":
            assert store.load_integration(identifier).result.commit == prior["commit"]
        else:
            with pytest.raises(KeyError):
                store.load_integration(identifier)
    retry = helpers.successful(*request_args)
    assert retry["verification"] == "verified"
    if point == "committed":
        assert retry["integration_id"] != identifier
        assert len(_refs(workflow)) == 2
    else:
        assert _refs(workflow) == [retry["candidate"]["ref"]]
        if point != "before_pin":
            assert retry["integration_id"] == identifier
            assert retry["candidate"]["commit"] == prior["commit"]
    assert show(workflow, retry)["candidate"] == retry["candidate"]
    assert helpers.git(workflow.repository, "rev-parse", "HEAD") == workflow.baseline
    assert prior["ref"] in message
    assert "integration show" in message
    if point == "database":
        assert "injected transaction failure" in message


def test_pending_ref_must_match_the_original_commit(
    workflow, request_args, monkeypatch, capsys
):
    with monkeypatch.context() as local:
        saved, _ = _interrupt(workflow, local, capsys, request_args, "interrupt")
    repo = workflow.repository
    altered = helpers.git(
        repo,
        "commit-tree",
        saved["commit"] + "^{tree}",
        "-p",
        workflow.baseline,
        "-m",
        "same tree, different commit",
    )
    helpers.git(repo, "update-ref", saved["ref"], altered, saved["commit"])
    refused = helpers.module_cli(*request_args)
    assert refused.returncode == 2 and saved["ref"] in refused.stderr
    assert _refs(workflow) == [saved["ref"]]
    assert helpers.git(repo, "rev-parse", saved["ref"]) == altered
    with IntegrationStore.open_readonly(workflow.database) as store:
        assert not store.list_integration_candidates(str(repo / ".git"))
    helpers.git(repo, "update-ref", saved["ref"], saved["commit"], altered)
    fixed = helpers.successful(*request_args)
    assert fixed["candidate"]["commit"] == saved["commit"]
    assert _refs(workflow) == [saved["ref"]]


def test_pending_rebase_is_not_an_independent_create(
    workflow, request_args, monkeypatch, capsys
):
    original = helpers.successful(*request_args)
    repo = workflow.repository
    advanced = helpers.git(
        repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "advance target"
    )
    helpers.git(repo, "update-ref", original["target_ref"], advanced, workflow.baseline)
    rebase = _arguments(workflow, "rebase", original)
    with monkeypatch.context() as local:
        saved, _ = _interrupt(workflow, local, capsys, rebase, "database")
    other = helpers.successful(*request_args)
    assert other["candidate"]["ref"] != saved["ref"]
    assert show(workflow, other)["rebased_from"] is None
    retry = helpers.successful(*rebase)
    assert retry["candidate"]["ref"] == saved["ref"]
    assert retry["candidate"]["commit"] == saved["commit"]
    assert show(workflow, retry)["rebased_from"] == original["integration_id"]
    assert len(_refs(workflow)) == 3


def test_target_advanced_during_pin_never_licenses_a_stale_record(
    workflow, request_args, monkeypatch, capsys
):
    repo = workflow.repository
    target = helpers.git(repo, "symbolic-ref", "HEAD")
    advanced = helpers.git(
        repo, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "move during pin"
    )
    original = IntegrationGit.pin

    def move(git, ref, commit):
        original(git, ref, commit)
        helpers.git(repo, "update-ref", target, advanced, workflow.baseline)

    with monkeypatch.context() as local:
        local.setattr(IntegrationGit, "pin", move)
        status = main(
            ["--data-dir", str(workflow.base / "control"), *map(str, request_args)]
        )
    (saved,) = _refs(workflow)
    assert status == 2 and saved in capsys.readouterr().err
    with IntegrationStore.open_readonly(workflow.database) as store:
        assert not store.list_integration_candidates(str(repo / ".git"))
    current = helpers.successful(*request_args)
    assert current["target_baseline"] == advanced
    assert current["candidate"]["ref"] != saved
    helpers.git(repo, "update-ref", target, workflow.baseline, advanced)
    assert helpers.successful(*request_args)["candidate"]["ref"] == saved
    assert len(_refs(workflow)) == 2


def test_hard_exit_under_writer_contention_reuses_the_reserved_candidate(
    workflow, request_args
):
    marker = workflow.base / "entered"
    release = workflow.base / "release"
    script = """
import json, os, sys, time
from pathlib import Path
from multi_agent.cli.main import main
from multi_agent.store.integration_store import IntegrationStore

original = IntegrationStore._insert_integration

def pause(store, record):
    original(store, record)
    message = Path(sys.argv[1])
    staging = message.with_suffix(".tmp")
    staging.write_text(json.dumps([record.result.ref, record.result.commit]))
    staging.rename(message)
    until = time.monotonic() + 20
    while time.monotonic() < until and not Path(sys.argv[2]).exists():
        time.sleep(0.01)
    os._exit(73)

IntegrationStore._insert_integration = pause
raise SystemExit(main(sys.argv[3:]))
"""
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            script,
            str(marker),
            str(release),
            *map(str, request_args),
        ],
        cwd=helpers.REPOSITORY,
    )
    try:
        until = time.monotonic() + 20
        while not marker.exists() and child.poll() is None and time.monotonic() < until:
            time.sleep(0.01)
        saved, commit = json.loads(marker.read_text())
        blocked = helpers.module_cli(*request_args)
        assert (
            blocked.returncode == 2
            and "already has an implementation executor" in blocked.stderr
        )
        with pytest.raises(subprocess.CalledProcessError) as movement:
            helpers.git(
                workflow.repository, "update-ref", saved, workflow.baseline, commit
            )
        assert b".lock" in movement.value.stderr
    finally:
        release.touch()
        try:
            child.wait(timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)
    assert child.returncode == 73
    recovered = helpers.successful(*request_args)
    assert recovered["candidate"]["ref"] == saved
    assert recovered["candidate"]["commit"] == commit
    assert _refs(workflow) == [saved]
