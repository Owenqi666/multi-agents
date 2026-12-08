"""Export committed predictions for an ordered FeatureBench instance manifest."""

import json
import shutil
from pathlib import Path
from tempfile import TemporaryFile
from typing import Any, TextIO

from multi_agent.adapters.runtime_decode import strict_json_loads

from .integration_git import _git
from .main import object_fields
from .snapshot import _OID, _diff, _repository_dir, _resolve_commit, _string


def _indexed_rows(path: Path, fields: set[str]) -> dict[str, dict[str, Any]]:
    rows = strict_json_loads(path.read_text(encoding="utf-8"))
    if not isinstance(rows, list):
        raise TypeError(f"{path}: expected a JSON array")
    indexed = {}
    for number, raw in enumerate(rows, 1):
        row = object_fields(raw, {"instance_id", *fields}, f"{path}: row {number}")
        identifier = _string(row["instance_id"], "instance_id", nonempty=True)
        if identifier in indexed:
            raise ValueError(f"{path}: duplicate instance_id {identifier!r}")
        indexed[identifier] = row
    return indexed


def _commit(repository: Path, value: object, name: str) -> str:
    if not isinstance(value, str) or not _OID.fullmatch(value):
        raise ValueError(f"{name} must be a full Git commit ID")
    if _resolve_commit(repository, value) != value:
        raise ValueError(f"{name} must identify a commit directly")
    return value


def export_predictions(
    instances_path: Path, results_path: Path, output: TextIO
) -> None:
    instances = _indexed_rows(instances_path, {"repository", "baseline"})
    results = _indexed_rows(results_path, {"candidate"})
    unknown = results.keys() - instances.keys()
    if unknown:
        raise ValueError(f"unknown result instance IDs: {sorted(unknown)}")

    # Buffer to disk so a late bad commit cannot publish a partial submission.
    with TemporaryFile(mode="w+", encoding="utf-8", newline="\n") as staged:
        for identifier, instance in instances.items():
            repository = _repository_dir(
                instances_path.parent
                / _string(instance["repository"], "repository", nonempty=True)
            )
            baseline = _commit(repository, instance["baseline"], "baseline")
            result = results.get(identifier)
            patch = ""
            if result is not None and result["candidate"] is not None:
                candidate = _commit(repository, result["candidate"], "candidate")
                ancestry = _git(
                    repository,
                    "merge-base",
                    "--is-ancestor",
                    baseline,
                    candidate,
                    statuses=(0, 1),
                )
                if ancestry.returncode:
                    raise ValueError(
                        f"{identifier}: baseline is not an ancestor of candidate"
                    )
                patch = _diff(repository, baseline, candidate, binary=True)
            prediction = {
                "instance_id": identifier,
                "model_patch": patch,
                "success": bool(patch),
            }
            staged.write(json.dumps(prediction, ensure_ascii=True) + "\n")
        staged.seek(0)
        shutil.copyfileobj(staged, output)
