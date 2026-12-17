"""Exercise irreversible-dispatch crash windows and process cleanup with a local stand-in."""

import argparse
import fcntl
import shutil
import subprocess
import sys
import time
from pathlib import Path

from batch import connection, job_protocol, path_for, update
from cohort import active_protocol, read, register, save, utc
from ownership import identity

STUB = r"""
import json, os, signal, subprocess, sys, time
from pathlib import Path
j=json.loads(Path(sys.argv[1]).read_bytes())
s=Path(j["state_dir"])
with (s/"local-submissions").open("a") as f:
    f.write(str(os.getpid())+"\n")
if j.get("ignore_term_child"):
    child = subprocess.Popen([sys.executable,"-c",
        "import os,signal,sys,time;from pathlib import Path;signal.signal(signal.SIGTERM,signal.SIG_IGN);"
        "Path(sys.argv[1]).write_text(str(os.getpid()));time.sleep(40)",str(s/"ignoring-child")],
        start_new_session=True)
    signal.signal(signal.SIGTERM,lambda *_:sys.exit(0))
    time.sleep(40)
else:
    time.sleep(0.5)
Path(j["receipt"]).write_text(json.dumps({"arm":j["arm"],"status":"no_delivery","reason":"rehearsal","finished_epoch":time.time()}))
"""


def wait_for(condition, timeout=15):
    end = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > end:
            raise RuntimeError("Rehearsal condition timed out")
        time.sleep(0.02)


def main(root):
    root.mkdir(parents=True, exist_ok=False)
    cluster = root / "fixture-bin"
    source = Path(__file__).resolve().parent
    cluster.mkdir()
    for path in source.glob("*.py"):
        shutil.copy2(path, cluster / path.name)
    for script in ("workbench.py", "direct.py"):
        (cluster / script).write_text(STUB)
    register(root)
    db = connection(root)
    result = []
    for idx, scenario in enumerate(
        (
            "job_saved_before_sql",
            "forked_before_claim",
            "coordinator_after_claim",
            "early_parent_exit",
        )
    ):
        row = db.execute("SELECT * FROM attempts WHERE idx=?", (idx,)).fetchone()
        folder = path_for(root, row)
        state = folder / "state"
        state.mkdir(parents=True)
        start = time.time()
        job = {
            "state_dir": str(state),
            "receipt": str(folder / "delivery.json"),
            "python": sys.executable,
            "baseline": "0" * 40,
            "problem_statement": "local rehearsal",
            "protected_paths": [],
            **job_protocol(active_protocol(root), row["arm"]),
            "started_epoch": start,
            "deadline_epoch": start + (3 if scenario == "early_parent_exit" else 60),
            "workbench_src": str(source.parents[1] / "src"),
            "ignore_term_child": scenario == "early_parent_exit",
        }
        save(folder / "job.json", job)
        update(db, row, phase="reserved")
        gate = (folder / "bootstrap.lock").open("a+b")
        if scenario == "forked_before_claim":
            fcntl.flock(gate, fcntl.LOCK_EX)
        cmd = [
            sys.executable,
            "-B",
            str(cluster / "batch.py"),
            "worker",
            str(root),
            str(idx),
        ]
        proc = subprocess.Popen(cmd)
        if scenario == "forked_before_claim":
            wait_for(lambda folder=folder: (folder / "permit.json").exists())
            time.sleep(0.2)
            proc.kill()
            proc.wait()
            proc = subprocess.Popen(cmd)
            time.sleep(0.2)
            fcntl.flock(gate, fcntl.LOCK_UN)
        if scenario == "coordinator_after_claim":
            wait_for(lambda state=state: (state / "local-submissions").exists())
            proc.kill()
            proc.wait()
            proc = subprocess.Popen(cmd)
        if scenario == "early_parent_exit":
            wait_for(lambda state=state: (state / "ignoring-child").exists())
            child = identity(int((state / "ignoring-child").read_text()))
            assert child
        assert proc.wait(timeout=18) == 0
        gate.close()
        assert len((state / "local-submissions").read_text().splitlines()) == 1
        final = db.execute("SELECT * FROM attempts WHERE idx=?", (idx,)).fetchone()
        assert final["phase"] == "sealed" and final["started"] == start
        if scenario == "early_parent_exit":
            assert identity(child[0]) != child, "Surviving child escaped cleanup"
        result.append(
            {
                "scenario": scenario,
                "standin_invocations": 1,
                "native_calls": 0,
                "durable_claim": read(folder / "dispatch-claim.json"),
                "terminal": read(folder / "terminal.json"),
            }
        )
    save(root / "result.json", {"time": utc(), "checks": result, "paid_model_calls": 0})


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    main(p.parse_args().root.resolve())
