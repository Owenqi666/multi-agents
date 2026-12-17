"""Durable whole-task reservations, immutable receipts and private Git publication."""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from multi_agent.adapters.runtime_decode import strict_json_loads
from multi_agent.core.dispatch import ImplementationChoice, OwnerScope
from multi_agent.core.planning import planning_hash, planning_json
from multi_agent.core.project_plan import ConfirmedGoal
from multi_agent.store.task_codec import _workspace

from . import workspaces
from .integration_git import read_ref, read_tree
from .snapshot import _OID
from .task_context import _sync_directory
from .workspaces import ExecutorLease

type Record = dict[str, Any]

SUITE_STOP_RECORD = "unconfirmed-suite.json"
SUITE_STOP_NOTE = (
    "Public test stop is unconfirmed. Reconcile the runner before retrying."
)


def suite_unconfirmed(root: Path, *, locked: bool = True) -> bool:
    path = root / SUITE_STOP_RECORD
    if not (path.exists() or path.is_symlink()):
        return False
    if not locked:
        # A reader without the lease cannot claim a live handoff was lost.
        # It also cannot verify or reuse any previous approval.
        try:
            return read_record(path)[0].get("in_flight") is not True
        except (ValueError, OSError):
            return True
    return True


def release_suite(root: Path, digest: str) -> None:
    """Clear only this controller's handoff after all processes have stopped."""
    path = root / SUITE_STOP_RECORD
    read_record(path, digest)
    path.unlink()
    _sync_directory(root)


def write_record(path: Path, value: Record) -> str:
    if path.resolve() != path:
        raise ValueError("owner records must have host-owned paths")
    raw = (planning_json(value) + "\n").encode()
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, path)
            _sync_directory(path.parent)
        finally:
            temporary.unlink(missing_ok=True)
    return hashlib.sha256(raw).hexdigest()


def read_record(path: Path, expected: str | None = None) -> tuple[Record, str]:
    if path.resolve(strict=True) != path or not path.is_file():
        raise ValueError(f"expected a regular owner record at {path}")
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    if expected is not None and digest != expected:
        raise ValueError(f"owner record at {path} differs from its digest")
    value = strict_json_loads(raw.decode())
    if not isinstance(value, dict):
        raise TypeError(f"owner record at {path} must be an object")
    return value, digest


def attempt_folder(root: Path, entry: Record, *, review: bool = False) -> Path:
    number = entry["attempt"]
    if type(number) is not int or number <= 0:
        raise ValueError("invalid owner attempt number")
    return root / (("review-" if review else "run-") + str(number))


def read_receipt(
    root: Path, view: Record, entry: Record, *, review: bool, reserved: bool = False
) -> tuple[Record, str]:
    path = attempt_folder(root, entry, review=review) / "receipt.json"
    receipt, digest = read_record(path)
    recorded = receipt["transition"]["entry"]
    if reserved and entry.get("publication_sha256"):
        original = {key: value for key, value in receipt.items() if key != "transition"}
        expected = hashlib.sha256((planning_json(original) + "\n").encode()).hexdigest()
        if expected != entry["publication_sha256"]:
            raise ValueError(
                "terminal owner receipt differs from its publication intent"
            )
    if (
        receipt["scope"] != "whole_task"
        or receipt["owner_id"] != view["owner_id"]
        or receipt["candidate_before"] != entry["start_candidate"]
        or receipt["role"] != entry["request"]["role"]
        or recorded["receipt"] != str(path)
        or recorded["status"] == "running"
        or any(
            planning_json(recorded.get(key)) != planning_json(entry.get(key))
            for key in (
                "attempt",
                "start_candidate",
                "request",
                "workspace_sha256",
                "workspace_token",
                "publication_sha256",
            )
        )
        or (
            not reserved
            and planning_json({**recorded, "receipt_sha256": digest})
            != planning_json(entry)
        )
    ):
        raise ValueError("whole-task receipt differs from the reserved attempt")
    return receipt, digest


def check_owner_commit(
    repo: Path, baseline: str, candidate: str, role: Record | None
) -> OwnerScope:
    """Apply the original implementation policy to a checkpoint or recovered delivery."""
    if not _OID.fullmatch(baseline) or not _OID.fullmatch(candidate):
        raise ValueError("invalid whole-task baseline or candidate")
    scope = workspaces.load_owner_scope(
        repo, baseline, ImplementationChoice(**role) if role is not None else None
    )
    if baseline != candidate:
        changed = workspaces._git(
            repo,
            "diff-tree",
            "--no-commit-id",
            "--no-renames",
            "--name-only",
            "--ignore-submodules=none",
            "-r",
            "-z",
            baseline,
            candidate,
            "--",
        )
        paths = tuple(p.decode() for p in changed.split(b"\0") if p)
        workspaces.check_delivery_paths(paths, None, scope.protected_paths, scope)
    return scope


def verify_delivery(
    goal: ConfirmedGoal, entry: Record, receipt: Record, *, pending: bool = False
) -> str | None:
    """Check the exact direct ref and tree. A repeated delivery can reuse its start commit."""
    repo = Path(goal.git_common_dir)
    delivery = receipt["delivery"]
    sha = delivery["candidate"]
    ref = delivery["ref"]
    parent = entry["start_candidate"]
    if (
        not _OID.fullmatch(sha)
        or not _OID.fullmatch(parent)
        or not re.fullmatch(r"refs/multi-agent/candidates/[0-9a-f]{32}", ref)
        or (
            "workspace_token" in entry
            and ref.rsplit("/", 1)[1] != entry["workspace_token"]
        )
        or delivery["baseline"] != goal.baseline_commit
        or receipt["candidate_before"] != parent
        or receipt["inputs"]["candidate"] != parent
        or receipt["inputs"]["owner_attempt"] != entry["attempt"]
        or receipt["inputs"]["original_baseline"] != goal.baseline_commit
        or receipt["inputs"]["original_goal"] != goal.original_goal
        or receipt["inputs"]["confirmed_goal"] != goal.confirmed_goal
        or receipt["role"] != entry["request"]["role"]
        or receipt["error"] is not None
        or stop_unconfirmed(receipt)
        or receipt["result"]["status"] not in ("delivered", "needs_support")
        or (
            not delivery["changed_paths"]
            and not (
                receipt["result"]["status"] == "needs_support"
                and sha == parent != goal.baseline_commit
            )
        )
        or read_tree(repo, sha) != delivery["tree"]
    ):
        raise ValueError("whole-task delivery is inconsistent with its owner or commit")
    if sha != parent:
        parents = workspaces._git(repo, "rev-list", "--parents", "-1", sha)
        if parents.decode().split() != [sha, parent]:
            raise ValueError("owner delivery has another parent")
    check_owner_commit(repo, goal.baseline_commit, sha, receipt["role"])
    current = read_ref(repo, ref)
    if current != sha and not (pending and current is None):
        raise ValueError("whole-task private reference no longer matches its delivery")
    return current


def stop_unconfirmed(receipt: Record) -> bool:
    runtime = receipt.get("runtime") or {}
    # Older receipts need not include these flags. An explicit negative or
    # indeterminate ownership report must survive restart.
    return (
        "retained_workspace" in receipt
        or any(
            key in runtime and runtime[key] is not True
            for key in ("processes_stopped", "resources_released")
        )
        or (receipt.get("error") or {}).get("raw_type") == "adapter.cleanup_incomplete"
    )


def review_handoff_binding(view: Record, entry: Record) -> str:
    return planning_hash(
        [view["owner_id"], entry["attempt"], entry["start_candidate"], entry["request"]]
    )


def _review_stop_pending(root: Path, view: Record, entry: Record) -> bool:
    folder = attempt_folder(root, entry, review=True)
    marker = folder / "handoff.json"
    try:
        handoff, _ = read_record(marker)
    except FileNotFoundError:
        # Older writers had no handoff record. Starting the transport created
        # the log directory, even if no event reached its transcript.
        logs = folder / "logs"
        return marker.is_symlink() or logs.exists() or logs.is_symlink()
    except (OSError, ValueError, TypeError):
        return True
    return (
        handoff.get("binding") != review_handoff_binding(view, entry)
        or handoff.get("released") is not True
    )


def _pending_stop(root: Path, view: Record, entry: Record, *, review: bool) -> bool:
    category = entry.get("failure_category")
    if category == "cleanup_incomplete":
        return True
    if review and entry["status"] in ("running", "interrupted"):
        return _review_stop_pending(root, view, entry)
    if not review and entry["status"] == "interrupted":
        workspace = attempt_folder(root, entry) / "workspace"
        return workspace.exists() or workspace.is_symlink()
    if entry["status"] != "failed" or not entry.get("receipt_sha256"):
        return False
    # Older writers only recorded shutdown evidence in the receipt. Also
    # recheck a current failure even if the index names a different cause.
    history = view["reviews" if review else "attempts"]
    if category and (view["status"] != "failed" or entry is not history[-1]):
        return False
    try:
        receipt, _ = read_receipt(root, view, entry, review=review)
        return stop_unconfirmed(receipt)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return True


def unresolved_stop(root: Path, view: Record, *, locked: bool) -> str | None:
    """A later receipt from an older writer cannot confirm a previous stop."""
    if suite_unconfirmed(root, locked=locked):
        return SUITE_STOP_NOTE
    for history, reviewing in ((view["attempts"], False), (view["reviews"], True)):
        for entry in reversed(history):
            if (
                reviewing
                and not locked
                and entry is history[-1]
                and entry["status"] == "running"
                and view["status"] == "reviewing"
            ):
                # A read without the lease can overlap a live controller.
                continue
            if _pending_stop(root, view, entry, review=reviewing):
                folder = attempt_folder(root, entry, review=reviewing)
                return (
                    f"The previous stop was not confirmed in {folder}. "
                    "Reconcile its workspace and runtime before retrying."
                )
    if view.get("failure_category") == "cleanup_incomplete":
        return "The previous stop was not confirmed. Reconcile it before retrying."
    return None


def reconcile_publication(
    lease: ExecutorLease, root: Path, goal: ConfirmedGoal, view: Record
) -> Record | None:
    """Resume only the private publication bound before Git's create-only update."""
    if note := unresolved_stop(root, view, locked=True):
        raise ValueError(note)
    if not view["attempts"]:
        return None
    entry = view["attempts"][-1]
    if entry["status"] != "running":
        return None
    folder = attempt_folder(root, entry)
    checkout = folder / "workspace"
    if not entry.get("workspace_sha256"):
        if (
            "workspace_sha256" not in entry
            or checkout.exists()
            or checkout.is_symlink()
        ):
            raise ValueError(
                "unbound owner workspace or publication requires reconciliation"
            )
        return None  # Interrupted after reservation, before workspace creation.
    record = _workspace(
        read_record(folder / "workspace.json", entry["workspace_sha256"])[0]
    )
    if (
        record.root != str(checkout)
        or record.repository != goal.git_common_dir
        or record.repository != str(lease.repository)
        or record.source != str(lease.source)
        or record.start_commit != entry["start_candidate"]
        or record.task_baseline != goal.baseline_commit
        or record.owner_token != entry["workspace_token"]
        or not re.fullmatch(r"[0-9a-f]{32}", record.owner_token)
    ):
        raise ValueError("whole-task workspace differs from the reserved attempt")
    retained = checkout.exists() or checkout.is_symlink()
    admin = Path(record.git_directory)
    ref = "refs/multi-agent/candidates/" + record.owner_token
    if not (expected := entry.get("publication_sha256")):
        if (
            retained
            or admin.exists()
            or admin.is_symlink()
            or read_ref(lease.repository, ref)
        ):
            raise ValueError(
                "Owner stop or publication is unconfirmed. Reconcile the retained workspace."
            )
        return None

    receipt, _ = read_record(folder / "publication.json", expected)
    reservation = {k: v for k, v in entry.items() if k != "publication_sha256"}
    if (
        receipt["reservation_sha256"] != planning_hash(reservation)
        or receipt["owner_id"] != view["owner_id"]
        or receipt["scope"] != "whole_task"
    ):
        raise ValueError("pending publication differs from the owner reservation")
    published = verify_delivery(goal, entry, receipt, pending=True)
    delivery = receipt["delivery"]
    candidate = delivery["candidate"]
    inspection = workspaces._inspection(
        workspaces._baseline_files(lease.repository, candidate)
    )
    paths = workspaces._delivery_paths(
        lease.repository,
        goal.baseline_commit,
        inspection,
        None,
        tuple(receipt["inputs"]["protected_paths"]),
    )
    if (
        list(paths) != delivery["changed_paths"]
        or inspection.digest != delivery["digest"]
    ):
        raise ValueError("pending owner delivery differs from the frozen files")
    if retained:
        if workspaces.inspect_workspace(lease, record).digest != inspection.digest:
            raise ValueError("pending owner workspace changed after inspection")
        if published is None:
            # The controller stopped between the intent and update-ref. The owned,
            # unchanged checkout is still present. Never resurrect a lost final ref.
            if workspaces._candidate_ref(lease, record) != ref:
                raise ValueError("unexpected owner publication reference")
            workspaces._git(
                lease.repository,
                "update-ref",
                "--no-deref",
                ref,
                candidate,
                "0" * len(candidate),
            )
        workspaces.remove_workspace(lease, record)
    elif published is None or admin.exists() or admin.is_symlink():
        raise ValueError("missing owner publication or incomplete workspace cleanup")
    return receipt
