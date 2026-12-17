"""Seal real software/process settings and all three manifests before the formal worker starts."""

import argparse
import hashlib
import importlib.metadata
import json
import os
import platform
import subprocess
import sys
from pathlib import Path

from cohort import CASES, active_protocol, digest, git, read, save, utc


def file_hash(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def runtime_imports(checkout, python, whole_task):
    src = checkout / "src"
    scripts = checkout / "scripts/workflow_benchmark"
    expected = {"multi_agent": src / "multi_agent/__init__.py"}
    if whole_task:
        expected.update(
            {
                "multi_agent.core.model_policy": src
                / "multi_agent/core/model_policy.py",
                "multi_agent.core.whole_task_flow": src
                / "multi_agent/core/whole_task_flow.py",
                "workbench": scripts / "workbench.py",
                "workbench_owner": scripts / "workbench_owner.py",
                "isolation": scripts / "isolation.py",
            }
        )
    code = (
        "import importlib,json,sys;"
        "print(json.dumps({m:importlib.import_module(m).__file__ for m in sys.argv[1:]}))"
    )
    loaded = json.loads(
        subprocess.check_output(
            [python, "-B", "-c", code, *expected],
            cwd=scripts if whole_task else checkout,
            env=dict(os.environ, PYTHONPATH=str(src), PYTHONNOUSERSITE="1"),
        )
    )
    if any(Path(loaded[k]).resolve() != path for k, path in expected.items()):
        raise ValueError("Formal driver imported code outside its frozen checkout")
    return loaded


def seal(root):
    if (root / "release.json").exists():
        raise FileExistsError("Formal release already sealed")
    registered = active_protocol(root)
    assert (
        digest((root / "registration.json").read_bytes())
        == read(root / "registration-seal.json")["sha256"]
    )
    assert [r["instance_id"] for r in registered["case_order"]] == list(CASES)
    software = root / "software"
    checkout = software / "checkout"
    manifest = software / "manifest.json"
    assert file_hash(manifest) == read(software / "seal.json")["manifest_sha256"]
    for rel, mode, expected in read(manifest)["files"]:
        path = checkout / rel
        raw = os.fsencode(os.readlink(path)) if path.is_symlink() else path.read_bytes()
        assert digest(raw) == expected and path.lstat().st_mode & 0o7777 == mode, rel
    inputs = root / "manifests"
    tables = {}
    for f, expected in read(root / "baselines-seal.json")["manifests"].items():
        assert file_hash(inputs / f) == expected
        tables[f] = read(inputs / f)
    checks = []
    for index, instance in enumerate(CASES):
        case = f"F{index + 1:02d}"
        trusted = root / "trusted/cases" / case
        clean = read(trusted / "prepared.json")
        arena = read(trusted / "arenas.json")
        assert arena["official_repository"] == clean["official_repository"]
        assert arena["official_baseline"] == clean["official_baseline"]
        assert arena["baseline"] == tables["logical.json"][index]["baseline"]
        assert (
            arena["image_digest"]
            == read(root / "trusted/registered-images.json")["cases"][case][
                "image_digest"
            ]
        )
        metadata_paths = sorted(v["path"] for v in clean["visible_ignored_files"])
        assert metadata_paths == sorted(
            p for p in arena["protected_paths"] if p.startswith(".pdm-build/")
        )
        assert all(
            p
            in {
                ".multi-agent/**",
                *metadata_paths,
                *arena.get("generated_environment_files", []),
                *arena["settings"]["tests"],
            }
            for p in arena["protected_paths"]
        )
        for arm in "WSO":
            row = tables[arm + ".json"][index]
            assert (
                row["instance_id"] == instance
                and row["repository"] == arena["arms"][arm]
            )
            repo = Path(row["repository"])
            assert (
                git(repo, "rev-parse", "HEAD").decode().strip()
                == row["baseline"]
                == arena["baseline"]
            )
            assert (
                git(repo, "rev-parse", "HEAD^{tree}").decode().strip() == arena["tree"]
            )
            assert (
                not git(repo, "remote").strip()
                and not git(repo, "status", "--porcelain").strip()
            )
            assert not (repo / ".git/objects/info/alternates").exists()
            assert file_hash(repo.parent / "problem.txt") == arena["problem_sha256"]
            assert (repo / ".multi-agent/public_check.py").read_bytes() == (
                checkout / "scripts/workflow_benchmark/public_check.py.in"
            ).read_bytes()
        checks.append(
            {
                "case": case,
                "prepared_sha256": file_hash(trusted / "prepared.json"),
                "arenas_sha256": file_hash(trusted / "arenas.json"),
                "baseline": arena["baseline"],
                "isolation_sha256": file_hash(trusted / "public-isolation.json"),
                "library_files_sha256": file_hash(
                    trusted / "public-library-hashes.json"
                ),
            }
        )
    preflight = read(root / "service-preflight.json")
    codex = preflight["checks"]["codex"]
    if (
        not codex["reported_login"]
        or not codex["available"]
        or codex["model"] != registered["S"]["model"]
        or codex["effort"] != registered["S"]["effort"]
        or codex["sha256"] != file_hash(Path(codex["binary"]))
    ):
        raise ValueError(
            "Preflight did not confirm this Codex binary, model and effort"
        )
    assert preflight["registration_sha256"] == file_hash(root / "registration.json")
    assert read(root / "trusted/self-check/no-answer-F01-1/result.json")["completed"]
    assert read(root / "rehearsal/recovery-1/result.json")["paid_model_calls"] == 0
    assert (
        read(root / "rehearsal/grading-recovery/latest.json")["paid_model_calls"] == 0
    )
    python = str(Path(sys.executable).absolute())
    loaded = runtime_imports(checkout, python, whole_task=True)
    data = {
        "time_utc": utc(),
        "python": python,
        "python_version": sys.version,
        "operating_system": platform.platform(),
        "registration_sha256": file_hash(root / "registration.json"),
        "software_sha256": file_hash(manifest),
        "data_sha256": file_hash(root / "trusted/data/fast.parquet"),
        "manifests_sha256": file_hash(root / "baselines-seal.json"),
        "codex_bin": codex["binary"],
        "cases": checks,
        "providers": {"codex": codex},
        "workbench_import": loaded["multi_agent"],
        "runtime_imports": loaded,
        "dependencies": {
            d.metadata["Name"]: d.version for d in importlib.metadata.distributions()
        },
    }
    save(root / "release.json", data)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    seal(p.parse_args().root.resolve())
