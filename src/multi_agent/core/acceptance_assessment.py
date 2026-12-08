"""Combine host measurements and independent, per-criterion coverage judgments."""

from collections.abc import Iterable
from copy import deepcopy
from typing import Any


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
                    a.get(k) == row[k] for k in ("task_run_id", "task_hash", "ordinal")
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
