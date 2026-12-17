"""Freeze public checks on a masked tree and fork three independent arm repositories."""

import argparse
import ast
import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path

from cohort import digest, git, read, registered_case, save, utc
from public_runtime import clean_python, excluded_packages, runtime_audit

CHECK_SCRIPT = Path(__file__).with_name("public_check.py.in")
SELECTED_REGRESSION = ".multi-agent/selected_regression.py"
SELECTED_REGRESSION_SOURCE = (
    'import os\nimport runpy\nos.environ["PYTEST_ADDOPTS"] = "-o addopts="\n'
    'runpy.run_path(".multi-agent/public_check.py", run_name="__main__")\n'
)
RUNTIME_FILES = (
    "pytest",
    "_pytest",
    "py.py",
    "packaging",
    "pygments",
    "pluggy",
    "iniconfig",
)


def test_libraries(root, case):
    from sysconfig import get_path

    upgraded = (
        case in {"F02", "F09"}
        or (root / "trusted/public-wheels" / case / "approved.json").exists()
    )
    destination = root / "public-runtime" / (case + "-locked" if upgraded else case)
    origin = Path(get_path("purelib"))
    # Never supply a pristine installed copy of the feature under test.
    excluded = excluded_packages(root, case)
    if "_pytest" in excluded:
        excluded.add("py.py")
    files = {}
    destination.mkdir(parents=True, exist_ok=True)
    for name in RUNTIME_FILES:
        if name in excluded:
            continue
        source = origin / name
        target = destination / name
        if not target.exists():
            if source.is_dir():
                shutil.copytree(
                    source,
                    target,
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
                )
            elif source.is_file():
                shutil.copyfile(source, target)
            else:
                raise FileNotFoundError(f"Missing test dependency: {source}")
        paths = (
            [target]
            if target.is_file()
            else sorted(p for p in target.rglob("*") if p.is_file())
        )
        for path in paths:
            files[str(path.relative_to(destination))] = digest(path.read_bytes())
    save(root / "trusted/cases" / case / "public-library-hashes.json", files)
    return destination


def sandbox_test(repo, command, libraries, *, timeout=45):
    repo = repo.resolve()
    python_prefix = Path(command[0]).resolve().parent.parent
    with tempfile.TemporaryDirectory(prefix="fb-public-") as tmp:
        scratch = Path(tmp).resolve()
        paths = [
            repo,
            python_prefix,
            libraries.resolve(),
            Path("/usr/bin"),
            Path("/bin"),
        ]
        reads = " ".join("(subpath " + json.dumps(str(p)) + ")" for p in paths)
        # Disclose only stat information for the traversal path. Pytest checks
        # its containing directories when collecting modules.
        parents = " ".join("(literal " + json.dumps(str(p)) + ")" for p in repo.parents)
        profile = (
            '(version 1)(deny default)(import "system.sb")'
            "(allow process-exec process-fork sysctl-read)"
            f"(allow file-read* file-map-executable {reads})"
            f"(allow file-read-metadata file-test-existence {parents})"
            f"(allow file-read* file-write* (subpath {json.dumps(str(scratch))}))"
        )
        env = {
            "HOME": str(scratch),
            "TMPDIR": str(scratch),
            "PATH": "/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "LC_ALL": "C",
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
        }
        with tempfile.TemporaryFile() as log:
            process = subprocess.Popen(
                ["/usr/bin/sandbox-exec", "-p", profile, *command],
                cwd=repo,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                code = process.wait(timeout)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
                code = 124
            log.seek(0, os.SEEK_END)
            log.seek(max(0, log.tell() - 32768))
            return code, log.read().decode("utf-8", "replace")


def public_checks(root, repo, case, libraries, passive_files):
    files = [os.fsdecode(n) for n in git(repo, "ls-files", "-z").split(b"\0") if n]
    paths = [
        Path(s) for s in files if s.endswith(".py") and not (repo / s).is_symlink()
    ]
    tests = [
        p
        for p in paths
        if p.name.startswith("test_")
        and any(part in {"tests", "test", "testing"} for part in p.parts[:-1])
    ]
    ordered = sorted(
        tests, key=lambda p: digest(("public-test-v1|" + p.as_posix()).encode())
    )
    checked = []
    candidates = []
    conf = repo / ".multi-agent"
    conf.mkdir()
    shutil.copyfile(CHECK_SCRIPT, conf / "public_check.py")
    binary = clean_python(root)
    isolation = runtime_audit(root, case, libraries, binary)
    python = str(binary)
    command = [python, "-ISB", ".multi-agent/public_check.py"]
    approval = root / "trusted/public-wheels" / case / "approved.json"
    if approval.is_file() and read(approval).get("clear_project_wide_pytest_addopts"):
        # The selected file runs independently of the project's full-suite
        # optional mypy plugins. Its own source, fixtures and assertions apply.
        (repo / SELECTED_REGRESSION).write_text(SELECTED_REGRESSION_SOURCE)
        command[-1] = SELECTED_REGRESSION

    if case == "F06" and approval.is_file():
        from hatch_public import configure

        command[-1] = configure(root, repo, libraries, conf)
    settings = {"tests": [], "sources": [], "test_libraries": str(libraries)}
    for test in ordered[:12]:
        if (
            set(test.parts[:-1]).intersection(
                {"example_scripts", "fixtures", "testdata"}
            )
            or "/freeze/tests/" in "/" + test.as_posix()
        ):
            checked.append(
                {
                    "path": str(test),
                    "pass": False,
                    "reason": "example input for the test framework",
                }
            )
            continue
        settings["tests"] = [test.as_posix()]
        save(conf / "public.json", settings)
        code, output = sandbox_test(repo, command, libraries, timeout=20)
        passed = code == 0 and re.search(r"\b[1-9]\d* passed\b", output) is not None
        checked.append(
            {
                "path": str(test),
                "code": code,
                "output_tail": output[-1024:],
                "pass": passed,
            }
        )
        if passed:
            candidates.append(str(test))
            break
    named_suite = (
        read(approval).get("explicit_visible_suite") if approval.is_file() else None
    )
    if not candidates and named_suite:
        if named_suite not in files:
            raise ValueError("Configured public suite is absent from the masked source")
        settings["tests"] = [named_suite]
        save(conf / "public.json", settings)
        code, output = sandbox_test(repo, command, libraries)
        if code or not re.search(r"\b[1-9]\d* passed\b", output):
            raise RuntimeError(
                f"Native repository-visible regression failed: {output[-500:]}"
            )
        candidates.append(named_suite)
        checked.append(
            {
                "path": named_suite,
                "code": code,
                "output_tail": output[-1024:],
                "pass": True,
                "reason": "repository-native public unittest suite",
            }
        )
    settings["tests"] = candidates
    if not candidates:
        # Register a syntax smoke check of actual source modules on this host.
        # Select only files parseable on the masked baseline; some repos ship
        # deliberately invalid syntax as compiler/test fixtures.
        excluded = {
            "test",
            "tests",
            "testing",
            "docs",
            "doc",
            "examples",
            "fixtures",
            "vendor",
            "vendored",
        }
        ranked = sorted(
            (p for p in paths if not set(p.parts).intersection(excluded)),
            key=lambda p: digest(("public-source-v1|" + p.as_posix()).encode()),
        )
        for path in ranked:
            if len(settings["sources"]) == 200:
                break
            try:
                ast.parse((repo / path).read_bytes(), filename=str(path))
            except (SyntaxError, ValueError, UnicodeError):
                continue
            settings["sources"].append(path.as_posix())
        if not settings["sources"]:
            raise ValueError(
                "Official repository has no eligible visible source for a smoke check"
            )
    save(conf / "public.json", settings)
    code, output = sandbox_test(repo, command, libraries)
    if code:
        raise RuntimeError(
            f"Selected public command failed at freeze: {output[-1000:]}"
        )
    from multi_agent.core.model_policy import EFFORT, MODEL, PROVIDER

    rules = {
        "version": 1,
        "commands": {"public": {"executable": command[0], "args": command[1:]}},
        "protected_paths": [".multi-agent/**", *candidates, *passive_files],
        "implementation": [],
        "default_implementation": {
            "provider": PROVIDER,
            "default_model": MODEL,
            "default_effort": EFFORT,
        },
    }
    save(conf / "rules.yaml", rules)
    for private_path in isolation["probe_paths"]:
        canary = "import sys; f=open(sys.argv[1],'rb'); f.read(1)"
        denial, _ = sandbox_test(
            repo, [python, "-ISB", "-c", canary, private_path], libraries
        )
        if not denial:
            raise ValueError(
                "Unmasked interpreter content was readable by public tests"
            )
    return {
        "visible_command": command,
        "forbidden_runtime_paths": isolation["denied_runtime_paths"],
        "protected_paths": rules["protected_paths"],
        "test_kind": "existing_visible_regression" if candidates else "syntax_smoke",
        "settings": settings,
        "selection_probes": checked,
        "baseline_stdout": output,
        "runtime_read_paths": [str(Path(python).parent.parent), str(libraries)],
        "tool_directories": [],
        "prepared_at": utc(),
    }


def prepare(root, case):
    folder = root / "trusted/cases" / case
    metadata = read(folder / "prepared.json")
    if metadata["black_box"] is not True or not re.fullmatch(
        "sha256:[0-9a-f]{64}", metadata["image_digest"]
    ):
        raise ValueError("Black-box initialization and image digest are required")
    origin = Path(metadata["official_repository"])
    initial = metadata["official_baseline"]
    if git(origin, "rev-list", "--all").decode().splitlines() != [initial]:
        raise ValueError("Expected a single commit after official initialization")
    problem = Path(metadata["problem_file"]).read_bytes()
    receipt = folder / "arenas.json"
    if receipt.exists():
        result = read(receipt)
        if (
            result["official_baseline"] != initial
            or result["official_repository"] != str(origin)
            or result["problem_sha256"] != digest(problem)
            or result["image_digest"] != metadata["image_digest"]
        ):
            raise ValueError("Prepared identity changed")
        return result
    libraries = test_libraries(root, case)
    repo = folder / "public-baseline"
    if repo.exists():
        # This path belongs exclusively to the trusted staging operation. A
        # partially staged case can be retried before any arm receives the task.
        if (root / "runs" / case).exists():
            raise RuntimeError("Cannot alter an already dispatched baseline")
        # Preserve the partial directory for diagnosis.
        repo.rename(folder / ("partial-public-" + os.urandom(5).hex()))
    git(folder, "clone", "-q", "--no-local", "--no-hardlinks", str(origin), str(repo))
    git(repo, "remote", "remove", "origin")
    # Only passive, separately attested files from the official initialized
    # working directory. Compiler outputs and caches stay with the grader.
    passive = []
    for item in metadata.get("visible_ignored_files", []):
        rel = Path(item["path"])
        path = origin / rel
        if case != "F02" or rel.as_posix() not in (
            ".pdm-build/.gitignore",
            ".pdm-build/fastapi.pth",
        ):
            raise ValueError(
                "Generated/cache file outside the passive environment whitelist"
            )
        if (
            item["kind"] != "regular"
            or rel.is_absolute()
            or ".." in rel.parts
            or ".git" in rel.parts
            or not path.resolve().is_relative_to(origin.resolve())
            or path.is_symlink()
            or digest(path.read_bytes()) != item["sha256"]
            or (repo / rel).exists()
        ):
            raise ValueError("Invalid registered passive environment file")
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, repo / rel)
        passive.append(rel.as_posix())
    built = []
    if case in {"F02", "F09"}:
        from public_deps import enhance

        built = enhance(root, repo, case, libraries)
    if (root / "trusted/public-wheels" / case / "approved.json").exists():
        from locked_wheels import install_approved

        install_approved(root, case, libraries)
    passive.extend(built)
    public = public_checks(root, repo, case, libraries, passive)
    git(repo, "add", "--force", "--", ".multi-agent", *passive)
    git(
        repo,
        "-c",
        "user.name=FeatureBench",
        "-c",
        "user.email=benchmark@localhost",
        "commit",
        "-qm",
        "Register visible checks and workbench roles",
    )
    baseline = git(repo, "rev-parse", "HEAD").decode().strip()
    tree = git(repo, "rev-parse", "HEAD^{tree}").decode().strip()
    # Both commits contain only the official masked tree and the public rules.
    histories = git(repo, "rev-list", "--all").decode().splitlines()
    if histories != [baseline, initial]:
        raise ValueError("Unexpected ancestry on shared baseline")
    arms = {}
    for arm in "WSO":
        dest = root / "arms" / arm / case
        dest.mkdir(parents=True, exist_ok=True)
        clone = dest / "repo"
        if (
            clone.exists()
            and git(clone, "rev-parse", "HEAD").decode().strip() != baseline
        ):
            if (root / "runs" / case).exists():
                raise RuntimeError("Existing arm is active")
            clone.rename(folder / ("partial-" + arm + "-" + os.urandom(5).hex()))
        if not clone.exists():
            git(
                dest,
                "clone",
                "-q",
                "--no-local",
                "--no-hardlinks",
                str(repo),
                str(clone),
            )
            git(clone, "remote", "remove", "origin")
        # No origin URLs, original refs, reflog source paths or shared object stores.
        git(clone, "reflog", "expire", "--expire=now", "--all")
        if (
            git(clone, "rev-list", "--all").decode().splitlines() != histories
            or git(clone, "remote").strip()
        ):
            raise RuntimeError("Arm clone ancestry or remote differs")
        if (clone / ".git/objects/info/alternates").exists() or git(
            clone, "status", "--porcelain"
        ).strip():
            raise RuntimeError("Arm baseline is not clean and independent")
        (dest / "problem.txt").write_bytes(problem)
        arms[arm] = str(clone)
    result = {
        "case": case,
        "instance_id": registered_case(root, case)["instance_id"],
        "official_baseline": initial,
        "official_repository": str(origin),
        "generated_environment_files": built,
        "image_digest": metadata["image_digest"],
        "baseline": baseline,
        "tree": tree,
        "problem_sha256": digest(problem),
        "arms": arms,
        **public,
    }
    save(receipt, result)
    return result


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("case", choices=[f"F{i:02d}" for i in range(1, 13)])
    args = p.parse_args()
    print(prepare(args.root.resolve(), args.case)["baseline"])
