"""Private, candidate-bound publications from the whole-task owner driver."""

import json
import os
import re
import stat
from pathlib import Path

from cohort import digest, save

MODE = "whole_task_owner"


def receipt_bytes(path):
    """Read the opened regular file, even if a receipt was replaced mid-scan."""

    def open_receipt(name, flags):
        return os.open(name, flags | os.O_NONBLOCK | os.O_NOFOLLOW)

    with open(path, "rb", opener=open_receipt) as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise ValueError(f"Expected a regular receipt: {path}")
        return source.read()


def read(path):
    return json.loads(receipt_bytes(path))


def _root(job):
    if job["arm"] != "W" or job.get("workflow_mode") != MODE:
        raise ValueError("Only the registered whole-task W driver may publish")
    return Path(job["state_dir"]).resolve() / "workbench-run"


def _source(root, path, identity, status=None):
    if path.resolve(strict=True) != path:
        raise ValueError("Expected a private receipt without redirection")
    raw = receipt_bytes(path)
    value = json.loads(raw)
    if (
        not isinstance(value, dict)
        or any(value.get(k) != v for k, v in identity.items())
        or (status is not None and value.get("status") != status)
    ):
        raise ValueError(
            "Receipt does not bind this whole-task owner, candidate or status"
        )
    return {"file": str(path.relative_to(root)), "sha256": digest(raw)}, value


def _owner_record(job, candidate, owner_id, owner_receipt):
    root = _root(job)
    if (
        not re.fullmatch(r"[a-f0-9]{40}", candidate)
        or not isinstance(owner_id, str)
        or not owner_id
    ):
        raise ValueError("A whole-task publication requires a candidate and its owner")
    source = Path(owner_receipt).absolute()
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
    receipt, owner = _source(root, source, identity)
    record = {**identity, "owner_receipt": receipt}
    goal_id = owner.get("goal_id")
    attempts = owner.get("attempts", [])
    attempt = attempts[-1] if isinstance(attempts, list) and attempts else {}
    if (
        not isinstance(goal_id, str)
        or goal_id in ("", ".", "..")
        or Path(goal_id).name != goal_id
        or owner.get("status") != "candidate_ready"
        or not isinstance(attempt, dict)
        or type(attempt.get("attempt")) is not int
        or attempt["attempt"] <= 0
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
    implementation, delivered = _source(
        root, expected, {"scope": "whole_task", "owner_id": owner_id}
    )
    inputs = delivered.get("inputs", {})
    if (
        implementation["sha256"] != attempt["receipt_sha256"]
        or not isinstance(delivered.get("delivery"), dict)
        or not isinstance(inputs, dict)
        or delivered.get("delivery", {}).get("candidate") != candidate
        or inputs.get("original_baseline") != job["baseline"]
        or inputs.get("original_goal") != job["problem_statement"]
        or inputs.get("confirmed_goal") != job["problem_statement"]
    ):
        raise ValueError("Owner implementation receipt does not attest this commit")
    record.update(goal_id=goal_id, implementation_receipt=implementation)
    return record, owner


def review_status(assessment, verification):
    from multi_agent.core.whole_task_flow import selected_verification_passed

    if assessment["outcome"] == "needs_work":
        return "rejected"
    if (
        assessment["outcome"] == "approved"
        and verification == "passed"
        and selected_verification_passed(assessment)
    ):
        return "signed"
    return "unverified"


def review_paths(root, attempt, review_id):
    folder = root / "whole-task/checks" / attempt["candidate"]
    run = folder / f"run-{attempt['attempt']}"
    if re.fullmatch(r"review-[1-9][0-9]*", review_id):
        yield run / review_id / "review.json"
    yield run / "review.json"
    yield folder / "review.json"


def _product_review(product, checked, review, test, roles):
    """Reopen the product receipts without consulting today's Git or owner state."""
    from multi_agent.cli.owner_evidence import review_key
    from multi_agent.cli.owner_records import (
        read_receipt,
        read_record,
        review_handoff_binding,
        stop_unconfirmed,
    )
    from multi_agent.cli.owner_selected_review import (
        registered_attempts,
        selected_measurement_summary,
    )

    def seat(name):
        return dict(zip(("provider", "model", "effort"), roles[name], strict=True))

    attempt = checked["attempts"][-1]
    implementation, _ = read_receipt(product, checked, attempt, review=False)
    receipt, _ = read_receipt(product, checked, review, review=True)
    request = review["request"]
    inputs = receipt["inputs"]
    feedback = inputs["public_feedback"]
    key = review_key(attempt, checked.get("public_verification"))
    candidate = attempt["candidate"]
    result = {k: review[k] for k in ("summary", "outcome", "findings")}
    if (
        checked["delivery_verified"] is not True
        or checked["implementation"] != seat("owner")
        or implementation["role"] != checked["implementation"]
        or implementation["delivery"]["candidate"] != candidate
        or implementation["inputs"]["owner_attempt"] != attempt["attempt"]
        or review["seat"] != seat("reviewer")
        or receipt["role"] != review["seat"]
        or checked["reviews"][-1:] != [review]
        or review["status"] != review["outcome"]
        or review["review_id"] != f"review-{review['attempt']}"
        or receipt["result"] != result
        or receipt["error"] is not None
        or stop_unconfirmed(receipt)
        or not receipt.get("snapshot_id")
        or any(request[k] != v for k, v in key.items())
    ):
        raise ValueError("Product review differs from its delivery, seat or result")
    feedback_hash = digest(feedback["text"].encode())
    answer = json.loads(feedback["text"])
    selected = review.get("selected_public_tests")
    if (
        receipt["candidate_before"] != candidate
        or any(
            row["candidate"] != candidate for row in (request, inputs, feedback, answer)
        )
        or any(
            inputs[k] != implementation["inputs"][k]
            for k in ("original_goal", "confirmed_goal", "original_baseline")
        )
        or inputs["public_verification"] != checked.get("public_verification")
        or request["feedback"] != feedback_hash
        or feedback["sha256"] != feedback_hash
        or checked["public_evidence"] != feedback
        or answer["public_test"] != test
        or inputs.get("selected_public_tests") != selected
        or bool(request.get("selected_public_plans")) != bool(selected)
        or any(a.get("selected_requests") for a in checked["attempts"])
        != bool(selected)
    ):
        raise ValueError("Independent review does not cover this delivery and test")
    if selected:
        # Verify the original registrations as well as this review's measurements.
        registered_attempts(product, checked["attempts"])
        path = product / review["review_id"] / "selected-public-tests.json"
        measured, sha = read_record(path, selected["sha256"])
        if (
            selected != selected_measurement_summary(measured, sha)
            or selected["candidate"] != attempt["candidate"]
            or selected["tree"] != implementation["delivery"]["tree"]
            or measured["review_binding"] != review_handoff_binding(checked, review)
        ):
            raise ValueError("Selected tests differ from the independent review")
    return implementation["delivery"]["tree"]


def check_review(root, owner, attempts, test, evidence, roles):
    """A review may be consumed later, but covers exactly this prefix of deliveries."""
    attempt = attempts[-1]
    identity = {k: owner[k] for k in ("scope", "baseline", "owner_id")}
    identity["candidate"] = attempt["candidate"]
    if any(row.get(k) != v for row in (test, evidence) for k, v in identity.items()):
        raise ValueError("Whole-task test or review does not bind this delivery")
    legacy = (
        roles is None and "request" not in attempt and "implementation" not in owner
    )
    if legacy and "product_review" not in evidence and "product_stdout" not in evidence:
        if (
            evidence.get("attempts") == attempts
            and evidence.get("goal_id") == owner["goal_id"]
        ):
            return
        raise ValueError("Historical review does not bind this owner attempt")
    review = evidence.get("product_review") or {}
    output = Path(evidence.get("product_stdout", ""))
    if output.parent != root or not re.fullmatch(
        r"[0-9]{3,}-owner-review\.json", output.name
    ):
        raise ValueError("Expected a bound independent owner-review output")
    _, checked = _source(root, output, {**identity, "goal_id": owner["goal_id"]})
    product = root / "product/project-owners" / owner["goal_id"]
    if (
        checked.get("independently_reviewed") is not True
        or checked.get("attempts") != attempts
        or checked.get("implementation") != owner.get("implementation")
        or checked.get("review") != review
        or review.get("candidate") != attempt["candidate"]
        or review.get("outcome") not in ("approved", "needs_work", "unverified")
        or checked.get("status") != review["outcome"]
        or (review["outcome"] == "approved" and review["findings"])
        or not re.fullmatch(r"review-[1-9][0-9]*", review["review_id"])
        or evidence["status"] != review_status(review, test["status"])
    ):
        raise ValueError("Independent review does not bind this owner attempt")
    if not legacy:
        if owner["delivery_verified"] is not True:
            raise ValueError("The owner did not verify this delivery")
        return _product_review(product, checked, review, test, roles)
    origin = product / review["review_id"] / "receipt.json"
    if (
        Path(review["receipt"]) != origin
        or digest(receipt_bytes(origin)) != review["receipt_sha256"]
        or read(origin)["result"]
        != {key: review[key] for key in ("outcome", "summary", "findings")}
    ):
        raise ValueError("Independent reassessment does not bind this owner attempt")


def _publication_record(
    job,
    *,
    candidate,
    owner_id,
    owner_receipt,
    verification,
    review,
    pending,
    verification_receipt,
    review_receipt,
):
    root = _root(job)
    record, owner = _owner_record(job, candidate, owner_id, owner_receipt)
    if review == "signed" and verification != "passed":
        raise ValueError("Independent signature requires passing public verification")
    if isinstance(pending, str) or not all(
        isinstance(item, str) and item for item in pending
    ):
        raise ValueError("Expected a sequence of outstanding requirements")
    record.update(
        pending=list(pending),
        verification=verification,
        review=review,
        verification_receipt=None,
        review_receipt=None,
    )
    identity = {k: record[k] for k in ("scope", "baseline", "candidate", "owner_id")}
    test = None
    if verification != "pending" or verification_receipt is not None:
        smoke = root / "whole-task/checks" / candidate / "public.json"
        if (
            verification not in ("passed", "failed", "unverified")
            or verification_receipt is None
            or Path(verification_receipt).resolve() != smoke
        ):
            raise ValueError(
                f"Expected a bound verification receipt for {verification}"
            )
        record["verification_receipt"], test = _source(
            root, smoke, identity, verification
        )
    attempt = owner["attempts"][-1]["attempt"]
    if review == "pending" and review_receipt is None:
        return record, (attempt, False, 0, test is not None)
    path = Path(review_receipt).resolve() if review_receipt is not None else None
    if (
        review not in ("signed", "rejected", "unverified")
        or test is None
        or path is None
        or path not in review_paths(root, owner["attempts"][-1], path.parent.name)
    ):
        raise ValueError(f"Expected a bound review receipt for {review}")
    record["review_receipt"], evidence = _source(root, path, identity, review)
    try:
        if (
            path.parent.name.startswith("review-")
            and evidence["product_review"]["review_id"] != path.parent.name
        ):
            raise ValueError("Wrong independent reassessment receipt")
        roles = (
            job["whole_task_roles"]
            if "model_protocol" in job
            else job.get("whole_task_roles")
        )
        check_review(root, owner, owner["attempts"], test, evidence, roles)
    except (LookupError, TypeError, AttributeError) as error:
        raise ValueError("Incomplete independent owner review") from error
    # Compact historical reviews have no sequence. Keep publication order on ties.
    number = (
        int(evidence["product_review"]["review_id"].removeprefix("review-"))
        if "product_review" in evidence
        else 0
    )
    return record, (attempt, True, number, True)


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
    record, _ = _publication_record(
        job,
        candidate=candidate,
        owner_id=owner_id,
        owner_receipt=owner_receipt,
        verification=verification,
        review=review,
        pending=pending,
        verification_receipt=verification_receipt,
        review_receipt=review_receipt,
    )
    # A duplicate publication retains the original inode and its deadline evidence.
    key = digest(json.dumps(record, sort_keys=True).encode())
    target = _root(job) / "whole-task/publications" / (key + ".json")
    if not target.exists():
        save(target, record)
    return target


def _verify_publication(job, root, record):
    # The filename authenticates only the journal bytes. Replay the writer's
    # checks before using any candidate or review claim.
    offer = {
        key: record[key]
        for key in ("candidate", "owner_id", "pending", "verification", "review")
    }
    for key in ("owner_receipt", "verification_receipt", "review_receipt"):
        source = record[key]
        offer[key] = root / source["file"] if source is not None else None
    expected, position = _publication_record(job, **offer)
    if record != expected:
        raise ValueError("Whole-task publication binding changed")
    return position


def publications(job, started, deadline, *, rejected=None):
    """Keep candidate order by arrival and use the latest eligible review per delivery."""
    root = _root(job)
    lower, upper = (value.as_integer_ratio() for value in (started, deadline))
    entries = []
    journal = root / "whole-task/publications"
    for path in (*journal.glob("*.json"), *root.glob("[0-9]*-owner-run.json")):
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or path.resolve(strict=True) != path:
                raise ValueError("Expected a private regular publication")
        except (OSError, ValueError, RuntimeError) as error:
            if rejected is None:
                raise
            rejected.append({"receipt": str(path), "reason": str(error)})
            continue
        published_ns = max(info.st_ctime_ns, info.st_mtime_ns)
        if (
            published_ns * lower[1] >= lower[0] * 1_000_000_000
            and published_ns * upper[1] <= upper[0] * 1_000_000_000
        ):
            entries.append((published_ns, path, info))
    sequence = []
    groups = {}
    for published_ns, path, info in sorted(entries, reverse=True):
        try:
            record = read(path)
            if not isinstance(record, dict):
                raise TypeError("Expected a whole-task receipt object")
            if path.parent == root:
                # The product may have committed and flushed its complete CLI response
                # just before the driver was killed. The response's inode dates this
                # submission; no later review, stage or workspace state is inferred.
                if record.get("status") != "candidate_ready":
                    continue
                record, owner = _owner_record(
                    job, record["candidate"], record["owner_id"], path
                )
                position = (owner["attempts"][-1]["attempt"], False, 0, False)
                record = {
                    **record,
                    "pending": ["public test", "independent whole-task review"],
                    "verification": "pending",
                    "review": "pending",
                    "verification_receipt": None,
                    "review_receipt": None,
                }
            else:
                if path.stem != digest(json.dumps(record, sort_keys=True).encode()):
                    raise ValueError("Whole-task publication contents changed")

                position = _verify_publication(job, root, record)
            latest = path.lstat()
            if (
                not os.path.samestat(latest, info)
                or latest.st_ctime_ns != info.st_ctime_ns
            ):
                raise ValueError("Publication changed during validation")
        except (
            ValueError,
            OSError,
            KeyError,
            TypeError,
            AttributeError,
            IndexError,
            RuntimeError,
        ) as error:
            if rejected is None:
                raise
            rejected.append({"receipt": str(path), "reason": str(error)})
            continue
        key = (record["goal_id"], record["owner_id"], record["candidate"])
        sequence.append(key)
        item = {**record, "receipt": str(path), "publication_ns": published_ns}
        groups.setdefault(key, []).append((position, item))

    # A late but valid earlier decision is still history. It cannot supersede
    # a later attempt or reassessment of these exact bytes inside this window.
    ranked = {
        key: iter(sorted(group, key=lambda pair: pair[0], reverse=True))
        for key, group in groups.items()
    }
    for key in sequence:
        _, item = next(ranked[key])
        yield item
