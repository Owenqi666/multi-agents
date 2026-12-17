"""Recover the Git-to-SQLite handoff under the repository's executor lease."""

import os
import re
import sys
from dataclasses import replace
from pathlib import Path

from multi_agent.core.integration import IntegrationCandidate, IntegrationRecord
from multi_agent.core.task_execution import task_execution_hash
from multi_agent.store.integration_store import IntegrationStore

from .integration_git import IntegrationGit, verify_integration_refs
from .snapshot import _OID
from .task_context import (
    _check_lease,
    _Database,
    _directory,
    _identity,
    _json,
    _json_bytes,
    _read_file,
    _store_database,
    _sync_directory,
    _write_control,
)
from .workspaces import ExecutorLease


def _intent(key: str, record: IntegrationRecord) -> bytes:
    return _json_bytes(
        {
            "version": 1,
            "request_sha256": key,
            "integration_id": record.integration_id,
            "target_ref": record.target_ref,
            "target_baseline": record.target_baseline,
            "candidate": record.result,
            "binding_sha256": task_execution_hash((key, record)),
        }
    )


def _reserve(path: Path, record: IntegrationRecord) -> None:
    # Expose only a complete, synced intent. A process exit before link() leaves
    # an inert temporary file, never an instruction to adopt a Git ref.
    temporary = path.with_suffix(f".{record.integration_id}.tmp")
    _write_control(temporary, _intent(path.stem, record))
    try:
        os.link(temporary, path, follow_symlinks=False)
        _sync_directory(path.parent)
    finally:
        temporary.unlink()


def _check_intent(path: Path, record: IntegrationRecord) -> None:
    if _read_file(path, mode=0o400)[2] != _intent(path.stem, record):
        raise ValueError(f"integration publication intent changed at {path}")


def _retire(path: Path, record: IntegrationRecord) -> None:
    _check_intent(path, record)
    path.unlink()
    _sync_directory(path.parent)


def _restore(path: Path, current: IntegrationRecord) -> IntegrationRecord:
    from .integration_cli import _candidate_ref

    try:
        _, _, raw = _read_file(path, mode=0o400)
        value = _json(raw)
    except (OSError, ValueError, RecursionError) as error:
        raise ValueError(
            f"cannot read integration publication intent at {path}: {error}"
        ) from error
    identifier = value.get("integration_id")
    candidate = value.get("candidate")
    commit = candidate.get("commit") if isinstance(candidate, dict) else None
    if (
        not isinstance(identifier, str)
        or not re.fullmatch("[0-9a-f]{32}", identifier)
        or not isinstance(commit, str)
        or not _OID.fullmatch(commit)
    ):
        raise ValueError(f"invalid integration publication intent at {path}")
    # commit-tree timestamps can differ on retry. Only the original ID and
    # commit come from the intent. Recompute the tree and every frozen input.
    assert isinstance(current.result, IntegrationCandidate)
    prior = replace(
        current,
        integration_id=identifier,
        result=IntegrationCandidate(
            _candidate_ref(identifier), commit, current.result.tree
        ),
    )
    if raw != _intent(path.stem, prior):
        raise ValueError(f"integration publication intent differs at {path}")
    return prior


def _committed(
    database: _Database, record: IntegrationRecord, rebased_from: str | None
) -> bool:
    database.check()
    with IntegrationStore.open_readonly(database.path) as reader:
        if _store_database(reader) != database:
            raise ValueError("integration publication database changed")
        try:
            stored = reader.load_integration(record.integration_id)
        except KeyError as error:
            if (
                error.args != (record.integration_id,)
                or reader.integration_parent(record.integration_id) is not None
            ):
                raise
            return False
        if (
            task_execution_hash(stored) != task_execution_hash(record)
            or reader.integration_parent(record.integration_id) != rebased_from
        ):
            raise ValueError(
                f"integration {record.integration_id} has a different binding"
            )
    return True


def publish_integration(
    store: IntegrationStore,
    database: _Database,
    lease: ExecutorLease,
    git: IntegrationGit,
    fresh: IntegrationRecord,
    *,
    rebased_from: str | None,
    request: dict[str, object],
) -> IntegrationRecord:
    """Finish one pending publication or start a new explicit integration."""
    record = fresh
    _check_lease(lease)
    database.check()
    if (
        _store_database(store) != database
        or str(lease.repository) != record.repository
        or git.repository != lease.repository
    ):
        raise ValueError("integration publication database or repository changed")
    key = task_execution_hash(
        {
            "database": database.value(),
            "database_parent": database.parent_identity,
            "repository": record.repository,
            "repository_identity": _identity(lease.repository.lstat()),
            "target": record.target_ref,
            "baseline": record.target_baseline,
            "members": record.members,
            "rebased_from": rebased_from,
            "request": request,
        }
    )
    directory = lease.repository / "multi-agent-integration-publications"
    if not directory.exists():
        directory.mkdir(mode=0o700)
        _sync_directory(lease.repository)
    _directory(directory)
    prepared = directory / f"{key}.prepared"
    pinned = directory / f"{key}.pinned"
    pending: Path | None = None
    for path in prepared, pinned:
        if path.exists() or path.is_symlink():
            if pending is not None:
                raise ValueError(f"ambiguous integration publication intents for {key}")
            pending = path
    if pending is not None:
        record = _restore(pending, fresh)
    try:
        if pending is not None:
            assert isinstance(record.result, IntegrationCandidate)
            # Only SQLite proves completion. After commit a new create must
            # remain independent, even if the interrupted CLI returned 130.
            start_new = _committed(database, record, rebased_from)
            if not start_new and pending == prepared:
                actual = git.ref_commit(record.result.ref)
                if actual is not None and actual != record.result.commit:
                    raise ValueError(
                        f"integration reference changed: {record.result.ref}"
                    )
                # An interrupted preparation without a published ref has
                # nothing to recover. Never recreate a confirmed missing pin.
                if actual is None:
                    start_new = True
            if start_new:
                _retire(pending, record)
                pending = None
                record = fresh
        candidate = record.result
        assert isinstance(candidate, IntegrationCandidate)
        if pending is None:
            if git.ref_commit(record.target_ref) != record.target_baseline:
                raise ValueError("integration target changed before publication")
            if git.ref_commit(candidate.ref) is not None or _committed(
                database, record, rebased_from
            ):
                raise ValueError(
                    f"integration reference already exists: {candidate.ref}"
                )
            _reserve(prepared, record)
            git.pin(candidate.ref, candidate.commit)
        if pending != pinned:
            prepared.rename(pinned)
            _sync_directory(directory)
        with verify_integration_refs(
            lease.repository,
            record.target_ref,
            record.target_baseline,
            candidate.ref,
            candidate.commit,
        ):
            if git.tree(candidate.commit) != candidate.tree or not git.is_ancestor(
                record.target_baseline, candidate.commit
            ):
                raise ValueError(f"invalid integration candidate at {candidate.ref}")
            for member in record.members:
                if git.ref_commit(member.delivery.ref) != member.delivery.candidate:
                    raise ValueError(
                        f"integration member changed: {member.task_run_id}"
                    )
            _check_lease(lease)
            database.check()
            _check_intent(pinned, record)
            store.create_integration(record, rebased_from=rebased_from)
            if not _committed(database, record, rebased_from):
                raise ValueError("integration publication was not committed")
            _check_lease(lease)
            _retire(pinned, record)
        return record
    except (Exception, KeyboardInterrupt) as error:
        assert isinstance(record.result, IntegrationCandidate)
        note = (
            f"Integration ref: {record.result.ref}. Check integration show "
            f"{record.integration_id} --database <same database> before retrying. "
            "Retry only if the record is absent and the original inputs are unchanged."
        )
        error.add_note(note)
        if isinstance(error, KeyboardInterrupt):
            print(note, file=sys.stderr)
        raise
