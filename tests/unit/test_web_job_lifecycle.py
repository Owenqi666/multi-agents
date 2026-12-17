"""Controller lifetime, delayed scheduler delivery, and persisted failure boundaries."""

import fcntl
import json
import sys
from uuid import uuid4

import pytest
import test_web_workspace as workspace
from test_web_workspace import _finished, _request, _serve, _wait_for

from multi_agent.web import jobs, server

repository = workspace.repository


def command(_directory):
    return [sys.executable, "-ISB", "-c", 'print("{}")']


def test_interrupted_controller_excludes_new_work_across_two_restarts(
    tmp_path, repository, monkeypatch
):
    data = tmp_path / "data"
    old = uuid4().hex
    with _serve(repository, data, {}) as api:
        with api.jobs.lock:
            api.jobs._accept(old, "project.confirm", {})
            api.jobs.jobs[old]["state"] = "running"
            api.jobs._save()
        api.jobs.job_root.mkdir(mode=0o700)
        directory = api.jobs.job_root / old
        directory.mkdir(mode=0o700)
    path = directory / "activity.jsonl"
    monkeypatch.setattr(server, "prepare_action", lambda *a, **kw: command(None))
    body = {"action": "project.confirm", "args": {}}
    with path.open("xb") as writer:
        path.chmod(0o600)
        fcntl.flock(writer, fcntl.LOCK_EX)
        for index in range(2):
            with _serve(repository, data, {}) as api:
                job = api.jobs.get(old)
                assert (
                    job["state"] == "interrupted" and job["error_kind"] == "interrupted"
                )
                assert api.jobs.read_gate.active_job_id == old
                with api.jobs.read_gate.read() as allowed:
                    assert not allowed
                assert _request(api, "GET", "/api/jobs/" + old)[0] == 200
                status, reply = _request(api, "POST", "/api/jobs", body)
                assert status == 409 and reply["error"]["details"] == {
                    "active_job_id": old
                }
                assert [p.name for p in api.jobs.job_root.iterdir()] == [old]
                if index:
                    fcntl.flock(writer, fcntl.LOCK_UN)
                    with api.jobs.read_gate.read() as allowed:
                        assert allowed
                    status, reply = _request(api, "POST", "/api/jobs", body)
                    assert status == 202, reply
                    assert (
                        _wait_for(
                            lambda job_id=reply["job_id"]: _finished(api, job_id)
                        )["exit_code"]
                        == 0
                    )
                    assert api.jobs.get(old) == job


@pytest.mark.parametrize("environment", [True, False])
def test_submit_failure_cannot_strand_or_later_execute_a_job(
    tmp_path, repository, monkeypatch, environment
):
    data = tmp_path / "data"
    late = []
    with _serve(repository, data, {}) as api:
        service = api.jobs

        def submit():
            if environment:
                return service.start("codex")
            return service.start_cli("project.confirm", command)

        def rejected(*call):
            late.append(call)
            raise RuntimeError("executor could not schedule")

        observed = []

        def observe(*args):
            observed.append(args)
            return {}, None

        monkeypatch.setattr(service, "_observe", observe)
        with monkeypatch.context() as m:
            m.setattr(service.pool, "submit", rejected)
            with pytest.raises(jobs.BusyJob, match="could not be scheduled"):
                submit()
        (entry,) = service.list_jobs()["items"]
        assert entry["state"] == "interrupted"
        assert entry["error_kind"] == "interrupted"
        assert not service.active and service.read_gate.active_job_id is None
        assert not (service.job_root / entry["job_id"]).exists()
        with monkeypatch.context() as m:
            pending = []
            m.setattr(service.pool, "submit", lambda *args: pending.append(args))
            live = submit()["job_id"]
        stale, *args = late[0]
        stale(*args)
        assert not observed
        assert service.get(entry["job_id"]) == entry
        if environment:
            assert service.active == {"codex"}
        else:
            assert service.read_gate.active_job_id == live
        run, *args = pending[0]
        run(*args)
        completed = _finished(api, live)
        assert completed["error"] is None and completed["result"] is not None
        run(*args)
        assert service.get(live) == completed
        assert len(observed) == int(environment)
        assert not service.active and service.read_gate.active_job_id is None
    with _serve(repository, data, {}) as restarted:
        assert restarted.jobs.get(entry["job_id"]) == entry


@pytest.mark.parametrize("failure", [ValueError, RuntimeError])
def test_resource_decoding_failure_releases_gate_and_preserves_receipts(
    tmp_path, repository, monkeypatch, failure
):
    data = tmp_path / "data"
    with _serve(repository, data, {}) as api:
        service = api.jobs

        def broken(*_):
            raise failure("inconsistent resource")

        with monkeypatch.context() as m:
            m.setattr(jobs, "references", broken)
            first = service.start_cli("project.confirm", command)["job_id"]
            _wait_for(lambda: (service.job_root / first / "stdout").exists())
            _wait_for(lambda: service.read_gate.active_job_id is None)
        failed = service.get(first)
        assert failed["state"] == "interrupted" and failed["result"] is None
        assert failed["error_kind"] == "interrupted" and failed["exit_code"] == 0
        assert json.loads((service.job_root / first / "stdout").read_bytes()) == {}
        assert failed["resources"] == []
        second = service.start_cli("project.confirm", command)["job_id"]
        assert _wait_for(lambda: _finished(api, second))["error"] is None
    with _serve(repository, data, {}) as restarted:
        assert restarted.jobs.get(first) == failed


def test_invalid_command_is_a_visible_failure_and_releases_gate(tmp_path, repository):
    data = tmp_path / "data"
    with _serve(repository, data, {}) as api:
        service = api.jobs
        job_id = service.start_cli("project.confirm", lambda _: ["bad\0argv"])["job_id"]
        _wait_for(lambda: service.read_gate.active_job_id is None)
        failed = service.get(job_id)
        assert failed["exit_code"] is None and failed["result"] is None
        assert failed["error"]["code"] == "cli_launch_failed"
        assert "argv" not in json.dumps(failed)
        next_id = service.start_cli("project.confirm", command)["job_id"]
        assert _wait_for(lambda: _finished(api, next_id))["exit_code"] == 0
    with _serve(repository, data, {}) as restarted:
        assert restarted.jobs.get(job_id) == failed
