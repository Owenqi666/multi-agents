"""Bind a delegated stage to its host-created directory outside the repository."""

import json
import os
import re
import stat
from pathlib import Path

from multi_agent.store.planning_store import PlanningStore


def _root(database: Path, stage_run_id: str) -> Path:
    if not re.fullmatch(r"stage-[0-9a-f]{32}", stage_run_id):
        raise ValueError("invalid stage scratch workspace ID")
    parent = database.parent
    if not parent.is_absolute() or parent.resolve(strict=True) != parent:
        raise ValueError("stage scratch needs a canonical workbench directory")
    return parent / f"{stage_run_id}-scratch"


def allocate_stage_scratch(
    database: Path, stage_run_id: str, repository: Path, git_common: Path
) -> tuple[Path, tuple[int, int]]:
    root = _root(database, stage_run_id)
    if any(
        root.is_relative_to(p.resolve(strict=True)) for p in (repository, git_common)
    ):
        raise ValueError(
            "stage scratch must be outside the repository and its Git metadata"
        )
    root.mkdir(mode=0o700)
    info = root.lstat()
    return root, (info.st_dev, info.st_ino)


def verified_stage_scratch(store: PlanningStore, stage_run_id: str) -> Path:
    row = store._connection.execute(
        "SELECT * FROM project_stage_runs WHERE stage_run_id = ?", (stage_run_id,)
    ).fetchone()
    grant = dict(row).get("scratch_identity") if row is not None else None
    if grant is None or row["mode"] != "delegate":
        raise ValueError("stage has no host scratch grant")
    parent = store.load_planning_input(row["planning_run_id"])
    if parent.scratch_workspace_id != stage_run_id:
        raise ValueError("stage scratch differs from the frozen grant")
    database = next(
        Path(item["file"])
        for item in store._connection.execute("PRAGMA database_list")
        if item["name"] == "main"
    )
    root = _root(database, stage_run_id)
    info = root.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o700
        or info.st_uid != os.getuid()
        or [info.st_dev, info.st_ino] != json.loads(grant)
        or root.is_relative_to(Path(parent.frozen_rules.repository).resolve())
    ):
        raise ValueError("stage scratch directory identity or ownership changed")
    return root
