"""Verify declared row ownership and public API obligations against frozen evidence."""

import ast
import hashlib
import re
import symtable
from collections import defaultdict
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from .scratch_files import concrete_parts, read_artifact

_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def lexical_bindings(tree: ast.Module) -> tuple[dict[str, list[int]], set[str]]:
    """Lexical definitions and bindings. A reference alone does not define a name."""
    result: dict[str, list[int]] = defaultdict(list)
    scopes = set()

    def visit(node: ast.AST, scope: str) -> None:
        if isinstance(node, _SCOPES):
            result[scope + node.name].append(node.lineno)
            scopes.add(scope + node.name)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for param in ast.walk(node.args):
                    if isinstance(param, ast.arg):
                        result[scope + node.name + "." + param.arg].append(param.lineno)
            for statement in node.body:
                visit(statement, scope + node.name + ".")
            return
        if isinstance(
            node,
            (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp),
        ):
            return
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for item in node.names:
                result[scope + (item.asname or item.name.split(".")[0])].append(
                    node.lineno
                )
            return
        if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
            result[scope + node.id].append(node.lineno)
        for child in ast.iter_child_nodes(node):
            visit(child, scope)

    visit(tree, "")
    return result, scopes


def _row_text(markdown: str, stages: set[str]) -> dict[str, list[tuple[str, str]]]:
    """An owner table has the stage ID in its heading and the row ID in its first column."""
    rows: dict[str, list[tuple[str, str]]] = {}
    owner = ""
    prose = re.sub(
        r"^[ ]{0,3}(`{3,}|~{3,})[^\n]*\n.*?^[ ]{0,3}\1[ \t]*$",
        "",
        markdown,
        flags=re.MULTILINE | re.DOTALL,
    )
    for line in re.sub(r"<!--.*?-->", "", prose, flags=re.DOTALL).splitlines():
        if re.match(r"^#{1,6}\s", line):
            matches = _labels(line, stages)
            owner = matches[0] if len(matches) == 1 else ""
        elif line.startswith("|"):
            fields = line.split("|", 2)
            if len(fields) == 3:
                rows.setdefault(fields[1].strip(" `"), []).append((owner, fields[2]))
    return rows


def _labels(text: str, labels: set[str]) -> list[str]:
    return [
        s
        for s in sorted(labels)
        if re.search(r"(?<![\w-])" + re.escape(s) + r"(?![\w-])", text)
    ]


def _call_sites(raw: bytes, module: str, name: str) -> tuple[list[int], list[int]]:
    """Direct calls to an unshadowed top-level from-import, including aliased imports."""
    tree = ast.parse(raw)
    top = symtable.symtable(raw.decode("utf-8-sig"), "<public test>", "exec")
    bindings, _ = lexical_bindings(tree)
    names = {}
    for stmt in tree.body:
        if (
            isinstance(stmt, ast.ImportFrom)
            and stmt.level == 0
            and stmt.module == module
        ):
            for alias in stmt.names:
                local = alias.asname or alias.name
                if alias.name == name and bindings.get(local) == [stmt.lineno]:
                    names[local] = alias.lineno
    calls = []

    def visit(node: ast.AST, scope: symtable.SymbolTable) -> None:
        if isinstance(node, _SCOPES):
            child = next(
                (
                    t
                    for t in scope.get_children()
                    if t.get_name() == node.name and t.get_lineno() == node.lineno
                ),
                None,
            )
            if child:
                for statement in node.body:
                    visit(statement, child)
            return
        if isinstance(
            node,
            (ast.Lambda, ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp),
        ):
            return
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in names
        ) and scope.lookup(node.func.id).is_global():
            calls.append(node.lineno)
        for sub in ast.iter_child_nodes(node):
            visit(sub, scope)

    visit(tree, top)
    return sorted(names.values()), sorted(calls)


def _absent_api(
    source: Path, obligation: dict[str, Any], human: str, claims: list[dict[str, Any]]
) -> dict[str, Any]:
    row, path, name, test = (obligation[k] for k in ("row", "source", "name", "test"))
    for filename in (path, test):
        concrete_parts(filename)
    # Convert the frozen source path to its import identity, including src-layout packages.
    relative = PurePosixPath(path).relative_to(obligation.get("import_root", "."))
    parts = list(relative.with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    if (
        relative.suffix != ".py"
        or not parts
        or not all(p.isidentifier() for p in [*parts, name])
    ):
        raise ValueError("expected a Python module path and module-level API name")
    module = ".".join(parts)
    source_bytes = read_artifact(source, path)
    test_bytes = read_artifact(source, test)
    bindings, _ = lexical_bindings(ast.parse(source_bytes))
    imports, calls = _call_sites(test_bytes, module, name)
    # Bind the absent disposition to this exact symbol and call site in the human row.
    citation = rf"`{re.escape(name)}`\s*\(absent,\s*called at\s+`{re.escape(test)}:([1-9][0-9]{{0,8}})`\)"
    cited = [int(m) for m in re.findall(citation, human)]
    signed = [
        c["claim"]
        for c in claims
        if (c["row"], c["path"], c["name"]) == (row, path, name)
    ]
    direct = bindings.get(name, [])
    return {
        "kind": "tested_missing_api",
        "row": row,
        "name": name,
        "source": path,
        "module": module,
        "test": test,
        "test_sha256": hashlib.sha256(test_bytes).hexdigest(),
        "source_sha256": hashlib.sha256(source_bytes).hexdigest(),
        "test_import_lines": imports,
        "test_call_lines": calls,
        "human_cited_calls": cited,
        "signed_dispositions": signed,
        "module_binding_lines": direct,
        "passed": bool(
            imports
            and calls
            and not direct
            and signed == ["absent"]
            and cited
            and set(cited) <= set(calls)
        ),
    }


def review_obligations(
    spec: dict[str, Any],
    *,
    source: Path,
    plan: list[dict[str, Any]],
    ledger_prose: str,
    report: str,
    register: dict[str, dict[str, set[str]]],
    claims: list[dict[str, Any]],
    finding_paths: Mapping[str, set[str]],
) -> list[dict[str, Any]]:
    """The operator selects scoped obligations; the host verifies their actual evidence."""
    if not spec.get("owner_obligations") and not spec.get("api_obligations"):
        return []
    stages = {s["stage_id"]: s for s in plan}
    human = _row_text(ledger_prose, set(stages))
    results = []
    for rule in spec.get("owner_obligations", []):
        row, path, owner, ref = (
            rule[k] for k in ("row", "source", "owner", "plan_path")
        )
        concrete_parts(path)
        concrete_parts(ref)
        quotes = [
            t
            for t in stages.get(owner, {}).get("deliverables", [])
            if re.search(r"(?<![\w/.-])" + re.escape(ref) + r"(?![\w/.-])", t)
        ]
        declared = register.get(row, {}).get("owner", set())
        sources = set(finding_paths.get(row, ())) | {
            c["path"] for c in claims if c["row"] == row
        }
        human_rows = human.get(row, [])
        locations = [h for h, _ in human_rows]
        # The report may refer back to the ledger. If it repeats an assignment, require an
        # unambiguous single owner for the affected row in that clause.
        conflicts = [
            p.strip()
            for p in re.split(r"[;\n]|\.\s+", report)
            if _labels(p, {row}) and set(_labels(p, set(stages))) - {owner}
        ]
        matches = (
            PurePosixPath(path).parts[-len(PurePosixPath(ref).parts) :]
            == PurePosixPath(ref).parts
        )
        record = {
            "kind": "planned_owner",
            "row": row,
            "source": path,
            "owner": owner,
            "plan_path": ref,
            "frozen_deliverable_quotes": quotes,
            "registered_owners": sorted(declared),
            "row_sources": sorted(sources),
            "human_owners": locations,
            "report_conflicts": conflicts,
            "passed": bool(
                matches
                and quotes
                and sources == {path}
                and declared == {owner}
                and locations == [owner]
                and not conflicts
            ),
        }
        results.append(record)
    for rule in spec.get("api_obligations", []):
        rows = human.get(rule["row"], [])
        record = _absent_api(source, rule, rows[0][1] if len(rows) == 1 else "", claims)
        row = rule["row"]
        locations = (
            re.findall(r"`([^`]+\.py)`", rows[0][1].split("|", 1)[0])
            if len(rows) == 1
            else []
        )
        parts = PurePosixPath(rule["source"]).parts
        source_location = any(
            tuple(parts[-len(PurePosixPath(p).parts) :]) == PurePosixPath(p).parts
            for p in locations
        )
        record["human_source_matches"] = source_location
        record["finding_sources"] = sorted(finding_paths.get(row, ()))
        status = register.get(row, {}).get("disposition", set())
        record["row_dispositions"] = sorted(status)
        allowed = rule.get("allowed_finding_dispositions", ["confirmed"])
        if (
            not isinstance(allowed, list)
            or not allowed
            or not all(value in ("confirmed", "investigate") for value in allowed)
        ):
            raise ValueError(
                "a missing API requires confirmed or investigative scan evidence"
            )
        record["passed"] = (
            record["passed"]
            and source_location
            and bool(status.intersection(allowed))
            and rule["source"] in record["finding_sources"]
        )
        results.append(record)
    return results
