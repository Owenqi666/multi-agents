"""Exercise the actual benchmark entry points with an offline Codex transport."""

import asyncio
import hashlib
import json
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
import test_task_workflow_cli as cli

from multi_agent.adapters.implementation_runtime import ImplementationRuntimeAdapter
from multi_agent.adapters.runtime import RuntimeAdapter
from multi_agent.cli.workspaces import create_workspace, executor_lock, remove_workspace

workflow = cli.workflow


@pytest.fixture
def benchmark(workflow, monkeypatch):
    monkeypatch.delenv("MULTI_AGENT_PROFILE", raising=False)
    monkeypatch.syspath_prepend(str(cli.REPOSITORY / "scripts/workflow_benchmark"))
    import cohort

    root = workflow.base
    cohort.register(root)
    executable = root / "bin/codex-offline"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import os\n"
        "os.environ['FAKE_IMPLEMENTATION']='1'\n"
        'os.environ[\'FAKE_RUNTIME_REPORT\']=\'{"status":"delivered", "summary":"fixture"}\'\n'
        + (cli.FAKES / "fake_cli.py").read_text()
    )
    executable.chmod(0o755)
    cohort.save(
        root / "cli-environment.json",
        {"providers": {"codex": {"binary": str(executable)}}},
    )
    return root, executable, cohort.active_protocol(root)


def test_service_requires_exact_catalog_effort_before_dispatch(benchmark):
    import service

    root, exe, _ = benchmark
    service.preflight(root)
    receipt = json.loads((root / "service-preflight.json").read_bytes())
    assert receipt["paid_calls"] == 0 and set(receipt["checks"]) == {"codex"}
    observed = receipt["checks"]["codex"]
    assert observed["available"] and observed["reported_login"]
    assert (observed["model"], observed["effort"]) == ("gpt-6.3-astra", "ultra")
    exe.write_text(exe.read_text().replace('"ultra"', '"high"'))
    with pytest.raises(RuntimeError, match="does not advertise"):
        service.preflight(root)
    assert not any(
        b'"turn/start"' in p.read_bytes()
        for p in (root / "preflight-logs").rglob("*.jsonl")
    )


def direct_job(benchmark, workflow, arm):
    _, executable, protocol = benchmark
    return {
        "arm": arm,
        "model_protocol": protocol["model_protocol"],
        "direct_role": protocol[arm],
        "repo": str(workflow.repository),
        "baseline": workflow.baseline,
        "codex_bin": str(executable),
        "deadline_epoch": time.time() + 20,
        "problem_statement": "Synthetic response",
        "visible_command": [sys.executable, "-V"],
    }


def run_direct(benchmark, workflow, arm):
    import direct

    root, _, _ = benchmark
    job = direct_job(benchmark, workflow, arm)
    with executor_lock(workflow.repository) as lease:
        record = create_workspace(lease, workflow.baseline, root / "direct-workspace")
        try:
            assert (
                asyncio.run(direct.session(job, record, root))["status"] == "delivered"
            )
        finally:
            remove_workspace(lease, record)
    return job


@pytest.mark.parametrize("arm", ("S", "O"))
def test_both_direct_repetitions_send_exact_flagship_on_wire(
    benchmark, workflow, arm, monkeypatch
):
    from native_usage import meter, usage_totals

    deadlines = []
    check = RuntimeAdapter.check_environment
    start = ImplementationRuntimeAdapter.start_session

    async def preflight(adapter):
        deadlines.append(("preflight", adapter.deadline_at))
        return await check(adapter)

    async def session(adapter, config):
        deadlines.append(("session", adapter.deadline_at))
        return await start(adapter, config)

    monkeypatch.setattr(RuntimeAdapter, "check_environment", preflight)
    monkeypatch.setattr(ImplementationRuntimeAdapter, "start_session", session)
    root, _, _ = benchmark
    job = run_direct(benchmark, workflow, arm)
    assert [step for step, _ in deadlines] == ["preflight", "session"]
    assert deadlines[0][1] is not None and deadlines[0][1] == deadlines[1][1]
    (wire,) = (root / "logs").glob("codex-*.jsonl")
    assert (
        sum(
            row["kind"] == "send" and row["message"].get("method") == "turn/start"
            for row in map(json.loads, wire.read_text().splitlines())
        )
        == 1
    )
    row = meter(wire)
    assert row["model_request_sent"]
    assert (row["provider"], row["sent_model"], row["sent_effort"]) == (
        "codex",
        "gpt-6.3-astra",
        "ultra",
    )
    totals = usage_totals([], arm, model_protocol=job["model_protocol"])
    assert totals["claude"]["total"]["complete_total"] == 0
    assert totals["codex"]["total"]["complete_total"] is None


@pytest.mark.parametrize("arm", ("S", "O"))
def test_direct_rechecks_catalog_after_registration(benchmark, workflow, arm):
    import service

    root, exe, _ = benchmark
    marker = root / "reduced-catalog"
    exe.write_text(
        exe.read_text().replace(
            '{"reasoningEffort": "ultra"}',
            '{"reasoningEffort": "high" if Path('
            + repr(str(marker))
            + ').exists() else "ultra"}',
        )
    )
    service.preflight(root)
    receipt = json.loads((root / "service-preflight.json").read_bytes())
    marker.touch()
    with pytest.raises(RuntimeError, match="does not advertise"):
        run_direct(benchmark, workflow, arm)
    assert (
        hashlib.sha256(exe.read_bytes()).hexdigest()
        == receipt["checks"]["codex"]["sha256"]
    )
    assert not (root / "prompt.txt").exists()
    assert not any(
        b'"turn/start"' in p.read_bytes() for p in root.rglob("codex-*.jsonl")
    )


def test_direct_preflight_failure_can_be_recorded_as_no_delivery(benchmark, workflow):
    import direct

    root, exe, _ = benchmark
    exe.write_text(exe.read_text().replace("0.169.0", "unsupported"))
    job = direct_job(benchmark, workflow, "S")
    job.update(
        python=sys.executable,
        workbench_src=str(cli.REPOSITORY / "src"),
        state_dir=str(root / "state"),
        receipt=str(root / "delivery.json"),
    )
    path = root / "job.json"
    path.write_text(json.dumps(job))
    subprocess.run(
        [sys.executable, "-B", direct.__file__, path], cwd=root, check=True, timeout=30
    )
    result = json.loads((root / "delivery.json").read_bytes())
    assert result["status"] == "no_delivery" and "preflight" in result["reason"]
    assert result["native_sessions"] == [] and result["meter_errors"] == []
    assert not (root / "state/direct/prompt.txt").exists()


def test_direct_preflight_cannot_extend_arm_deadline(benchmark, workflow, monkeypatch):
    import direct

    root, _, _ = benchmark
    clock = iter([time.time(), time.time() + 30])
    monkeypatch.setattr(direct, "time", SimpleNamespace(time=lambda: next(clock)))
    with pytest.raises(TimeoutError, match="deadline"):
        run_direct(benchmark, workflow, "S")
    assert not (root / "prompt.txt").exists()
