"""Materialize and verify the paired public baselines before the first formal arm."""

import argparse
import time
from pathlib import Path

from arena import prepare
from cohort import digest, git, read, save, utc


def build(root, wait):
    expected = read(root / "registration.json")["protocol"]["case_order"]
    arms = {k: [] for k in "WSO"}
    logical = []
    for entry in expected:
        case = entry["case"]
        receipt = root / "trusted/cases" / case / "prepared.json"
        while not receipt.exists():
            if not wait:
                raise FileNotFoundError(receipt)
            time.sleep(5)
        a = prepare(root, case)
        if a["instance_id"] != entry["instance_id"]:
            raise RuntimeError("Prepared case differs from preregistration")
        for arm, group in arms.items():
            repo = Path(a["arms"][arm])
            if git(repo, "rev-parse", "HEAD").decode().strip() != a["baseline"]:
                raise ValueError(f"{case}/{arm} baseline differs")
            group.append(
                {
                    "instance_id": a["instance_id"],
                    "baseline": a["baseline"],
                    "repository": str(repo),
                }
            )
        logical.append(
            {
                k: a[k]
                for k in (
                    "case",
                    "instance_id",
                    "official_baseline",
                    "image_digest",
                    "baseline",
                    "tree",
                    "problem_sha256",
                    "test_kind",
                    "visible_command",
                )
            }
        )
        print(case, a["baseline"], a["test_kind"], flush=True)
    directory = root / "manifests"
    for key, value in [("logical", logical), *arms.items()]:
        save(directory / (key + ".json"), value)
    paths = sorted(directory.glob("*.json"))
    save(
        root / "baselines-seal.json",
        {"utc": utc(), "manifests": {p.name: digest(p.read_bytes()) for p in paths}},
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("--wait", action="store_true")
    args = p.parse_args()
    build(args.root.resolve(), args.wait)
