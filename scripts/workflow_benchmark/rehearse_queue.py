"""No-model self-check for the durable queue, public checks, exporter and bounds."""

import argparse
import json
import sys
import time
from pathlib import Path

from arena import prepare, sandbox_test
from batch import connection, export, finalize, path_for, update
from cohort import digest, git, register, save, utc


def sample(repo, path, value):
    (repo / path).write_text(value)
    git(repo, "add", "-f", "--", path)
    git(
        repo,
        "-c",
        "user.name=Benchmark",
        "-c",
        "user.email=rehearsal@localhost",
        "commit",
        "-qm",
        "Ordinary edit",
    )
    return git(repo, "rev-parse", "HEAD").decode().strip()


def run(root, source):
    root.mkdir(parents=True, exist_ok=False)
    register(root)
    db = connection(root)
    assert db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 36
    official = root / "trusted/cases/F01"
    original = official / "clean"
    original.mkdir(parents=True)
    git(original, "init", "-q")
    base = sample(original, "example.py", "VALUE = 1\n")
    problem = official / "problem.txt"
    problem.write_text("Change VALUE to 2.")
    save(
        official / "prepared.json",
        {
            "official_repository": str(original),
            "official_baseline": base,
            "black_box": True,
            "image_digest": "sha256:" + "1" * 64,
            "problem_file": str(problem),
        },
    )
    prepared = prepare(root, "F01")
    private = root / "test-private.txt"
    private.write_text("Synthetic inaccessible content.")
    for name in prepared["arms"].values():
        repo = Path(name)
        assert git(repo, "rev-parse", "HEAD").decode().strip() == prepared["baseline"]
        assert not git(repo, "remote").strip()
        assert git(repo, "rev-list", "--all", "--count").strip() == b"2"
        assert (
            sandbox_test(
                repo,
                prepared["visible_command"],
                Path(prepared["settings"]["test_libraries"]),
            )[0]
            == 0
        )
        code, _ = sandbox_test(
            repo,
            [
                prepared["visible_command"][0],
                "-ISB",
                "-c",
                "from pathlib import Path;Path("
                + repr(str(private))
                + ").read_bytes()",
            ],
            Path(prepared["settings"]["test_libraries"]),
        )
        assert code != 0, "arm public command read trusted file"
    (root / "software/checkout").mkdir(parents=True)
    (root / "software/checkout/src").symlink_to(source)
    save(root / "release.json", {"python": sys.executable})
    checks = []
    for index, scenario in enumerate(("valid", "protected", "deadline")):
        row = db.execute("SELECT * FROM attempts WHERE idx=?", (index,)).fetchone()
        folder = path_for(root, row)
        repo = Path(prepared["arms"][row["arm"]])
        state = folder / "state"
        state.mkdir(parents=True)
        job = {
            "state_dir": str(state),
            "protected_paths": prepared["protected_paths"],
            "repo": str(repo),
            "problem_statement": problem.read_text(),
            "arm": row["arm"],
            "baseline": prepared["baseline"],
        }
        save(folder / "job.json", job)
        changed = ".multi-agent/rules.yaml" if scenario == "protected" else "example.py"
        cand = sample(repo, changed, "VALUE = 2\n")
        # Exercise a genuine overrun. Its completion precedes this observation.
        start = time.time() - (102 if scenario == "deadline" else 0)
        deadline = start + 100
        delivered = start + (101 if scenario == "deadline" else 0)
        save(
            folder / "delivery.json",
            {
                "status": "delivered",
                "candidate": cand,
                "arm": row["arm"],
                "delivered_epoch": delivered,
                "finished_epoch": delivered,
            },
        )
        update(db, row, started=start, deadline=deadline, phase="running")
        row = db.execute("SELECT * FROM attempts WHERE idx=?", (index,)).fetchone()
        finalize(root, row, db)
        row = db.execute("SELECT * FROM attempts WHERE idx=?", (index,)).fetchone()
        assert (row["candidate"] == cand) == (scenario == "valid")
        predicted = export(root, row)
        record = json.loads(predicted.read_bytes())
        assert record["success"] is (scenario == "valid")
        assert record["instance_id"] == prepared["instance_id"]
        assert ".multi-agent" not in record["model_patch"]
        assert not (folder / "first-native-request.json").exists()
        checks.append(
            {
                "scenario": scenario,
                "arm": row["arm"],
                "cause": row["cause"],
                "patch_sha256": digest(record["model_patch"].encode()),
                "success": record["success"],
            }
        )
    db.close()
    reopened = connection(root)
    assert (
        reopened.execute(
            "SELECT COUNT(*) FROM attempts WHERE phase='sealed'"
        ).fetchone()[0]
        == 3
    )
    assert (
        reopened.execute(
            "SELECT COUNT(*) FROM attempts WHERE phase='waiting'"
        ).fetchone()[0]
        == 33
    )
    save(
        root / "result.json",
        {
            "time": utc(),
            "paid_model_calls": 0,
            "reopened_rows": 36,
            "equal_starts": 3,
            "private_read_rejected_in_arms": 3,
            "dispatch_receipt_without_model": False,
            "export_checks": checks,
        },
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    args = parser.parse_args()
    run(args.root.resolve(), Path(__file__).resolve().parents[2] / "src")
