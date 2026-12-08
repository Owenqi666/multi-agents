"""Compare a scratch ledger's explicit claims with the evidence bound to its card."""

from __future__ import annotations

import argparse
import ast
import hashlib
import posixpath
import re
from collections import Counter, defaultdict
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote

from multi_agent.adapters.runtime_decode import strict_json_loads
from multi_agent.store.project_store import ProjectStore

from .planning_context import _tree_digest
from .scratch_execution import read_scratch_delivery
from .scratch_files import concrete_parts, read_artifact
from .scratch_obligations import lexical_bindings, review_obligations

_BLOCK = re.compile(
    r"^```scratch-review[ \t]*\r?\n(.*?)^```[ \t]*\r?$", re.MULTILINE | re.DOTALL
)
_CLASSES = {"confirmed", "present", "investigate"}


def _relative_links(report: bytes, name: str) -> set[str]:
    """Inline local Markdown links in prose, relative to the delivered report."""
    prose = re.sub(
        r"^[ ]{0,3}(`{3,}|~{3,})[^\n]*\n.*?^[ ]{0,3}\1[ \t]*$",
        "",
        report.decode(),
        flags=re.MULTILINE | re.DOTALL,
    )
    prose = re.sub(r"<!--.*?-->|(`+)[^`]*?\1", "", prose, flags=re.DOTALL)
    parent = PurePosixPath(name).parent
    targets = set()
    for plain, escaped in re.findall(
        r"(?<![!\\])\[[^\]\n]*\]\((?:<([^>\n]+)>|([^()\s]+))\)", prose
    ):
        target = unquote((plain or escaped).partition("#")[0])
        targets.add(posixpath.normpath(str(parent / target)))
    return targets


def _strings(value: Any, label: str) -> tuple[str, str, str, str]:
    if (
        not isinstance(value, list)
        or len(value) != 4
        or not all(isinstance(item, str) and item.strip() for item in value)
    ):
        raise ValueError(f"{label} requires four non-empty strings")
    return value[0], value[1], value[2], value[3]


def _groups(
    groups: list[Any],
    findings: list[dict[str, Any]],
    owners: set[str],
    errors: list[str],
) -> tuple[dict[str, Any], dict[str, dict[str, set[str]]]]:
    mapped: dict[str, Any] = {}
    rows: dict[str, dict[str, set[str]]] = {}
    for value in groups:
        row, owner, disposition, selectors = _strings(value, "group")
        bucket = rows.setdefault(row, {"owner": set(), "disposition": set()})
        bucket["owner"].add(owner)
        bucket["disposition"].add(disposition)
        if owner not in owners or disposition not in _CLASSES:
            errors.append(f"{row}: unrecognized owner or disposition")
        if selectors == "-":
            continue
        for part in selectors.split(","):
            match = re.fullmatch(
                r"([1-9][0-9]{0,8})(?:-([1-9][0-9]{0,8}))?", part.strip()
            )
            if not match:
                raise ValueError(f"{row}: invalid finding selector {part!r}")
            start, end = int(match[1]), int(match[2] or match[1])
            if not 1 <= start <= end <= len(findings):
                raise ValueError(f"{row}: selector outside the frozen findings array")
            for index in range(start - 1, end):
                finding = findings[index]
                key = finding["id"]
                if key in mapped:
                    errors.append(f"{key}: multiple primary dispositions")
                    continue
                mapped[key] = {
                    "row": row,
                    "owner": owner,
                    "disposition": disposition,
                    "kind": finding.get("kind"),
                    "confidence": finding.get("confidence"),
                    "manual_review": finding.get("manual_review"),
                }
    return mapped, rows


def _claims(
    source: Path, claims: list[Any], rows: set[str], errors: list[str]
) -> list[dict[str, Any]]:
    cache: dict[str, tuple[str, dict[str, list[int]], set[str]]] = {}
    result = []
    seen = set()
    for value in claims:
        row, path, name, status = _strings(value, "claim")
        concrete_parts(path)
        if not all(part.isidentifier() for part in name.split(".")):
            raise ValueError(f"expected a lexically qualified Python name: {name}")
        if status not in {"absent", "present", "investigate"}:
            raise ValueError("invalid source claim status")
        if row not in rows:
            errors.append(f"{row}: source claim refers to an unassigned row")
        key = (row, path, name)
        if key in seen:
            errors.append(f"{row}: duplicate source claim {path} {name}")
        seen.add(key)
        if path not in cache:
            raw = read_artifact(source, path)
            cache[path] = (
                hashlib.sha256(raw).hexdigest(),
                *lexical_bindings(ast.parse(raw, filename=path)),
            )
        digest, bindings, scopes = cache[path]
        lines = bindings.get(name, [])
        outer, _, _ = name.rpartition(".")
        known_scope = not outer or outer in scopes
        if status != "investigate":
            if not known_scope:
                errors.append(
                    f"{row}: enclosing scope {outer} has no lexical binding in {path}"
                )
            elif bool(lines) != (status == "present"):
                errors.append(
                    f"{row}: {status} claim contradicts direct bindings for {name} in {path}"
                )
        result.append(
            {
                "row": row,
                "path": path,
                "source_sha256": digest,
                "name": name,
                "claim": status,
                "binding_lines": lines,
                "enclosing_scope_found": known_scope,
            }
        )
    return result


def review_files(
    *,
    root: Path,
    source: Path,
    spec: dict[str, Any],
    owners: set[str],
    findings: list[dict[str, Any]],
    dependencies: dict[str, str],
    plan_stages: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return deterministic evidence; legacy extraction must name the exact old bytes."""
    errors: list[str] = []
    ledger = read_artifact(root, spec["ledger"])
    report = read_artifact(root, spec["report"])
    digests = {
        key: hashlib.sha256(raw).hexdigest()
        for key, raw in (("ledger_sha256", ledger), ("report_sha256", report))
    }
    blocks = _BLOCK.findall(ledger.decode())
    legacy = spec.get("legacy", {})
    data = None
    index_source = "missing"
    if len(blocks) == 1:
        data = strict_json_loads(blocks[0])
        index_source = "delivered"
    elif not blocks and legacy and all(legacy.get(k) == v for k, v in digests.items()):
        data = legacy["index"]
        index_source = "operator_extraction_of_hash_bound_legacy_documents"
    else:
        errors.append("ledger requires one unambiguous evidence index")
    ids = [f["id"] for f in findings]
    if (
        not ids
        or not all(isinstance(i, str) and i for i in ids)
        or len(set(ids)) != len(ids)
    ):
        raise ValueError("frozen findings require distinct non-empty IDs")
    mapping: dict[str, Any] = {}
    rows: dict[str, dict[str, set[str]]] = {}
    claims = []
    if data is not None:
        if (
            not isinstance(data, dict)
            or set(data) != {"groups", "claims"}
            or not all(isinstance(data[name], list) for name in ("groups", "claims"))
        ):
            raise ValueError("invalid ledger evidence index")
        mapping, rows = _groups(data["groups"], findings, owners, errors)
        claims = _claims(source, data["claims"], set(rows), errors)
        if not claims:
            errors.append("no qualified source claims supplied for review")
    missing = [name for name in ids if name not in mapping]
    if missing:
        errors.append(f"{len(missing)} frozen findings have no primary disposition")
    required = spec.get("required_claims", [])
    if not isinstance(required, list) or not all(
        isinstance(pair, list)
        and len(pair) == 2
        and all(isinstance(s, str) and s for s in pair)
        for pair in required
    ):
        raise ValueError(
            "required_claims must contain [source-relative path, qualified name] pairs"
        )
    stated = {(claim["path"], claim["name"]) for claim in claims}
    missing_claims = sorted({(path, name) for path, name in required} - stated)
    if missing_claims:
        errors.append(
            f"{len(missing_claims)} required source subjects lack an explicit disposition"
        )
    targets = _relative_links(report, spec["report"])
    links = []
    for path, expected in sorted(dependencies.items()):
        actual = None
        if path in targets:
            try:
                actual = hashlib.sha256(read_artifact(root, path)).hexdigest()
            except (OSError, ValueError):
                pass
        if actual != expected:
            errors.append(f"report lacks a working link to sealed dependency {path}")
        links.append(
            {
                "path": path,
                "linked": path in targets,
                "sha256": actual,
                "expected_sha256": expected,
            }
        )
    counts = {
        k: dict(Counter(v[k] for v in mapping.values()))
        for k in ("owner", "disposition", "row")
    }
    by_kind: dict[str, Counter[str]] = defaultdict(Counter)
    for item in mapping.values():
        by_kind[item["kind"]][item["confidence"] or "unreported"] += 1
    finding_paths: dict[str, set[str]] = defaultdict(set)
    for f in findings:
        if f["id"] in mapping and isinstance(f.get("path"), str):
            finding_paths[mapping[f["id"]]["row"]].add(f["path"])
    obligations = review_obligations(
        spec,
        source=source,
        plan=plan_stages or [],
        ledger_prose=_BLOCK.sub("", ledger.decode()),
        report=report.decode(),
        register=rows,
        claims=claims,
        finding_paths=finding_paths,
    )
    for obligation in obligations:
        if not obligation["passed"]:
            errors.append(
                f"{obligation['row']}: unsatisfied {obligation['kind']} obligation for "
                f"{obligation.get('name', obligation.get('owner'))}"
            )
    return {
        **digests,
        "index_source": index_source,
        "errors": errors,
        "checks_passed": not errors,
        "frozen_findings": len(ids),
        "mapped_findings": len(mapping),
        "missing_ids": missing,
        "counts_by_finding": counts,
        "counts_by_row": {
            key: dict(
                Counter(
                    next(iter(row[key])) if len(row[key]) == 1 else "mixed"
                    for row in rows.values()
                )
            )
            for key in ("owner", "disposition")
        },
        "confidence_by_kind": dict(by_kind),
        "finding_map": mapping,
        "source_claims": claims,
        "required_claims_missing": missing_claims,
        "obligations": obligations,
        "dependency_links": links,
        "scope": "Checks listed declarations and bindings in frozen Python syntax, primary mapping, "
        "frozen confidence and linked dependency bytes. Free-text claims, historical intent, inherited "
        "or dynamic behavior, and completeness of source claims require independent review.",
    }


def run_cli(args: argparse.Namespace, store: ProjectStore) -> dict[str, Any]:
    """Use the delivery, source, owners and finding IDs from the actual frozen projection."""
    stage = store.load_stage(args.stage_run_id)
    identifier = store.leaf_runs(stage.stage_run_id).get(args.card_id)
    if not identifier:
        raise ValueError("unknown stage leaf")
    delivery = read_scratch_delivery(store, identifier)
    projection = store.load_planning(identifier).projection
    if not delivery or not delivery["verified"] or projection is None:
        raise ValueError("delivery review requires a sealed scratch leaf")
    ctx = delivery["implementation_context"]
    context = Path(ctx["path"])
    if _tree_digest(context, portable=True) != ctx["content_sha256"]:
        raise ValueError("frozen implementation evidence changed")
    dependencies = {}
    for dep in projection.scratch_dependencies or ():
        upstream = read_scratch_delivery(store, dep.planning_run_id)
        if (
            not upstream
            or not upstream["verified"]
            or upstream["artifacts_hash"] != dep.artifacts_hash
        ):
            raise ValueError("dependency differs from the reviewed projection")
        for file in upstream["artifacts"]:
            dependencies[f"scratch-inputs/{dep.card_id}/{file['path']}"] = file[
                "sha256"
            ]
    spec_bytes = args.spec.read_bytes()
    spec = strict_json_loads(spec_bytes.decode())
    if (
        not isinstance(spec, dict)
        or not all(
            isinstance(spec.get(key), str) for key in ("findings", "ledger", "report")
        )
        or not isinstance(spec.get("legacy", {}), dict)
    ):
        raise ValueError(
            "a review specification requires ledger, report and findings paths"
        )
    if spec["findings"] not in dependencies:
        raise ValueError(
            "review must use a finding catalog from a projected dependency"
        )
    scan = read_artifact(context, spec["findings"])
    if hashlib.sha256(scan).hexdigest() != dependencies[spec["findings"]]:
        raise ValueError("finding catalog does not match the delivered dependency")
    if args.revision_directory:
        from .scratch_revision import inspect_delivery_revision

        delivery = inspect_delivery_revision(
            store, stage.stage_run_id, args.card_id, args.revision_directory
        )
        if not delivery["verified"]:
            raise ValueError("delivery revision is not sealed")
    outputs = {entry["path"] for entry in delivery["artifacts"]}
    if (
        spec["ledger"] == spec["report"]
        or not {spec["ledger"], spec["report"]} <= outputs
    ):
        raise ValueError("select a ledger and report in the approved delivery")
    stages = store.show_plan(stage.plan_id)["document"]["stages"]
    owners = {s["stage_id"] for s in stages}
    review = review_files(
        root=Path(delivery["root"]),
        source=context / "source/baseline",
        spec=spec,
        owners=owners,
        findings=strict_json_loads(scan.decode())["findings"],
        dependencies=dependencies,
        plan_stages=stages,
    )
    return {
        "stage_run_id": stage.stage_run_id,
        "card_id": args.card_id,
        "baseline": stage.execution_baseline,
        "delivery_manifest": delivery["manifest"],
        "spec_sha256": hashlib.sha256(spec_bytes).hexdigest(),
        "finding_catalog_sha256": dependencies[spec["findings"]],
        **review,
    }
