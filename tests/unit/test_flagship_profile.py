"""Regression checks for the normal profile, with no installed provider required."""

import argparse
import asyncio
import json
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest
import test_runtime as transport
from test_planning_inputs import planning_input

from multi_agent.adapters import codex_isolation, runtime
from multi_agent.adapters.runtime import normalized_config
from multi_agent.adapters.runtime_decode import CodexDecoder
from multi_agent.cli.planning_inputs import validate_planning_input
from multi_agent.cli.runner import validate_review_settings
from multi_agent.cli.task_cli import _initial_planning_policy, _selected_dispatch
from multi_agent.core.dispatch import DispatchDecision, ImplementationChoice
from multi_agent.core.events import Completed, Error, FailureCategory, SessionStarted
from multi_agent.core.handoff_routing import HandoffSource, first_handoff
from multi_agent.core.model_policy import EFFORT, FLAGSHIP, MODEL
from multi_agent.core.planning import PlanningRequest, task_defaults
from multi_agent.core.project_roles import stage_roles, validate_leaf_executor
from multi_agent.core.state import SeatConfig
from multi_agent.core.task_execution import TaskDispatchPolicy
from multi_agent.web.onboarding import _provider_check
from multi_agent.web.workspace import _role_options

synthetic_codex_auth_and_fake_environment = (
    transport.synthetic_codex_auth_and_fake_environment
)


@pytest.fixture(autouse=True)
def flagship(synthetic_codex_auth_and_fake_environment, monkeypatch):
    monkeypatch.delenv("MULTI_AGENT_PROFILE", raising=False)


def test_default_planning_requires_only_codex_and_preserves_explicit_budgets(tmp_path):
    assert FLAGSHIP == ("codex", "gpt-6.3-astra", "ultra")
    draft, review = task_defaults()
    assert draft == review == PlanningRequest(*FLAGSHIP)
    validate_planning_input(planning_input(draft_request=draft, review_request=review))
    args = argparse.Namespace(
        codex_bin=transport.fake(tmp_path, "codex"),
        timeout=None,
        grace=None,
        max_attempts=None,
    )
    policy = _initial_planning_policy(args)
    assert [p.provider for p in policy.providers] == ["codex"]
    assert policy.timeout == 1200
    args.timeout = 45
    assert _initial_planning_policy(args).timeout == 45


def test_desktop_binary_when_installed_and_path_otherwise(tmp_path, monkeypatch):
    path = tmp_path / "desktop"
    monkeypatch.setattr(codex_isolation, "_DESKTOP_CODEX", path)
    assert codex_isolation.default_codex() == "codex"
    path.touch(mode=0o700)
    assert codex_isolation.default_codex() == str(path)


def test_independent_seats_and_leaf_keep_model_identity():
    primary = ImplementationChoice(*FLAGSHIP)
    assert stage_roles("delegate") == stage_roles("direct") == task_defaults()
    splitter, _ = stage_roles("delegate")
    validate_leaf_executor(splitter, primary)
    with pytest.raises(ValueError):
        validate_leaf_executor(splitter, replace(primary, model="gpt-6.2-sol"))
    seats = (SeatConfig("a", *FLAGSHIP), SeatConfig("b", *FLAGSHIP))
    validate_review_settings(seats, timeout=123, grace=1)
    with pytest.raises(ValueError, match="ultra"):
        validate_review_settings(
            (replace(seats[0], effort="high"),), timeout=123, grace=1
        )
    with pytest.raises(ValueError):
        validate_review_settings((seats[0], seats[0]), timeout=123, grace=1)
    planning = SimpleNamespace(projection=None)
    assert _selected_dispatch(planning, TaskDispatchPolicy()).requested == primary
    with pytest.raises(ValueError, match="fallback"):
        _selected_dispatch(planning, TaskDispatchPolicy(fallbacks=(primary,)))
    with pytest.raises(ValueError, match="ultra"):
        _selected_dispatch(
            planning, TaskDispatchPolicy(requested=replace(primary, effort="high"))
        )


@pytest.mark.parametrize("kind", ["ordinary", "delegated", "project_direct"])
def test_peer_handoff_is_concise_and_explicit_override_wins(kind):
    primary = ImplementationChoice(*FLAGSHIP)
    decision = DispatchDecision(
        primary, "explicit", (), (), True, "task", "rules", None, primary, (), (MODEL,)
    )
    source = HandoffSource(kind, "codex", MODEL, None)
    version, selection = first_handoff("auto", source, decision)
    assert (version, selection.reason) == ("implementation-handoff-v2", "auto_astra_v2")
    assert first_handoff("v1", source, decision)[0] == "implementation-managed-v1"
    assert (
        first_handoff(
            "auto", replace(source, reported_planner_model="gpt-6.2-astra"), decision
        )[0]
        == "implementation-managed-v1"
    )


@pytest.mark.parametrize(
    "logged_in, models, efforts",
    [
        (False, [MODEL], [EFFORT]),
        (True, ["gpt-6.4-astra"], [EFFORT]),
        (True, [MODEL], ["high", "max"]),
        (True, [MODEL], []),
    ],
)
def test_no_gui_fallback_or_guessed_effort(logged_in, models, efforts):
    roles = _role_options(
        {
            "codex": {
                "logged_in": logged_in,
                "models": models,
                "model_efforts": {MODEL: efforts},
            }
        }
    )
    assert roles and all(not role["candidates"] for role in roles)
    status = _provider_check(
        sys.executable,
        {"logged_in": logged_in, "models": models, "model_efforts": {MODEL: efforts}},
    )
    if logged_in:
        assert (
            status["error"]["code"] == "model_unavailable"
            and status["status"] == "check_failed"
        )
    else:
        assert status["status"] == "login_required"


@pytest.mark.parametrize(
    "provider,model,effort",
    [
        ("claude", "claude-opus-5-5", "high"),
        ("codex", MODEL, "high"),
        ("codex", "gpt-6.2-astra", EFFORT),
    ],
)
def test_refuse_alternative_before_starting_adapter(
    tmp_path, monkeypatch, provider, model, effort
):
    adapter, config, capture = transport.setup(tmp_path, monkeypatch, provider)
    with pytest.raises(ValueError, match="gpt-6.3-astra ultra"):
        asyncio.run(adapter.start_session(replace(config, model=model, effort=effort)))
    assert not capture.exists()


@pytest.mark.parametrize(
    "mode", ["success", "wrong-thread-model", "rerouted", "late-reroute"]
)
def test_model_pin_covers_start_turn_and_final_drain(tmp_path, monkeypatch, mode):
    adapter, config, capture = transport.setup(
        tmp_path, monkeypatch, "codex", mode, timeout=15
    )
    _, result = asyncio.run(
        transport.collect(adapter, replace(config, model=MODEL, effort=EFFORT))
    )
    requests = {
        r["message"].get("method"): r["message"].get("params")
        for r in map(json.loads, capture.read_text().splitlines())
        if r["kind"] == "request"
    }
    assert requests["thread/start"]["model"] == MODEL
    assert requests["thread/start"]["ephemeral"] is True
    if mode == "wrong-thread-model":
        assert "turn/start" not in requests
    else:
        assert requests["turn/start"]["model"] == MODEL
        assert requests["turn/start"]["effort"] == EFFORT
    if mode == "success":
        assert isinstance(result.terminal, Completed)
    else:
        assert isinstance(result.terminal, Error)
        assert result.terminal.failure_category == FailureCategory.MODEL_UNAVAILABLE


@pytest.mark.parametrize(
    "overrides",
    [
        {"cwd": "/other"},
        {"ephemeral": False},
        {"ephemeral": 1},
        {"ephemeral": None},
        {"forkedFromId": "parent"},
        {"turns": [{"id": "previous"}]},
        {"modelProvider": "different"},
        {"model": "different"},
        {"model": None},
        {},
    ],
)
def test_thread_receipt_must_agree_before_sending_prompt(
    tmp_path, monkeypatch, overrides
):
    adapter, config, capture = transport.setup(tmp_path, monkeypatch, "codex")
    request = runtime._Rpc.request

    async def reply(rpc, method, params):
        response = await request(rpc, method, params)
        if method == "thread/start":
            response.update(modelProvider="other", reasoningEffort="low")
            response["thread"].update(
                cwd=params["cwd"],
                ephemeral=True,
                forkedFromId=None,
                turns=[],
                modelProvider="other",
                model=MODEL,
            )
            response["thread"].update(overrides)
        return response

    monkeypatch.setattr(runtime._Rpc, "request", reply)
    events, result = asyncio.run(
        transport.collect(adapter, replace(config, model=MODEL, effort=EFFORT))
    )
    sent = [
        row["message"]["params"]
        for row in map(json.loads, capture.read_text().splitlines())
        if row["kind"] == "request" and row["message"].get("method") == "turn/start"
    ]
    if overrides in ({}, {"model": None}):
        assert isinstance(result.terminal, Completed)
        assert result.terminal.reported_model is None
        assert [message["effort"] for message in sent] == [EFFORT]
        (started,) = [e for e in events if isinstance(e, SessionStarted)]
        assert started.reported_model is None and started.reported_effort is None
    else:
        assert not sent
        assert isinstance(result.terminal, Error)
        assert not any(isinstance(e, SessionStarted) for e in events)


@pytest.mark.parametrize("cross_page", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("malformed", [False, True])
def test_catalog_excludes_only_ambiguous_models(
    tmp_path, monkeypatch, cross_page, reverse, malformed
):
    adapter, _, _ = transport.setup(tmp_path, monkeypatch, "codex")

    def entry(name, *efforts):
        return {
            "id": name,
            "hidden": False,
            "supportedReasoningEfforts": [
                {"reasoningEffort": effort} for effort in efforts
            ],
        }

    valid = entry(MODEL, EFFORT, "low")
    other = entry("other", "high")
    first = [valid, entry("hidden", "high"), entry("repeat", "low", "high")]
    second = [
        entry(MODEL, "low"),
        dict(entry("hidden", "high"), hidden=True),
        entry("repeat", "high", "low"),
        other,
        other,
    ]
    for name, flag in [("number", 0), ("string", "false"), ("null", None)]:
        first.append(entry(name, EFFORT))
        second.append(dict(entry(name, EFFORT), hidden=flag))
    missing = entry("missing", EFFORT)
    del missing["hidden"]
    first.append(missing)
    second.extend([entry("missing", EFFORT), valid])
    if malformed:
        first.extend([entry("incomplete", EFFORT), entry("invalid", EFFORT)])
        second.extend([{"id": "incomplete", "hidden": False}, entry("invalid", None)])
    if reverse:
        first, second = second, first

    class Catalog:
        async def request(self, method, params):
            assert method == "model/list" and params["includeHidden"] is False
            if not cross_page:
                return {"data": first + second}
            if "cursor" not in params:
                return {"data": first, "nextCursor": "next"}
            assert params["cursor"] == "next"
            return {"data": second}

    models, efforts = asyncio.run(adapter._codex_catalog(Catalog()))
    assert sorted(models) == ["other", "repeat"]
    assert efforts == {
        "other": ("high",),
        "repeat": ("high", "low") if reverse else ("low", "high"),
    }


def test_other_turns_cannot_contaminate_model_binding():
    decoder = CodexDecoder("t", "active", structured=True, pinned_model=MODEL)
    assert (
        decoder.decode(
            {
                "method": "model/rerouted",
                "params": {"threadId": "t", "turnId": "old", "toModel": "other"},
            }
        )
        == ()
    )


def test_desktop_config_delta_cannot_hide_drift():
    config = {
        "permissions": {
            "review": {"credentials": None, "network": {"transparent_tcp": None}}
        },
        "code_mode": None,
        "rollout_trace": None,
        "responses": None,
        "features": {"mcp_shared_repl_cwd": True, "realtime_frames_local": False},
    }

    def audit():
        return normalized_config(config, codex_isolation.DESKTOP_VERSION, "review")

    assert audit() == {
        "permissions": {"review": {"network": {}}},
        "features": {},
        "client_search_provider": None,
    }
    assert normalized_config(config, codex_isolation.VERSION, "review") == config
    config["permissions"]["review"]["network"]["transparent_tcp"] = True
    with pytest.raises(ValueError):
        audit()
    del config["code_mode"]
    with pytest.raises(ValueError, match="incomplete"):
        audit()
