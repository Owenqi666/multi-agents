"""Seal the owner's chosen public checks and repeat them on an explicit delivery."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any, cast

from multi_agent.core.integration import IntegrationCandidate
from multi_agent.core.planning import planning_json


def selected_requests(folder: Path) -> list[dict[str, Any]]:
    """Only the host writes these receipts. Legacy fixed-command requests have no selection."""
    refs = []
    for path in sorted((folder / "public-tests").glob("*.json")):
        raw = path.read_bytes()
        row = json.loads(raw)
        if row.get("kind") not in (
            "rejected_public_selection",
            "selected_public_tests",
        ):
            continue
        reference = {
            "file": path.name,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "request_id": row["request_id"],
        }
        if row.get("kind") == "rejected_public_selection":
            rejection = planning_json([row.get("selection"), row.get("output")])
            refs.append(
                {
                    **reference,
                    "kind": "rejected_public_selection",
                    "plan": "rejected:"
                    + hashlib.sha256(rejection.encode()).hexdigest(),
                    "observed_status": "not_registered",
                }
            )
            continue
        plan = dict(row["selection"])
        replaces = plan.pop("replaces_unverified", None)
        key = hashlib.sha256(planning_json([plan, row["runtime"]]).encode()).hexdigest()
        refs.append(
            {
                **reference,
                "plan": key,
                "observed_status": row["status"],
                **({"replaces_unverified": replaces} if replaces else {}),
            }
        )
    return refs


def _plan_history(
    attempts: list[dict[str, Any]], reviews: list[dict[str, Any]]
) -> tuple[dict[str, tuple[int, dict[str, Any]]], set[str], list[dict[str, Any]]]:
    registrations = [
        (a["attempt"], ref) for a in attempts for ref in a.get("selected_requests", ())
    ]
    failed = {
        ref["plan"] for _, ref in registrations if ref["observed_status"] == "failed"
    }
    latest: dict[str, str] = {}
    for review in reviews:
        measured = review.get("selected_public_tests", {}).get("plan_statuses", {})
        failed.update(plan for plan, status in measured.items() if status == "failed")
        latest.update(measured)

    first: dict[str, tuple[int, dict[str, Any]]] = {}
    ids: dict[tuple[int, str], dict[str, Any]] = {}
    superseded: set[str] = set()
    decisions = []
    for attempt, ref in registrations:
        if ref.get("kind") == "rejected_public_selection":
            ids[(attempt, ref["request_id"])] = ref
            continue
        replacement = ref["plan"]
        first.setdefault(replacement, (attempt, ref))
        if correction := ref.get("replaces_unverified"):
            old = ids.get((correction["attempt"], correction["request_id"]))
            target = old["plan"] if old else None
            rejected_target = bool(
                old and old.get("kind") == "rejected_public_selection"
            )
            applies = rejected_target
            if (
                old
                and not rejected_target
                and isinstance(target, str)
                and (
                    target not in failed
                    and target not in superseded
                    and replacement != target
                    and replacement not in superseded
                    and latest.get(target, old["observed_status"]) == "unverified"
                )
            ):
                applies = True
                superseded.add(target)
            decisions.append(
                {
                    "requested_by_attempt": attempt,
                    "requested_by": ref["request_id"],
                    "target": correction,
                    "target_plan": target,
                    "replacement_plan": replacement,
                    "applied": applies,
                    "target_kind": "rejected_public_selection"
                    if rejected_target
                    else "registered_selection"
                    if old
                    else "unknown",
                    **(
                        {
                            "effect": "Documents the rejected request; no registered check was removed."
                        }
                        if rejected_target
                        else {}
                    ),
                }
            )
        ids[(attempt, ref["request_id"])] = ref
    return first, superseded, decisions


def _read_request(root: Path, attempt: int, ref: dict[str, Any]) -> dict[str, Any]:
    raw = (root / f"run-{attempt}" / "public-tests" / ref["file"]).read_bytes()
    if hashlib.sha256(raw).hexdigest() != ref["sha256"]:
        raise ValueError(
            "owner selected public test receipt differs from its registration"
        )
    return cast(dict[str, Any], json.loads(raw))


def review_selected_tests(
    root: Path,
    attempts: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
    repo: Path,
    baseline: str,
    candidate: IntegrationCandidate,
    seconds: float,
) -> dict[str, Any]:
    from .owner_selected_tests import run_selected_tests

    plans, superseded, replacements = _plan_history(attempts, reviews)
    runs: list[dict[str, Any]] = []
    historical: list[dict[str, Any]] = []
    deadline = time.monotonic() + seconds
    rejected: list[dict[str, Any]] = []
    for turn in attempts:
        for ref in turn.get("selected_requests", ()):
            if ref.get("kind") != "rejected_public_selection":
                continue
            original = _read_request(root, turn["attempt"], ref)
            rejected.append(
                {
                    "owner_attempt": turn["attempt"],
                    "request_id": ref["request_id"],
                    "receipt_sha256": ref["sha256"],
                    "reason": original["output"],
                    "kind": "rejected_public_selection",
                    "executed": False,
                    "selection_available": "selection" in original,
                    **{
                        k: original[k]
                        for k in (
                            "selection",
                            "selection_sha256",
                            "request_file_sha256",
                            "candidate",
                            "tree",
                        )
                        if k in original
                    },
                }
            )
    for plan, (attempt, ref) in plans.items():
        original = _read_request(root, attempt, ref)
        source = {"owner_attempt": attempt, "registered_request": ref}
        if plan in superseded:
            historical.append(
                {
                    **source,
                    "original_observation": {
                        k: v for k, v in original.items() if k != "runtime"
                    },
                }
            )
            continue
        left = deadline - time.monotonic()
        started = time.time()
        if left > 0:
            checked = run_selected_tests(
                repo=repo,
                baseline=baseline,
                candidate=candidate,
                selection=original["selection"],
                runtime=original["runtime"],
                source_candidate=original["candidate"],
                seconds=left,
            )
            if (
                checked.get("candidate") != candidate.commit
                or checked.get("tree") != candidate.tree
            ):
                raise ValueError(
                    "selected public test result differs from the delivered candidate"
                )
        else:
            checked = {
                "selection": original["selection"],
                "candidate": candidate.commit,
                "tree": candidate.tree,
                "status": "unverified",
                "exit_code": None,
                "checks": [],
                "output": "Review test budget expired before this selection could run",
            }
        # Keep host runtime paths out of the model-visible evidence.
        runs.append(
            {
                **source,
                "started_epoch": started,
                "finished_epoch": time.time(),
                "result": {k: v for k, v in checked.items() if k != "runtime"},
            }
        )
    statuses = {row["result"]["status"] for row in runs}
    return {
        "candidate": candidate.commit,
        "tree": candidate.tree,
        "status": "failed"
        if "failed" in statuses
        else "passed"
        if statuses == {"passed"}
        else "unverified",
        "runs": runs,
        "superseded": historical,
        "replacement_requests": replacements,
        "rejected_requests": rejected,
    }
