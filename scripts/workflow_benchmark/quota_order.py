"""Select a registered arm before its clock starts during a confirmed Claude outage."""

import time

from claude_quota import active_limit
from cohort import save, utc


def select(rows, limit):
    for row in rows:
        if row["phase"] in ("running", "sealed") or row["started"] is not None:
            return row
    if limit is None:
        return rows[0]
    return next((row for row in rows if row["arm"] == "S"), None)


def choose(root, rows):
    # Recover the same paid attempt even when a crash preceded its SQLite update.
    for row in rows:
        folder = root / "runs" / row["case_id"] / row["arm"]
        if row["phase"] == "reserved" and (folder / "clock.json").exists():
            return row
    limit = active_limit(root, time.time())
    row = select(rows, limit)
    if row is not None and row["idx"] != rows[0]["idx"] and limit:
        receipt = (
            root
            / "operations/quota-routing-20261201/decisions"
            / f"{row['case_id']}-{row['arm']}.json"
        )
        if not receipt.exists():
            save(
                receipt,
                {
                    "utc": utc(),
                    "selected": [row["case_id"], row["arm"]],
                    "registered_idx": row["idx"],
                    "deferred": [rows[0]["case_id"], rows[0]["arm"]],
                    "reason": "confirmed Claude cooldown; direct Sol available",
                    "provider_receipt": limit,
                },
            )
    return row
