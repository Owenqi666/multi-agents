"""Validate persisted official scores against the registered case, arm, patch and raw report."""

import json
import re

from cohort import DATA, GRADER, digest, read, registered_case


def verified_score(root, row, formal_predictions_path, label):
    case, arm = row["case_id"], row["arm"]
    if not re.fullmatch("formal-" + re.escape(case + "-" + arm) + "-[12]", label):
        raise ValueError("Grader label does not belong to this arm")
    output = root / "trusted/grading" / label
    score_file = output / "score.json"
    if not score_file.is_file():
        return None
    score = read(score_file)
    entry = registered_case(root, case)
    if arm not in entry["order"]:
        raise ValueError("Arm was not enrolled for this case")
    identifier = entry["instance_id"]
    current = formal_predictions_path.read_bytes()
    local = output / "predictions.jsonl"
    (prediction,) = [json.loads(line) for line in current.splitlines()]
    registered = read(root / "trusted/registered-images.json")["cases"][case]
    expected = (
        case,
        DATA,
        GRADER,
        str(output),
        str(formal_predictions_path),
        digest(current),
        digest(prediction["model_patch"].encode()),
        digest(local.read_bytes()),
        registered["image_digest"],
    )
    actual = tuple(
        score.get(k)
        for k in (
            "case",
            "data_revision",
            "evaluator_revision",
            "working_directory",
            "source_predictions",
            "source_predictions_sha256",
            "patch_sha256",
            "predictions_sha256",
            "image_digest",
        )
    )
    if (
        actual != expected
        or json.loads(local.read_bytes()) != prediction
        or prediction["instance_id"] != identifier
    ):
        raise ValueError(
            "Stored grader identity or prediction inconsistent with this arm"
        )
    started = read(output / "started.json")
    if any(started.get(k) != score.get(k) for k in started):
        raise ValueError("Grader launch fields differ from completion receipt")
    if not score["verdict_available"]:
        return None
    report = output / "eval_outputs" / identifier / "attempt-1/report.json"
    if (
        score.get("exit") != 0
        or str(report) != score["report"]
        or digest(report.read_bytes()) != score["report_sha256"]
    ):
        raise ValueError("Final report path, process exit or digest mismatch")
    raw = read(report)
    if set(raw) != {identifier}:
        raise ValueError("Official report belongs to a different instance")
    values = raw[identifier]
    if (
        values.get("n_attempt") != 1
        or values.get("featurebench_eval_completed") is not True
        or values.get("error")
    ):
        raise ValueError("Official grader did not complete attempt 1")
    facts = {
        "resolved": values["resolved"],
        "pass_rate": values["pass_rate"],
        "regressions": len(values["tests_status"]["PASS_TO_PASS"]["failure"]),
        "applied": values["patch_successfully_applied"],
    }
    if not isinstance(facts["resolved"], bool) or any(
        score[k] != v for k, v in facts.items()
    ):
        raise ValueError("Persisted score differs from official verdict")
    return {
        **facts,
        "score": str(score_file),
        "raw_report": str(report),
        "grader_seconds": score["grader_seconds"],
    }
