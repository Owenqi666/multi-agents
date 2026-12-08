"""Freeze host-selected outputs and runtime resources for a reviewed scratch card."""

import json
import os
import stat
from dataclasses import asdict
from pathlib import Path
from typing import Any

from multi_agent.core.planning import planning_hash, planning_json
from multi_agent.core.planning_execution import PlanningExecutionPolicy, prepared_for
from multi_agent.store.planning_store import PlanningStore
from multi_agent.store.project_store import ProjectStore

from .planning_context import capture_planning_policy
from .stage_scratch import verified_stage_scratch


def _checked_document(row: Any) -> dict[str, Any]:
    doc: dict[str, Any] = json.loads(row["document"])
    if planning_hash(doc) != row["sha256"]:
        raise ValueError("scratch authorization document digest changed")
    return doc


def load_scratch_contract(
    store: PlanningStore, planning_run_id: str
) -> dict[str, Any] | None:
    row = store._connection.execute(
        "SELECT document, sha256 FROM scratch_execution_contracts WHERE planning_run_id=?",
        (planning_run_id,),
    ).fetchone()
    if row is None:
        return None
    doc = _checked_document(row)
    state = store.load_planning(planning_run_id)
    if (
        not state.card
        or not state.projection
        or doc["card_hash"] != state.card.task_hash
        or doc["stage_run_id"] != state.planning_input.scratch_workspace_id
        or doc["stage_run_id"] != state.projection.stage_run_id
    ):
        raise ValueError(
            "scratch execution contract no longer matches the reviewed card"
        )
    return doc


def bind_scratch_contract(store: ProjectStore, identifier: str, path: Path) -> None:
    from .scratch_checks import capture_scratch_runtime

    state = store.load_planning(identifier)
    card = state.card
    workspace = state.planning_input.scratch_workspace_id
    if (
        not state.can_bind
        or workspace is None
        or card is None
        or state.projection is None
    ):
        raise ValueError(
            "a scratch execution contract requires a reviewed scratch leaf"
        )
    stage_root = verified_stage_scratch(store, workspace)
    source = path.expanduser().absolute()
    if (
        source.resolve(strict=True) != source
        or source.is_relative_to(stage_root)
        or source.is_relative_to(
            Path(state.planning_input.frozen_rules.repository).resolve(strict=True)
        )
    ):
        raise ValueError(
            "supply a private operator contract outside the repository and stage scratch"
        )
    with os.fdopen(
        os.open(source, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as stream:
        st = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.getuid()
            or st.st_mode & 0o077
            or st.st_size > 65536
        ):
            raise ValueError("scratch contract must be a private operator-owned file")
        doc = json.loads(stream.read(65537))
    fields = {
        "stage_run_id",
        "card_id",
        "card_hash",
        "command",
        "runtime_read_paths",
        "scanner",
        "command_log",
        "environment_report",
    }
    if (
        not isinstance(doc, dict)
        or set(doc) != fields
        or (doc["stage_run_id"], doc["card_id"], doc["card_hash"])
        != (workspace, card.id, card.task_hash)
    ):
        raise ValueError(
            "scratch contract must identify the exact stage, card and reviewed hash"
        )
    commands = {
        cmd.name: cmd for cmd in state.planning_input.frozen_rules.rules.commands
    }
    if not isinstance(doc["command"], str) or doc["command"] not in commands:
        raise ValueError(
            "select a registered interpreter command from the frozen rules"
        )
    command = commands[doc["command"]]
    scope = set(card.write_scope)
    outputs = [
        doc[k] for k in ("command_log", "environment_report") if doc[k] is not None
    ]
    if doc["command_log"] is not None and command.name not in card.test_refs:
        raise ValueError("a named command log requires a registered test on this card")
    scanner = doc["scanner"]
    if scanner is not None:
        if (
            not isinstance(scanner, dict)
            or set(scanner) != {"script", "stdout"}
            or not isinstance(scanner["script"], str)
            or not isinstance(scanner["stdout"], str)
            or not scanner["script"].endswith(".py")
            or not scanner["stdout"].endswith(".json")
        ):
            raise ValueError(
                "scratch scanner requires an approved Python script and JSON stdout target"
            )
        outputs += [scanner["script"], scanner["stdout"]]
    if any(not isinstance(p, str) or p not in scope for p in outputs) or len(
        set(outputs)
    ) != len(outputs):
        raise ValueError(
            "scratch contract outputs must be distinct files in the reviewed write scope"
        )
    roots = doc.pop("runtime_read_paths")
    if not isinstance(roots, list) or not all(
        isinstance(p, str) and Path(p).is_absolute() for p in roots
    ):
        raise ValueError(
            "runtime read paths must be explicitly selected absolute paths"
        )
    doc.update(
        runtime=capture_scratch_runtime(command.executable, tuple(roots)),
        command_argv=list(command.argv),
    )
    raw = planning_json(doc)
    with store._connection:
        store._connection.execute("BEGIN IMMEDIATE")
        previous = store._connection.execute(
            "SELECT document FROM scratch_execution_contracts WHERE planning_run_id=?",
            (identifier,),
        ).fetchone()
        if previous is not None:
            if previous["document"] != raw:
                raise ValueError(
                    "the existing scratch leaf retains its frozen execution contract"
                )
            return
        if store._connection.execute(
            "SELECT 1 FROM scratch_leaf_deliveries WHERE planning_run_id=?",
            (identifier,),
        ).fetchone():
            raise ValueError("scratch delivery already started before this contract")
        store._connection.execute(
            "INSERT INTO scratch_execution_contracts VALUES(?,?,?)",
            (identifier, raw, planning_hash(doc)),
        )


def bind_fork_providers(
    store: ProjectStore,
    stage_run_id: str,
    old_database: Path,
    executables: dict[str, str],
) -> None:
    """Register new native entrypoints in an isolated copy, preserving sealed attempts."""
    target = verified_stage_scratch(store, stage_run_id)
    stage = store.load_stage(stage_run_id)
    with ProjectStore.open_readonly(old_database) as historical:
        old_target = verified_stage_scratch(historical, stage_run_id)
        prior = historical.load_stage(stage_run_id)
        leaves = historical.leaf_runs(stage_run_id)
        if (
            prior.to_dict() != stage.to_dict()
            or target.samefile(old_target)
            or old_target.parent == target.parent
            or prior.scratch_identity == stage.scratch_identity
            or leaves != store.leaf_runs(stage_run_id)
        ):
            raise ValueError(
                "expected a separate copy of the same stage with a fresh grant"
            )
        for run_id in (prior.planning_run_id, *leaves.values()):
            if historical.load_planning(run_id) != store.load_planning(run_id):
                raise ValueError("copied planning history differs from its original")
        split = historical.load_planning(prior.planning_run_id).current("draft")
        prepared = prepared_for(split) if split else None
        if prepared is None:
            raise ValueError("source stage lacks its frozen splitter policy")
    policy = prepared.policy
    new = capture_planning_policy(
        executables,
        {p.provider: p.max_attempts for p in policy.providers},
        policy.timeout,
        policy.grace,
    )
    doc = {
        "source_database": str(old_database.resolve(strict=True)),
        "source_grant": prior.scratch_identity,
        "grant": stage.scratch_identity,
        "original": asdict(policy),
        "replacement": asdict(new),
    }
    with store._connection:
        store._connection.execute("BEGIN IMMEDIATE")
        if store._connection.execute(
            "SELECT 1 FROM scratch_leaf_deliveries WHERE stage_run_id=?",
            (stage_run_id,),
        ).fetchone():
            raise ValueError("cannot rebind an active scratch delivery")
        store._connection.execute(
            "INSERT INTO scratch_fork_providers VALUES(?,?,?)",
            (stage_run_id, planning_json(doc), planning_hash(doc)),
        )


def scratch_provider_policy(
    store: PlanningStore, stage_run_id: str, policy: PlanningExecutionPolicy
) -> PlanningExecutionPolicy:
    row = store._connection.execute(
        "SELECT document,sha256 FROM scratch_fork_providers WHERE stage_run_id=?",
        (stage_run_id,),
    ).fetchone()
    if row is None:
        return policy
    doc = _checked_document(row)
    grant = verified_stage_scratch(store, stage_run_id).stat()
    if doc["grant"] != [grant.st_dev, grant.st_ino]:
        raise ValueError("scratch fork provider binding differs from this grant")

    def identities(items: list[dict[str, Any]]) -> list[tuple[Any, ...]]:
        return [
            (
                item["provider"],
                item["executable"],
                tuple(item["executable_identity"]),
                item["executable_sha256"],
            )
            for item in items
        ]

    new = doc["replacement"]
    if identities(asdict(policy)["providers"]) not in (
        identities(doc["original"]["providers"]),
        identities(new["providers"]),
    ):
        raise ValueError("scratch fork provider policy differs from its sealed source")
    resolved = capture_planning_policy(
        {p["provider"]: p["executable"] for p in new["providers"]},
        {p.provider: p.max_attempts for p in policy.providers},
        policy.timeout,
        policy.grace,
    )
    if identities(asdict(resolved)["providers"]) != identities(new["providers"]):
        raise ValueError("scratch fork executable identity changed")
    return resolved
