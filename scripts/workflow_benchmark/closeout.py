"""Export the ordered three-arm cohort and reconcile every native model session."""

import argparse
import os
import sqlite3
import subprocess
from pathlib import Path

from cohort import digest, read, save, utc
from native_usage import KEYS, METER_ERRORS, reconcile_usage, session_key


def build(root):
    db = sqlite3.connect(f"file:{root / 'queue.sqlite3'}?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    rows = db.execute("SELECT * FROM attempts ORDER BY idx").fetchall()
    expected = read(root / "registration.json")["protocol"]["formal_arms"]
    if len(rows) != expected or any(
        r["phase"] not in ("done", "missing_score") for r in rows
    ):
        raise ValueError(f"Formal cohort has not reached {expected} terminal states")
    db.close()
    release = read(root / "release.json")
    env = dict(
        os.environ,
        PYTHONPATH=str(root / "software/checkout/src"),
        PYTHONDONTWRITEBYTECODE="1",
    )
    receipts = {}
    physical = {}
    missing = set()
    usage_errors = []
    for arm in "WSO":
        instances = root / "manifests" / (arm + ".json")
        ids = read(instances)
        results = []
        owner_deliveries = {}
        expected = []
        directory = root / "exports" / arm
        directory.mkdir(parents=True, exist_ok=True)
        for row, item in zip([r for r in rows if r["arm"] == arm], ids, strict=True):
            folder = root / "runs" / row["case_id"] / arm
            results.append(
                {"instance_id": item["instance_id"], "candidate": row["candidate"]}
            )
            expected.append((folder / "predictions.jsonl").read_bytes())
            if arm == "W" and row["candidate"]:
                export = read(folder / "export.json")
                if owner := export.get("whole_task"):
                    if owner["candidate"] != row["candidate"]:
                        raise ValueError(
                            "Cohort export differs from the whole-task publication"
                        )
                    owner_deliveries[item["instance_id"]] = {
                        "patch_sha256": export["patch_sha256"],
                        **owner,
                    }
            errors = []
            try:
                job = read(folder / "job.json")
                ledger = reconcile_usage(folder, arm, job, errors)
            except METER_ERRORS as error:
                errors.append(f"usage: {error}")
                ledger = None
            if errors:
                usage_errors.append(
                    {"case": row["case_id"], "arm": arm, "errors": errors}
                )
            for provider in ("codex", "claude"):
                if ledger is None or (
                    ledger["totals"][provider]["total"]["complete_total"] is None
                ):
                    missing.add((provider, row["case_id"], arm))
            if ledger is None:
                continue
            for s in ledger["sessions"]:
                key = session_key(s)
                if key in physical:
                    raise ValueError(
                        f"Native session reused between experimental arms: {key}"
                    )
                physical[key] = {**s, "case": row["case_id"], "arm": arm}
        result_file = directory / "results.json"
        save(result_file, results)
        cmd = [
            release["python"],
            "-B",
            "-m",
            "multi_agent",
            "benchmark",
            "export-featurebench",
            "--instances",
            str(instances),
            "--results",
            str(result_file),
        ]
        raw = subprocess.check_output(cmd, env=env, cwd=directory)
        if raw != b"".join(expected):
            raise RuntimeError(
                "Cohort export differs from patches given to the official grader"
            )
        predictions = directory / "predictions.jsonl"
        predictions.write_bytes(raw)
        receipts[arm] = {
            "records": len(results),
            "predictions": str(predictions),
            "sha256": digest(raw),
            "argv": cmd,
            **({"whole_task_deliveries": owner_deliveries} if owner_deliveries else {}),
        }
    totals = {}
    for provider in ("codex", "claude"):
        sessions = [s for s in physical.values() if s["provider"] == provider]
        totals[provider] = {}
        for k in KEYS:
            values = [(s["complete_counts"] or {}).get(k) for s in sessions]
            known = sum(v for v in values if v is not None)
            complete = all(v is not None for v in values) and not any(
                p == provider for p, _, _ in missing
            )
            totals[provider][k] = {
                "known_subtotal": known,
                "complete_total": known if complete else None,
            }
    save(
        root / "exports/physical-ledger.json",
        {
            "utc": utc(),
            "sessions": list(physical.values()),
            "by_provider": totals,
            "unknown_arm_totals": sorted(missing),
            "usage_errors": usage_errors,
            "actual_billed_usd": None,
        },
    )
    save(
        root / "exports/verification.json",
        {
            "utc": utc(),
            "registered": len(rows),
            "reproduced": receipts,
            "distinct_native_sessions": len(physical),
        },
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    build(p.parse_args().root.resolve())
