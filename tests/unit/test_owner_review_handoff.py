"""A reviewer can outlive the controller that opened its read-only snapshot."""

import json
import shutil

import pytest
import test_owner_recovery as recovery

from multi_agent.cli import project_owner

ledger = recovery.ledger
project = recovery.project
synthetic_codex_auth_and_fake_environment = (
    recovery.synthetic_codex_auth_and_fake_environment
)


def _remove_fixture(snapshot):
    assert snapshot.name.startswith("project-owner-review-")
    for path in (snapshot, *snapshot.rglob("*")):
        if path.is_dir() and not path.is_symlink():
            path.chmod(0o700)
    shutil.rmtree(snapshot)


@pytest.mark.parametrize(
    "record,superseded",
    [
        ("pending", False),
        ("pending", True),
        ("legacy", False),
        ("legacy", True),
        ("missing", False),
        ("corrupt", False),
        ("unrelated", True),
    ],
)
def test_lost_review_handoff_blocks_more_turns(ledger, monkeypatch, record, superseded):
    initial = ledger.run("run")
    state = ledger.root / "state.json"
    reserved = state.read_bytes()
    snapshots = []
    folder = ledger.root / "review-1"
    marker = folder / "handoff.json"

    def lose_controller(role, args, cwd, directory, prompt, schema):
        assert directory == folder
        assert (cwd / "review-input.json").is_file()
        snapshots.append(cwd)
        if record == "legacy":
            # Older writers could leave logs without recording the snapshot.
            marker.unlink(missing_ok=True)
            (directory / "logs").mkdir(exist_ok=True)
        if record == "missing":
            marker.unlink(missing_ok=True)
        if record == "corrupt":
            marker.write_bytes(b"{")
        raise KeyboardInterrupt

    try:
        with monkeypatch.context() as local:
            local.setattr(project_owner, "_turn", lose_controller)
            with pytest.raises(KeyboardInterrupt):
                ledger.run("review")
        (snapshot,) = snapshots
        assert snapshot.is_dir() and not (folder / "receipt.json").exists()
        pending = json.loads(state.read_bytes())["reviews"][-1]
        assert pending["status"] == "running"
        if superseded:
            # An older writer can turn an abandoned review into history.
            state.write_bytes(reserved)
            later = ledger.run("review")
            assert later["status"] == "approved"
            mixed = json.loads(state.read_bytes())
            pending["status"] = "interrupted"
            mixed["reviews"].insert(0, pending)
            state.write_text(json.dumps(mixed))
            if record == "unrelated":
                released = ledger.root / "review-2" / "handoff.json"
                if released.exists():
                    marker.write_bytes(released.read_bytes())
        before = state.read_bytes()
        count = len(ledger.turns)
        current = ledger.run("show")
        assert current.get("failure_category") == "cleanup_incomplete"
        assert current["workflow_outcome"] == "open"
        assert current["candidate"] == initial["candidate"]
        assert not current["independently_reviewed"]
        assert str(folder) in current["workflow_note"]
        if record == "pending":
            handoff = json.loads(marker.read_bytes())
            assert handoff["workspace"] == str(snapshot)
            assert handoff["snapshot_id"] and handoff["released"] is False
        if record == "unrelated":
            assert json.loads(marker.read_bytes())["released"] is True
        for action in ("run", "review", "work"):
            assert "stop" in ledger.refuse(action).lower()
        assert len(ledger.turns) == count
        assert state.read_bytes() == before and snapshot.is_dir()
    finally:
        for path in snapshots:
            if path.exists():
                _remove_fixture(path)


@pytest.mark.parametrize("boundary", ["prepared", "settled", "receipt"])
def test_safe_review_interruptions_resume_without_losing_a_receipt(
    ledger, monkeypatch, boundary
):
    first = ledger.run("run")
    write = project_owner._write
    prepare = project_owner.materialize_review_input
    prepared = []

    def interrupt_write(path, value):
        if boundary == "settled" and path.name == "receipt.json":
            raise KeyboardInterrupt
        if (
            boundary == "receipt"
            and path.name == "state.json"
            and value["status"] == "approved"
        ):
            raise KeyboardInterrupt
        return write(path, value)

    def interrupt_prepare(snapshot, cwd):
        prepare(snapshot, cwd)
        assert (cwd / "review-input.json").is_file()
        prepared.append(cwd)
        if boundary == "prepared":
            raise KeyboardInterrupt

    with monkeypatch.context() as local:
        local.setattr(project_owner, "_write", interrupt_write)
        local.setattr(project_owner, "materialize_review_input", interrupt_prepare)
        with pytest.raises(KeyboardInterrupt):
            ledger.run("review")
    (workspace,) = prepared
    assert not workspace.exists()
    assert ledger.snapshots == ([] if boundary == "prepared" else [workspace])
    assert all(not cwd.exists() for cwd in ledger.snapshots)
    before = (ledger.root / "state.json").read_bytes()
    current = ledger.run("show")
    assert not current.get("failure_category")
    assert (ledger.root / "state.json").read_bytes() == before
    assert current["independently_reviewed"] is (boundary == "receipt")
    resumed = ledger.run("review")
    assert resumed["candidate"] == first["candidate"]
    assert resumed["independently_reviewed"]
    assert len(ledger.snapshots) == (2 if boundary == "settled" else 1)
    assert len(resumed["reviews"]) == (1 if boundary == "receipt" else 2)
    assert all(not cwd.exists() for cwd in ledger.snapshots)


def test_active_review_is_not_reported_as_interrupted(ledger, monkeypatch):
    ledger.run("run")
    turn = project_owner._turn
    observed = []

    def during(*args):
        observed.append(ledger.run("show"))
        return turn(*args)

    monkeypatch.setattr(project_owner, "_turn", during)
    assert ledger.run("review")["independently_reviewed"]
    (current,) = observed
    assert current["status"] == "reviewing"
    assert not current.get("failure_category") and not current["independently_reviewed"]
