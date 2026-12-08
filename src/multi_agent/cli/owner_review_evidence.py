"""Address individual host observations and compare the inputs of a claimed contrast."""

from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path
from typing import Any

from .owner_selected_tests import _test_blob, pytest_case_ref

EVIDENCE_REF_SCHEMA = {"type": "string"}
PAIR_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        key: EVIDENCE_REF_SCHEMA for key in ("condition", "control", "contrast")
    },
    "required": ["condition", "control", "contrast"],
}


def review_evidence_index(
    runs: list[dict[str, Any]],
    live_records: list[dict[str, Any]],
    *,
    candidate: str,
    tree: str,
    repo: Path | None = None,
) -> dict[str, dict[str, Any]]:
    """Only caller-verified host inputs may enter here. Ref names locate, rather than authenticate, a result."""
    index: dict[str, dict[str, Any]] = {}
    records = []
    for run in runs:
        ref = run["registered_request"]
        prefix = (
            f"reviewer/{run['review_id']}"
            if "review_id" in run
            else f"owner/{run['owner_attempt']}"
        )
        records.append(
            (
                f"{prefix}/{ref['request_id']}",
                run["result"],
                {
                    **ref,
                    "registered_epoch": run.get("registered_epoch")
                    or run.get("started_epoch")
                    or run["result"].get("started_epoch"),
                },
            )
        )
    for live in live_records:
        records.append(
            (f"reviewer/{live['review_id']}/{live['request_id']}", live, live)
        )

    # Reload the executed source from its frozen Git object to name the actual
    # assert, including on failure. Never look for live source in a working tree.
    sources: dict[tuple[str, str, str], dict[int, str]] = {}
    for prefix, result, origin in records:
        if (result.get("candidate"), result.get("tree")) != (candidate, tree):
            continue
        binding = {
            key: origin[key]
            for key in ("finding", "finding_review_id", "dispatch_condition")
            if key in origin
        }
        binding.update(
            candidate=candidate,
            tree=tree,
            registration_origin=prefix.rpartition("/")[0],
            registered_epoch=origin.get("registered_epoch")
            or origin.get("started_epoch"),
        )
        if digest := origin.get("sha256"):
            binding["receipt_sha256"] = digest
        selection = result.get("selection") or {}
        for check in result.get("checks", []):
            obs = check.get("observation") or {}
            ref = f"{prefix}/{check['name']}"
            if node := obs.get("public_test"):
                file = node.partition("::")[0]
                src = result.get("test_sources", {}).get(file, {})
                sha = src.get("file_sha256")
                commit = src.get("source_commit")
                if not repo or not sha or not commit or sha != obs.get("file_sha256"):
                    continue
                key = (commit, file, sha)
                if key not in sources:
                    try:
                        data = _test_blob(repo, commit, file)
                    except ValueError:
                        data = None
                    lines: dict[int, str] = {}
                    if data and hashlib.sha256(data).hexdigest() == sha:
                        try:
                            module = ast.parse(data)
                        except (SyntaxError, ValueError):
                            pass
                        else:
                            for n in ast.walk(module):
                                if isinstance(n, ast.Assert):
                                    # Multiple assert statements at the same source line
                                    # cannot be distinguished by a traceback line number.
                                    lines[n.lineno] = (
                                        "" if n.lineno in lines else ast.unparse(n.test)
                                    )
                    sources[key] = lines
                for phase in obs.get("phase_results", []):
                    case = phase.get("nodeid")
                    if not case:
                        continue
                    executed = phase.get("call")
                    case_ref = f"{prefix}/{pytest_case_ref(check['name'], sha, phase)}"
                    case_evidence = {
                        **binding,
                        "operation": case.split("[", 1)[0],
                        "node": case,
                        "source_sha256": sha,
                        "original_public_source": src.get("source_kind") == "original"
                        and commit == result.get("baseline"),
                        "inputs": phase.get("inputs"),
                        "expected": "passed",
                        "actual": executed,
                    }
                    verified = False
                    if phase.get("setup") == phase.get(
                        "teardown"
                    ) == "passed" and executed in ("passed", "failed"):
                        for assertion in phase.get("assertions", ()):
                            line = assertion["line"]
                            if not sources[key].get(line) or bool(
                                assertion.get("failed")
                            ) != (executed == "failed"):
                                continue
                            verified = True
                            index[f"{case_ref}@L{line}"] = {
                                **case_evidence,
                                "status": executed,
                                "assertions": [
                                    {**assertion, "assertion": sources[key][line]}
                                ],
                            }
                    if not verified:
                        index[case_ref] = {
                            **case_evidence,
                            "status": "unverified",
                            "assertions": [],
                        }
                continue

            decl = next(
                (
                    d
                    for d in selection.get("observations", ())
                    if d["id"] == check["name"]
                ),
                None,
            )
            if not decl:
                continue
            site = [decl["file"], decl["function"], decl["path"], decl["select"]]
            status = "unverified"
            if (
                check.get("kind") == "behavior"
                and type(check.get("passed")) is bool
                and obs.get("observations", 0) > 0
                and obs.get("boundary") in ("return", "raise", "mixed")
                and site
                == [
                    obs.get(k) for k in ("candidate_file", "function", "path", "select")
                ]
                and "actual" in check
                and check.get("expected") == json.loads(decl["expected_json"])
            ):
                status = "passed" if check["passed"] else "failed"
            index[ref] = {
                **binding,
                "operation": site,
                "boundary": obs.get("boundary"),
                "calls_observed": obs.get("observations", 0),
                "candidate_calls": obs.get("candidate_calls", []),
                "status": status,
                "action": decl["action"],
                "fixture_sha256": hashlib.sha256(
                    selection["python"].encode()
                ).hexdigest(),
                "inputs": selection.get("inputs"),
                "expected": check.get("expected"),
                "actual": check.get("actual"),
            }
    return index


def contrast_evidence_error(
    pair: dict[str, str], index: dict[str, dict[str, Any]], finding: str
) -> str | None:
    """Check matched inputs/outcomes; the reviewer explains why the condition selects a relevant branch."""
    condition = pair["condition"]
    sides = [index.get(pair[side], {}) for side in ("control", "contrast")]
    if any(s.get("status") not in ("passed", "failed") for s in sides):
        return "Both sides require a reached public observation or executed assertion on this candidate."
    if any(
        s.get("finding", finding) != finding
        or s.get("dispatch_condition", condition) != condition
        for s in sides
    ):
        return (
            "A cited observation belongs to a different finding or dispatch condition."
        )
    left, right = sides
    if left["status"] != "passed":
        return "The control must have passed on this candidate."
    if left["operation"] != right["operation"]:
        return "Both sides must measure the same public operation and observable."
    if not all(isinstance(s.get("inputs"), dict) for s in sides):
        return "The two executed inputs could not be identified."
    a, b = left["inputs"], right["inputs"]
    if set(a) != set(b) or {k for k in a if json.dumps(a[k]) != json.dumps(b[k])} != {
        condition
    }:
        return "The two inputs must differ only in the named dispatch condition."
    if "fixture_sha256" not in left:
        return "The pytest inputs and assertions do not identify the actual candidate call. Use a public behavior observation for this contrast."
    if left["fixture_sha256"] != right.get("fixture_sha256") or left[
        "action"
    ] != right.get("action"):
        return "Both inputs must be supplied to the same frozen fixture action."
    ordinary = left["candidate_calls"]
    variant = right["candidate_calls"]
    if not ordinary or len(ordinary) != len(variant):
        return "The selected candidate calls could not be matched."
    changed_boundary = False
    for first, second in zip(ordinary, variant, strict=True):
        entered_a, entered_b = first["arguments"], second["arguments"]
        varying = [
            name
            for name in entered_a.keys() & entered_b.keys()
            if json.dumps(entered_a[name]) != json.dumps(entered_b[name])
        ]
        if len(varying) > 1:
            return "More than one measured scalar argument to the candidate changed."
        if varying:
            name = varying[0]
            changed_boundary |= json.dumps(entered_a[name]) == json.dumps(
                a[condition]
            ) and json.dumps(entered_b[name]) == json.dumps(b[condition])
        if first["lines"] and second["lines"] and first["lines"] != second["lines"]:
            changed_boundary = True
    if not changed_boundary:
        return "The selected candidate boundary did not show the changing input or a different executed path."
    return None
