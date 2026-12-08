"""Run a whole-task owner's public selection on a frozen Git tree with the host observer."""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import shutil
import tarfile
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from multi_agent.adapters.public_test_bridge import run_public_test
from multi_agent.core.integration import IntegrationCandidate
from multi_agent.core.planning import planning_hash
from multi_agent.core.public_selection import validate

from .behavior_evidence import MAX_BEHAVIOR_BYTES
from .snapshot import _git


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
        libraries = list(runtime_read_paths)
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


def pytest_case_ref(check: str, file_sha: str, phase: dict[str, Any]) -> str:
    """A receipt-local case identity that survives reordering in a repaired candidate."""
    return f"{check}#{planning_hash([file_sha, phase['nodeid'], phase.get('inputs')])}"


def run_selected_tests(
    *,
    repo: Path,
    baseline: str,
    candidate: IntegrationCandidate,
    selection: dict[str, Any],
    runtime: dict[str, Any],
    seconds: float,
    source_candidate: str | None = None,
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
        inputs = selection.get("inputs", {})
        if not isinstance(inputs, dict) or any(
            not key.isidentifier()
            or key.startswith("_")
            or type(value) not in (str, int, float, bool, type(None))
            for key, value in inputs.items()
        ):
            raise ValueError(
                "inputs must be named public scalar arguments to the fixture action"
            )
        candidate_files = selection.get("candidate_tests", [])
        design = _design(
            {
                k: v
                for k, v in selection.items()
                if k not in ("candidate_tests", "replaces_unverified", "inputs")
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
        if inputs and not design["python"]:
            raise ValueError("named inputs require a public behavior fixture")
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
    record = {
        **binding,
        "kind": "selected_public_tests",
        "selection": selection,
        "source_candidate": origin,
        "runtime": runtime,
        "test_sources": sources,
    }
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
            with tarfile.open(
                fileobj=io.BytesIO(
                    _git(repo, "archive", "--format=tar", candidate.commit)
                )
            ) as archive:
                archive.extractall(root, filter="data")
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
            code = (
                "import sys,json,os\nfrom pathlib import Path\nroot=Path.cwd()\n"
                f"sys.path[:0]=[str(root),str(root/'src'),*{runtime['runtime_read_paths']!r}]\n"
                + body
                + "\nwith os.fdopen(os.dup(1),'w',encoding='ascii') as packet:\n"
                + "    os.dup2(2,1)\n"
                + f"    fixture=load_fixture({design['python']!r})\n"
                + f"    checks=measure(fixture,{declarations!r},root,owner_options={runtime['pytest_options']!r},fixture_inputs={inputs!r})\n"
                + "    print(json.dumps(checks,allow_nan=False),file=packet)\n"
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
        record.update(
            exit_code=result["exit_code"],
            output=result["diagnostics"]["output"],
            output_bytes=result["output_bytes"],
            truncated=result["truncated"],
        )
        if result["exit_code"] in (0, 1, 2) and not result["truncated"]:
            checks = json.loads(result["output"])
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
                    for check in checks:
                        observation = check.get("observation", {})
                        for phase in observation.get("phase_results", ()):
                            ref = pytest_case_ref(
                                check["name"], observation["file_sha256"], phase
                            )
                            phase["ref_suffix"] = ref
                            for assertion in phase.get("assertions", ()):
                                assertion["ref_suffix"] = f"{ref}@L{assertion['line']}"
                    return {**record, "status": status, "checks": checks}
        raise ValueError(
            "selected public observer did not return a complete matching result"
        )
    except (ValueError, OSError, tarfile.TarError) as error:
        return {
            **record,
            "status": "unverified",
            "exit_code": record.get("exit_code"),
            "checks": [],
            "output": (str(record.get("output", "")) + "\n" + str(error)).strip(),
        }
