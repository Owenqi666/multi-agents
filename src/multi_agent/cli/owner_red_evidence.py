"""Adjudicate mismatches between a reviewer-authored expectation and a measured public result."""

import ast
import doctest
import re
from collections import Counter
from typing import Any

from multi_agent.adapters.project_planner import _object
from multi_agent.core.planning import planning_json
from multi_agent.core.snapshot import FrozenSnapshot

from .owner_finding_dispositions import _source_ref
from .owner_review_evidence import contrast_evidence_error

_TEXT = {"type": "string"}
RED_ATTRIBUTION_SCHEMA = _object(
    {
        "red": _TEXT,
        "kind": {
            "type": "string",
            "enum": ["product", "expectation_error", "unverified"],
        },
        "replacement": _TEXT,
        "corroboration": _TEXT,
        "contract": _TEXT,
        "rationale": _TEXT,
    }
)
RED_INSTRUCTIONS = (
    " For each failed reviewer check, return a red_attributions item with its exact red ref, kind, "
    "public contract ref (contract:original#L... or contract:confirmed#L... or baseline:path#L...), "
    "and a rationale relating the expectation to that public obligation and actual observed boundary. "
    "For product, cite this failed ref in the disposition for the same finding (as the measured contrast "
    "if this is a dispatch check). The contract must pinpoint a matching public doctest or an executed original test assertion, or cite corroboration from an independent prior check of the same public input and expectation. For expectation_error cite replacement (a passed corrected expectation "
    "on the same exact input and public boundary) and corroboration (a separately registered, independent "
    "public observation supporting that corrected result on this candidate). Use unverified if the "
    "evidence is insufficient. Empty strings are allowed for inapplicable refs. When a failed expectation "
    "is already confirmed by an earlier review, retain the original input and expectation. Refer to the "
    "host-observed operation rather than the value the fixture action itself returned."
)


def _earlier_decisions(prior: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {
        ref: item
        for review in prior
        for ref, item in review.get("red_assessment", {}).get("items", {}).items()
        if item["kind"] in ("product", "expectation_error")
    }


def _same_observation(proof: dict[str, Any], other: dict[str, Any]) -> bool:
    return all(
        planning_json(proof.get(k)) == planning_json(other.get(k))
        for k in (
            "candidate",
            "tree",
            "finding",
            "finding_review_id",
            "operation",
            "fixture_sha256",
            "action",
            "inputs",
            "boundary",
            "candidate_calls",
            "actual",
            "dispatch_condition",
        )
    ) and bool(proof.get("fixture_sha256"))


def _same_public_call(left: dict[str, Any], right: dict[str, Any]) -> bool:
    """Independent fixtures need positive proof of the same public input and reached path."""
    return bool(
        left.get("candidate_calls")
        and left.get("inputs") is not None
        and all(
            planning_json(left.get(k)) == planning_json(right.get(k))
            for k in (
                "candidate",
                "tree",
                "operation",
                "inputs",
                "candidate_calls",
                "boundary",
                "actual",
            )
        )
    )


def _independent_prior(proof: dict[str, Any], witness: dict[str, Any]) -> bool:
    # A second registration by the same reviewer in that turn is still the
    # same author's expectation, even when its fixture bytes differ.
    return bool(
        witness.get("registration_origin")
        and proof.get("registration_origin")
        and witness["registration_origin"] != proof["registration_origin"]
        and witness.get("receipt_sha256")
        and proof.get("receipt_sha256")
        and witness["receipt_sha256"] != proof["receipt_sha256"]
        and isinstance(witness.get("registered_epoch"), (int, float))
        and isinstance(proof.get("registered_epoch"), (int, float))
        and witness["registered_epoch"] < proof["registered_epoch"]
        and witness.get("fixture_sha256")
        and witness["fixture_sha256"] != proof.get("fixture_sha256")
        and _same_public_call(proof, witness)
    )


def _public_oracle(
    anchor: str, proof: dict[str, Any], snapshot: FrozenSnapshot, texts: dict[str, str]
) -> bool:
    """Verify an original executed assertion or a literal public doctest; never run the example."""
    match = re.fullmatch(r"(.+)#L(\d+)(?:-L(\d+))?", anchor)
    if not match or not _source_ref(anchor, texts):
        return False
    start, end = int(match[2]), int(match[3] or match[2])
    doc = "\n".join(texts[match[1]].splitlines()[start - 1 : end])
    operation = proof["operation"]
    if isinstance(operation, str):
        return bool(
            proof.get("original_public_source")
            and match[1] == "baseline:" + operation.partition("::")[0]
            and any(
                a.get("failed") and start <= a["line"] <= end
                for a in proof["assertions"]
            )
        )
    file, function, path, select = operation
    if path or select == "all" or len(proof.get("candidate_calls", ())) != 1:
        return False
    baseline = match[1].startswith("baseline:")
    if baseline and match[1] != f"baseline:{file}":
        return False
    side = "baseline" if baseline else "candidate"
    source = next(
        (f.text for f in snapshot.files if f.side == side and f.path == file), None
    )
    if not source:
        return False
    try:
        node: ast.AST = ast.parse(source)
        for part in function.split("."):
            node = next(
                n
                for n in ast.iter_child_nodes(node)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                and n.name == part
            )
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return False
        if baseline and (
            not ast.get_docstring(node)
            or not (
                node.body[0].lineno <= start <= end <= (node.body[0].end_lineno or 0)
            )
        ):
            return False
        names = [a.arg for a in (*node.args.posonlyargs, *node.args.args)]
        actual_input = proof["candidate_calls"][0]["arguments"]
        for example in doctest.DocTestParser().get_examples(doc):
            expr = ast.parse(example.source, mode="eval").body
            if (
                not isinstance(expr, ast.Call)
                or ast.unparse(expr.func) != function
                or any(kw.arg is None for kw in expr.keywords)
            ):
                continue
            args = {name: ast.literal_eval(v) for name, v in zip(names, expr.args)}
            args.update(
                {
                    kw.arg: ast.literal_eval(kw.value)
                    for kw in expr.keywords
                    if kw.arg is not None
                }
            )
            if len(args) != len(expr.args) + len(expr.keywords) or planning_json(
                args
            ) != planning_json(actual_input):
                continue
            expected: Any
            if example.exc_msg:
                expected = {"raises": example.exc_msg.partition(":")[0].strip()}
            else:
                value = (
                    ast.literal_eval(example.want.strip())
                    if example.want.strip()
                    else None
                )
                expected = {"returns": value} if select == "outcome" else value
            if planning_json(expected) == planning_json(proof["expected"]):
                return True
    except (ValueError, SyntaxError, StopIteration, TypeError, RecursionError):
        pass
    return False


def qualify_red_evidence(
    response: dict[str, Any],
    index: dict[str, dict[str, Any]],
    snapshot: FrozenSnapshot,
    revision: dict[str, Any],
    prior: list[dict[str, Any]],
    runs: list[dict[str, Any]],
    live: dict[str, Any] | None,
) -> dict[str, Any]:
    # index is constructed only from hash-checked current runs and active host
    # publications. Old decisions carry authority only for that exact registration.
    earlier = _earlier_decisions(prior)
    claimed = [
        c
        for c in response.get("red_attributions", ())
        if isinstance(c, dict) and isinstance(c.get("red"), str)
    ]
    counts = Counter(c["red"] for c in claimed)
    declarations = {c["red"]: c for c in claimed}
    texts = {
        f"baseline:{f.path}": f.text
        for f in snapshot.files
        if f.side == "baseline" and f.text is not None
    }
    texts.update(
        {
            "contract:original": snapshot.requirements,
            "contract:confirmed": "\n".join(snapshot.acceptance),
        }
    )
    items = {}
    issues: list[dict[str, Any]] = []
    raw_failures = [
        {
            **r["registered_request"],
            "failed_checks": [
                c["name"]
                for c in r["result"].get("checks", ())
                if c.get("passed") is False
            ],
            "all_checks_failed": r.get(
                "source_all_checks_failed",
                r["registered_request"].get("all_checks_failed", False),
            ),
        }
        for r in runs
        if "review_id" in r
        and r.get("qualified_status", r["result"]["status"]) == "failed"
    ]
    if live:
        raw_failures.extend(
            r
            for r in live["requests"]
            if r["observed_status"] == "failed"
            and r["request_id"] not in live["superseded"]
        )

    for ref, proof in index.items():
        if not ref.startswith("reviewer/") or proof["status"] != "failed":
            continue
        finding = proof.get("finding", "")
        fact = {
            k: proof.get(k)
            for k in (
                "candidate",
                "tree",
                "receipt_sha256",
                "finding",
                "finding_review_id",
                "expected",
                "actual",
                "boundary",
                "operation",
                "inputs",
                "fixture_sha256",
                "action",
            )
        }
        kind = "unverified"
        declaration = declarations.get(ref, {})
        norm = declaration.get("contract", "")
        reason = declaration.get("rationale", "")
        detail = "Identify the failed expectation, its frozen public contract and the evidence for its attribution."
        previous = earlier.get(ref)
        if (
            previous
            and previous.get("receipt_sha256")
            and previous["receipt_sha256"] == fact["receipt_sha256"]
        ):
            items[ref] = {**previous, **fact, "inherited": True}
            continue
        if finding not in revision["findings"] or proof.get(
            "finding_review_id"
        ) not in {
            revision["review_id"],
            *revision.get("open_finding_evidence", {})
            .get(finding, {})
            .get("source_reviews", ()),
        }:
            detail = "The failed observation is not bound to a finding in the current signed revision chain."
        elif (
            counts[ref] == 1
            and isinstance(reason, str)
            and reason.strip()
            and isinstance(norm, str)
            and _source_ref(norm, texts)
        ):
            requested = declaration.get("kind")
            if requested == "expectation_error":
                replacement_ref = declaration.get("replacement", "")
                witness_ref = declaration.get("corroboration", "")
                new = index.get(replacement_ref, {})
                witness = index.get(witness_ref, {})
                # Only change the oracle, not the public input, code site, observed
                # outcome or finding. A second green copy of the same fixture is not
                # independent support for adopting its new expectation.
                if (
                    _independent_prior(proof, witness)
                    and new.get("status") == witness.get("status") == "passed"
                    and proof.get("fixture_sha256")
                    and _same_observation(proof, new)
                    and planning_json(new["expected"]) == planning_json(proof["actual"])
                    and proof.get("candidate") == snapshot.candidate
                    and witness_ref != replacement_ref
                    and planning_json(witness["expected"])
                    == planning_json(new["expected"])
                    and planning_json(witness["actual"]) == planning_json(new["actual"])
                ):
                    kind = requested
                else:
                    detail = "A changed expectation needs the same input, finding, site and observed outcome, and an independent prior public observation of that contract."
            elif requested == "product":
                number = revision["findings"].index(finding) + 1
                row: dict[str, Any] = next(
                    (
                        r
                        for r in response.get("finding_dispositions", ())
                        if r.get("finding") == number
                    ),
                    {},
                )
                if proof.get("dispatch_condition"):
                    verified = any(
                        p.get("contrast") == ref
                        and p.get("condition") == proof["dispatch_condition"]
                        and contrast_evidence_error(p, index, finding) is None
                        for p in row.get("contrasts", ())
                        if isinstance(p, dict)
                        and all(
                            isinstance(p.get(k), str)
                            for k in ("control", "contrast", "condition")
                        )
                    )
                else:
                    verified = ref in row.get("evidence", ())
                conflicts = [
                    key
                    for key, other in index.items()
                    if other["status"] == "passed"
                    and (
                        _same_observation(proof, other)
                        or _same_public_call(proof, other)
                    )
                    and planning_json(other["expected"])
                    != planning_json(proof["expected"])
                ]
                witness = index.get(declaration.get("corroboration", ""), {})
                corroborated = (
                    witness.get("status") == "failed"
                    and _independent_prior(proof, witness)
                    and planning_json(witness["expected"])
                    == planning_json(proof["expected"])
                )
                verified = verified and (
                    corroborated or _public_oracle(norm, proof, snapshot, texts)
                )
                if conflicts:
                    verified = False
                    detail = (
                        "A different expectation passed on the very same input and observed boundary: "
                        + ", ".join(conflicts)
                    )
                if verified:
                    kind = requested
                elif not conflicts:
                    detail = "Bind this finding and measured check to a matching literal public doctest, original executed public assertion, or independently registered expectation on this same public input."
        if kind == "unverified":
            issues.append({"red": ref, "detail": detail})
        items[ref] = {
            **fact,
            **{
                k: declaration.get(k, "")
                for k in ("contract", "corroboration", "replacement", "rationale")
            },
            "kind": kind,
            "request": ref.rpartition("/")[0],
        }
    corrected_requests = {}
    uncovered = []
    for registration in raw_failures:
        digest = registration.get("sha256")
        matching = {
            ref: item for ref, item in items.items() if item["receipt_sha256"] == digest
        }
        checked_names = {ref.rsplit("/", 1)[-1].partition("#")[0] for ref in matching}
        if (
            not digest
            or not matching
            or not set(registration.get("failed_checks", ())) <= checked_names
        ):
            uncovered.append(registration)
            continue
        group = list(matching.values())
        if (
            digest
            and group
            and all(item["kind"] == "expectation_error" for item in group)
            and not any(
                v["status"] == "unverified"
                for v in index.values()
                if v.get("receipt_sha256") == digest
            )
        ):
            corrected_requests[digest] = registration["plan"]
    if uncovered:
        issues.append(
            {
                "detail": "A failed registration has no bound, attributable public observation.",
                "requests": [ref["request_id"] for ref in uncovered],
            }
        )
    extras = sorted(set(declarations) - set(items))
    if extras:
        issues.append(
            {"detail": "Unknown or non-failing red references.", "refs": extras}
        )
    return {
        "candidate": snapshot.candidate,
        "tree": next((v["tree"] for v in index.values() if v.get("tree")), None),
        "items": items,
        "corrected_requests": corrected_requests,
        "retired_requests": [
            r["sha256"]
            for r in raw_failures
            if r.get("all_checks_failed") and r.get("sha256") in corrected_requests
        ],
        "deferred_requests": [
            r["sha256"]
            for r in raw_failures
            if r.get("all_checks_failed")
            and any(x["receipt_sha256"] == r["sha256"] for x in items.values())
            and not any(
                x["receipt_sha256"] == r["sha256"] and x["kind"] == "product"
                for x in items.values()
            )
            and r["sha256"] not in corrected_requests
        ],
        "unclassified_requests": uncovered,
        "issues": issues,
        "requires_correction": bool(issues),
        "confirmed_failure": any(item["kind"] == "product" for item in items.values()),
    }
