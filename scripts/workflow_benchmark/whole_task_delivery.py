"""Private, candidate-bound publications from the whole-task owner driver."""

import json
import re
from pathlib import Path

from cohort import digest, read, save

MODE = "whole_task_owner"


def _root(job):
    if job["arm"] != "W" or job.get("workflow_mode") != MODE:
        raise ValueError("Only the registered whole-task W driver may publish")
    return Path(job["state_dir"]).resolve() / "workbench-run"


def _source(root, path, identity, status=None):
    path = Path(path).resolve(strict=True)
    raw = path.read_bytes()
    value = json.loads(raw)
    if any(value.get(k) != v for k, v in identity.items()) or (
        status is not None and value.get("status") != status
    ):
        raise ValueError(
            "Receipt does not bind this whole-task owner, candidate or status"
        )
    return {"file": str(path.relative_to(root)), "sha256": digest(raw)}


def _owner_record(job, candidate, owner_id, owner_receipt):
    root = _root(job)
    if not re.fullmatch(r"[a-f0-9]{40}", candidate) or not owner_id:
        raise ValueError("A whole-task publication requires a candidate and its owner")
    source = Path(owner_receipt).resolve(strict=True)
    if source.parent != root or not re.fullmatch(
        r"[0-9]{3,}-owner-run\.json", source.name
    ):
        raise ValueError("Expected the host's product owner-run receipt")
    identity = {
        "scope": "whole_task",
        "baseline": job["baseline"],
        "candidate": candidate,
        "owner_id": owner_id,
    }
    record = {**identity, "owner_receipt": _source(root, source, identity)}
    owner = read(source)
    goal_id = owner.get("goal_id")
    attempts = owner.get("attempts", [])
    attempt = attempts[-1] if attempts else {}
    if (
        not goal_id
        or Path(goal_id).name != goal_id
        or owner.get("status") != "candidate_ready"
        or attempt.get("status") != "delivered"
        or attempt.get("candidate") != candidate
    ):
        raise ValueError(
            "No product owner implementation attempt delivered this candidate"
        )
    expected = (
        root
        / "product/project-owners"
        / goal_id
        / f"run-{attempt['attempt']}"
        / "receipt.json"
    )
    if Path(attempt["receipt"]).resolve() != expected:
        raise ValueError("Expected the implementation receipt for this owner attempt")
    implementation = _source(
        root, expected, {"scope": "whole_task", "owner_id": owner_id}
    )
    delivered = read(expected)
    inputs = delivered.get("inputs", {})
    if (
        implementation["sha256"] != attempt["receipt_sha256"]
        or delivered.get("delivery", {}).get("candidate") != candidate
        or inputs.get("original_baseline") != job["baseline"]
        or inputs.get("original_goal") != job["problem_statement"]
        or inputs.get("confirmed_goal") != job["problem_statement"]
    ):
        raise ValueError("Owner implementation receipt does not attest this commit")
    record.update(goal_id=goal_id, implementation_receipt=implementation)
    return record


def publish_whole_task(
    job,
    *,
    candidate,
    owner_id,
    owner_receipt,
    verification="pending",
    review="pending",
    pending=(),
    verification_receipt=None,
    review_receipt=None,
):
    root = _root(job)
    record = _owner_record(job, candidate, owner_id, owner_receipt)
    if review == "signed" and verification != "passed":
        raise ValueError("Independent signature requires passing public verification")
    if isinstance(pending, str) or not all(
        isinstance(item, str) and item for item in pending
    ):
        raise ValueError("Expected a sequence of outstanding requirements")
    record.update(pending=list(pending), verification=verification, review=review)
    for name, value, statuses, path, filename in (
        (
            "verification",
            verification,
            ("passed", "failed", "unverified"),
            verification_receipt,
            "public.json",
        ),
        (
            "review",
            review,
            ("signed", "rejected", "unverified"),
            review_receipt,
            "review.json",
        ),
    ):
        if value == "pending" and path is None:
            record[name + "_receipt"] = None
            continue
        expected = root / "whole-task/checks" / candidate / filename
        if name == "review" and path is not None and Path(path).resolve() != expected:
            # A subsequent delivery can add evidence without changing the commit.
            attempt = Path(record["implementation_receipt"]["file"]).parent.name
            expected = expected.parent / attempt / filename
            supplied = Path(path).resolve()
            if supplied.parent.parent == expected.parent and re.fullmatch(
                r"review-[1-9][0-9]*", supplied.parent.name
            ):
                # Additional independent assessments of the same delivered attempt
                # keep their own receipt and the original owner/reviewer identities.
                evidence = read(supplied)
                output = Path(evidence["product_stdout"]).resolve()
                if output.parent != root or not re.fullmatch(
                    r"[0-9]{3,}-owner-review\.json", output.name
                ):
                    raise ValueError("Expected a bound independent owner-review output")
                checked = read(output)
                assessment = checked.get("review") or {}
                origin = (
                    root
                    / "product/project-owners"
                    / record["goal_id"]
                    / supplied.parent.name
                    / "receipt.json"
                )
                sealed_review = read(origin)
                sealed_outcome = sealed_review.get("transition", {}).get(
                    "entry", sealed_review.get("result") or {}
                )
                effective = {
                    key: assessment.get(key)
                    for key in ("outcome", "summary", "findings")
                }
                if (
                    checked.get("goal_id") != record["goal_id"]
                    or checked.get("owner_id") != owner_id
                    or checked.get("candidate") != candidate
                    or not checked.get("independently_reviewed")
                    or checked.get("attempts", [])[-1:]
                    != read(owner_receipt)["attempts"][-1:]
                    or assessment != evidence.get("product_review")
                    or assessment.get("candidate") != candidate
                    or assessment.get("review_id") != supplied.parent.name
                    or Path(assessment.get("receipt", "")).resolve() != origin
                    or digest(origin.read_bytes()) != assessment.get("receipt_sha256")
                    or sealed_review.get("result")
                    != assessment.get("reviewer_response", effective)
                    or any(
                        sealed_outcome.get(key) != value
                        for key, value in effective.items()
                    )
                    or (value == "signed" and assessment.get("outcome") != "approved")
                ):
                    raise ValueError(
                        "Independent reassessment does not bind this owner attempt"
                    )
                expected = expected.parent / assessment["review_id"] / filename
        if value not in statuses or path is None or Path(path).resolve() != expected:
            raise ValueError(f"Expected a bound {name} receipt for {value}")
        record[name + "_receipt"] = _source(
            root,
            expected,
            {k: record[k] for k in ("scope", "baseline", "candidate", "owner_id")},
            value,
        )

    # A duplicate publication retains the original inode and its deadline evidence.
    key = digest(json.dumps(record, sort_keys=True).encode())
    target = root / "whole-task/publications" / (key + ".json")
    if not target.exists():
        save(target, record)
    return target


def publications(job, started, deadline, *, rejected=None):
    """Read newest eligible host publications first. Never infer one from HEAD or a stage."""
    root = _root(job)
    lower, upper = (value.as_integer_ratio() for value in (started, deadline))
    entries = []
    journal = root / "whole-task/publications"
    for path in (*journal.glob("*.json"), *root.glob("[0-9]*-owner-run.json")):
        stat = path.stat()
        published_ns = max(stat.st_ctime_ns, stat.st_mtime_ns)
        if (
            published_ns * lower[1] >= lower[0] * 1_000_000_000
            and published_ns * upper[1] <= upper[0] * 1_000_000_000
        ):
            entries.append((published_ns, path))
    for published_ns, path in sorted(entries, reverse=True):
        try:
            record = read(path)
            if path.parent == root:
                # The product may have committed and flushed its complete CLI response
                # just before the driver was killed. The response's inode dates this
                # submission; no later review, stage or workspace state is inferred.
                if record.get("status") != "candidate_ready":
                    continue
                record = _owner_record(
                    job, record["candidate"], record["owner_id"], path
                )
                yield {
                    **record,
                    "pending": ["public test", "independent whole-task review"],
                    "verification": "pending",
                    "review": "pending",
                    "verification_receipt": None,
                    "review_receipt": None,
                    "receipt": str(path),
                    "publication_ns": published_ns,
                }
                continue
            if path.stem != digest(json.dumps(record, sort_keys=True).encode()):
                raise ValueError("Whole-task publication contents changed")
            if record["scope"] != "whole_task" or record["baseline"] != job["baseline"]:
                raise ValueError("Whole-task publication binding changed")
            for key in (
                "owner_receipt",
                "implementation_receipt",
                "verification_receipt",
                "review_receipt",
            ):
                source = record[key]
                if (
                    source
                    and digest((root / source["file"]).read_bytes()) != source["sha256"]
                ):
                    raise ValueError(f"Whole-task {key} changed")
        except (ValueError, OSError, KeyError, TypeError) as error:
            if rejected is None:
                raise
            rejected.append({"receipt": str(path), "reason": str(error)})
            continue
        yield {**record, "receipt": str(path), "publication_ns": published_ns}
