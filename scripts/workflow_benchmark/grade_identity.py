"""Shared, read-only checks at the queue, prediction and grader boundaries."""

import json
import math
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from cohort import DATA, GRADER, digest
from whole_task_delivery import MODE, publications, read, receipt_bytes

RECEIPT_ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, IndexError)


def grading_folders(root, row):
    prefix = f"formal-{row['case_id']}-{row['arm']}-"
    return [root / "trusted/grading" / f"{prefix}{number}" for number in (1, 2)]


def grading_handoff(row, exported, run_name):
    """Bind one supervisor request, including nullable queue fields and its slot."""
    return digest(
        json.dumps(
            [dict(row), exported, run_name],
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    )


def queued_prediction(trusted, case, predictions, run_name, expected):
    """Reopen the queue read-only after waits. Return only the bytes just checked."""
    root, arm = trusted.parent, predictions.parent.name
    if (
        trusted.name != "trusted"
        or predictions != root / "runs" / case / arm / "predictions.jsonl"
    ):
        raise ValueError("Invalid queued prediction path")
    uri = (root / "queue.sqlite3").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        (row,) = db.execute(
            "SELECT * FROM attempts WHERE case_id=? AND arm=?", (case, arm)
        )
    if (
        row["phase"] != "sealed"
        or row["grade"] is not None
        or row["resolved"] is not None
        or run_name not in {p.name for p in grading_folders(root, row)}
    ):
        raise ValueError("Grading request no longer pending")
    exported = verified_export(root, row, predictions.parent)
    if not exported or grading_handoff(row, exported, run_name) != expected:
        raise ValueError("Grading request differs from queued submission")
    source = receipt_bytes(predictions)
    if digest(source) != exported["sha256"]:
        raise ValueError("Prediction changed during grading handoff")
    return source


def registered_arm(root, row):
    # Historical model protocols can be read without authorizing a new dispatch.
    data = receipt_bytes(root / "registration.json")
    if read(root / "registration-seal.json")["sha256"] != digest(data):
        raise ValueError("Registration differs from its seal")
    protocol = json.loads(data)["protocol"]
    if (
        protocol["data_version"] != DATA
        or protocol["grader_version"] != GRADER
        or protocol["split"] != "fast"
    ):
        raise ValueError("Unexpected registered data, split or grader version")
    case, arm = row["case_id"], row["arm"]
    ((index, entry),) = [
        (i, entry)
        for i, entry in enumerate(protocol["case_order"])
        if entry["case"] == case
    ]
    slots = entry["order"]
    if slots.count(arm) != 1:
        raise ValueError("Expected one registered arm for the case")
    expected = 3 * index + slots.index(arm)
    if dict(row).get("idx", expected) != expected:
        raise ValueError("Queue arm differs from its registered slot")
    return entry, protocol


def registered_image(root, case, instance):
    image = read(root / "trusted/registered-images.json")["cases"][case]
    if image.get("instance_id", instance) != instance:
        raise ValueError("Registered image belongs to a different instance")
    return image


def prediction_entry(data, instance):
    (line,) = data.splitlines()
    item = json.loads(line)
    if (
        not isinstance(item, dict)
        or item["instance_id"] != instance
        or type(item.get("n_attempt", 1)) is not int
        or item.get("n_attempt", 1) != 1
        or not isinstance(item["model_patch"], str)
        or item["success"] is not bool(item["model_patch"])
    ):
        raise ValueError(
            "Expected a first-attempt prediction for the registered instance"
        )
    return item


def _arena_file(root, row):
    return root / "trusted/cases" / row["case_id"] / "arenas.json"


def arm_metadata(root, row, folder):
    entry, protocol = registered_arm(root, row)
    arena_path = _arena_file(root, row)
    arena_bytes = receipt_bytes(arena_path)
    arena = json.loads(arena_bytes)
    case, arm = row["case_id"], row["arm"]
    job_bytes = receipt_bytes(folder / "job.json")
    job = json.loads(job_bytes)
    if (
        arena.get("case", case) != case
        or arena["instance_id"] != entry["instance_id"]
        or job["arm"] != arm
        or job["repo"] != arena["arms"][arm]
        or job["baseline"] != arena["baseline"]
        or Path(job["state_dir"]).resolve() != (folder / "state").resolve()
        or job.get("started_epoch", row["started"]) != row["started"]
        or job.get("deadline_epoch", row["deadline"]) != row["deadline"]
        or (
            "problem_sha256" in arena
            and digest(job["problem_statement"].encode()) != arena["problem_sha256"]
        )
    ):
        raise ValueError("Job, registered arm, baseline or private state differs")
    if "model_protocol" in job:
        roles = protocol["W"] if arm == "W" else {"direct_role": protocol[arm]}
        if job["model_protocol"] != protocol["model_protocol"] or any(
            job.get(key) != value for key, value in roles.items()
        ):
            raise ValueError("Job differs from registered model protocol")
    for name in ("permit.json", "dispatch-claim.json"):
        path = folder / name
        if path.exists(follow_symlinks=False):
            receipt = read(path)
            if receipt.get("idx", row["idx"]) != row["idx"] or receipt[
                "job_sha256"
            ] != digest(job_bytes):
                raise ValueError("Job differs from its dispatch receipt")
    release = read(root / "release.json")
    if "registration_sha256" in release and release["registration_sha256"] != digest(
        receipt_bytes(root / "registration.json")
    ):
        raise ValueError("Registration differs from frozen release")
    if "cases" in release:
        (source,) = [record for record in release["cases"] if record["case"] == case]
        if (
            source["baseline"] != arena["baseline"]
            or source["arenas_sha256"] != digest(arena_bytes)
            or (
                "prepared_sha256" in source
                and source["prepared_sha256"]
                != digest(receipt_bytes(arena_path.with_name("prepared.json")))
            )
        ):
            raise ValueError("Case differs from frozen release")
    if ("cases" in release and "image_digest" in arena) or (
        root / "trusted/registered-images.json"
    ).exists(follow_symlinks=False):
        image = registered_image(root, case, entry["instance_id"])
        if "image_digest" in arena and image["image_digest"] != arena["image_digest"]:
            raise ValueError("Registered image differs from frozen release")
    return arena, job


def prediction_manifests(row, arena):
    identifier = arena["instance_id"]
    source = {
        "instance_id": identifier,
        "repository": arena["arms"][row["arm"]],
        "baseline": arena["baseline"],
    }
    return [source], [{"instance_id": identifier, "candidate": row["candidate"]}]


def prediction_seal(root, row, folder, job):
    """Bind exact submission bytes through export.json, independently of mutable Git state."""
    files = {
        "job": folder / "job.json",
        "arenas": _arena_file(root, row),
        "export": folder / "export.json",
    }
    if "model_protocol" in job:
        files["registration"] = root / "registration.json"
        files["release"] = root / "release.json"
    if job.get("workflow_mode") != MODE:
        files["delivery"] = folder / "delivery.json"
    return {name: digest(receipt_bytes(path)) for name, path in files.items()}


def driver_receipt_error(row, receipt, job, observed_at=None):
    """Check direct and historical driver identity before and after sealing."""
    status, candidate = receipt.get("status"), receipt.get("candidate")
    if status == "no_delivery":
        if candidate is not None:
            return "Driver claims no delivery but names a candidate"
    elif status != "delivered" or not isinstance(candidate, str) or not candidate:
        return "Missing driver outcome or delivery candidate"
    if receipt.get("arm") != row["arm"]:
        return "Driver receipt lacks the registered arm"
    if "job_sha256" in receipt and receipt["job_sha256"] != digest(
        json.dumps(job, sort_keys=True, separators=(",", ":")).encode()
    ):
        return "Driver receipt belongs to a different job"
    started = receipt.get("started_epoch", row["started"])
    finished = receipt.get("finished_epoch")
    delivered = receipt.get("delivered_epoch", finished)
    if (
        not all(
            type(t) is int or (type(t) is float and math.isfinite(t))
            for t in (started, delivered, finished)
        )
        or not row["started"] <= started <= delivered <= finished
    ):
        return "Invalid driver delivery clock"
    if "deadline_epoch" in receipt:
        expected = row["deadline"]
        if row["arm"] == "W":
            # The historical stage driver caps its own run at one hour.
            expected = min(expected, started + 3600)
        if (
            type(receipt["deadline_epoch"]) is bool
            or receipt["deadline_epoch"] != expected
        ):
            return "Driver deadline differs from its job"
    if observed_at is not None and finished > observed_at:
        return "Driver finished after its receipt was observed"
    return None


def _driver_receipt(row, folder, terminal, job):
    raw = receipt_bytes(folder / "delivery.json")
    if (
        "empty_delivery_sha256" in terminal
        and digest(raw) != terminal["empty_delivery_sha256"]
    ):
        raise ValueError("Empty prediction lost its original driver receipt")
    receipt = json.loads(raw)
    observed_at = None
    if "observed_at" in terminal:
        observed = datetime.fromisoformat(terminal["observed_at"])
        if observed.tzinfo is None:
            raise ValueError("Missing timezone in terminal observation")
        observed_at = observed.timestamp()
    if error := driver_receipt_error(row, receipt, job, observed_at):
        raise ValueError(error)
    return receipt


def _empty_submission(row, folder, terminal, job):
    # Old writers checked the path again after observing the file. Losing
    # that path did not erase the original timestamps or a rejected candidate.
    timestamps = ("receipt_mtime_ns", "receipt_ctime_ns", "receipt_publication_ns")
    if (
        "empty_delivery_sha256" not in terminal
        and not terminal.get("receipt")
        and terminal["candidate"] is None
        and all(terminal.get(key) is None for key in timestamps)
    ):
        # A file that first appeared after an empty seal cannot change it.
        return
    receipt = _driver_receipt(row, folder, terminal, job)
    if receipt["status"] == "no_delivery":
        if terminal["candidate"] is not None:
            raise ValueError("Driver denied the rejected terminal candidate")
        return
    # A claimed delivery can produce an empty prediction only after an
    # explicit rejection. Historical terminals may lack a receipt digest.
    if row["cause"] == "invalid_delivery":
        if read(folder / "invalid-delivery.json")["candidate"] != receipt["candidate"]:
            raise ValueError("First export rejected a different candidate")
    elif row["cause"] not in {
        "candidate_sealed_outside_deadline",
        "invalid_candidate_identifier",
        "candidate_baseline_mismatch",
        "protected_content_changed",
        "empty_candidate_diff",
    }:
        raise ValueError("Empty prediction contradicts driver delivery")
    elif "empty_delivery_sha256" not in terminal:
        # Old drivers could also supply the rejection label as free text.
        # Only rule out impossible first rejections, without reopening Git.
        cause, candidate = row["cause"], receipt["candidate"]
        late = cause == "candidate_sealed_outside_deadline"
        published = terminal.get("receipt_publication_ns")
        modified = terminal.get("receipt_mtime_ns")
        due = terminal.get("deadline_ns")
        if None not in (published, modified, due):
            # Historical drivers without delivered_epoch used the original mtime.
            seconds, nanos = divmod(modified, 1_000_000_000)
            mtime = seconds + nanos / 1_000_000_000
            outside = (
                receipt.get("delivered_epoch", mtime) > row["deadline"]
                or mtime < row["started"]
                or published > due
            )
            if outside != late:
                raise ValueError("First rejection contradicts the sealed clock")
        if not late:
            valid = len(candidate) == 40 and all(
                c in "0123456789abcdef" for c in candidate
            )
            if valid == (cause == "invalid_candidate_identifier"):
                raise ValueError("First rejection contradicts the candidate identifier")
            if cause == "protected_content_changed" and candidate == job["baseline"]:
                raise ValueError("The baseline cannot change protected content")


def _delivery(row, folder, terminal, job):
    candidate = row["candidate"]
    whole = terminal.get("whole_task")
    if terminal["deadline_epoch"] != row["deadline"]:
        raise ValueError("Terminal belongs to a different clock")
    if "delivery_error" in terminal or row["cause"] == "unverified_delivery":
        raise ValueError(terminal.get("delivery_error") or "Unverified driver receipt")
    if not candidate:
        if whole or "prediction_seal" in terminal:
            raise ValueError("Queue lost sealed prediction")
        if not (row["arm"] == "W" and job.get("workflow_mode") == MODE):
            _empty_submission(row, folder, terminal, job)
        # Historical direct exports may have recorded a first-pass rejection.
        if terminal["candidate"] is not None and (
            row["cause"] != "invalid_delivery"
            or read(folder / "invalid-delivery.json")["candidate"]
            != terminal["candidate"]
        ):
            raise ValueError("Queue lost terminal candidate")
        return
    if candidate != terminal["candidate"]:
        raise ValueError("Queue candidate differs from terminal")
    if row["arm"] == "W" and job.get("workflow_mode") == MODE:
        if (
            not whole
            or whole["candidate"] != candidate
            or whole
            not in publications(job, row["started"], row["deadline"], rejected=[])
        ):
            raise ValueError("Whole-task export lacks its timely owner publication")
        return
    receipt = _driver_receipt(row, folder, terminal, job)
    if (
        whole
        or receipt["candidate"] != candidate
        or receipt["status"] != "delivered"
        or receipt.get("delivered_epoch", receipt["finished_epoch"]) > row["deadline"]
    ):
        raise ValueError("Candidate differs from delivery, job or deadline")


def verified_export(root, row, folder, instance=None):
    """Only a first export for an ungraded direct or empty delivery may be absent."""
    terminal = read(folder / "terminal.json")
    arena, job = arm_metadata(root, row, folder)
    _delivery(row, folder, terminal, job)
    ident = arena["instance_id"]
    if instance is not None and ident != instance:
        raise ValueError("Prediction belongs to a different instance")
    if "prediction_seal" in terminal and terminal["prediction_seal"] != prediction_seal(
        root, row, folder, job
    ):
        raise ValueError("Job, arena, delivery or export changed after sealing")
    path = folder / "export.json"
    if not path.exists(follow_symlinks=False):
        if (
            terminal.get("whole_task")
            or any(
                (folder / name).exists(follow_symlinks=False)
                for name in ("instances.json", "results.json", "predictions.jsonl")
            )
            or any(
                path.exists(follow_symlinks=False)
                for path in grading_folders(root, row)
            )
        ):
            raise ValueError("Missing original export")
        return {}
    exported = read(path)
    data = receipt_bytes(folder / "predictions.jsonl")
    patch = prediction_entry(data, ident)["model_patch"].encode()
    instances, results = prediction_manifests(row, arena)
    expected = {**instances[0], **results[0], "arm": row["arm"]}
    if (
        any(exported[k] != v for k, v in expected.items())
        or exported.get("whole_task") != terminal.get("whole_task")
        or exported["nonempty"] is not bool(patch)
        or bool(row["candidate"]) != bool(patch)
        or exported["sha256"] != digest(data)
        or exported["patch_sha256"] != digest(patch)
        or read(folder / "instances.json") != instances
        or read(folder / "results.json") != results
    ):
        raise ValueError(
            "Export differs from queue, manifests, publication or prediction bytes"
        )
    return exported
