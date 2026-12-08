"""Durable, serial worker for the registered FeatureBench arms."""

import argparse
import fcntl
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from arena import prepare
from cohort import digest, driver_directory, git, read, save, utc
from native_usage import first_event, summarize
from ownership import identity, reap, track
from score_identity import verified_score
from whole_task_delivery import MODE, publications

HERE = Path(__file__).resolve().parent


def connection(root):
    db = sqlite3.connect(root / "queue.sqlite3", timeout=10)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA synchronous=FULL")
    db.execute("""CREATE TABLE IF NOT EXISTS attempts (
         idx INTEGER PRIMARY KEY, case_id TEXT, arm TEXT, phase TEXT DEFAULT 'waiting',
         started REAL, deadline REAL, ended REAL, candidate TEXT, cause TEXT,
         grade TEXT, resolved INTEGER, UNIQUE(case_id,arm))""")
    entries = read(root / "registration.json")["protocol"]["case_order"]
    for case_index, entry in enumerate(entries):
        for index, arm in enumerate(entry["order"]):
            db.execute(
                "INSERT OR IGNORE INTO attempts(idx,case_id,arm) VALUES(?,?,?)",
                (3 * case_index + index, entry["case"], arm),
            )
    db.commit()
    return db


def update(db, row, **values):
    columns = ", ".join(k + "=?" for k in values)
    db.execute(
        f"UPDATE attempts SET {columns} WHERE idx=?", (*values.values(), row["idx"])
    )
    db.commit()


def path_for(root, row):
    return root / "runs" / row["case_id"] / row["arm"]


def status(root, db):
    rows = db.execute("SELECT * FROM attempts ORDER BY idx").fetchall()
    active = [r for r in rows if r["phase"] == "running"]
    checkpoints = []
    for row in rows:
        if row["arm"] == "W" and row["candidate"]:
            terminal = path_for(root, row) / "terminal.json"
            if terminal.is_file() and (owner := read(terminal).get("whole_task")):
                checkpoints.append(owner)
    ack = [
        r for r in rows if (path_for(root, r) / "first-native-request.json").is_file()
    ]
    snapshot = {
        "registered": len(rows),
        "official_scored": sum(r["phase"] == "done" for r in rows),
        "missing_official_score": sum(r["phase"] == "missing_score" for r in rows),
        "native_dispatched": len(ack),
        "scoreable_owner_deliveries": len(checkpoints),
        "publicly_verified_owner_deliveries": sum(
            r["verification"] == "passed" for r in checkpoints
        ),
        "independently_signed_owner_deliveries": sum(
            r["review"] == "signed" for r in checkpoints
        ),
        "running": [
            {"case": r["case_id"], "arm": r["arm"], "native_confirmed": r in ack}
            for r in active
        ],
        "awaiting_start": sum(r["phase"] in ("waiting", "reserved") for r in rows),
        "sealed_awaiting_grade": sum(r["phase"] == "sealed" for r in rows),
    }
    target = root / "status.json"
    if not target.exists() or read(target).get("counts") != snapshot:
        save(target, {"utc": utc(), "counts": snapshot})
    return snapshot


def official(root, *args, log):
    release = root / "release.json"
    driver = read(release).get("official_driver") if release.is_file() else None
    with log.open("ab") as out:
        return subprocess.run(
            [
                sys.executable,
                "-B",
                driver or str(HERE / "official.py"),
                "--trusted",
                str(root / "trusted"),
                *args,
            ],
            stdout=out,
            stderr=subprocess.STDOUT,
            check=False,
        ).returncode


def invalid_candidate(job, candidate):
    if not isinstance(candidate, str) or not re.fullmatch(r"[a-f0-9]{40}", candidate):
        return "invalid_candidate_identifier"
    repo = Path(job["repo"])
    try:
        git(repo, "merge-base", "--is-ancestor", job["baseline"], candidate)
    except subprocess.CalledProcessError:
        return "candidate_baseline_mismatch"
    protected = [path.removesuffix("/**") for path in job["protected_paths"]]
    if protected and git(
        repo, "diff", "--name-only", "-z", job["baseline"], candidate, "--", *protected
    ):
        return "protected_content_changed"
    if not git(repo, "diff", "--name-only", "-z", job["baseline"], candidate):
        return "empty_candidate_diff"
    return None


def finalize(root, row, db):
    folder = path_for(root, row)
    job = read(folder / "job.json")
    terminal = folder / "terminal.json"
    if job.get("workflow_mode") == MODE and terminal.is_file():
        prior = read(terminal)
        if prior["deadline_epoch"] != row["deadline"]:
            raise ValueError("Whole-task terminal belongs to another clock")
        if row["phase"] == "running":
            # Recover a crash after the durable terminal write, before the SQLite commit.
            update(
                db,
                row,
                phase="sealed",
                ended=row["started"] + prior["delivery_wall_seconds"],
                candidate=prior["candidate"],
                cause=prior["reason"],
            )
        return
    first_event(folder, job)
    receipt = folder / "delivery.json"
    outcome = read(receipt) if receipt.is_file() else {}
    receipt_stat = receipt.stat() if receipt.is_file() else None
    # The private driver publishes by atomic replace. On APFS rename leaves
    # mtime untouched but advances inode ctime at publication.
    publication_ns = (
        max(receipt_stat.st_ctime_ns, receipt_stat.st_mtime_ns)
        if receipt_stat is not None
        else None
    )
    candidate = outcome.get("candidate")
    reason = outcome.get("reason")
    deadline = row["deadline"]
    numerator, denominator = deadline.as_integer_ratio()
    deadline_ns = numerator * 1_000_000_000 // denominator
    stopped_at = time.time()
    whole_task = None
    rejected = []
    if job.get("workflow_mode") == MODE and row["arm"] == "W":
        candidate = None
        attempted = set()
        for record in publications(job, row["started"], deadline, rejected=rejected):
            sha = record["candidate"]
            if sha in attempted:
                continue
            attempted.add(sha)
            issue = invalid_candidate(job, sha)
            if not issue:
                try:
                    # Selection includes the same frozen exporter and masked apply
                    # check used for grading. A bad child cannot erase its parent.
                    export(root, dict(row) | {"candidate": sha}, whole_task=record)
                except InvalidDelivery as error:
                    issue = str(error)
            if not issue:
                candidate, whole_task = sha, record
                break
            rejected.append(
                {"candidate": sha, "reason": issue, "receipt": record["receipt"]}
            )
        if not outcome:
            reason = (
                "deadline"
                if time.time() >= deadline
                else "driver_stopped_without_terminal_receipt"
            )
        elif not candidate:
            reason = reason or "no_scoreable_owner_delivery"
    elif outcome.get("status") != "delivered" or not candidate:
        candidate = None
        reason = reason or (
            "deadline" if time.time() >= deadline else "missing_delivery"
        )
    elif (
        outcome.get("delivered_epoch", receipt_stat.st_mtime) > deadline
        or receipt_stat.st_mtime < row["started"]
        or publication_ns > deadline_ns
    ):
        candidate, reason = None, "candidate_sealed_outside_deadline"
    elif issue := invalid_candidate(job, candidate):
        candidate, reason = None, issue
    finish = min(
        deadline,
        publication_ns / 1_000_000_000 if publication_ns is not None else stopped_at,
    )
    finish = max(finish, row["started"])
    save(folder / "usage.json", summarize(Path(job["state_dir"]), row["arm"]))
    evidence = (folder / "first-native-request.json").is_file()
    save(
        folder / "terminal.json",
        {
            "observed_at": utc(),
            "candidate": candidate,
            "reason": reason,
            "native_request_confirmed": evidence,
            "deadline_epoch": deadline,
            "deadline_ns": deadline_ns,
            "receipt_mtime_ns": receipt_stat.st_mtime_ns
            if receipt_stat is not None
            else None,
            "receipt_ctime_ns": receipt_stat.st_ctime_ns
            if receipt_stat is not None
            else None,
            "receipt_publication_ns": publication_ns,
            "delivery_wall_seconds": finish - row["started"],
            "receipt": str(receipt) if receipt.exists() else None,
            **(
                {"whole_task": whole_task, "rejected_candidates": rejected}
                if job.get("workflow_mode") == MODE
                else {}
            ),
        },
    )
    update(db, row, phase="sealed", ended=finish, candidate=candidate, cause=reason)


def create_job(root, row, folder):
    existing = folder / "job.json"
    if existing.exists():
        # A coordinator can die after the atomic job write, before SQLite is
        # updated. No provider has permission to start in the reserved state.
        return read(existing)
    arena = read(root / "trusted/cases" / row["case_id"] / "arenas.json")
    settings = read(root / "release.json")
    repo = Path(arena["arms"][row["arm"]])
    if git(repo, "rev-parse", "HEAD").decode().strip() != arena["baseline"] or git(
        repo, "status", "--porcelain"
    ):
        raise ValueError("Arm changed after its baseline was sealed")
    statement = (repo.parent / "problem.txt").read_bytes()
    if digest(statement) != arena["problem_sha256"]:
        raise ValueError("Problem changed after official preparation")
    limit = read(root / "registration.json")["protocol"]["deadline_seconds"]
    clock = folder / "clock.json"
    if not clock.is_file():
        started = time.time()
        save(clock, {"started_epoch": started, "deadline_epoch": started + limit})
    window = read(clock)
    start = window["started_epoch"]
    if window["deadline_epoch"] != start + limit:
        raise ValueError("Previously registered clock window differs")
    keys = (
        "baseline",
        "visible_command",
        "protected_paths",
        "runtime_read_paths",
        "tool_directories",
        "forbidden_runtime_paths",
    )
    job = {k: arena[k] for k in keys}
    job.update(
        repo=str(repo),
        state_dir=str(folder / "state"),
        receipt=str(folder / "delivery.json"),
        arm=row["arm"],
        problem_statement=statement.decode("utf-8"),
        started_epoch=start,
        deadline_epoch=start + limit,
        python=settings["python"],
        workbench_src=str(root / "software/checkout/src"),
        codex_bin=settings["codex_bin"],
        claude_bin=settings["claude_bin"],
    )
    if row["arm"] == "W":
        protocol = read(root / "registration.json")["protocol"].get("W", {})
        if "workflow_mode" in protocol:
            job["workflow_mode"] = protocol["workflow_mode"]
            job["whole_task_roles"] = protocol["whole_task_roles"]
    from isolation import provider_bins

    job.update(provider_bins(job))
    save(existing, job)
    return job


def bootstrap(root, index):
    db = connection(root)
    row = db.execute("SELECT * FROM attempts WHERE idx=?", (index,)).fetchone()
    folder = path_for(root, row)
    with (folder / "bootstrap.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        mark = folder / "dispatch-claim.json"
        if mark.exists() or row["phase"] != "running":
            return
        permit = read(folder / "permit.json")
        job = read(folder / "job.json")
        if (
            permit["job_sha256"] != digest((folder / "job.json").read_bytes())
            or job["deadline_epoch"] != row["deadline"]
        ):
            raise ValueError("Dispatch handoff identity mismatch")
        if time.time() >= row["deadline"]:
            return
        owner = identity(os.getpid())
        if owner is None:
            raise RuntimeError("Cannot identify native driver owner")
        # The next exec retains our PID. No provider CLI is allowed to spawn
        # before both the queue authorization and the unique claim are durable.
        save(mark, {**permit, "owner": owner, "claimed_utc": utc()})
    db.close()
    env = dict(
        os.environ,
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONNOUSERSITE="1",
        PYTHONPATH=job["workbench_src"],
    )
    os.execve(
        job["python"],
        [job["python"], "-B", permit["driver"], str(folder / "job.json")],
        env,
    )


def worker(root, index):
    db = connection(root)
    row = db.execute("SELECT * FROM attempts WHERE idx=?", (index,)).fetchone()
    folder = path_for(root, row)
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / "worker.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        row = db.execute("SELECT * FROM attempts WHERE idx=?", (index,)).fetchone()
        if row["phase"] not in ("running", "reserved"):
            return
        job = create_job(root, row, folder)
        permit = {
            "idx": index,
            "job_sha256": digest((folder / "job.json").read_bytes()),
            "driver": str(
                HERE / ("workbench.py" if row["arm"] == "W" else "direct.py")
            ),
        }
        if (folder / "permit.json").is_file() and read(
            folder / "permit.json"
        ) != permit:
            raise ValueError("Existing permit differs")
        save(folder / "permit.json", permit)
        update(
            db,
            row,
            phase="running",
            started=job["started_epoch"],
            deadline=job["deadline_epoch"],
        )
        claim = folder / "dispatch-claim.json"
        process = None
        if not claim.exists() and time.time() < job["deadline_epoch"]:
            with (folder / "driver.log").open("ab") as log:
                process = subprocess.Popen(
                    [
                        sys.executable,
                        "-B",
                        str(Path(__file__).resolve()),
                        "bootstrap",
                        str(root),
                        str(index),
                    ],
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    start_new_session=True,
                )
            # Two coordinators recovering a fork-before-claim both use the
            # same bootstrap lock. Only the process owning the first claim runs.
            while not claim.exists() and process.poll() is None:
                time.sleep(0.05)
            if not claim.exists() and time.time() < job["deadline_epoch"]:
                raise RuntimeError(
                    "Bootstrap ended before its durable claim. See driver.log."
                )
        if claim.is_file():
            owner = read(claim)["owner"]
            while identity(owner[0]) == owner:
                track(folder, owner)
                first_event(folder, job)
                status(root, db)
                remaining = job["deadline_epoch"] - time.time()
                if remaining <= 0:
                    break
                if process is not None:
                    process.poll()
                time.sleep(min(1, remaining))
            reap(folder, owner)
        if process:
            process.wait(timeout=5)
        row = db.execute("SELECT * FROM attempts WHERE idx=?", (index,)).fetchone()
        finalize(root, row, db)
        status(root, db)


class InvalidDelivery(Exception):
    """Candidate data cannot be submitted to the official text patch protocol."""


def export(root, row, *, whole_task=None):
    folder = path_for(root, row)
    target = folder / "predictions.jsonl"
    prep = read(root / "trusted/cases" / row["case_id"] / "arenas.json")
    ident = prep["instance_id"]
    instances = [
        {
            "instance_id": ident,
            "repository": prep["arms"][row["arm"]],
            "baseline": prep["baseline"],
        }
    ]
    results = [{"instance_id": ident, "candidate": row["candidate"]}]
    env = dict(
        os.environ,
        PYTHONPATH=str(root / "software/checkout/src"),
        PYTHONDONTWRITEBYTECODE="1",
    )
    common = [
        read(root / "release.json")["python"],
        "-B",
        "-m",
        "multi_agent",
        "benchmark",
        "export-featurebench",
    ]
    with tempfile.TemporaryDirectory(prefix="export-", dir=folder) as temp:
        stage = Path(temp)
        save(stage / "instances.json", instances)
        save(stage / "results.json", results)
        cmd = [
            *common,
            "--instances",
            str(stage / "instances.json"),
            "--results",
            str(stage / "results.json"),
        ]
        exported = subprocess.run(
            cmd, cwd=stage, env=env, capture_output=True, check=False
        )
    if exported.returncode:
        (folder / "export-error.log").write_bytes(exported.stderr)
        if row["candidate"] and exported.returncode == 2:
            raise InvalidDelivery("Workbench exporter rejected the committed candidate")
        raise RuntimeError(
            f"Exporter failed with {exported.returncode}. See {folder}/export-error.log"
        )
    raw = exported.stdout
    prediction = json.loads(raw)
    if prediction["instance_id"] != ident:
        raise ValueError("Unexpected instance in exporter output")
    patch = prediction["model_patch"].encode()
    if patch:
        # Workbench rules are absent from this masked clone.
        apply = subprocess.run(
            ["git", "-C", prep["official_repository"], "apply", "--check", "-"],
            input=patch,
            capture_output=True,
            check=False,
        )
        if apply.returncode:
            (folder / "unapplicable.patch").write_bytes(patch)
            (folder / "apply-error.log").write_bytes(apply.stderr)
            raise InvalidDelivery(
                "Exported patch does not apply to the official masked baseline"
            )
    terminal = folder / "terminal.json"
    if whole_task is None and row["candidate"] and terminal.is_file():
        whole_task = read(terminal).get("whole_task")
    canonical = {
        "sha256": digest(raw),
        "patch_sha256": digest(patch),
        "nonempty": bool(patch),
        "candidate": row["candidate"],
        "baseline": prep["baseline"],
        "instance_id": ident,
        "arm": row["arm"],
        "repository": prep["arms"][row["arm"]],
        **({"whole_task": whole_task} if whole_task is not None else {}),
    }
    files = [
        target,
        folder / "instances.json",
        folder / "results.json",
        folder / "export.json",
    ]
    if all(p.is_file() for p in files):
        try:
            prior = read(files[3])
            if (
                target.read_bytes() == raw
                and read(files[1]) == instances
                and read(files[2]) == results
                and all(prior.get(k) == v for k, v in canonical.items())
            ):
                return target
        except (OSError, ValueError):
            pass
    old = [p for p in files if p.exists()]
    if old:
        preserved = Path(tempfile.mkdtemp(prefix="prior-export-", dir=folder))
        for path in old:
            path.rename(preserved / path.name)
    save(files[1], instances)
    save(files[2], results)
    target.write_bytes(raw)
    save(
        files[3],
        {
            **canonical,
            "replay_argv": [
                *common,
                "--instances",
                str(files[1]),
                "--results",
                str(files[2]),
            ],
        },
    )
    return target


def grade(root, row, db):
    folder = path_for(root, row)
    try:
        prediction = export(root, row)
    except InvalidDelivery as error:
        save(
            folder / "invalid-delivery.json",
            {"candidate": row["candidate"], "reason": str(error), "utc": utc()},
        )
        update(db, row, candidate=None, cause="invalid_delivery")
        row = db.execute("SELECT * FROM attempts WHERE idx=?", (row["idx"],)).fetchone()
        prediction = export(root, row)
    for attempt in (1, 2):
        label = f"formal-{row['case_id']}-{row['arm']}-{attempt}"
        target = root / "trusted/grading" / label / "score.json"
        if not target.is_file() and not target.parent.exists():
            official(
                root,
                "grade",
                "--case",
                row["case_id"],
                "--predictions",
                str(prediction),
                "--run",
                label,
                log=folder / "grader.log",
            )
        if target.is_file():
            try:
                value = verified_score(root, row, prediction, label)
            except (ValueError, KeyError, OSError) as error:
                save(
                    folder / f"grader-{attempt}-identity-error.json",
                    {"cause": str(error), "label": label},
                )
                value = None
            if value is not None:
                update(
                    db,
                    row,
                    phase="done",
                    grade=str(target),
                    resolved=int(value["resolved"]),
                )
                return
        # Even an interrupted invocation that created a directory consumes its
        # grader attempt. Never replace an archived attempt or change its patch.
    update(db, row, phase="missing_score", grade=None, resolved=None)


def supervise(root):
    db = connection(root)
    amendment = root / "operations/quota-routing-20261201/policy.json"
    quota_order = amendment.is_file()
    worker_script = Path(__file__).resolve()
    if quota_order:
        from quota_order import choose

        worker_script = root / "software/checkout/scripts/workflow_benchmark/batch.py"
    with (root / "supervisor.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        while True:
            rows = db.execute(
                "SELECT * FROM attempts WHERE phase NOT IN ('done','missing_score') ORDER BY idx"
            ).fetchall()
            if not rows:
                return
            if quota_order:
                row = choose(root, rows)
                if row is None:
                    time.sleep(10)
                    continue
            else:
                row = rows[0]
            folder = path_for(root, row)
            case = row["case_id"]
            if row["phase"] == "waiting":
                if not (root / "trusted/cases" / case / "prepared.json").exists():
                    rc = official(
                        root, "prepare", "--case", case, log=root / "prepare.log"
                    )
                    if rc:
                        raise RuntimeError(
                            f"Official black-box preparation failed for {case}"
                        )
                prepare(root, case)
                update(db, row, phase="reserved")
            elif row["phase"] in ("reserved", "running"):
                # Wait for the independent worker; it survives a lost supervisor.
                rc = subprocess.run(
                    [
                        sys.executable,
                        "-B",
                        str(worker_script),
                        "worker",
                        str(root),
                        str(row["idx"]),
                    ],
                    start_new_session=True,
                    check=False,
                ).returncode
                if rc:
                    raise RuntimeError(
                        f"Worker exited with {rc}. Inspect {folder} before recovery."
                    )
            elif row["phase"] == "sealed":
                grade(root, row, db)
                status(root, db)
                subprocess.run(
                    [sys.executable, "-B", str(HERE / "report.py"), str(root)],
                    check=True,
                )
                case_pending = db.execute(
                    "SELECT 1 FROM attempts WHERE case_id=? AND phase NOT IN ('done','missing_score') LIMIT 1",
                    (case,),
                ).fetchone()
                if case_pending is None:
                    rc = official(
                        root, "release", "--case", case, log=root / "prepare.log"
                    )
                    if rc:
                        raise RuntimeError(
                            f"Finish releasing this batch's {case} image before continuing"
                        )
            else:
                raise ValueError(row["phase"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=("init", "worker", "bootstrap", "run", "status")
    )
    parser.add_argument("root", type=Path)
    parser.add_argument("index", type=int, nargs="?")
    args = parser.parse_args()
    root = args.root.resolve()
    if args.action not in ("init", "status") and (root / "release.json").is_file():
        frozen = driver_directory(root) / "batch.py"
        if frozen.resolve() != Path(__file__).resolve():
            python = read(root / "release.json")["python"]
            os.execv(python, [python, "-B", str(frozen), *sys.argv[1:]])
    if args.action in ("init", "status"):
        db = connection(root)
        print(json.dumps(status(root, db), ensure_ascii=False))
    elif args.action in ("worker", "bootstrap"):
        (worker if args.action == "worker" else bootstrap)(root, args.index)
    else:
        try:
            supervise(root)
        except Exception as exc:
            save(
                root / "supervisor-error.json",
                {"utc": utc(), "failure": f"{type(exc).__name__}: {exc}"},
            )
            raise
