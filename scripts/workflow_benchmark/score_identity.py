"""Validate persisted official scores against the registered case, arm, patch and raw report."""

import json
import math
import re
from datetime import datetime

from cohort import DATA, GRADER, digest
from grade_identity import (
    RECEIPT_ERRORS,
    grading_folders,
    prediction_entry,
    registered_arm,
    registered_image,
)
from whole_task_delivery import read, receipt_bytes


def _number(value):
    return type(value) is int or (type(value) is float and math.isfinite(value))


def _same(left, right):
    # A JSON boolean must never match a numeric field of a different receipt.
    return json.dumps(left, sort_keys=True, allow_nan=False) == json.dumps(
        right, sort_keys=True, allow_nan=False
    )


def _launch_fields(launch, output, registered, patch):
    """Check the additional fields written by the current official wrapper."""
    if "argv" in launch:
        argv = launch["argv"]
        if not (
            isinstance(argv, list)
            and argv
            and isinstance(argv[0], str)
            and argv[0]
            and argv[1:]
            == [
                "eval",
                "--data-version",
                DATA,
                "--split",
                "fast",
                "--include-failed",
                "--n-concurrent",
                "1",
                "-p",
                str(output / "predictions.jsonl"),
            ]
        ):
            raise ValueError("Grader command differs from registered evaluation")
    times = {}
    for field in ("started_utc", "finished_utc"):
        if field not in launch:
            continue
        times[field] = datetime.fromisoformat(launch[field])
        if times[field].tzinfo is None:
            raise ValueError(f"Missing timezone in {field}")
    if len(times) == 2 and times["finished_utc"] < times["started_utc"]:
        raise ValueError("Grader finished before it started")
    if "daemon_image_id" in launch and (
        not launch["daemon_image_id"]
        or launch["daemon_image_id"]
        not in (registered["image_digest"], registered.get("config_digest"))
    ):
        raise ValueError("Grader daemon image differs from registered image")
    if "pure_official_baseline_check" in launch:
        check = launch["pure_official_baseline_check"]
        saved = output / "pure-baseline-check.json"
        prepared = output.parents[1] / "cases" / launch["case"] / "prepared.json"
        if (
            not isinstance(check, dict)
            or not re.fullmatch("[a-f0-9]{40}", check["baseline"])
            or (
                prepared.exists(follow_symlinks=False)
                and check["baseline"] != read(prepared)["official_baseline"]
            )
            or check["patch_present"] is not bool(patch)
            or check["applicable"] is not (True if patch else None)
            or check["protected_rules_touched"] is not False
            or (
                patch
                and (
                    type(check["changed_file_count"]) is not int
                    or check["changed_file_count"] <= 0
                )
            )
            or (saved.exists(follow_symlinks=False) and not _same(read(saved), check))
        ):
            raise ValueError("Official baseline check does not bind this prediction")


def verified_score(root, row, formal_predictions_path, label):
    """Read one verdict. An unavailable result alone never authorizes a retry."""
    result, _ = _read_score(root, row, formal_predictions_path, label, strict=False)
    return result


def _read_score(root, row, formal_predictions_path, label, *, strict):
    case = row["case_id"]
    if label not in {folder.name for folder in grading_folders(root, row)}:
        raise ValueError("Grader label does not belong to this arm")
    output = root / "trusted/grading" / label
    score_file, launch_file = output / "score.json", output / "started.json"
    local = output / "predictions.jsonl"
    if output.is_symlink() or (output.exists() and not output.is_dir()):
        raise ValueError("Expected a private grader directory")
    if not any(
        p.exists(follow_symlinks=False) for p in (score_file, launch_file, local)
    ):
        return None, {}
    entry, _ = registered_arm(root, row)
    identifier = entry["instance_id"]
    current = receipt_bytes(formal_predictions_path)
    prediction = prediction_entry(current, identifier)
    submitted = receipt_bytes(local)
    if not _same(prediction_entry(submitted, identifier), prediction):
        raise ValueError("Grader copy differs from sealed prediction")
    if not score_file.exists(follow_symlinks=False) and not launch_file.exists(
        follow_symlinks=False
    ):
        return None, {}  # Interrupted while preparing the grader directory.
    patch = prediction["model_patch"].encode()
    registered = registered_image(root, case, identifier)
    identity = {
        "case": case,
        "data_revision": DATA,
        "evaluator_revision": GRADER,
        "working_directory": str(output),
        "source_predictions": str(formal_predictions_path),
        "source_predictions_sha256": digest(current),
        "patch_sha256": digest(patch),
        "image_digest": registered["image_digest"],
    }
    started = read(launch_file)
    if (
        not isinstance(started, dict)
        or any(started.get(k) != v for k, v in identity.items())
        or started.get("predictions_sha256", digest(submitted)) != digest(submitted)
    ):
        raise ValueError("Missing or inconsistent grader launch identity")
    if not score_file.exists(follow_symlinks=False):
        _launch_fields(started, output, registered, patch)
        return None, {}
    score = read(score_file)
    if (
        not isinstance(score, dict)
        or score.get("predictions_sha256") != digest(submitted)
        or not started.keys() <= score.keys()
        or not _same(started, {key: score[key] for key in started})
    ):
        raise ValueError("Grader launch fields differ from completion receipt")
    _launch_fields(score, output, registered, patch)
    if (
        type(score["verdict_available"]) is not bool
        or type(score["exit"]) is not int
        or not _number(score["grader_seconds"])
        or score["grader_seconds"] < 0
    ):
        raise ValueError("Malformed grader completion receipt")
    report = output / "eval_outputs" / identifier / "attempt-1/report.json"
    if not score["verdict_available"]:
        if strict and any(
            score[key] is not None
            for key in ("resolved", "pass_rate", "regressions", "applied")
        ):
            raise ValueError("Unavailable verdict retains official result fields")
        if score["report"] is None:
            if score["report_sha256"] is not None or (
                strict and report.exists(follow_symlinks=False)
            ):
                raise ValueError("Report receipt disagrees with absent report")
            return None, score
    data = receipt_bytes(report)
    if (
        (score["verdict_available"] and score["exit"] != 0)
        or str(report) != score["report"]
        or digest(data) != score["report_sha256"]
    ):
        raise ValueError("Final report path, process exit or digest mismatch")
    if not score["verdict_available"] and not strict:
        return None, score
    raw = json.loads(data)
    if not isinstance(raw, dict) or set(raw) != {identifier}:
        raise ValueError("Official report belongs to a different instance")
    values = raw[identifier]
    if not score["verdict_available"]:
        # Match official.grade: a nonzero exit may leave a complete raw report.
        if not isinstance(values, dict) or (
            score["exit"] == 0
            and values.get("featurebench_eval_completed") is True
            and not values.get("error")
        ):
            raise ValueError("Unavailable verdict contradicts the official report")
        return None, score
    if (
        not isinstance(values, dict)
        or type(values.get("n_attempt")) is not int
        or values["n_attempt"] != 1
        or values.get("featurebench_eval_completed") is not True
        or values.get("error")
    ):
        raise ValueError("Official grader did not complete attempt 1")
    failures = values["tests_status"]["PASS_TO_PASS"]["failure"]
    if not isinstance(failures, list):
        raise TypeError("Invalid official regression list")
    facts = {
        "resolved": values["resolved"],
        "pass_rate": values["pass_rate"],
        "regressions": len(failures),
        "applied": values["patch_successfully_applied"],
    }
    if (
        type(score["regressions"]) is not int
        or any(
            type(record["resolved"]) is not bool
            or type(record["applied"]) is not bool
            or not _number(record["pass_rate"])
            or not 0 <= record["pass_rate"] <= 1
            for record in (facts, score)
        )
        or any(score[k] != v for k, v in facts.items())
    ):
        raise ValueError("Persisted score differs from official verdict")
    queued = dict(row)
    if queued.get("grade") not in (None, str(score_file)) or queued.get(
        "resolved"
    ) not in (None, int(facts["resolved"])):
        raise ValueError("Queue grade path or verdict differs from official result")
    return {
        **facts,
        "score": str(score_file),
        "raw_report": str(report),
        "grader_seconds": score["grader_seconds"],
    }, score


def scan_scores(root, row, formal_predictions_path):
    """Reconcile both durable slots for the supervisor, status and report."""
    official, attempts, errors = None, [], []
    for number, target in enumerate(grading_folders(root, row), 1):
        if not target.exists(follow_symlinks=False):
            continue
        attempt = {
            "number": number,
            "score": str(target / "score.json"),
            "seconds": None,
            "verified": False,
        }
        attempts.append(attempt)
        try:
            if formal_predictions_path is None:
                raise ValueError("official score without sealed export")
            result, score = _read_score(
                root, row, formal_predictions_path, target.name, strict=True
            )
            attempt.update(
                seconds=score.get("grader_seconds"), verified=result is not None
            )
            if result is not None:
                if official is not None:
                    raise ValueError("duplicate completed official attempts")
                official = {
                    **result,
                    "raw_report_sha256": score["report_sha256"],
                    "patch_sha256": score["patch_sha256"],
                }
        except RECEIPT_ERRORS as error:
            errors.append(f"{target.name}: {error}")
    if (
        row["phase"] == "done"
        and not errors
        and (not official or row["grade"] is None or row["resolved"] is None)
    ):
        errors.append("Completed queue row has no verified score")
    return None if errors else official, attempts, errors
