"""Classify public test data using observed reads and the selected Python imports."""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .owner_pytest_inputs import python_inputs

if TYPE_CHECKING:
    from multi_agent.core.workspaces import WorkspaceFile


DATA_SUFFIXES = {".json", ".jsonl", ".txt", ".csv", ".tsv", ".yaml", ".yml", ".snap"}


def observed_paths(files: tuple[WorkspaceFile, ...]) -> set[str]:
    """A replacement may refer to data in any earlier test directory."""
    test_dirs = {"test", "tests"}
    return {
        f.path
        for f in files
        if not f.path.endswith(".py")
        and (path := Path(f.path)).suffix.lower() in DATA_SUFFIXES
        and not test_dirs.isdisjoint(path.parts[:-1])
    }


def data_watch(
    files: tuple[WorkspaceFile, ...],
    tests: dict[str, bytes],
    selection: dict[str, Any],
    measured: set[str],
) -> tuple[dict[str, list[str]], bool]:
    """Follow the selected functions through re-exports without running project code."""
    modules = {
        f.path: f.content
        for f in files
        if f.path.endswith(".py") and f.path not in tests
    }
    packages = {p for p in modules if p.rpartition("/")[2] == "__init__.py"}
    entry = python_inputs(
        tests,
        packages=packages,
        consumed_exports=frozenset(),
        selected=tuple(selection.get("pytest", ())),
    )
    application: dict[str, set[str]] = {}
    pending = entry.automatic
    while pending:
        forwarded = {}
        for path, name in pending:
            if path in modules and name not in application.setdefault(path, set()):
                application[path].add(name)
                forwarded[path] = modules[path]
        if not forwarded:
            break
        pending = python_inputs(
            forwarded, packages=packages, consumed_exports=pending
        ).automatic
    for path in modules.keys() & (entry.implementations | entry.called | measured):
        application.setdefault(path, {"*"})
    # Reading both the computed value and another export of the same module
    # can supply a cached expected value. A second test file read is not proof.
    roots = modules.keys() & entry.dependencies
    first: dict[str, str] = {}
    coupled = any(
        first.setdefault(path, name) != name
        for path, name in entry.automatic
        if path in roots
    )
    configs = {
        str(parent / "conftest.py") for test in tests for parent in Path(test).parents
    }
    for file in modules.keys() & configs:
        if python_inputs({file: modules[file]}, packages=packages).dependencies & roots:
            application[file] = {"*"}
    return {
        p: sorted({name.partition(".")[0] for name in names})
        for p, names in sorted(application.items())
    }, coupled


def decode_data_reads(packet: Any, paths: set[str]) -> dict[str, list[str]]:
    """Only expose tracked project paths that contributed to a public test."""
    if not isinstance(packet, list) or any(
        not isinstance(k, str) or not re.fullmatch(r"(?:41|54)[a-f0-9]{64}", k)
        for k in packet
    ):
        raise ValueError("Invalid public input observation")
    if not packet:
        return {"test": [], "application": []}
    keys = set(packet)
    names = {f: hashlib.sha256(os.fsencode(f)).hexdigest() for f in paths}
    return {
        role: sorted(f for f, key in names.items() if prefix + key in keys)
        for role, prefix in (("test", b"T".hex()), ("application", b"A".hex()))
    }


def control_settings(
    changed: list[str],
    delivery: dict[str, Any],
    control: dict[str, Any],
    *extra: dict[str, Any],
) -> tuple[list[str], bool]:
    """Return the settings to keep and whether the roles could overlap."""
    inputs = set(changed)
    app: set[str] = set()
    test: set[str] = set()
    coupled = False
    for run in (delivery, control, *extra):
        reads = run.get("data_reads")
        if run.get("data_reads_incomplete") or not isinstance(reads, dict):
            return sorted(inputs), True
        for role, target in (("application", app), ("test", test)):
            observed = reads.get(role)
            if not isinstance(observed, list) or any(
                not isinstance(item, str) for item in observed
            ):
                return sorted(inputs), True
            target.update(inputs.intersection(observed))
        coupled |= bool(run.get("multiple_application_exports"))
    overlap = bool(
        app and (app & test or coupled or (not test and not control.get("fixed_call")))
    )
    return sorted(app), overlap
