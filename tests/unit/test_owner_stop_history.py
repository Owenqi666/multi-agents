"""Later deliveries do not settle an earlier unconfirmed runtime stop."""

import json
import shutil
from pathlib import Path

import pytest
import test_owner_recovery as recovery

from multi_agent.cli import project_owner
from multi_agent.cli.owner_records import write_record

ledger = recovery.ledger
project = recovery.project
synthetic_codex_auth_and_fake_environment = (
    recovery.synthetic_codex_auth_and_fake_environment
)


@pytest.fixture
def retained(ledger, request):
    action = request.param.removeprefix("old-")
    reviewing = action == "review"
    state = ledger.root / "state.json"
    if reviewing:
        ledger.run("run")
    prior = state.read_bytes() if state.exists() else None
    ledger.stopped = False
    ledger.error = {"detail": "Still active", "failure_category": "cancelled"}
    failed = ledger.run(action, status=1)
    history = "reviews" if reviewing else "attempts"
    entry = failed[history][-1]
    receipt = Path(entry["receipt"])
    workspace = ledger.snapshots[0] if reviewing else receipt.parent / "workspace"
    try:
        assert entry["failure_category"] == "cleanup_incomplete"
        assert workspace.is_dir()
        if request.param.startswith("old-"):
            # Previous versions only kept the shutdown evidence in the receipt.
            data = json.loads(receipt.read_bytes())
            assert data["runtime"]["processes_stopped"] is False
            data.pop("retained_workspace", None)
            data["transition"]["entry"].pop("failure_category")
            data["transition"]["view"].pop("failure_category")
            entry.pop("failure_category")
            entry["receipt_sha256"] = write_record(receipt, data)
        before = receipt.read_bytes()
        # An older writer can append a valid delivery and approval without
        # enforcing this stop. Issue those receipts in the next free folders.
        if prior is None:
            state.unlink()
        else:
            state.write_bytes(prior)
        ledger.stopped = True
        ledger.error = None
        success = ledger.run("work")
        assert success["workflow_outcome"] == "checks_and_review_passed"
        mixed = json.loads(state.read_bytes())
        assert mixed[history][0]["attempt"] > entry["attempt"]
        mixed[history].insert(0, entry)
        state.write_text(json.dumps(mixed))
        original = state.read_bytes()
        count = len(ledger.turns)
        yield success
        assert state.read_bytes() == original and receipt.read_bytes() == before
        assert workspace.is_dir() and len(ledger.turns) == count
    finally:
        if reviewing and workspace.exists():
            assert workspace.name.startswith("project-owner-review-")
            for path in (workspace, *workspace.rglob("*")):
                if path.is_dir() and not path.is_symlink():
                    path.chmod(0o700)
            shutil.rmtree(workspace)


@pytest.mark.parametrize(
    "retained", ["run", "review", "old-run", "old-review"], indirect=True
)
def test_later_approval_cannot_settle_a_retained_workspace(ledger, retained):
    current = ledger.run("show")
    assert current["candidate"] == retained["candidate"]
    assert current["public_verification"] == retained["public_verification"]
    assert current["review"] == retained["review"]
    assert current.get("failure_category") == "cleanup_incomplete"
    assert current["status"] == "candidate_ready"
    assert current["workflow_outcome"] == "open"
    assert not current["independently_reviewed"]
    for action in ("run", "review", "work"):
        assert "stop" in ledger.refuse(action).lower()


def test_unresolved_index_stop_alone_is_not_overridden_by_an_approval(ledger):
    approved = ledger.run("work")
    index = ledger.root / "state.json"
    mixed = json.loads(index.read_bytes())
    mixed["failure_category"] = "cleanup_incomplete"
    index.write_text(json.dumps(mixed))
    current = ledger.run("show")
    assert current["review"] == approved["review"]
    assert current["workflow_outcome"] == "open"
    assert not current["independently_reviewed"]
    assert "stop" in ledger.refuse("work").lower()


@pytest.mark.parametrize("retained", ["old-review"], indirect=True)
def test_inaccessible_legacy_stop_evidence_cannot_certify_cleanup(ledger, retained):
    receipt = ledger.root / "review-1" / "receipt.json"
    original = receipt.read_bytes()
    try:
        receipt.unlink()
        current = ledger.run("show")
        assert current["review"] == retained["review"]
        assert current["workflow_outcome"] == "open"
        assert not current["independently_reviewed"]
        assert current["failure_category"] == "cleanup_incomplete"
        assert "stop" in ledger.refuse("review").lower()
    finally:
        receipt.write_bytes(original)


def test_interrupted_workspace_is_not_released_by_another_delivery(ledger, monkeypatch):
    def lost_controller(role, args, cwd, folder, *rest):
        (folder / "logs").mkdir(exist_ok=True)
        raise KeyboardInterrupt

    with monkeypatch.context() as local:
        local.setattr(project_owner, "_turn", lost_controller)
        with pytest.raises(KeyboardInterrupt):
            ledger.run("run")
    state = ledger.root / "state.json"
    interrupted = json.loads(state.read_bytes())["attempts"][0]
    workspace = ledger.root / "run-1" / "workspace"
    assert interrupted["status"] == "running" and workspace.is_dir()
    assert not interrupted.get("publication_sha256")
    state.unlink()
    approved = ledger.run("work")
    assert approved["workflow_outcome"] == "checks_and_review_passed"
    # A downlevel writer marks the abandoned turn interrupted without checking
    # whether it left a workspace behind.
    mixed = json.loads(state.read_bytes())
    interrupted["status"] = "interrupted"
    mixed["attempts"].insert(0, interrupted)
    state.write_text(json.dumps(mixed))
    turns = len(ledger.turns)
    current = ledger.run("show")
    assert current["workflow_outcome"] == "open"
    assert current["failure_category"] == "cleanup_incomplete"
    assert not current["independently_reviewed"]
    assert "stop" in ledger.refuse("run").lower()
    assert len(ledger.turns) == turns and workspace.is_dir()
