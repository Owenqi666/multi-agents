"""Run a whole-task owner's public selection on a frozen Git tree with the host observer."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from multi_agent.adapters.public_test_bridge import run_public_test
from multi_agent.core.integration import IntegrationCandidate
from multi_agent.core.planning import planning_json
from multi_agent.core.public_selection import validate
from multi_agent.core.workspaces import WorkspaceFile

from .behavior_evidence import MAX_BEHAVIOR_BYTES
from .owner_data_inputs import (
    DATA_SUFFIXES,
    data_watch,
    decode_data_reads,
    observed_paths,
)
from .owner_pytest_inputs import (
    PythonInputs,
    changed_definitions,
    independent_calls,
    isolated_reference,
    python_inputs,
    same_python_code,
    simple_calculations,
)
from .snapshot import _git
from .workspaces import _baseline_files, _limits, _materialize

if TYPE_CHECKING:
    from .owner_selected_review import ControlSource

RUNTIME_INPUTS_VERSION = 3


def runtime_reference_paths(runtime: dict[str, Any]) -> list[str]:
    """Return the extra reference directories covered by the public observer."""
    return [
        p
        for p in runtime["runtime_read_paths"]
        if Path(p) != Path(runtime["python"]).parent.parent
        and Path(p).name not in {"site-packages", "dist-packages"}
    ]


def selected_runtime(
    commands: Sequence[Sequence[str]],
    runtime_read_paths: Sequence[str],
    forbidden_runtime_paths: Sequence[str] = (),
    *,
    pytest_options: Sequence[str] = (),
    tool_directories: Sequence[str] = (),
) -> dict[str, Any] | None:
    """Derive the interpreter from the registered suite, never from the request."""
    path = os.pathsep.join([*tool_directories, "/usr/bin", "/bin"])
    for argv in commands:
        if not argv:
            continue
        name = Path(argv[0]).name
        if not re.fullmatch(r"python(?:3(?:\.\d+)?)?|pytest(?:-\d+(?:\.\d+)*)?", name):
            continue
        found = shutil.which(argv[0], path=path)
        if not found:
            continue
        executable = Path(found)
        if name.startswith("pytest"):
            with executable.open("rb") as stream:
                line = stream.readline(4096).decode(errors="replace").rstrip()
            interpreter = Path(line.removeprefix("#!"))
            if (
                not line.startswith("#!")
                or not interpreter.is_absolute()
                or not re.fullmatch(r"python(?:3(?:\.\d+)?)?", interpreter.name)
            ):
                continue
            executable = interpreter
        # The Python prefix provides its stdlib. A registered venv's site-packages
        # also belongs to that explicit interpreter, including with isolated -S.
        libraries = [str(Path(p).expanduser().resolve()) for p in runtime_read_paths]
        if (executable.parent.parent / "pyvenv.cfg").is_file():
            libraries.extend(
                str(p.resolve())
                for p in executable.parent.parent.glob("lib/python*/site-packages")
            )
        if len(pytest_options) % 2 or any(
            not (
                (flag == "-o" and value == "addopts=")
                or (flag == "-p" and re.fullmatch(r"[A-Za-z_]\w*(?:\.\w+)*", value))
            )
            for flag, value in zip(
                pytest_options[::2], pytest_options[1::2], strict=True
            )
        ):
            raise ValueError("invalid host-selected pytest options")
        return {
            "python": str(executable.resolve(strict=True)),
            "runtime_read_paths": list(dict.fromkeys(libraries)),
            "forbidden_runtime_paths": list(forbidden_runtime_paths),
            "pytest_options": list(pytest_options),
        }
    return None


def _design(selection: dict[str, Any]) -> dict[str, Any]:
    if set(selection) == {"pytest"} and isinstance(selection["pytest"], list):
        observations = []
        for index, node in enumerate(selection["pytest"], 1):
            if not isinstance(node, str):
                raise TypeError(
                    "pytest selections must be repository-relative node names"
                )
            file, _, function = node.partition("::")
            observations.append(
                {
                    "id": f"test-{index}",
                    "action": "",
                    "file": file,
                    "function": function,
                    "path": [],
                    "select": "pytest",
                    "expected_json": '"passed"',
                }
            )
        design = {"python": "", "observations": observations}
    else:
        design = selection
    if set(design) != {"python", "observations"} or not design["observations"]:
        raise ValueError(
            "select public pytest nodes or nonempty public behavior observations"
        )
    return validate({**design, "coverage": []})


def _test_blob(repo: Path, sha: str, file: str) -> bytes | None:
    entry = _git(repo, "--literal-pathspecs", "ls-tree", "-z", sha, "--", file)
    if not entry:
        return None
    mode, kind, oid = entry.partition(b"\t")[0].split()
    if kind != b"blob" or mode not in (b"100644", b"100755"):
        raise ValueError("a public test must be a regular committed file")
    return _git(repo, "cat-file", "blob", oid.decode())


def _test_roots(tests: set[str]) -> set[Path]:
    return {
        p for test in tests for p in Path(test).parents if p.name in ("test", "tests")
    }


def _measured_files(selection: dict[str, Any]) -> set[str]:
    return {
        row["file"]
        for row in selection.get("observations", ())
        if row["select"] != "pytest"
    }


def _fixture_inputs(
    files: tuple[WorkspaceFile, ...],
    modules: dict[str, bytes],
    selection: dict[str, Any],
) -> tuple[PythonInputs, frozenset[str]]:
    """Use the same package layout for direct test and fixture imports."""
    measured = _measured_files(selection)
    packages = {f.path for f in files if f.path.rpartition("/")[2] == "__init__.py"}
    tests = python_inputs(modules, packages=packages if measured else None)
    if not measured and not tests.implementations:
        return tests, frozenset()
    configs = {str(p / "conftest.py") for test in modules for p in Path(test).parents}
    imports = python_inputs(
        {f.path: f.content for f in files if f.path in configs},
        packages=packages,
    )
    # Do not restore arbitrary application modules imported by a fixture.
    helpers = {p for p in imports.dependencies & measured if _test_roots({p})}
    fixtures = measured & (configs | helpers | imports.references)
    return tests.with_fixtures(imports), frozenset(fixtures)


def _test_context(
    files: tuple[WorkspaceFile, ...],
    tests: set[str],
    selection: dict[str, Any],
    *,
    helpers: PythonInputs | None = None,
    fixtures: frozenset[str] = frozenset(),
    automatic: bool = False,
    context_tests: frozenset[str] = frozenset(),
) -> dict[str, WorkspaceFile]:
    """Control public test inputs, leaving explicitly measured code in the delivery."""
    parents = {parent for test in tests for parent in Path(test).parents}
    # A replacement may move to a different test directory or the project
    # root. Keep both sets of input paths, including added and removed files.
    roots = _test_roots(tests | context_tests)
    measured = _measured_files(selection) - fixtures
    shared = helpers.shared_files() if automatic and helpers else set()
    context = {}
    for entry in files:
        if entry.path in tests:
            continue
        path = Path(entry.path)
        if entry.path in shared:
            context[entry.path] = entry
            continue
        if helpers and path.suffix.lower() == ".py" and path.name != "conftest.py":
            if entry.path in helpers.implementations:
                continue
            if entry.path in measured and entry.path not in helpers.dependencies:
                continue
            if (
                entry.path in helpers.references
                or entry.path in fixtures
                or any(parent in roots for parent in path.parents)
            ):
                context[entry.path] = entry
            continue
        if entry.path in measured:
            continue
        if (path.name == "conftest.py" and path.parent in parents) or (
            path.suffix.lower() in DATA_SUFFIXES
            and any(parent in roots for parent in path.parents)
        ):
            context[entry.path] = entry
    return context


def _shared_modules(
    context: dict[str, WorkspaceFile], helpers: PythonInputs, selection: dict[str, Any]
) -> set[str]:
    """Restoring a direct import or measurement can also replace the implementation."""
    return context.keys() & (helpers.called | _measured_files(selection))


def _shared_imports(
    files: tuple[WorkspaceFile, ...],
    modules: dict[str, bytes],
    direct: frozenset[str],
    context: dict[str, WorkspaceFile],
    frozen: dict[str, WorkspaceFile],
    nodes: tuple[str, ...],
    reference_changes: set[str] | None,
    keep: dict[str, set[str]],
    data_inputs: set[str],
    *,
    plain_runtime: bool,
    live_control: bool,
) -> set[str]:
    """Find implementations restored along with a changed reference."""
    edits = {
        path
        for path in context.keys() | frozen.keys()
        if (
            path not in context
            or path not in frozen
            or context[path].oid != frozen[path].oid
            or context[path].mode != frozen[path].mode
        )
    }
    changed = {p for p in edits if p.endswith(".py")}
    data_inputs.update(edits - changed)
    # A data file can remain the only altered answer, even after all
    # Python helpers have been moved back to their registered versions.
    if reference_changes is not None:
        reference_changes.update(data_inputs)
    if not changed:
        return set()
    # A helper can move between a module and a package in either direction.
    packages = {f.path for f in files if f.path.rpartition("/")[2] == "__init__.py"}
    packages.update(p for p in frozen if p.rpartition("/")[2] == "__init__.py")

    def uses(
        sources: dict[str, bytes],
        providers: dict[str, WorkspaceFile],
        exports: frozenset[tuple[str, str]] = frozenset(),
    ) -> dict[str, set[str]]:
        pending = python_inputs(
            sources, packages=packages, consumed_exports=exports, selected=nodes
        ).automatic
        # Follow reachable imports. A module can re-export several different
        # names, and an import cycle must not reopen the same binding.
        seen: set[tuple[str, str]] = set()
        names: dict[str, set[str]] = {}
        while pending:
            if ("*", "*") in pending:
                return {path: {"*"} for path in changed}
            forwarded = {}
            for path, name in pending:
                if path in changed:
                    names.setdefault(path, set()).add(name.partition(".")[0])
                if path in providers:
                    data = providers[path].content
                    # Ordinary leaf modules have no more imports to follow.
                    # Conftests also bind local fixtures. An encoding declaration
                    # can change how the parser sees the source bytes.
                    if (
                        b"import" in data
                        or b"coding" in data
                        or Path(path).name == "conftest.py"
                    ):
                        forwarded[path] = data
            if not forwarded:
                break
            seen.update(pending)
            pending = (
                python_inputs(
                    forwarded,
                    packages=packages,
                    consumed_exports=frozenset(b for b in pending if b[0] in forwarded),
                ).automatic
                - seen
            )
        return names

    # The delivered application stays in place. Its helpers may not.
    app_files = {
        f.path: f
        for f in files
        if f.path not in modules
        and f.path not in context
        and f.path not in frozen
        and f.path.endswith(".py")
    }
    # A public function can be re-exported directly. A scan of the application
    # alone would see the import but never see its use in the selected test.
    entries = python_inputs(
        modules, packages=packages, consumed_exports=frozenset(), selected=nodes
    ).automatic
    exports = frozenset(pair for pair in entries if pair[0] in app_files)
    roots = (direct & app_files.keys()) | {path for path, _ in exports}
    app = uses(
        {p: app_files[p].content for p in roots},
        app_files | context,
        exports,
    )
    configs = set()
    if data_inputs:
        configs = {
            p
            for p in context.keys() | frozen.keys()
            if p.rpartition("/")[2] == "conftest.py"
        }
        # Setup that imports the application can activate a different code
        # path at the same time as the expected answer changes.
        for path in changed & configs:
            for version in (context, frozen):
                if (
                    path in version
                    and python_inputs(
                        {path: version[path].content}, packages=packages
                    ).dependencies
                    & app_files.keys()
                ):
                    app[path] = {"*"}
    if not app and reference_changes is None:
        return set()
    reference = uses(
        modules
        | {
            p: f.content
            for p, f in frozen.items()
            if p in direct or Path(p).name == "conftest.py"
        },
        frozen,
    )
    if not reference and not data_inputs:
        return set()
    affected = {
        path: changed_definitions(context[path].content, frozen[path].content)
        if path in context and path in frozen
        else None
        for path in app.keys() | reference.keys()
    }

    def changed_uses(used: dict[str, set[str]]) -> set[str]:
        return {
            path
            for path, names in used.items()
            if "*" in names or (changes := affected[path]) is None or changes & names
        }

    # Restoring two different modules can also undo both changes.
    affected_app = changed_uses(app)
    affected_reference = changed_uses(reference)
    if reference_changes is not None:
        reference_changes.update(affected_reference)
    shared = affected_app if data_inputs else affected_app & reference.keys()
    # A static replacement check cannot assume a future control will pass.
    if (
        plain_runtime
        and nodes
        and len(modules) == 1
        and len(shared) == len(affected_app) == 1
        and (live_control or not affected_reference)
        and context.keys() == frozen.keys()
    ):
        path = next(iter(shared))
        answers = reference.get(path, set())
        measured = app[path] - answers
        if (changes := affected[path]) is not None:
            measured &= changes

        def identity(entry: WorkspaceFile) -> tuple[str, str]:
            return entry.mode, PythonInputs.return_identity(
                entry.content, entry.oid, measured, answers, independent=True
            )

        # For a data reference, keep a standalone arithmetic implementation
        # in the control. Do not infer independence for setup or I/O.
        def separate() -> bool:
            if not data_inputs:
                return independent_calls(files, modules, frozen)
            return (
                not configs
                and path not in reference
                and simple_calculations(context[path].content)
                and simple_calculations(frozen[path].content)
            )

        if (
            measured
            and identity(context[path]) == identity(frozen[path])
            and separate()
        ):
            keep[path] = measured
    # An application's module-level code may replace an otherwise unchanged
    # imported answer. Restoring a shared helper can still undo both roles.
    return affected_app if affected_reference else shared


def _context_digest(
    context: dict[str, WorkspaceFile], helpers: PythonInputs | None = None
) -> str:
    material = {
        path: [
            entry.mode,
            helpers.input_identity(path, entry.content, entry.oid)
            if helpers and helpers.automatic
            else entry.oid,
        ]
        for path, entry in context.items()
    }
    return hashlib.sha256(planning_json(material).encode()).hexdigest()


def _registered_modules(repo: Path, row: dict[str, Any]) -> dict[str, bytes]:
    modules = {}
    for file, source in row["test_sources"].items():
        raw = _test_blob(repo, source["source_commit"], file)
        if raw is None or hashlib.sha256(raw).hexdigest() != source["file_sha256"]:
            raise ValueError("registered pytest source changed")
        modules[file] = raw
    return modules


def registration_contexts(
    repo: Path, row: dict[str, Any]
) -> tuple[dict[str, Any], ...]:
    """Return the current obligation followed by all earlier review identities."""
    tests = set(row["test_sources"])
    version = row.get("test_context_version")
    if version is not None and (type(version) is not int or version not in (2, 3, 4)):
        raise ValueError("unknown public test context version")
    selection = row["selection"]
    mixed = bool(_measured_files(selection))
    if version == 3 and not mixed:
        raise ValueError("mixed public test context has no direct measurement")
    if (
        version == 2
        and not mixed
        and row.get("test_context_sha256") == _context_digest({})
    ):
        return (row,)
    modules = _registered_modules(repo, row)
    helpers = python_inputs(modules)
    scoped = bool(_test_roots(tests) or helpers.references)
    if (
        "test_context_sha256" in row
        and not mixed
        and not helpers.called
        and ((not scoped and version is None) or version == 2)
    ):
        return (row,)
    files = _baseline_files(repo, row["candidate"])
    history = []
    # An old registration can have reviews by several versions. Replay each
    # scope over its original Git files so even an intermediate key resolves.
    if version is None:
        data = _test_context(files, tests, selection)
        history.append({**row, "test_context_sha256": _context_digest(data)})
    if version == 2 or (version is None and scoped):
        modules_only = _test_context(files, tests, selection, helpers=helpers)
        history.append(
            {
                **row,
                "test_context_version": 2,
                "test_context_sha256": _context_digest(modules_only),
            }
        )
    helpers, fixtures = _fixture_inputs(files, modules, selection)
    current = _test_context(
        files, tests, selection, helpers=helpers, fixtures=fixtures, automatic=True
    )
    if mixed and version != 4:
        previous = (
            _test_context(files, tests, selection, helpers=helpers, fixtures=fixtures)
            if helpers.automatic
            else current
        )
        history.append(
            {
                **row,
                "test_context_version": 3,
                "test_context_sha256": _context_digest(previous),
            }
        )
    if _shared_modules(current, helpers, selection):
        history.append(
            {
                **row,
                "test_context_version": 4,
                "test_context_sha256": _context_digest(current, helpers),
            }
        )
    elif version == 4:
        raise ValueError("shared public test context lacks its input")
    if (
        "test_context_sha256" in row
        and row["test_context_sha256"] != history[0]["test_context_sha256"]
    ):
        raise ValueError("registered pytest input digest changed")
    return tuple(reversed(history))


def _prepare_inputs(
    files: tuple[WorkspaceFile, ...],
    selection: dict[str, Any],
    modules: dict[str, bytes],
    *,
    original: tuple[WorkspaceFile, ...] | None,
    context_tests: frozenset[str] = frozenset(),
    delivered_settings: tuple[str, ...] = (),
    reference_changes: set[str] | None = None,
    plain_runtime: bool = False,
    live_control: bool = False,
) -> tuple[tuple[WorkspaceFile, ...], dict[str, Any], list[str]]:
    """Bind the active scope and identify any implementation displaced by a control."""
    tests = set(modules)
    # Apply one role assignment to both sides of a control. A newly
    # imported helper may originally have been measured code.
    helpers, fixtures = _fixture_inputs(
        files if original is None else original, modules, selection
    )

    def inputs(source: tuple[WorkspaceFile, ...]) -> dict[str, WorkspaceFile]:
        return _test_context(
            source,
            tests,
            selection,
            helpers=helpers,
            fixtures=fixtures,
            automatic=True,
            context_tests=context_tests,
        )

    context = inputs(files)
    displaced = []
    evidence = {}
    data_inputs: set[str] = set()
    if original is not None:
        frozen = inputs(original)
        if any(f.mode == "120000" for f in (*context.values(), *frozen.values())):
            raise ValueError("Cannot safely restore linked pytest inputs")
        for shared in helpers.shared_files() & context.keys() & frozen.keys():
            if _context_digest({shared: context[shared]}, helpers) == _context_digest(
                {shared: frozen[shared]}, helpers
            ):
                frozen[shared] = context[shared]
        # Passing on two different pairs is insufficient if the control
        # silently undid the implementation change too.
        shared_inputs = _shared_modules(context, helpers, selection)
        shared_inputs.update(_shared_modules(frozen, helpers, selection))
        nodes = tuple(selection.get("pytest", ()))
        if nodes and any("::" in node for node in nodes):
            focused = python_inputs(modules, selected=nodes)
            shared_inputs.intersection_update(
                focused.called | helpers.references | _measured_files(selection)
            )
        keep: dict[str, set[str]] = {}
        indirect = _shared_imports(
            files,
            modules,
            helpers.dependencies | _measured_files(selection),
            context,
            frozen,
            nodes,
            reference_changes,
            keep,
            data_inputs,
            plain_runtime=plain_runtime,
            live_control=live_control,
        )
        shared_inputs.update(indirect)
        # If pytest also calls into this module, direct observations alone
        # cannot enumerate the functions whose implementations matter.
        measured: dict[str, set[str]] = {}
        for check in selection.get("observations", ()):
            if check["select"] != "pytest" and check["file"] not in helpers.called:
                measured.setdefault(check["file"], set()).add(check["function"])
        displaced = sorted(
            path
            for path in shared_inputs
            if path in indirect
            or path not in context
            or path not in frozen
            or not same_python_code(
                context[path].content, frozen[path].content, measured.get(path, set())
            )
        )
        retained = tuple(f for f in files if f.path not in context)
        if (
            len(nodes) == len(shared_inputs) == len(displaced) == 1
            and displaced[0] in helpers.references
            and isolated_reference(
                displaced[0], nodes[0], modules, retained, context, frozen
            )
        ):
            displaced = []
        if keep and set(displaced) <= keep.keys() | helpers.references:
            ((path, names),) = keep.items()
            evidence = {
                "module": path,
                "functions": sorted(names),
                "registered_oid": frozen[path].oid,
                "delivered_oid": context[path].oid,
                "registered_context_sha256": _context_digest(frozen, helpers),
            }
            frozen[path] = context[path]
            displaced = []
        if delivered_settings:
            if not set(delivered_settings) <= data_inputs:
                raise ValueError("Unexpected settings in the public input control")
            for path in delivered_settings:
                if path in context:
                    frozen[path] = context[path]
                else:
                    frozen.pop(path, None)
        files = retained + tuple(frozen.values())
        _limits(files)
        context = frozen
    stamp: dict[str, Any] = {"test_context_sha256": _context_digest(context, helpers)}
    if evidence:
        stamp["retained_implementation"] = evidence
    if data_inputs:
        stamp["changed_data"] = sorted(data_inputs)
        if helpers.fixed:
            stamp["fixed_call"] = True
    if delivered_settings:
        stamp["configuration_inputs"] = sorted(delivered_settings)
    if _shared_modules(context, helpers, selection):
        stamp["test_context_version"] = 4
    elif _measured_files(selection):
        stamp["test_context_version"] = 3
    elif _test_roots(tests) or helpers.references:
        stamp["test_context_version"] = 2
    return files, stamp, displaced


def earlier_control_covers_delivery(
    repo: Path,
    original: dict[str, Any],
    result: dict[str, Any],
    *,
    configuration: bool = False,
) -> bool:
    """Reconstruct the input set required today without running project code."""
    if not original.get("test_sources"):
        return False
    control = result["input_control"]
    _, required, displaced = _prepare_inputs(
        _baseline_files(repo, result["candidate"]),
        original["selection"],
        _registered_modules(repo, original),
        original=_baseline_files(repo, original["candidate"]),
        plain_runtime=not original["runtime"]["pytest_options"],
        live_control=True,
        delivered_settings=tuple(control["configuration_inputs"])
        if configuration
        else (),
    )
    if displaced:
        return False
    needed: str = required["test_context_sha256"]
    if configuration:
        settings: list[str] | None = required.get("configuration_inputs")
        digest: str | None = control["configuration_control"].get("test_context_sha256")
        return (
            settings == control["configuration_inputs"]
            and required.get("changed_data") == control.get("changed_data")
            and needed == digest
        )
    if required.get("changed_data"):
        return False
    if retained := required.get("retained_implementation"):
        # A historical control may have run an older implementation. Only
        # count the delivered run itself if it used every required input.
        return (retained["registered_context_sha256"], needed) == (
            control.get("test_context_sha256"),
            result.get("test_context_sha256"),
        )
    recorded: str | None = control.get("test_context_sha256")
    return needed == recorded


def replacement_inputs(
    repo: Path,
    result: dict[str, Any],
    origins: dict[ControlSource, set[str]],
    deadline: float,
) -> tuple[set[str], dict[ControlSource, set[str]]]:
    """Separate displacements from changed references that can now be replayed."""
    modules = _registered_modules(repo, result)
    files = _baseline_files(repo, result["candidate"])
    conflicts: set[str] = set()
    rechecks: dict[ControlSource, set[str]] = {}
    for origin, paths in origins.items():
        if time.monotonic() >= deadline:
            raise TimeoutError("Review budget expired checking replacement inputs")
        # A reference may have changed in a different file from the implementation.
        changed: set[str] = set()
        _, _, displaced = _prepare_inputs(
            files,
            result["selection"],
            modules,
            original=_baseline_files(repo, origin.candidate),
            context_tests=origin.tests,
            reference_changes=changed,
            plain_runtime=not result["runtime"]["pytest_options"],
        )
        if overlap := paths.intersection(displaced):
            conflicts.update(overlap)
        elif changed:
            # Inlining or moving the code can end the displacement while
            # leaving the replacement dependent on an altered answer.
            rechecks[origin] = changed
    if time.monotonic() >= deadline:
        raise TimeoutError("Review budget expired checking replacement inputs")
    return conflicts, rechecks


def run_selected_tests(
    *,
    repo: Path,
    baseline: str,
    candidate: IntegrationCandidate,
    selection: dict[str, Any],
    runtime: dict[str, Any],
    seconds: float,
    source_candidate: str | None = None,
    restore_context: bool = False,
    context_candidate: str | None = None,
    context_tests: frozenset[str] = frozenset(),
    delivered_settings: tuple[str, ...] = (),
) -> dict[str, Any]:
    """Freeze and execute host-owned observations. A later candidate retains the same test sources."""
    end = time.monotonic() + seconds
    binding = {
        "candidate": candidate.commit,
        "tree": candidate.tree,
        "baseline": baseline,
    }
    if (
        _git(repo, "rev-parse", candidate.commit + "^{tree}").decode().strip()
        != candidate.tree
    ):
        raise ValueError("selected public candidate commit and tree disagree")
    origin = source_candidate or candidate.commit
    try:
        replaces = selection.get("replaces_unverified")
        if replaces is not None and (
            not isinstance(replaces, dict)
            or set(replaces) != {"request_id", "attempt", "reason"}
            or not isinstance(replaces["request_id"], str)
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", replaces["request_id"])
            or type(replaces["attempt"]) is not int
            or replaces["attempt"] < 1
            or not isinstance(replaces["reason"], str)
            or not replaces["reason"].strip()
        ):
            raise ValueError(
                "invalid replacement reference; identify the original attempt, request_id and reason"
            )
        candidate_files = selection.get("candidate_tests", [])
        design = _design(
            {
                k: v
                for k, v in selection.items()
                if k not in ("candidate_tests", "replaces_unverified")
            }
        )
        if not isinstance(candidate_files, list) or any(
            not isinstance(path, str)
            or path
            not in {
                r["file"] for r in design["observations"] if r["select"] == "pytest"
            }
            for path in candidate_files
        ):
            raise ValueError(
                "candidate_tests must name files used in this pytest selection"
            )
        declarations = []
        sources: dict[str, dict[str, Any]] = {}
        test_bytes = {}
        for row in design["observations"]:
            if row["select"] == "pytest":
                file = row["file"]
                if file not in sources:
                    source = origin if file in candidate_files else baseline
                    data = _test_blob(repo, source, file)
                    if data is None:
                        source = origin
                        data = _test_blob(repo, origin, file)
                    if data is None:
                        raise ValueError(
                            f"public test is not present in its source tree: {file}"
                        )
                    test_bytes[file] = data
                    sources[file] = {
                        "source_commit": source,
                        "source_kind": "candidate-authored"
                        if file in candidate_files or source != baseline
                        else "original",
                        "file_sha256": hashlib.sha256(data).hexdigest(),
                    }
                row = {**row, "public_test_sha256": sources[file]["file_sha256"]}
            declarations.append(row)
    except (TypeError, ValueError, KeyError, AttributeError) as error:
        return {
            **binding,
            "kind": "rejected_public_selection",
            "status": "unverified",
            "exit_code": None,
            "output": str(error),
        }
    record: dict[str, Any] = {
        **binding,
        "kind": "selected_public_tests",
        "selection": selection,
        "source_candidate": origin,
        "runtime": runtime,
        "test_sources": sources,
    }
    if context_candidate is not None:
        record["context_candidate"] = context_candidate
        record["context_tests"] = sorted(context_tests)
    displaced: list[str] = []
    try:
        body = (
            Path(__file__)
            .with_name("public_observation_runtime.py.in")
            .read_text()
            .split("\ndef main():")[0]
        )
        # As in the stage runner, reserve stdout for the host packet; ordinary
        # output from the fixture and its children is captured separately.
        with tempfile.TemporaryDirectory(prefix="owner-selected-") as tmp:
            root = Path(tmp).resolve()
            # Packaging attributes may drop or rewrite blobs. Use the same validated
            # Git objects as the implementation workspace, then overlay pinned tests.
            files = _baseline_files(repo, candidate.commit)
            paths = (
                observed_paths(files)
                if sources and source_candidate is not None
                else set()
            )
            if sources:
                files, stamp, displaced = _prepare_inputs(
                    files,
                    selection,
                    test_bytes,
                    original=_baseline_files(repo, context_candidate or origin)
                    if restore_context
                    else None,
                    context_tests=context_tests,
                    delivered_settings=delivered_settings,
                    plain_runtime=not runtime["pytest_options"],
                    live_control=restore_context,
                )
                record.update(stamp)
                if restore_context:
                    paths.update(stamp.get("changed_data", ()))
                    record["input_control_version"] = 1
            _materialize(root, files)
            measured_sources = {
                r["file"] for r in declarations if r["select"] != "pytest"
            }
            for file, frozen_bytes in test_bytes.items():
                path = root / file
                clean_path = path.resolve() == path and (
                    not path.exists() or path.is_file()
                )
                current = (
                    hashlib.sha256(path.read_bytes()).hexdigest()
                    if clean_path and path.is_file()
                    else None
                )
                metadata = sources[file]
                metadata["candidate_file_sha256"] = current
                metadata["test_input_restored"] = False
                if (
                    clean_path
                    and current != metadata["file_sha256"]
                    and file not in measured_sources
                    and (
                        path.name.startswith("test_") or path.name.endswith("_test.py")
                    )
                ):
                    # The candidate's implementation stays intact. Restore only a
                    # conventional test module in the isolated copy, as a frozen input.
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(frozen_bytes)
                    metadata["test_input_restored"] = True
            # The interpreter and installed packages are environment requirements.
            # Additional public directories can supply the test's reference values.
            references = runtime_reference_paths(runtime)
            recorder = (
                Path(__file__).with_name("owner_runtime_inputs.py").read_text()
                if references or paths
                else "def observe_runtime_inputs(roots,measure): return measure(),None\n"
            )
            observe = (
                f"observe_runtime_inputs({references!r},lambda: measure("
                f"{design['python']!r},{declarations!r},root,"
                f"owner_options={runtime['pytest_options']!r},packet_limit={MAX_BEHAVIOR_BYTES}))"
            )
            if paths:
                application, coupled = data_watch(
                    files, test_bytes, selection, _measured_files(selection)
                )
                if coupled:
                    record["multiple_application_exports"] = True
                observe = f"observe_data_reads(root,{sorted(test_bytes)!r},{application!r},{sorted(DATA_SUFFIXES)!r},lambda: {observe})"
            code = (
                "import sys,json,os\nfrom pathlib import Path\nroot=Path.cwd()\n"
                + recorder
                + f"sys.path[:0]=[str(root),str(root/'src'),*{runtime['runtime_read_paths']!r}]\n"
                + body
                + "\nwith os.fdopen(os.dup(1),'w',encoding='ascii') as packet:\n"
                + "    os.dup2(2,1)\n"
                + f"    result={observe}\n"
                + "    checks=result[0]\n"
                + "    print(json.dumps(result,allow_nan=False),file=packet)\n"
                + "sys.exit(1 if any(c.get('passed') is False for c in checks) else 2 if any('passed' not in c for c in checks) else 0)\n"
            )
            job = {
                **runtime,
                "visible_command": [runtime["python"], "-ISB", "-c", code],
            }
            remaining = end - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    "selected public test deadline expired before execution"
                )
            result = run_public_test(
                job, root, remaining, observation_limit=MAX_BEHAVIOR_BYTES
            )
        diagnostics = result["diagnostics"]
        record.update(
            exit_code=result["exit_code"],
            output=diagnostics["output"],
            diagnostic_bytes=diagnostics["output_bytes"],
            diagnostic_truncated=diagnostics["truncated"],
            # The original counters describe the observation packet used below.
            output_bytes=result["output_bytes"],
            truncated=result["truncated"],
        )
        if result["exit_code"] in (0, 1, 2) and not result["truncated"]:
            packet = json.loads(result["output"])
            if paths:
                if not isinstance(packet, list) or len(packet) != 3:
                    raise ValueError("Missing data measurements")
                reads = packet.pop()
                if reads is None:
                    record["data_reads_incomplete"] = True
                else:
                    record["data_reads"] = decode_data_reads(reads, paths)
            elif sources and source_candidate is not None:
                record["data_reads"] = {"application": [], "test": []}
            if not isinstance(packet, list) or len(packet) != 2:
                raise ValueError("Incomplete public observation packet")
            checks, digest = packet
            if references:
                record["runtime_inputs_version"] = RUNTIME_INPUTS_VERSION
            if digest == "incomplete":
                record["runtime_inputs_incomplete"] = True
            elif digest is not None:
                if not isinstance(digest, str) or not re.fullmatch(
                    "[a-f0-9]{64}", digest
                ):
                    raise ValueError("Invalid public runtime input digest")
                record["runtime_inputs_sha256"] = digest
            if isinstance(checks, list) and sorted(c["name"] for c in checks) == sorted(
                r["id"] for r in declarations
            ):
                status = (
                    "failed"
                    if any(c.get("passed") is False for c in checks)
                    else "unverified"
                    if any("passed" not in c for c in checks)
                    else "passed"
                )
                if (
                    result["exit_code"]
                    == {"passed": 0, "failed": 1, "unverified": 2}[status]
                ):
                    if status == "passed" and record.get("data_reads_incomplete"):
                        record.update(
                            exit_code=None,
                            output="Could not confirm all public test data reads.",
                        )
                        status = "unverified"
                    if status == "passed" and displaced:
                        record.update(
                            exit_code=None,
                            output="The input control also replaced possible implementation code. Separate the measured functions from the fixtures and review again.",
                            displaced_modules=displaced,
                        )
                        status = "unverified"
                    if status == "passed" and record.get("runtime_inputs_incomplete"):
                        record.update(
                            exit_code=None,
                            output="Could not confirm all external public runtime inputs.",
                        )
                        status = "unverified"
                    return {**record, "status": status, "checks": checks}
        raise ValueError(
            "selected public observer did not return a complete matching result"
        )
    except (ValueError, OSError) as error:
        return {
            **record,
            "status": "unverified",
            "exit_code": record.get("exit_code"),
            "checks": [],
            "output": (str(record.get("output", "")) + "\n" + str(error)).strip(),
        }
