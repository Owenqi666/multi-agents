"""Run one of the two matched native sessions on the registered public problem."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path
from uuid import uuid4

from isolation import install_codex_policy, protected, runtime_denials

if __name__ == "__main__":
    job = json.loads(Path(sys.argv[1]).read_bytes())
    sys.path.insert(0, str(Path(job["workbench_src"]).resolve()))
    if Path(sys.executable).resolve() != Path(job["python"]).resolve():
        os.execv(
            job["python"],
            [job["python"], "-B", str(Path(__file__).resolve()), sys.argv[1]],
        )
from multi_agent.adapters import public_test_bridge

CONSOLE_OUTPUT_BYTES = public_test_bridge.CONSOLE_OUTPUT_BYTES
REQUEST = public_test_bridge.REQUEST
RESPONSE = public_test_bridge.RESPONSE

INSTRUCTIONS = f"""Work independently in the supplied source tree. Implement the issue and deliver the finished changes in this session. The host records the candidate from your edits.
{public_test_bridge.TEST_INSTRUCTIONS}
Keep the registered checks and configuration intact. Work only on this issue using the supplied repository. To finish, return status delivered or no_delivery and a short summary."""


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + "." + uuid4().hex)
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n")
    temp.replace(path)


def git(root, *args, **kwargs):
    command = [
        "git",
        "--no-optional-locks",
        "-c",
        "core.hooksPath=/dev/null",
        "-C",
        str(root),
        *args,
    ]
    env = {
        "PATH": "/usr/bin:/bin",
        "HOME": "/var/empty",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Benchmark",
        "GIT_AUTHOR_EMAIL": "benchmark@localhost",
        "GIT_COMMITTER_NAME": "Benchmark",
        "GIT_COMMITTER_EMAIL": "benchmark@localhost",
    }
    return subprocess.check_output(command, env=env, **kwargs)


def public_test(job, root, seconds, *, observation_limit=None):
    return public_test_bridge.run_public_test(
        {**job, "forbidden_runtime_paths": runtime_denials(job)},
        root,
        seconds,
        observation_limit=observation_limit,
    )


def public_test_config(job):
    return {
        "repo": str(Path(job["repo"]).resolve()),
        "baseline": job["baseline"],
        "deadline_epoch": job["deadline_epoch"],
        "visible_command": job["visible_command"],
        "protected_paths": protected(job),
        "runtime_read_paths": job.get("runtime_read_paths", []),
        "forbidden_runtime_paths": runtime_denials(job),
        **(
            {"selected_pytest_options": job["selected_pytest_options"]}
            if job.get("selected_pytest_options")
            else {}
        ),
    }


def direct_role(job):
    from cohort import model_protocol

    protocol = model_protocol()
    arm = job["arm"]
    if (
        arm not in ("S", "O")
        or job.get("model_protocol") != protocol["model_protocol"]
        or job.get("direct_role") != protocol[arm]
    ):
        raise ValueError("unregistered direct benchmark role")
    role = protocol[arm]
    return role["provider"], role["model"], role["effort"]


async def session(job, workspace, state):
    from multi_agent.adapters.base import Permission, SessionConfig
    from multi_agent.adapters.implementation_runtime import ImplementationRuntimeAdapter
    from multi_agent.adapters.runtime import RuntimeAdapter, RuntimeFailure
    from multi_agent.core.events import Completed
    from multi_agent.core.task_execution import task_execution_value

    provider, model, effort = direct_role(job)
    logs = state / "logs"
    logs.mkdir()
    schema = {
        "type": "object",
        "properties": {
            "status": {"type": "string", "enum": ["delivered", "no_delivery"]},
            "summary": {"type": "string"},
        },
        "required": ["status", "summary"],
        "additionalProperties": False,
    }
    remaining = job["deadline_epoch"] - time.time()
    if remaining <= 0:
        raise TimeoutError("arm deadline reached before session")
    # Registration can outlive the provider catalog. Keep discovery logs
    # separate from native turns, on the same absolute arm deadline.
    options = {
        "executable": job[provider + "_bin"],
        "timeout": remaining,
        "deadline_at": asyncio.get_running_loop().time() + remaining,
        "grace": 2,
    }
    check = RuntimeAdapter(provider, log_dir=state / "dispatch-preflight", **options)
    try:
        info = await check.check_environment()
    except RuntimeFailure as error:
        raise RuntimeError(
            f"Direct preflight failed before dispatch: {error}"
        ) from error
    if info.logged_in is not True:
        raise RuntimeError("Direct preflight found no provider login")
    advertised = (info.model_efforts or {}).get(model, ())
    if model not in (info.models or ()) or effort not in advertised:
        raise RuntimeError(f"Direct runtime does not advertise {model} / {effort}")
    if time.time() >= job["deadline_epoch"]:
        raise TimeoutError("arm deadline reached during direct preflight")
    adapter = ImplementationRuntimeAdapter(
        provider,
        workspace=workspace,
        log_dir=logs,
        output_schema=schema,
        **options,
    )
    root = Path(workspace.root)
    bridge = public_test_bridge.registered_command_bridge(
        root, public_test_config(job), state / "public-tests", job["deadline_epoch"]
    )
    try:
        prompt = job["problem_statement"] + "\n\n" + INSTRUCTIONS
        (state / "prompt.txt").write_text(prompt)
        handle = await adapter.start_session(
            SessionConfig(model, effort, Permission.WORKSPACE_WRITE, root)
        )
        turn = await adapter.submit_turn(handle, prompt)

        async def collect():
            events = []
            async for event in adapter.events(turn):
                events.append(
                    {"type": type(event).__name__, **task_execution_value(event)}
                )
            result = await adapter.result(turn)
            save(state / "native-events.json", events)
            save(state / "native-result.json", task_execution_value(result))
            return result

        task = asyncio.create_task(collect())
        result = await bridge.during(adapter, turn, task)
        if not isinstance(result.terminal, Completed):
            raise TypeError(f"native session ended without delivery: {result.terminal}")
        if result.process_exit is None or result.process_exit.exit_code != 0:
            raise RuntimeError("native runtime process did not exit successfully")
        report = task_execution_value(result.terminal.result)
        if isinstance(report, str):
            report = json.loads(report)
        if not isinstance(report, dict) or report.get("status") != "delivered":
            raise ValueError(f"model did not deliver: {report}")
        return report
    finally:
        bridge.close()


def main(job):
    from multi_agent.cli.workspaces import _owned, _record, executor_lock

    repo = Path(job["repo"]).resolve(strict=True)
    base = job["baseline"]
    state = Path(job["state_dir"]).resolve() / "direct"
    state.mkdir(parents=True)
    root = state / "workspace"
    if git(repo, "rev-parse", "HEAD").decode().strip() != base:
        raise ValueError("source baseline differs")
    paths = protected(job)
    direct_role(job)
    install_codex_policy(paths, runtime_denials(job))
    if time.time() >= job["deadline_epoch"]:
        raise TimeoutError("deadline before worktree")
    with executor_lock(repo) as lease:
        git(
            repo,
            "worktree",
            "add",
            "--quiet",
            "--detach",
            "--no-relative-paths",
            str(root),
            base,
        )
        workspace = _record(
            lease,
            root,
            base,
            base,
            uuid4().hex,
            git(repo, "rev-parse", "--show-object-format").decode().strip(),
        )
        model_report = asyncio.run(session(job, workspace, state))
        _owned(lease, workspace)
        if time.time() >= job["deadline_epoch"]:
            raise TimeoutError("delivery after deadline")
        git(root, "add", "-A")
        tree = git(root, "write-tree").decode().strip()
        changed = (
            git(repo, "diff", "--no-ext-diff", "--name-only", "-z", base, tree)
            .decode()
            .split("\0")[:-1]
        )
        if not changed:
            raise ValueError("no source change delivered")
        if any(
            p == item or p.startswith(item + "/") for item in paths for p in changed
        ):
            raise ValueError(
                "candidate changed a protected public test or configuration"
            )
        cand = (
            git(repo, "commit-tree", tree, "-p", base, "-m", "Benchmark candidate")
            .decode()
            .strip()
        )
        if time.time() >= job["deadline_epoch"]:
            raise TimeoutError("candidate freeze exceeded deadline")
        git(repo, "update-ref", "refs/benchmark/candidate", cand, "0" * len(cand))
        return {
            "status": "delivered",
            "candidate": cand,
            "changed_paths": changed,
            "model_report": model_report,
        }


if __name__ == "__main__":
    import fcntl
    import hashlib

    from native_usage import meter

    identity = hashlib.sha256(
        json.dumps(job, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    receipt = Path(job["receipt"])
    state = Path(job["state_dir"])
    state.mkdir(parents=True, exist_ok=True)
    with (state / ".direct.lock").open("ab") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("the reserved direct session is already running")
        if receipt.exists():
            previous = json.loads(receipt.read_bytes())
            if previous.get("job_sha256") != identity:
                raise SystemExit("existing receipt belongs to another job")
            print(json.dumps(previous, ensure_ascii=False))
            raise SystemExit(0)
        started = time.time()
        try:
            result = main(job)
        except (
            OSError,
            ValueError,
            RuntimeError,
            TypeError,
            KeyError,
            subprocess.SubprocessError,
            KeyboardInterrupt,
        ) as error:
            result = {"status": "no_delivery", "reason": str(error)}
        sessions = []
        meter_errors = []
        for path in sorted((state / "direct/logs").glob("*.jsonl")):
            if not re.fullmatch(r"(codex|claude)-[0-9a-f]{32}\.jsonl", path.name):
                continue
            try:
                entry = meter(path)
                if entry is not None:
                    sessions.append(entry)
            except (OSError, ValueError, KeyError, TypeError) as error:
                meter_errors.append({"log": str(path), "error": str(error)})
        save(
            receipt,
            {
                **result,
                "native_sessions": sessions,
                "meter_errors": meter_errors,
                "job_sha256": identity,
                "arm": job["arm"],
                "started_epoch": started,
                "finished_epoch": time.time(),
            },
        )
        print(json.dumps(result, ensure_ascii=False))
