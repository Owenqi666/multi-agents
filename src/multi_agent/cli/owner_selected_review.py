"""Seal the owner's chosen public checks and repeat them on an explicit delivery."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any, cast

from multi_agent.core.integration import IntegrationCandidate
from multi_agent.core.planning import planning_json

from .owner_review_evidence import review_evidence_index
from .snapshot import MAX_FILE_BYTES, _git, _path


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
            **{
                k: row[k]
                for k in ("finding_review_id", "finding", "dispatch_condition")
                if k in row
            },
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
        if row.get("status") == "failed":
            reference["failed_checks"] = [
                c["name"] for c in row["checks"] if c.get("passed") is False
            ]
            reference["all_checks_failed"] = bool(row.get("checks")) and all(
                c.get("passed") is False for c in row["checks"]
            )
        plan = dict(row["selection"])
        replaces = plan.pop("replaces_unverified", None)
        key = hashlib.sha256(planning_json([plan, row["runtime"]]).encode()).hexdigest()
        if "finding_review_id" in reference:
            test_sources = {
                file: src["file_sha256"] for file, src in row["test_sources"].items()
            }
            identity = [
                key,
                reference["finding_review_id"],
                reference["finding"],
                test_sources,
            ]
            key = (
                "reviewer:"
                + hashlib.sha256(planning_json(identity).encode()).hexdigest()
            )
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


def _read_request(folder: Path, ref: dict[str, Any]) -> dict[str, Any]:
    raw = (folder / "public-tests" / ref["file"]).read_bytes()
    if hashlib.sha256(raw).hexdigest() != ref["sha256"]:
        raise ValueError(
            "owner selected public test receipt differs from its registration"
        )
    return cast(dict[str, Any], json.loads(raw))


def reviewer_red_requires_audit(review: dict[str, Any]) -> bool:
    """Before resuming an old signed repair, qualify any reviewer red carried by this delivery."""
    if (
        review.get("outcome") != "needs_work"
        or not review.get("candidate")
        or review.get("candidate") != review.get("start_candidate", review["candidate"])
        or "red_assessment" in review
    ):
        return False
    live = review.get("reviewer_public_tests", {})
    if live.get("candidate") == review["candidate"] and any(
        ref["observed_status"] == "failed"
        and ref["request_id"] not in live.get("superseded", ())
        for ref in live["requests"]
    ):
        return True
    sealed = review.get("selected_public_tests", {})
    return sealed.get("candidate") == review["candidate"] and any(
        plan.startswith("reviewer:") and status == "failed"
        for plan, status in sealed.get("plan_statuses", {}).items()
    )


def reviewer_counterexamples(
    reviews: list[dict[str, Any]],
) -> dict[str, tuple[str, dict[str, Any]]]:
    """Keep the first frozen input for each reviewer-observed failure."""
    retained: dict[str, tuple[str, dict[str, Any]]] = {}
    retired = {
        digest
        for review in reviews
        for field in ("retired_requests", "deferred_requests")
        for digest in review.get("red_assessment", {}).get(field, ())
    }
    repeat_check = {
        ref.rsplit("/", 1)[0]
        for review in reviews
        for row in review.get("finding_assessment", {}).get("rows", ())
        for pair in row["required_contrasts"]
        for ref in (pair["control"], pair["contrast"])
    }
    # A validated replacement must follow the same repair chain even when
    # its original selection had no dispatch condition.
    repeat_check.update(
        item["replacement"].rsplit("/", 1)[0]
        for review in reviews
        for item in review.get("red_assessment", {}).get("items", {}).values()
        if item["kind"] == "expectation_error"
    )
    for review in reviews:
        for ref in review.get("reviewer_public_tests", {}).get("requests", []):
            if ref.get("sha256") in retired:
                continue
            key = f"reviewer/review-{review['attempt']}/{ref['request_id']}"
            if ref["observed_status"] == "failed" or (
                ref["observed_status"] == "passed"
                and (ref.get("dispatch_condition") or key in repeat_check)
            ):
                retained.setdefault(ref["plan"], (f"review-{review['attempt']}", ref))
    return retained


def expose_test_assertions(
    repo: Path, measured: dict[str, Any], cwd: Path, folder: Path
) -> None:
    """Link executed pytest nodes to their exact read-only test source, including an older test revision."""
    from .owner_selected_tests import _test_blob

    indexed: dict[tuple[str, str], str] = {}
    for run in measured["runs"]:
        result = run["result"]
        for check in result.get("checks", ()):
            observation = check.get("observation") or {}
            node = observation.get("public_test")
            if not node or not any(
                phase.get("call") in ("passed", "failed")
                for phase in observation.get("phase_results", ())
            ):
                continue
            file = _path(node.partition("::")[0])
            source = result.get("test_sources", {}).get(file)
            digest = observation.get("file_sha256")
            if not source or not digest or source.get("file_sha256") != digest:
                continue
            key = (file, digest)
            if key not in indexed:
                for side in ("candidate", "baseline"):
                    relative = Path("source", side, file)
                    existing = cwd / relative
                    if (
                        existing.is_file()
                        and hashlib.sha256(existing.read_bytes()).hexdigest() == digest
                    ):
                        indexed[key] = relative.as_posix()
                        break
                else:
                    commit = source.get("source_commit")
                    if not commit:
                        continue
                    try:
                        data = _test_blob(repo, commit, file)
                        if (
                            data is None
                            or len(data) > MAX_FILE_BYTES
                            or b"\0" in data
                            or hashlib.sha256(data).hexdigest() != digest
                        ):
                            continue
                        data.decode("utf-8")
                    except (ValueError, UnicodeError):
                        continue
                    relative = Path("selected-test-sources", digest + ".py")
                    for destination in (folder, cwd):
                        target = destination / relative
                        target.parent.mkdir(exist_ok=True)
                        if not target.exists():
                            target.write_bytes(data)
                            target.chmod(0o444)
                    indexed[key] = relative.as_posix()
            source["review_file"] = indexed[key]


def _reviewer_status(record: dict[str, Any], repo: Path) -> str:
    """Separate a failed pytest process from a measured failure at the public boundary."""
    if record["status"] == "failed" and any(
        (check.get("observation") or {}).get("public_test")
        for check in record.get("checks", [])
    ):
        index = review_evidence_index(
            [],
            [{**record, "review_id": "status", "request_id": "result"}],
            candidate=record["candidate"],
            tree=record["tree"],
            repo=repo,
        )
        if not any(check["status"] == "failed" for check in index.values()):
            return "unverified"
    return cast(str, record["status"])


def reviewer_selections(
    folder: Path, candidate: str, tree: str, attempt: int, repo: Path
) -> dict[str, Any] | None:
    refs = selected_requests(folder)
    if not refs:
        return None
    active: dict[str, dict[str, Any]] = {}
    superseded = []
    for ref in refs:
        record = _read_request(folder, ref)
        if ref["observed_status"] != "not_registered" and (
            record["candidate"] != candidate or record["tree"] != tree
        ):
            raise ValueError(
                "reviewer public observation belongs to a different candidate"
            )
        if (
            ref["observed_status"] == "failed"
            and _reviewer_status(record, repo) == "unverified"
        ):
            ref.update(observed_status="unverified", raw_status="failed")
        if change := ref.get("replaces_unverified"):
            old = active.get(change["request_id"])
            if (
                change["attempt"] == attempt
                and old
                and old["observed_status"] in ("unverified", "not_registered")
                and old.get("finding")
                and old["finding"] == ref.get("finding")
                and old.get("finding_review_id") == ref.get("finding_review_id")
            ):
                del active[old["request_id"]]
                superseded.append(old["request_id"])
        active[ref["request_id"]] = ref
    statuses = {r["observed_status"] for r in active.values()}
    return {
        "candidate": candidate,
        "tree": tree,
        "requests": refs,
        "superseded": superseded,
        "status": "failed"
        if "failed" in statuses
        else "passed"
        if statuses == {"passed"}
        else "unverified",
    }


def current_reviewer_records(
    folder: Path, checks: dict[str, Any]
) -> list[dict[str, Any]]:
    return [
        {
            **_read_request(folder, ref),
            "review_id": folder.name,
            "sha256": ref["sha256"],
        }
        for ref in checks["requests"]
        if ref["request_id"] not in checks["superseded"]
    ]


def reviewer_feedback(folder: Path, checks: dict[str, Any]) -> list[dict[str, Any]]:
    """Give the owner the public input, expected/observed values and host provenance."""
    result: list[dict[str, Any]] = []
    for ref in checks["requests"]:
        if (
            ref["request_id"] in checks["superseded"]
            or ref["observed_status"] == "passed"
        ):
            continue
        raw = _read_request(folder, ref)
        result.append(
            {
                "registered_request": ref,
                **{
                    k: raw[k]
                    for k in (
                        "selection",
                        "boundary",
                        "candidate",
                        "tree",
                        "exit_code",
                        "output",
                    )
                    if k in raw
                },
                "checks": [
                    row
                    for row in raw.get("checks", ())
                    if row.get("passed") is not True
                ],
            }
        )
    return result


def recover_reviewer_selections(root: Path, repo: Path, view: dict[str, Any]) -> None:
    """Recover host publications before a new owner or reviewer can advance this goal."""
    reviews = view["reviews"]
    if not reviews:
        return
    review = reviews[-1]
    pending = review["status"] == "running"
    if not pending and (
        review["status"] != "failed" or review.get("reviewer_public_tests")
    ):
        return
    folder = root / f"review-{review['attempt']}"
    archive = folder / "public-tests"
    bound = review.get("reviewer_receipt_hashes", {})
    if archive.resolve() != archive or any(
        path.name not in bound for path in archive.glob("*.json")
    ):
        raise ValueError("interrupted review contains an unbound public receipt")
    if not bound:
        return

    for name, digest in bound.items():
        path = archive / name
        if (
            path.parent != archive
            or not path.stem.isdecimal()
            or path.suffix != ".json"
        ):
            raise ValueError("invalid interrupted review public receipt path")
        # The reservation can reach disk immediately before the final rename.
        raw = path if path.exists() or path.is_symlink() else path.with_suffix(".tmp")
        if (
            raw.is_symlink()
            or not raw.is_file()
            or raw.stat().st_nlink != 1
            or hashlib.sha256(raw.read_bytes()).hexdigest() != digest
        ):
            raise ValueError(
                "interrupted review public receipt differs from its reservation"
            )
        if raw != path:
            raw.replace(path)

    candidate = review["start_candidate"]
    tree = _git(repo, "rev-parse", candidate + "^{tree}").decode().strip()
    checks = reviewer_selections(folder, candidate, tree, review["attempt"], repo)
    if not checks or len(checks["requests"]) != len(bound):
        raise ValueError("missing registered public selection in interrupted review")
    delivery = next(
        (
            a
            for a in reversed(view["attempts"])
            if a["status"] == "delivered" and a["candidate"] == candidate
        ),
        None,
    )
    finding_id = delivery["request"].get("owner_review") if delivery else None
    finding_source = next(
        (r for r in reviews if finding_id and r.get("review_id") == finding_id),
        None,
    )
    for ref in checks["requests"]:
        if ref["observed_status"] == "not_registered" and not ref.get("finding"):
            continue
        if (
            ref["observed_status"] != "not_registered"
            and _read_request(folder, ref)["baseline"] != view["baseline"]
        ):
            raise ValueError(
                "interrupted review observation belongs to a different baseline"
            )
        if (
            not finding_source
            or ref.get("finding_review_id") != finding_source["review_id"]
            or ref.get("finding") not in finding_source["findings"]
        ):
            raise ValueError(
                "interrupted review observation belongs to a different finding"
            )
    review["reviewer_public_tests"] = checks
    if pending:
        review.update(
            status="interrupted",
            summary="Recovered the host public observations from the interrupted review.",
        )


def effective_review(
    response: dict[str, Any],
    live: dict[str, Any] | None,
    repeated: list[dict[str, Any]],
    *,
    red_assessment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """An independent opinion cannot override its own executed public counterexample."""
    observations = [
        (r.get("qualified_status", r["result"]["status"]), r["registered_request"])
        for r in repeated
        if "review_id" in r
    ]
    if live:
        observations.extend(
            (r["observed_status"], r)
            for r in live["requests"]
            if r["request_id"] not in live["superseded"]
        )
    if red_assessment is not None:
        # A raw mismatch describes a measurement. Route it to the owner only
        # after its exact oracle has been confirmed against the public contract.
        observations = [(s, r) for s, r in observations if s != "failed"]
        observations.extend(
            ("unverified", ref) for ref in red_assessment["unclassified_requests"]
        )
        observations.extend(
            ("failed" if row["kind"] == "product" else "unverified", row)
            for row in red_assessment["items"].values()
            if row["kind"] != "expectation_error"
        )
    failed = [ref for status, ref in observations if status == "failed"]
    unknown = [
        ref
        for status, ref in observations
        if status in ("unverified", "not_registered")
    ]
    if not failed and not unknown:
        return response
    findings = list(response["findings"])
    for ref in failed or unknown:
        finding = (
            ref.get("finding")
            or f"Public selection {ref['request_id']} remains unverified."
        )
        if finding not in findings:
            findings.append(finding)
    unknown_findings = {ref.get("finding") for ref in unknown}
    if red_assessment is not None and failed:
        confirmed = {ref.get("finding") for ref in failed}
        findings = [f for f in findings if f not in unknown_findings or f in confirmed]
    independent_findings = set(response["findings"]) - unknown_findings
    outcome = (
        "needs_work"
        if failed or (response["outcome"] == "needs_work" and independent_findings)
        else "unverified"
    )
    if response["outcome"] == outcome and response["findings"] == findings:
        return response
    summary = (
        "A reviewer-selected public check failed on this candidate."
        if failed
        else "A reviewer-selected public check lacks a verified result on this candidate."
    )
    return {"outcome": outcome, "summary": summary, "findings": findings}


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
            original = _read_request(root / f"run-{turn['attempt']}", ref)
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
    sources: list[tuple[str, Path, dict[str, Any]]] = [
        (
            plan,
            root / f"run-{attempt}",
            {"owner_attempt": attempt, "registered_request": ref},
        )
        for plan, (attempt, ref) in plans.items()
    ]
    sources.extend(
        (plan, root / review_id, {"review_id": review_id, "registered_request": ref})
        for plan, (review_id, ref) in reviewer_counterexamples(reviews).items()
    )
    for plan, folder, source in sources:
        original = _read_request(folder, source["registered_request"])
        source["registered_epoch"] = original.get("started_epoch")
        if "review_id" in source and original.get("status") == "failed":
            source["source_all_checks_failed"] = bool(original.get("checks")) and all(
                c.get("passed") is False for c in original["checks"]
            )
        if "review_id" in source:
            source["boundary"] = original["boundary"]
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
        if "review_id" in source and original["candidate"] == candidate.commit:
            # This exact published candidate already has a sealed physical execution.
            runs.append(
                {
                    **source,
                    "reused_receipt": True,
                    "result": {k: v for k, v in original.items() if k != "runtime"},
                }
            )
            continue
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
    for run in runs:
        if "review_id" in run:
            qualified = _reviewer_status(run["result"], repo)
            if qualified != run["result"]["status"]:
                run["qualified_status"] = qualified
    statuses = {row.get("qualified_status", row["result"]["status"]) for row in runs}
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
