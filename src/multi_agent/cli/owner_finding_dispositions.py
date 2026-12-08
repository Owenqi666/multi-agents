"""Bind an independent revision assessment to each finding in the review it answers."""

import re
from collections import Counter
from typing import Any

from jsonschema import Draft202012Validator

from multi_agent.adapters.project_planner import _object
from multi_agent.core.snapshot import FrozenSnapshot

from .owner_review_evidence import (
    EVIDENCE_REF_SCHEMA,
    PAIR_SCHEMA,
    contrast_evidence_error,
)

DISPOSITION_SCHEMA = _object(
    {
        "finding": {"type": "integer"},
        "kind": {"enum": ["direct", "dispatch", "unverified"], "type": "string"},
        "rationale": {"type": "string"},
        "evidence": {"type": "array", "items": EVIDENCE_REF_SCHEMA},
        "contrasts": {"type": "array", "items": PAIR_SCHEMA},
    }
)

FINDING_INSTRUCTIONS = (
    " Return exactly one finding_dispositions entry per historical finding (one-based finding number). "
    "Compare the public contract, frozen code and actual inputs/assertions. If caller context, type, "
    "configuration, or another selector can make the same public operation take different paths, use "
    "kind=dispatch. Identify each material selection condition and use contrasts, with a passing routine "
    "control and a check that changes only that condition. In evidence cite the specific public contract, "
    "candidate call path, or executed public assertion that establishes this distinction. Explain that link "
    "in rationale. For the original or confirmed public goal use contract:original#Lline or "
    "contract:confirmed#Lline. Cite checks that actually measured both sides "
    "on this candidate; request missing public observations via the host when available. Keep inherited "
    "condition identifiers and rerun a previously failing input and its control on the current delivery. "
    "For a finding without such a selection condition, use kind=direct and explain why the cited evidence "
    "settles that specific obligation without a contrast. Cite a measured check by its evidence reference; "
    "for a fact established by the frozen source itself, cite candidate:relative/path#Lstart-Lend (or #Lline). "
    "A source citation alone does not demonstrate runtime behavior. References to executed checks already "
    "available are listed in review-evidence.json. Use unverified for unresolved or unevidenced findings. "
    "In rationale, explain the connection between the cited evidence, the actual public input and the finding."
)


def finding_obligations(
    prior: dict[str, Any], reviews: list[dict[str, Any]]
) -> dict[str, dict[str, Any]]:
    """Use finding identity and the signed revision chain, including interrupted host requests."""
    active: dict[str, dict[str, Any]] = {}
    for text in prior["findings"]:
        active[text] = {
            "source_reviews": [prior["review_id"]],
            "conditions": [],
            "requires_dispatch": False,
            "requires_measurement": False,
            "required_contrasts": [],
            "measurement_refs": [],
        }
    for review in [prior, *reviews]:
        for row in review.get("finding_assessment", {}).get("rows", []):
            item = active.get(row["text"])
            if not item or (
                review is not prior and prior["review_id"] not in row["source_reviews"]
            ):
                continue
            item["requires_dispatch"] |= row["requires_dispatch"]
            item["requires_measurement"] |= row["requires_measurement"]
            for key in (
                "source_reviews",
                "conditions",
                "required_contrasts",
                "measurement_refs",
            ):
                for value in row[key]:
                    if value not in item[key]:
                        item[key].append(value)
        for ref in review.get("reviewer_public_tests", {}).get("requests", []):
            item = active.get(ref.get("finding"))
            source = ref.get("finding_review_id")
            if not item or not source:
                continue
            if source not in item["source_reviews"]:
                if review is not prior:
                    continue
                item["source_reviews"].append(source)
            item["requires_measurement"] = True
            condition = ref.get("dispatch_condition")
            if condition:
                item["requires_dispatch"] = True
                if condition not in item["conditions"]:
                    item["conditions"].append(condition)
    return {
        text: item
        for text, item in active.items()
        if item["requires_dispatch"]
        or item["requires_measurement"]
        or len(item["source_reviews"]) > 1
    }


def _source_ref(ref: str, texts: dict[str, str]) -> bool:
    match = re.fullmatch(r"(.+)#L([1-9]\d*)(?:-L([1-9]\d*))?", ref)
    if not match or match[1] not in texts:
        return False
    first, last = int(match[2]), int(match[3] or match[2])
    lines = texts[match[1]].splitlines()
    return 1 <= first <= last <= len(lines) and any(
        line.strip() for line in lines[first - 1 : last]
    )


def assess_findings(
    response: dict[str, Any],
    revision: dict[str, Any],
    index: dict[str, Any],
    snapshot: FrozenSnapshot,
    live_requests: list[dict[str, Any]],
) -> dict[str, Any]:
    raw = response.get("finding_dispositions")
    items = (
        [
            item
            for item in raw
            if isinstance(item, dict) and type(item.get("finding")) is int
        ]
        if isinstance(raw, list)
        else []
    )
    counts = Counter(item["finding"] for item in items)
    statements = {item["finding"]: item for item in items}
    validator = Draft202012Validator(DISPOSITION_SCHEMA)
    texts = {
        f"candidate:{f.path}": f.text
        for f in snapshot.files
        if f.side == "candidate"
        and f.mode in ("100644", "100755")
        and f.text is not None
    }
    texts.update(
        {
            "contract:original": snapshot.requirements,
            "contract:confirmed": "\n".join(snapshot.acceptance),
        }
    )
    rows = []
    for number, text in enumerate(revision["findings"], 1):
        item = statements.get(number, {})
        prior = revision.get("open_finding_evidence", {}).get(text, {})
        origins = list(
            dict.fromkeys([*prior.get("source_reviews", []), revision["review_id"]])
        )
        conditions = list(prior.get("conditions", []))
        required = list(prior.get("required_contrasts", []))
        registered = [
            ref
            for ref in live_requests
            if ref.get("finding") == text and ref.get("finding_review_id") in origins
        ]
        declared = [
            ref["dispatch_condition"]
            for ref in registered
            if ref.get("dispatch_condition")
        ]
        valid = counts[number] == 1 and validator.is_valid(item)
        pairs = item["contrasts"] if valid else []
        conditions = list(
            dict.fromkeys(
                conditions
                + declared
                + [p["condition"] for p in pairs if p["condition"].strip()]
            )
        )
        needs_contrast = bool(
            prior.get("requires_dispatch")
            or conditions
            or (valid and item["kind"] == "dispatch")
        )
        inherited_measurement = bool(prior.get("requires_measurement") or registered)
        needs_measurement = inherited_measurement or needs_contrast
        issues = []
        failed = False

        available = {
            ref: proof
            for ref, proof in index.items()
            if not proof.get("finding")
            or (proof["finding"] == text and proof.get("finding_review_id") in origins)
        }
        pinned = list(prior.get("measurement_refs", []))
        measured = {
            ref
            for ref, proof in available.items()
            if proof["status"] in ("passed", "failed")
        }
        # An unbound owner result can be introduced by the reviewer; once a
        # finding has a measurement obligation only its own evidence can close it.
        applicable = {
            ref
            for ref in measured
            if not inherited_measurement
            or ref in pinned
            or available[ref].get("finding") == text
        }
        if not valid or not item["rationale"].strip():
            issues.append("Supply one disposition with a rationale for this finding.")
        elif item["kind"] == "unverified":
            issues.append("The independent reviewer left this finding unverified.")
        elif item["kind"] == "direct":
            if needs_contrast:
                issues.append(
                    "The recorded dispatch condition needs a measured contrast."
                )
            if needs_measurement and not applicable.intersection(item["evidence"]):
                issues.append(
                    "This finding requires an executed observation on this candidate."
                )
            if not item["evidence"]:
                issues.append("A direct disposition needs evidence for this finding.")
        else:
            if not any(
                _source_ref(ref, texts)
                or (
                    ref in available
                    and index[ref]["status"] in ("passed", "failed")
                    and index[ref].get("assertions")
                )
                for ref in item["evidence"]
            ):
                issues.append(
                    "Identify the frozen public contract, call path, or executed assertion that establishes the dispatch condition."
                )
            pairs = item["contrasts"]
            declared = [p["condition"] for p in pairs if p["condition"].strip()]
            if not pairs or any(c not in declared for c in conditions):
                issues.append(
                    "A declared dispatch condition lacks its control and contrast."
                )
            for pair in pairs:
                refs = [pair["control"], pair["contrast"]]
                if not all(ref in available for ref in refs):
                    issues.append(
                        "The pair has missing evidence or evidence bound to another finding."
                    )
                    continue
                reason = contrast_evidence_error(pair, index, text)
                if reason:
                    issues.append(reason)
                    continue
                if any(index[ref]["status"] == "failed" for ref in refs):
                    failed = True
                    if pair not in required:
                        required.append(pair)
            if any(pair not in pairs for pair in required):
                issues.append(
                    "Repeat the original failed contrast and its control on this candidate."
                )
        if valid:
            for ref in item["evidence"]:
                if _source_ref(ref, texts):
                    continue
                eligible = applicable if item["kind"] == "direct" else measured
                if ref not in eligible:
                    issues.append(
                        f"Evidence is unavailable or is not a measurement for this finding: {ref}"
                    )
                    continue
                needs_measurement = True
                if ref not in pinned:
                    pinned.append(ref)
                if index[ref]["status"] == "failed":
                    failed = True
        rows.append(
            {
                "finding": number,
                "text": text,
                "status": "failed"
                if failed
                else "unverified"
                if issues
                else "verified",
                "conditions": conditions,
                "requires_dispatch": needs_contrast,
                "requires_measurement": needs_measurement,
                "source_reviews": origins,
                "required_contrasts": required,
                "measurement_refs": pinned,
                "issues": issues,
            }
        )
    unexpected = (
        not isinstance(raw, list)
        or len(items) != len(raw)
        or any(n < 1 or n > len(rows) for n in counts)
    )
    if unexpected:
        for row in rows:
            if row["status"] == "verified":
                row.update(
                    status="unverified",
                    issues=[
                        "The supplied dispositions do not match the historical finding list."
                    ],
                )
    return {
        "source_review": revision["review_id"],
        "candidate": snapshot.candidate,
        "rows": rows,
        "unexpected_dispositions": unexpected,
    }


def apply_finding_assessment(
    response: dict[str, Any], assessment: dict[str, Any]
) -> dict[str, Any]:
    unresolved = [r for r in assessment["rows"] if r["status"] != "verified"]
    if not unresolved and not assessment["unexpected_dispositions"]:
        return response
    failed = any(row["status"] == "failed" for row in unresolved)
    outcome = (
        "needs_work" if failed or response["outcome"] == "needs_work" else "unverified"
    )
    findings = list(
        dict.fromkeys([*response["findings"], *(row["text"] for row in unresolved)])
    )
    return {"outcome": outcome, "findings": findings, "summary": response["summary"]}
