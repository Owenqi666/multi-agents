"""Launch one independent macOS user service and keep recoverable batch evidence."""

import argparse
import json
import os
import plistlib
import subprocess
import sys
import time
from pathlib import Path

from cohort import digest, driver_directory, read, save, utc

LABEL = "local.multiagent.featurebench."
HERE = Path(__file__).resolve().parent


def preflight(root):
    cli = read(root / "cli-environment.json")["providers"]
    checks = {}
    for key, flags in (
        ("codex", ["login", "status"]),
        ("claude", ["auth", "status", "--json"]),
    ):
        result = subprocess.run(
            [cli[key]["binary"], *flags], capture_output=True, text=True, check=False
        )
        checks[key] = {
            "version": cli[key]["version"],
            "exit": result.returncode,
            "reported_login": False,
        }
        if result.returncode == 0:
            checks[key]["reported_login"] = (
                bool(json.loads(result.stdout).get("loggedIn"))
                if key == "claude"
                else "Logged in" in result.stdout + result.stderr
            )
    data = {
        "checked_utc": utc(),
        "checks": checks,
        "paid_calls": 0,
        "registration_sha256": digest((root / "registration.json").read_bytes()),
        "python": sys.executable,
        "uid": os.getuid(),
        "pid": os.getpid(),
    }
    save(root / "service-preflight.json", data)
    if not all(value["reported_login"] for value in checks.values()):
        raise RuntimeError(
            "Service context cannot access the registered provider login"
        )


def dispatch(root):
    env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1")
    start = root / "release.json"
    if not start.exists():
        preflight(root)
        return
    release = read(start)
    if release["registration_sha256"] != digest(
        (root / "registration.json").read_bytes()
    ):
        raise ValueError("Formal protocol seal changed")
    drivers = driver_directory(root)
    last = None
    for delay in (0, 10, 40):
        if delay:
            time.sleep(delay)
        out = subprocess.run(
            [release["python"], "-B", str(drivers / "batch.py"), "run", str(root)],
            env=env,
            check=False,
        )
        if out.returncode == 0:
            subprocess.run(
                [release["python"], "-B", str(drivers / "closeout.py"), str(root)],
                check=True,
            )
            subprocess.run(
                [release["python"], "-B", str(drivers / "report.py"), str(root)],
                check=True,
            )
            save(
                root / "service-finished.json",
                {"utc": utc(), "release": digest(start.read_bytes())},
            )
            return
        last = out.returncode
    # Queued attempts stay unstarted; a deliberate resume reuses the durable
    # queue. Do not cycle automatically through corrupted infrastructure forever.
    save(
        root / "service-stopped.json",
        {"utc": utc(), "code": last, "evidence": str(root / "supervisor-error.json")},
    )


def start(root, *, smoke=False):
    label = LABEL + digest(str(root).encode())[:12] + (".preflight" if smoke else "")
    target = root / (label + ".plist")
    entry = (
        driver_directory(root) / "service.py"
        if not smoke and (root / "release.json").is_file()
        else Path(__file__).resolve()
    )
    settings = {
        "Label": label,
        "ProgramArguments": [
            "/usr/bin/caffeinate",
            "-s",
            sys.executable,
            "-B",
            str(entry),
            "preflight" if smoke else "dispatch",
            str(root),
        ],
        "WorkingDirectory": str(root),
        "RunAtLoad": True,
        "KeepAlive": False if smoke else {"SuccessfulExit": False},
        "ThrottleInterval": 30,
        "Umask": 0o077,
        "EnvironmentVariables": {
            "PATH": "/usr/bin:/bin:/usr/sbin:/sbin:/opt/homebrew/bin",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONNOUSERSITE": "1",
        },
        "StandardOutPath": str(root / "service.stdout.log"),
        "StandardErrorPath": str(root / "service.stderr.log"),
    }
    target.write_bytes(plistlib.dumps(settings))
    service = f"gui/{os.getuid()}/{label}"
    query = subprocess.run(
        ["launchctl", "print", service], capture_output=True, check=False
    )
    if query.returncode:
        subprocess.run(
            ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(target)], check=True
        )
    elif not smoke and "state = running" not in query.stdout.decode():
        subprocess.run(["launchctl", "kickstart", service], check=True)
    print(service)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "action", choices=("start", "check-service", "preflight", "dispatch")
    )
    p.add_argument("root", type=Path)
    args = p.parse_args()
    root = args.root.resolve()
    if args.action in ("start", "check-service"):
        start(root, smoke=args.action == "check-service")
    elif args.action == "preflight":
        preflight(root)
    else:
        dispatch(root)
