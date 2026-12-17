"""Formal FeatureBench protocol and the exact dirty workbench used to launch it."""

import argparse
import hashlib
import itertools
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

DATA = "76b4a4566e04f4bcc13c35125d4f301791efa736"
GRADER = "08b25d95421f65d4600d387c5cf74e5bb3756a20"
CASES = (
    "pypa__packaging.013f3b03.test_metadata.e00b5801.lv1",
    "fastapi__fastapi.02e108d1.test_compat.71e8518f.lv1",
    "matplotlib__matplotlib.86a476d2.test_backend_registry.872ba384.lv1",
    "pydata__xarray.97f3a746.test_range_index.7b95ba66.lv1",
    "astropy__astropy.b0db0daa.test_tilde_path.383d7c0c.lv1",
    "pypa__hatch.ff4b4040.test_fmt.782c88a8.lv1",
    "Netflix__metaflow.b390a8d4.test_stub_generator.7bf08c98.lv1",
    "mesonbuild__meson.f5d81d07.cargotests.8e49c2d0.lv1",
    "pytest-dev__pytest.68016f0e.test_local.40fb2f1f.lv1",
    "scikit-learn__scikit-learn.5741bac9.test_arff_parser.ecde431a.lv1",
    "python__mypy.8e2ce962.testconstraints.db380fe7.lv1",
    "mwaskom__seaborn.7001ebe7.test_plot.b645d353.lv1",
)
PROJECT = Path(__file__).resolve().parents[2]
# CLI entry points also run from sealed source checkouts outside the development venv.
if (PROJECT / "src/multi_agent").is_dir() and str(PROJECT / "src") not in sys.path:
    sys.path.insert(0, str(PROJECT / "src"))
ORDERS = list(itertools.permutations(("W", "S", "O"))) * 2


def utc():
    return datetime.now(UTC).isoformat()


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read(path):
    return json.loads(path.read_bytes())


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        json.dump(data, f, indent=2, ensure_ascii=False, allow_nan=False)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.replace(f.name, path)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def git(repo, *args):
    # The benchmark repos have no remotes. Prevent local clean filters/user hooks
    # and nested test modifications from depending on the operator's Git settings.
    env = dict(
        os.environ,
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_OPTIONAL_LOCKS="0",
    )
    return subprocess.check_output(
        ["git", "-c", "core.hooksPath=/dev/null", "-C", str(repo), *args], env=env
    )


MODEL_PROTOCOL = "whole-task-matched-direct-v2"


def model_protocol():
    """Use both historical direct slots as independent repetitions, keeping the paired order."""
    from whole_task_delivery import MODE

    from multi_agent.core.model_policy import FLAGSHIP

    provider, model, effort = FLAGSHIP
    return {
        "model_protocol": MODEL_PROTOCOL,
        "W": {
            "workflow_mode": MODE,
            "whole_task_roles": {
                role: list(FLAGSHIP) for role in ("owner", "support", "reviewer")
            },
        },
        **{
            arm: {
                "provider": provider,
                "model": model,
                "effort": effort,
                "sessions": 1,
                "direct_replicate": index,
            }
            for index, arm in enumerate(("S", "O"), 1)
        },
    }


def active_protocol(root):
    """Historical scores remain readable. Only the current registration can launch jobs."""
    target = root / "registration.json"
    raw = target.read_bytes()
    if read(root / "registration-seal.json")["sha256"] != digest(raw):
        raise ValueError("registration differs from its seal")
    protocol = json.loads(raw)["protocol"]
    if any(protocol.get(k) != v for k, v in model_protocol().items()):
        raise ValueError(
            "Historical or incompatible model protocol. Register a new batch in a fresh directory."
        )
    return protocol


def register(root):
    target = root / "registration.json"
    protocol = {
        "data_version": DATA,
        "grader_version": GRADER,
        "split": "fast",
        "formal_arms": 36,
        "paid_pilots": 0,
        "deadline_seconds": 3600,
        "concurrent_arms": 1,
        "case_order": [
            {"case": f"F{i:02d}", "instance_id": instance, "order": list(order)}
            for i, (instance, order) in enumerate(zip(CASES, ORDERS, strict=True), 1)
        ],
        **model_protocol(),
        "outcome": {
            "primary": "official resolved per 12",
            "untested_is_unknown": True,
            "unstarted_is_unknown": True,
            "attempt_without_delivery": "unresolved",
            "max_same_patch_grader_retries_on_infra": 1,
            "model_restarts": 0,
            "winner_threshold_net_more_than_each_baseline": 2,
            "monetary_limit": None,
            "monetary_limit_basis": "No paid pilot or currency cap specified",
        },
        "source_plan_sha256": digest(
            (PROJECT / "docs/workflow-benchmark-plan.md").read_bytes()
        ),
    }
    if target.exists():
        frozen = active_protocol(root)
        protocol["source_plan_sha256"] = frozen["source_plan_sha256"]
        if frozen != protocol:
            raise ValueError("registration differs from the sealed protocol")
        return
    save(target, {"registered_utc": utc(), "protocol": protocol})
    save(root / "registration-seal.json", {"sha256": digest(target.read_bytes())})


def registered_case(root, case):
    entries = read(root / "registration.json")["protocol"]["case_order"]
    matches = [entry for entry in entries if entry["case"] == case]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one registered instance for {case}")
    return matches[0]


def driver_directory(root):
    active_protocol(root)
    return root / "software/checkout/scripts/workflow_benchmark"


def snapshot(root):
    target = root / "software"
    if target.exists():
        raise FileExistsError(target)
    tmp = Path(tempfile.mkdtemp(prefix="software-", dir=root))
    src = tmp / "checkout"
    src.mkdir()
    tracked = git(
        PROJECT, "ls-files", "--cached", "--others", "--exclude-standard", "-z"
    )
    items, skipped = [], []
    for raw in sorted(set(tracked.split(b"\0")) - {b""}):
        rel = Path(os.fsdecode(raw))
        path = PROJECT / rel
        if path.is_dir() and not path.is_symlink():
            # Nested, untracked copies of other checkouts never enter sys.path.
            skipped.append(
                {
                    "path": str(rel),
                    "type": "nested_git_checkout",
                    "head": git(path, "rev-parse", "HEAD").decode().strip(),
                }
            )
            continue
        if not os.path.lexists(path):
            skipped.append({"path": str(rel), "type": "deleted_in_worktree"})
            continue
        dest = src / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest, follow_symlinks=False)
        content = (
            os.fsencode(os.readlink(dest)) if dest.is_symlink() else dest.read_bytes()
        )
        items.append([str(rel), stat.S_IMODE(dest.lstat().st_mode), digest(content)])
    (tmp / "git-status.z").write_bytes(
        git(PROJECT, "status", "--porcelain=v1", "-z", "--untracked-files=normal")
    )
    (tmp / "worktree.patch").write_bytes(
        git(PROJECT, "diff", "--no-ext-diff", "--binary", "HEAD")
    )
    save(
        tmp / "manifest.json",
        {
            "time": utc(),
            "base": git(PROJECT, "rev-parse", "HEAD").decode().strip(),
            "files": items,
            "excluded": skipped,
            "runtime_src": "checkout/src",
        },
    )
    save(
        tmp / "seal.json",
        {
            "manifest_sha256": digest((tmp / "manifest.json").read_bytes()),
            "worktree_patch_sha256": digest((tmp / "worktree.patch").read_bytes()),
        },
    )
    tmp.rename(target)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=("register", "snapshot"))
    p.add_argument("root", type=Path)
    args = p.parse_args()
    args.root.mkdir(parents=True, exist_ok=True)
    (register if args.action == "register" else snapshot)(args.root.resolve())
