"""Retain a verified accepted prerequisite when a project continues in a new clone."""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from multi_agent.core.planning import planning_json
from multi_agent.core.project_plan import (
    StageDependency,
    StageIntegrationProof,
    StageRun,
)
from multi_agent.store.integration_store import IntegrationStore
from multi_agent.store.project_store import ProjectStore

from .snapshot import _git, _resolve_commit


def inherit_acceptance(
    store: ProjectStore, database: Path, plan_id: str, stage_id: str, source_db: Path
) -> dict[str, Any]:
    from .project_stage import _prerequisite_run, stage_view

    plan = store.show_plan(plan_id)
    run = _prerequisite_run(store, plan_id, stage_id)
    if run is None or run.plan_id == plan_id or run.mode != "delegate":
        raise ValueError("expected an inherited delegated stage of the source plan")
    source_plan = store.show_plan(run.plan_id)
    if source_plan["goal"]["git_common_dir"] == plan["goal"]["git_common_dir"]:
        raise ValueError(
            "inherited acceptance requires an independent continuation repository"
        )
    if source_db.resolve(strict=True) == database.resolve(strict=True):
        raise ValueError(
            "the original workbench database is required to verify its execution"
        )
    with ProjectStore.open_readonly(source_db) as source:
        if (
            source.load_stage(run.stage_run_id) != run
            or source.show_plan(run.plan_id) != source_plan
        ):
            raise ValueError(
                "source stage or source plan differs from the archived record"
            )
        result = stage_view(source, source_db, run)
    integration = result["integration"]
    if not (integration and result["review_satisfied"] and result["tests_passed"]):
        raise ValueError(
            "source stage lacks verified testing and a ready independent review"
        )
    iid = integration["integration_id"]
    with (
        IntegrationStore.open_readonly(source_db) as original,
        IntegrationStore.open_readonly(database) as target,
    ):
        accepted = original.load_integration_acceptance(iid)
        if accepted is None or target.load_integration_acceptance(iid) != accepted:
            raise ValueError(
                "acceptance differs between the original and continued databases"
            )
    if (
        accepted.candidate.commit != result["candidate"]
        or accepted.review_round_id != result["review_round_id"]
        or accepted.test_evidence_hash != integration["test_evidence_hash"]
        or accepted.test_attempt != result["test_attempt"]
        or accepted.snapshot_id != integration["review_snapshot_id"]
    ):
        raise ValueError("accepted coordinates differ from the verified test or review")
    proof = {
        "source_plan_id": run.plan_id,
        "stage_run_id": run.stage_run_id,
        "stage_id": run.stage_id,
        "acceptance": asdict(accepted),
    }
    project = plan["goal"]["project_id"]
    with store._connection as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            "INSERT INTO continued_stage_acceptances VALUES (?, ?, ?) ON CONFLICT DO NOTHING",
            (project, run.stage_run_id, planning_json(proof)),
        )
        if planning_json(
            stored_acceptance(store, project, run.stage_run_id)
        ) != planning_json(proof):
            raise ValueError("a different source acceptance is already registered")
        inherited_dependency(store, plan_id, run)
    return proof


def stored_acceptance(
    store: ProjectStore, project: str, run: str
) -> dict[str, Any] | None:
    if store._connection.execute("PRAGMA user_version").fetchone()[0] < 21:
        return None
    row = store._connection.execute(
        "SELECT proof FROM continued_stage_acceptances WHERE project_id=? AND stage_run_id=?",
        (project, run),
    ).fetchone()
    return json.loads(row[0]) if row else None


def inherited_dependency(
    store: ProjectStore, plan_id: str, run: StageRun
) -> StageDependency | None:
    if run.plan_id == plan_id:
        return None
    plan = store.show_plan(plan_id)
    original = store.show_plan(run.plan_id)["goal"]
    if original["git_common_dir"] == plan["goal"]["git_common_dir"]:
        return None
    # A copied database cannot substitute the source checkout for an explicit
    # carry. Its acceptance and review must still describe the same integration.
    try:
        entry = stored_acceptance(store, plan["goal"]["project_id"], run.stage_run_id)
        if entry is None:
            raise ValueError("the continued stage requires an inherited acceptance")
        a = entry["acceptance"]
        if (
            entry["source_plan_id"] != run.plan_id
            or entry["stage_run_id"] != run.stage_run_id
            or entry["stage_id"] != run.stage_id
            or not isinstance(a, dict)
            or not store.matches_continued_acceptance(
                original["git_common_dir"], run, a
            )
        ):
            raise ValueError("inherited acceptance no longer matches the frozen stage")
        commit = a["candidate"]["commit"]
        tree = a["candidate"]["tree"]
    except (KeyError, TypeError, json.JSONDecodeError) as error:
        raise ValueError("incomplete inherited acceptance") from error
    repo = Path(plan["goal"]["repository"])
    if (
        _resolve_commit(repo, commit) != commit
        or _git(repo, "rev-parse", commit + "^{tree}").decode().strip() != tree
    ):
        raise ValueError("continued repository lacks the exact accepted tree")
    return StageDependency(
        stage_id=run.stage_id,
        stage_run_id=run.stage_run_id,
        plan_id=run.plan_id,
        candidate=a["candidate"]["commit"],
        test_attempt=a["test_attempt"],
        review_round_id=a["review_round_id"],
        integration=StageIntegrationProof(
            integration_id=a["integration_id"],
            candidate=a["candidate"]["commit"],
            test_attempt=a["test_attempt"],
            test_evidence_hash=a["test_evidence_hash"],
            review_round_id=a["review_round_id"],
            review_snapshot_id=a["snapshot_id"],
        ),
    )
