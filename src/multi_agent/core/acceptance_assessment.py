"""Combine host measurements and independent, per-criterion coverage judgments."""

from collections.abc import Iterable
from copy import deepcopy
from typing import Any

from .task_execution import task_execution_json


def permits_extension(prior: dict[str, Any], current: dict[str, Any]) -> bool:
    """A new registration may add obligations without replacing evidence requirements."""
    prev = {s["id"]: s for s in current["scenarios"]}
    if not set(prior.get("required_probes", [])) <= set(
        current.get("required_probes", [])
    ):
        return False
    if any(
        task_execution_json(prev.get(s["id"])) != task_execution_json(s)
        for s in prior["scenarios"]
    ):
        return False
    rows = {(r["task_run_id"], r["ordinal"]): r for r in current["rows"]}
    for old in prior["rows"]:
        new = rows.get((old["task_run_id"], old["ordinal"]))
        if not new or (old["coverage"] == "complete" and new["coverage"] != "complete"):
            return False
        now = {o["id"]: o for o in new["obligations"]}
        added = len(now) > len(old["obligations"])
        for original in old["obligations"]:
            item = now.get(original["id"])
            if (
                not item
                or item["text"] != original["text"]
                or item.get("kind") != original.get("kind")
                or item.get("command") != original.get("command")
                or not set(original["scenarios"]) <= set(item["scenarios"])
            ):
                return False
            added |= len(item["scenarios"]) > len(original["scenarios"])
        if old["coverage"] == "joint" and new["coverage"] == "partial":
            return False
        if (
            old["coverage"] == "partial"
            and new["coverage"] in ("joint", "complete")
            and not added
        ):
            return False
    return True


def adjudicate(
    gate: dict[str, Any],
    reports: dict[str, dict[str, Any]],
    seats: Iterable[str],
    *,
    behavior_evidence: dict[str, Any] | None = None,
) -> dict[str, Any]:
    result = deepcopy(gate)
    seats = tuple(seats)
    for row in result["rows"]:
        row["measured_status"] = row["status"]
        row["reviewers"] = {}
        scenarios = {s["id"] for o in row["obligations"] for s in o["scenarios"]}
        for seat in seats:
            matches = [
                a
                for a in reports.get(seat, {}).get("criterion_assessments", [])
                if all(
                    task_execution_json(a.get(k)) == task_execution_json(row[k])
                    for k in ("task_run_id", "task_hash", "ordinal")
                )
            ]
            signed = matches[0] if len(matches) == 1 else None
            row["reviewers"][seat] = signed
            if signed is None:
                row["missing"].append(
                    f"{seat}: no independent assessment of this criterion"
                )
            elif signed["missing"] or signed["coverage"] != "complete":
                for gap in signed["missing"] or [
                    "independent coverage is " + signed["coverage"]
                ]:
                    row["missing"].append(f"{seat}: {gap}")
            elif (
                not signed["covered"].strip()
                or not scenarios
                or not set(signed["scenarios"]) <= scenarios
                or not signed["scenarios"]
            ):
                row["missing"].append(
                    f"{seat}: coverage judgment does not bind the full registered scenario set"
                )
            elif set(signed["scenarios"]) != scenarios:
                from .acceptance_witnesses import substitutes

                cited = set(signed["scenarios"])
                representatives = substitutes(
                    gate, row, cited.copy(), behavior_evidence
                )
                if representatives:
                    row.setdefault("scenario_substitutions", {})[seat] = representatives
                missing = sorted(scenarios - cited - representatives.keys())
                if missing:
                    row["missing"].append(
                        f"{seat}: coverage judgment lacks a signed equivalent for {', '.join(missing)}"
                    )
        if not seats:
            row["missing"].append("no independent review seat")
        if row["status"] != "failed" and row["missing"]:
            row["status"] = "unverified"
    result["independently_reviewed"] = True
    result["passed"] = gate["passed"] and all(
        r["status"] == "passed" for r in result["rows"]
    )
    return result
