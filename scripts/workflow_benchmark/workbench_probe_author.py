"""Materialize and execute a model-authored public regression with the frozen read-only checker."""

import argparse
import asyncio
import hashlib
import io
import json
import sys
import tarfile
from pathlib import Path

from cohort import git, save


def export_source(repo, candidate, destination, *, public_only=False):
    destination.mkdir(mode=0o700)
    with tarfile.open(
        fileobj=io.BytesIO(git(repo, "archive", "--format=tar", candidate))
    ) as archive:
        members = None
        if public_only:
            # Read-only model tools follow symlinks. Only expose regular, committed public files.
            members = [
                m
                for m in archive
                if (m.isfile() or m.isdir())
                and not {".git", ".multi-agent"}.intersection(Path(m.name).parts)
            ]
        archive.extractall(destination, members=members, filter="data")


def program(value):
    if (
        not isinstance(value, dict)
        or set(value) != {"python"}
        or not isinstance(value["python"], str)
    ):
        raise ValueError("expected one Python behavior observation")
    code = value["python"]
    if not code.strip() or len(code.encode()) > 24 * 1024:
        raise ValueError("behavior observation is empty or too large")
    compile(code, "public-probe", "exec")
    return code


def authored_probe(bench, entry, failure, member, facts):
    from workbench import SONNET, require
    from workbench_behavior import file_hash

    from multi_agent.adapters.project_planner import _run_project_turn
    from multi_agent.core.planning import PlanningRequest

    tag = hashlib.sha256(
        (failure.integration_id + failure.review["round_id"]).encode()
    ).hexdigest()[:32]
    root = bench.data / ("behavior-author-" + tag)
    root.mkdir(mode=0o700)
    ctx = root / "context"
    ctx.mkdir(mode=0o700)
    export_source(bench.repo, failure.candidate, ctx / "source")
    save(
        ctx / "planning-input.json",
        {
            "original_card": member["task_input"]["card"],
            "candidate": failure.candidate,
            "current_findings": facts,
            "stage_id": entry["stage_id"],
        },
    )
    prompt = (
        "Design one small executable public regression for the verified blocking findings in planning-input.json. "
        "Inspect candidate source under source/. Return Python defining observe(), which calls the public "
        "behavior and returns a nonempty list of {name,expected,actual} JSON records. Include a positive "
        "control and the reported failing behavior. Use immutable simple expected values derived from the "
        "frozen card. Do not inspect source text, commit IDs, time, environment or write any files. "
        "An exception is an observation only when caught from the specific public call. "
        "Do not implement a solution. The host will run the same bytes in its public sandbox before and "
        "after repair, and the independent reviewer will see the program and results."
    )
    source, error, runtime = asyncio.run(
        _run_project_turn(
            PlanningRequest("claude", *SONNET[1:]),
            executable=bench.job["claude_bin"],
            timeout=bench.remaining(),
            grace=2,
            cwd=ctx,
            log_dir=root / "logs",
            prompt=prompt,
            output_schema={
                "type": "object",
                "additionalProperties": False,
                "required": ["python"],
                "properties": {"python": {"type": "string"}},
            },
            parse_output=program,
            role="targeted public regression",
        )
    )
    save(
        root / "author.json",
        {
            "runtime": runtime,
            "error": error,
            "prompt": prompt,
            "candidate": failure.candidate,
            "role": SONNET,
        },
    )
    require(
        source is not None and error is None,
        "original actor did not deliver an executable public probe",
    )
    test = root / "observe.py"
    test.write_text(source)
    options = freeze_public_runtime(bench, root)
    wrapper = Path(__file__).resolve()
    return {
        "stage_id": entry["stage_id"],
        "argv": [
            str(bench.job["python"]),
            str(wrapper),
            "--program",
            str(test),
            "--runtime",
            str(options),
        ],
        "sha256": file_hash(wrapper),
        "files": {str(test): file_hash(test), str(options): file_hash(options)},
        "review_program": str(test),
        "finding_ids": [f["id"] for f in facts],
    }


def freeze_public_runtime(bench, root):
    from workbench import require

    from multi_agent.cli.scratch_checks import capture_scratch_runtime

    rule = bench.job["visible_command"]
    paths = bench.job.get(
        "behavior_runtime_read_paths", bench.job["runtime_read_paths"]
    )
    require(
        bool(paths)
        and all(
            Path(p).is_absolute()
            and not Path(p).resolve().is_relative_to(bench.repo)
            and not bench.repo.is_relative_to(Path(p).resolve())
            for p in paths
        ),
        "behavior runtime roots must be frozen absolute paths outside the source repository",
    )
    runtime = capture_scratch_runtime(rule[0], tuple(paths))
    denied = [Path(path).resolve() for path in bench.job["forbidden_runtime_paths"]]
    require(
        not any(
            Path(p).resolve().is_relative_to(d) or d.is_relative_to(Path(p).resolve())
            for p in runtime["runtime_read_paths"]
            for d in denied
        ),
        "public probe runtime meets a deny path",
    )
    options = root / "runtime.json"
    save(options, {**runtime, "forbidden_runtime_paths": list(map(str, denied))})
    return options


def main():
    from direct import public_test

    from multi_agent.cli.scratch_checks import capture_scratch_runtime

    p = argparse.ArgumentParser()
    for name in ("program", "runtime", "repo", "output"):
        p.add_argument("--" + name, type=Path, required=True)
    p.add_argument("--candidate", required=True)
    args = p.parse_args()
    runtime = json.loads(args.runtime.read_bytes())
    folder = args.output.resolve().parent
    source = folder / "source"
    export_source(args.repo, args.candidate, source)
    denied = runtime.pop("forbidden_runtime_paths", [])
    if (
        capture_scratch_runtime(runtime["python"], tuple(runtime["runtime_read_paths"]))
        != runtime
    ):
        raise ValueError("registered behavior runtime changed")
    libraries = list(runtime["runtime_read_paths"])[1:]
    code = (
        "import json,sys\nsys.path[:0] = [sys.argv[1], *"
        + repr(libraries)
        + "]\n"
        + args.program.read_text()
        + "\nprint('PUBLIC_OBSERVATIONS='+json.dumps(observe(),allow_nan=False))\n"
    )
    command = [runtime["python"], "-ISB", "-c", code, str(source)]
    # Use exactly the benchmark's public-test Seatbelt, including its subprocess, Git, network and tmp rules.
    check = public_test(
        {
            "visible_command": command,
            "runtime_read_paths": runtime["runtime_read_paths"],
            "forbidden_runtime_paths": denied,
        },
        source,
        120,
    )
    save(folder / "execution.json", {**check, "argv": command})
    if check["exit_code"] != 0 or check["truncated"]:
        raise ValueError(
            "public observation program did not complete with valid results"
        )
    lines = [
        line.removeprefix("PUBLIC_OBSERVATIONS=")
        for line in check["output"].splitlines()
        if line.startswith("PUBLIC_OBSERVATIONS=")
    ]
    if len(lines) != 1:
        raise ValueError("expected exactly one public observation document")
    rows = json.loads(lines[0])
    if (
        not isinstance(rows, list)
        or not rows
        or any(
            not isinstance(row, dict)
            or set(row) != {"name", "expected", "actual"}
            or not isinstance(row["name"], str)
            or not row["name"].strip()
            for row in rows
        )
    ):
        raise ValueError("invalid public behavior observations")
    for row in rows:
        row["passed"] = json.dumps(row["actual"], sort_keys=True) == json.dumps(
            row["expected"], sort_keys=True
        )
    passed = all(row["passed"] for row in rows)
    save(args.output, {"candidate": args.candidate, "passed": passed, "checks": rows})
    return 0 if passed else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, TypeError, ValueError, RuntimeError) as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(2)
