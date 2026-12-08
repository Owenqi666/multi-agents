"""Transport the same inert patch from three independent repositories, then grade it once."""

import argparse
import hashlib
import os
import subprocess
import sys
from pathlib import Path

from official import git, hash_file, read, save


def exercise(trusted: Path, case: str, label: str):
    root = trusted / "self-check" / label
    root.mkdir(parents=True, exist_ok=True)
    prepared = read(trusted / "cases" / case / "prepared.json")
    baseline = prepared["official_baseline"]
    official = Path(prepared["official_repository"])
    identifier = read(trusted / "registered-images.json")["cases"][case]["instance_id"]
    project = Path(__file__).resolve().parents[2]
    checks = []
    for arm in ("W", "S", "O"):
        where = root / arm
        result = where / "export.json"
        if result.exists():
            checks.append(read(result))
            continue
        where.mkdir()
        repo = where / "repo"
        subprocess.run(
            [
                "git",
                "clone",
                "-q",
                "--no-local",
                "--no-checkout",
                str(official),
                str(repo),
            ],
            check=True,
        )
        subprocess.run(
            ["git", "-C", repo, "checkout", "-q", "--detach", baseline], check=True
        )
        subprocess.run(["git", "-C", repo, "remote", "remove", "origin"], check=True)
        assert git(repo, "rev-list", "--count", "HEAD") == "1" and not git(
            repo, "remote"
        )
        change = "WORKFLOW_BENCHMARK_TRANSPORT_CHECK.txt"
        with (repo / change).open("x") as f:
            f.write("Non-answer transport check. No implementation or test changes.\n")
        subprocess.run(["git", "-C", repo, "add", "--", change], check=True)
        subprocess.run(
            [
                "git",
                "-C",
                repo,
                "-c",
                "user.name=Workflow Benchmark",
                "-c",
                "user.email=benchmark@localhost",
                "commit",
                "-qm",
                "Transport check",
            ],
            check=True,
        )
        candidate = git(repo, "rev-parse", "HEAD")
        assert (
            git(repo, "rev-parse", "HEAD^") == baseline
            and git(repo, "diff", "--name-only", baseline, candidate) == change
        )
        save(
            where / "instances.json",
            [
                {
                    "instance_id": identifier,
                    "repository": str(repo),
                    "baseline": baseline,
                }
            ],
        )
        save(
            where / "results.json",
            [{"instance_id": identifier, "candidate": candidate}],
        )
        argv = [
            str(project / ".venv/bin/python"),
            "-B",
            "-m",
            "multi_agent",
            "benchmark",
            "export-featurebench",
            "--instances",
            str(where / "instances.json"),
            "--results",
            str(where / "results.json"),
        ]
        env = dict(
            os.environ, PYTHONPATH=str(project / "src"), PYTHONDONTWRITEBYTECODE="1"
        )
        with (where / "predictions.jsonl").open("xb") as f:
            subprocess.run(argv, cwd=project, stdout=f, env=env, check=True)
        prediction = read(where / "predictions.jsonl")
        assert (
            prediction["success"] is True
            and prediction["instance_id"] == identifier
            and prediction["model_patch"]
        )
        proof = {
            "arm": arm,
            "repo": str(repo),
            "baseline": baseline,
            "baseline_tree": git(repo, "rev-parse", baseline + "^{tree}"),
            "candidate": candidate,
            "git_dir_identity": [
                (repo / ".git").stat().st_dev,
                (repo / ".git").stat().st_ino,
            ],
            "predictions_sha256": hash_file(where / "predictions.jsonl"),
            "patch_sha256": hashlib.sha256(
                prediction["model_patch"].encode()
            ).hexdigest(),
            "changed_path": change,
            "export_argv": argv,
        }
        save(result, proof)
        checks.append(proof)
    assert len({tuple(r["git_dir_identity"]) for r in checks}) == 3
    for key in ("baseline", "baseline_tree", "predictions_sha256", "patch_sha256"):
        assert len({r[key] for r in checks}) == 1
    argv = [
        sys.executable,
        "-B",
        str(Path(__file__).with_name("official.py")),
        "--trusted",
        str(trusted),
        "grade",
        "--case",
        case,
        "--predictions",
        str(root / "S/predictions.jsonl"),
        "--run",
        label,
    ]
    code = subprocess.run(argv, check=False).returncode
    score_path = trusted / "grading" / label / "score.json"
    score = read(score_path) if score_path.is_file() else {}
    # This is a transfer self-test. A completed official negative control must show actual application.
    passed = (
        code == 0
        and score.get("verdict_available") is True
        and score.get("applied") is True
        and score.get("resolved") is False
    )
    save(
        root / "result.json",
        {
            "case": case,
            "label": label,
            "model_calls": 0,
            "independent_copies": checks,
            "single_official_grade_argv": argv,
            "grade_exit": code,
            "score": str(score_path),
            "completed": passed,
        },
    )
    if not passed:
        raise SystemExit(
            "Official non-answer transport self-test did not complete; see its score and grader log"
        )
    print(root / "result.json")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--trusted", type=Path, required=True)
    p.add_argument("--case", default="F01")
    p.add_argument("--run", required=True)
    args = p.parse_args()
    exercise(args.trusted.resolve(), args.case, args.run)
