"""The last successful catalog is history when a newer check cannot confirm it."""

import json
import sys
from threading import Event

import pytest
import test_web_workspace as workspace
from test_web_workspace import _finished, _refresh, _serve, _wait_for, _workspace

from multi_agent.core.model_policy import EFFORT, MODEL
from multi_agent.web.jobs import EnvironmentJobs

repository = workspace.repository


def _providers(view):
    return {
        option["provider"]
        for role in view["presets"]["roles"]
        for option in role["candidates"]
    }


def _check(api, provider):
    status, accepted = _refresh(api, provider)
    assert status == 202
    return _wait_for(lambda: _finished(api, accepted["job_id"]))


@pytest.mark.parametrize("change", ["switch", "replace", "historical"])
def test_role_choices_require_a_check_of_the_current_executable(
    repository, tmp_path, monkeypatch, change
):
    data = tmp_path / "data"
    old, new = tmp_path / "first", tmp_path / "second"
    for binary in (old, new):
        binary.write_text("#!/bin/sh\nexit 1\n")
        binary.chmod(0o755)
    binaries = {"codex": str(old), "claude": sys.executable}
    calls = []

    def observe(_, provider, identifier):
        calls.append(identifier)
        return {
            "logged_in": True,
            "cli_version": "fixture",
            "models": [MODEL],
            "model_efforts": {MODEL: [EFFORT]},
        }, None

    def status(api):
        code, result = workspace._request(api, "GET", "/api/workspace/onboarding")
        assert code == 200
        return result["providers"]["codex"]["status"]

    monkeypatch.setattr(EnvironmentJobs, "_observe", observe)
    with _serve(repository, data, binaries) as api:
        first = _check(api, "codex")
        assert status(api) == "ready" and _providers(_workspace(api)) == {"codex"}
        assert "environment_sources" not in first

    with _serve(repository, data, binaries) as api:
        assert status(api) == "ready" and _providers(_workspace(api)) == {"codex"}
    if change == "switch":
        binaries["codex"] = str(new)
    elif change == "replace":
        new.replace(old)
    else:
        path = data / "web-environment" / "state.json"
        state = json.loads(path.read_bytes())
        state.pop("environment_sources", None)
        path.write_text(json.dumps(state))

    with _serve(repository, data, binaries) as api:
        view = _workspace(api)
        assert view["environments"]["codex"] == first["result"]
        assert workspace._request(api, "GET", "/api/jobs/" + first["job_id"]) == (
            200,
            first,
        )
        assert (status(api), _providers(view)) == ("unknown", set())
        assert calls == [first["job_id"]]
        second = _check(api, "codex")
        assert status(api) == "ready" and _providers(_workspace(api)) == {"codex"}
        assert calls == [first["job_id"], second["job_id"]]


def test_program_changed_during_check_cannot_supply_a_catalog(
    repository, tmp_path, monkeypatch
):
    first = tmp_path / "original"
    second = tmp_path / "replacement"
    alias = tmp_path / "selected"
    for binary in (first, second):
        binary.write_text("#!/bin/sh\nexit 1\n")
        binary.chmod(0o755)
    alias.symlink_to(first)

    def observe(_, provider, identifier):
        alias.unlink()
        alias.symlink_to(second)
        return {
            "logged_in": True,
            "models": [MODEL],
            "model_efforts": {MODEL: [EFFORT]},
        }, None

    monkeypatch.setattr(EnvironmentJobs, "_observe", observe)
    with _serve(repository, tmp_path / "data", {"codex": str(alias)}) as api:
        job = _check(api, "codex")
        assert job["result"]["logged_in"] is True
        assert _providers(_workspace(api)) == set()
        # Neither endpoint alone proves which program answered.
        alias.unlink()
        alias.symlink_to(first)
        assert _providers(_workspace(api)) == set()


@pytest.mark.parametrize("legacy", [False, True])
def test_environment_refresh_invalidates_only_that_provider(
    repository, tmp_path, monkeypatch, legacy
):
    if legacy:
        monkeypatch.setenv("MULTI_AGENT_PROFILE", "legacy-v1")
    expected = {"codex", "claude"} if legacy else {"codex"}
    data = tmp_path / "data"
    binaries = dict.fromkeys(("codex", "claude"), sys.executable)
    waiting, release = Event(), Event()
    fail = set()

    def observe(_, provider, _job_id):
        if provider in fail:
            waiting.set()
            assert release.wait(timeout=5)
            return {}, {"code": "environment_check_failed", "message": "offline"}
        return {
            "cli_version": "fixture",
            "logged_in": True,
            "models": [MODEL] if provider == "codex" else None,
            "model_efforts": {MODEL: [EFFORT]} if provider == "codex" else None,
        }, None

    monkeypatch.setattr(EnvironmentJobs, "_observe", observe)
    with _serve(repository, data, binaries) as api:
        for provider in binaries:
            assert not _check(api, provider)["error"]
        first = _workspace(api)
        assert _providers(first) == expected
        fail.add("codex")
        status, accepted = _refresh(api, "codex")
        try:
            assert status == 202 and waiting.wait(timeout=5)
            assert _providers(_workspace(api)) == expected - {"codex"}
        finally:
            release.set()
        assert _wait_for(lambda: _finished(api, accepted["job_id"]))["error"]
        failed = _workspace(api)
        assert failed["environments"] == first["environments"]
        assert _providers(failed) == expected - {"codex"}
    with _serve(repository, data, binaries) as api:
        assert _providers(_workspace(api)) == expected - {"codex"}
        fail.clear()
        assert not _check(api, "codex")["error"]
        assert _providers(_workspace(api)) == expected
        fail.add("claude")
        assert _check(api, "claude")["error"]
        assert _providers(_workspace(api)) == {"codex"}
