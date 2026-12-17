"""An optional loopback receipt identifies a submission across connection failures."""

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
import test_web_workspace as workspace
from test_web_workspace import _finished, _refresh, _request, _serve, _wait_for

from multi_agent.web import server

repository = workspace.repository
BODY = {
    "action": "project.confirm",
    "args": {"original_goal": "private goal A", "confirmed_goal": "private goal B"},
}


def _submit(api, token, body=BODY):
    headers = {} if token is None else {"Idempotency-Key": token}
    return _request(api, "POST", "/api/jobs", body, **headers)


@pytest.fixture
def starts(monkeypatch):
    prepared = []

    def prepare(action, args, **kwargs):
        prepared.append(action)
        return [sys.executable, "-ISB", "-c", 'print("{}")']

    monkeypatch.setattr(server, "prepare_action", prepare)
    return prepared


def test_confirmation_retry_across_restart_preserves_one_receipt(
    tmp_path, repository, starts
):
    data, token = tmp_path / "data", str(uuid4())
    with _serve(repository, data, {}) as api:
        with ThreadPoolExecutor(max_workers=4) as pool:
            replies = list(pool.map(lambda _: _submit(api, token), range(4)))
        status, first = replies[0]
        assert status == 202 and first["state"] == "queued"
        assert all(reply == replies[0] for reply in replies)
        job = _wait_for(lambda: _finished(api, first["job_id"]))
        assert job["exit_code"] == 0 and len(starts) == 1
        assert len(list(api.jobs.job_root.iterdir())) == 1
        state = api.jobs.state_path.read_text()
        public = json.dumps([job, api.jobs.list_jobs()])
        for hidden in (token, *BODY["args"].values()):
            assert hidden not in state and hidden not in public
    with _serve(repository, data, {}) as api:
        reordered = {
            "args": dict(reversed(BODY["args"].items())),
            "action": BODY["action"],
        }
        assert _submit(api, token, reordered) == (202, first)
        assert _finished(api, first["job_id"]) == job
        changed = {**BODY["args"], "original_goal": "private goal C"}
        for other in (
            {**BODY, "args": changed},
            {**BODY, "action": "project.consult"},
            {"action": "environment.refresh", "args": {"provider": "codex"}},
        ):
            status, result = _submit(api, token, other)
            assert status == 409 and result["error"]["code"] == "idempotency_conflict"
        assert len(starts) == 1
        for count, key in enumerate((uuid4().hex, None, None), 2):
            status, accepted = _submit(api, key)
            assert status == 202 and accepted != first
            assert _wait_for(lambda job_id=accepted["job_id"]: _finished(api, job_id))
            assert len(starts) == count


def test_provider_receipt_replays_while_pending_and_after_interruption(
    tmp_path, repository, monkeypatch
):
    data, token = tmp_path / "data", uuid4().hex
    headers = {"Idempotency-Key": token}
    with _serve(repository, data, {}) as api:
        calls = []
        monkeypatch.setattr(api.jobs.pool, "submit", lambda *a: calls.append(a))
        try:
            reply = _refresh(api, "codex", **headers)
            assert reply[0] == 202
            assert _refresh(api, "codex", **headers) == reply
            assert _refresh(api, "claude", **headers)[0] == 409
            assert len(calls) == 1
        finally:
            api.jobs.active.clear()  # Simulate restart before the scheduled callback.
    with _serve(repository, data, {}) as api:
        assert _refresh(api, "codex", **headers) == reply
        assert api.jobs.get(reply[1]["job_id"])["state"] == "interrupted"
        assert len(api.jobs.list_jobs()["items"]) == 1


def test_invalid_key_or_failed_preparation_does_not_reserve_an_intent(
    tmp_path, repository, monkeypatch, starts
):
    with _serve(repository, tmp_path / "data", {}) as api:
        for key in ("", "not valid", "a" * 129, "a,b"):
            assert _submit(api, key)[0] == 400
        twice = {"Idempotency-Key": "first", "idempotency-key": "second"}
        assert _request(api, "POST", "/api/jobs", BODY, **twice)[0] == 400
        assert not starts and not api.jobs.list_jobs()["items"]
        token = uuid4().hex

        def reject(*a, **kw):
            raise ValueError("invalid command")

        with monkeypatch.context() as m:
            m.setattr(server, "prepare_action", reject)
            assert _submit(api, token)[0] == 400
        with monkeypatch.context() as m:

            def fail():
                raise OSError("disk unavailable")

            m.setattr(api.jobs, "_save", fail)
            assert _submit(api, token)[0] == 500
        assert not api.jobs.list_jobs()["items"]
        status, accepted = _submit(api, token)
        assert status == 202
        assert _wait_for(lambda: _finished(api, accepted["job_id"]))["exit_code"] == 0


def test_cross_action_claim_during_preparation_cannot_launch_both(
    tmp_path, repository, monkeypatch
):
    token = uuid4().hex
    with _serve(repository, tmp_path / "data", {}) as api:
        monkeypatch.setattr(api.jobs, "_observe", lambda *_: ({}, None))
        stored = []

        def prepare(*args, **kwargs):
            stored.append(api.jobs.start("codex", key=token))
            return ["must-not-run"]

        monkeypatch.setattr(server, "prepare_action", prepare)
        status, reply = _submit(api, token)
        assert status == 409 and reply["error"]["code"] == "idempotency_conflict"
        assert api.jobs.start("codex", key=token) == stored[0]
        assert len(api.jobs.list_jobs()["items"]) == 1
        assert not list(api.jobs.job_root.iterdir())
        assert _wait_for(lambda: _finished(api, stored[0]["job_id"]))["error"] is None


def test_typed_request_digest_and_dangling_receipt(tmp_path, repository, starts):
    data, token = tmp_path / "data", uuid4().hex
    with _serve(repository, data, {}) as api:
        body = {"action": "project.confirm", "args": {"enabled": True}}
        status, reply = _submit(api, token, body)
        assert status == 202
        assert _wait_for(lambda: _finished(api, reply["job_id"]))
        assert _submit(api, token, {**body, "args": {"enabled": 1}})[0] == 409
        assert len(starts) == 1
        path = api.jobs.state_path
    state = json.loads(path.read_text())
    state["jobs"].clear()
    path.write_text(json.dumps(state))
    before = path.read_bytes()
    with (
        pytest.raises(ValueError, match="unreadable|receipts"),
        _serve(repository, data, {}),
    ):
        pytest.fail("service silently reused a broken key")
    assert path.read_bytes() == before
