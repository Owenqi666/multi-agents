"""The one-turn native meter must not charge an unrelated RPC notification."""

import json
from pathlib import Path

import pytest
from test_runtime_reroutes import (
    _recv,
    _reroute,
    _send,
    _thread,
    _turn_request,
    _turn_response,
)


@pytest.fixture
def native(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[2] / "scripts/workflow_benchmark")
    )
    import native_usage

    path = tmp_path / ("codex-" + "a" * 32 + ".jsonl")

    def observe(*records):
        path.write_text(
            "".join(
                json.dumps(dict(record, seq=i)) + "\n"
                for i, record in enumerate(records, 1)
            )
        )
        return native_usage.meter(path), native_usage.dispatch(path)

    return observe


def usage(total=15, *, thread="session", turn="turn", **options):
    return _recv(
        {
            "method": "thread/tokenUsage/updated",
            "params": {
                "threadId": thread,
                "turnId": turn,
                "tokenUsage": {
                    "total": {
                        "inputTokens": total - 5,
                        "outputTokens": 5,
                        "cachedInputTokens": 2,
                        "cacheWriteInputTokens": 1,
                        "totalTokens": total,
                    }
                },
            },
        },
        **options,
    )


def notice(method="completed", *, thread="session", turn="turn"):
    return _recv(
        {
            "method": "turn/" + method,
            "params": {"threadId": thread, "turn": {"id": turn, "status": method}},
        }
    )


def test_only_matching_process_thread_and_turn_supply_measurements(native):
    row, proof = native(
        *_thread(),
        _recv(_reroute()),
        usage(990),
        _turn_request(),
        notice("started", turn="unrelated"),
        notice("started"),
        _recv(_reroute()),
        usage(),
        usage(),
        _turn_response(),
        notice(),
        notice(),
        usage(995, thread="another"),
        usage(995, turn="another"),
        usage(995, process="version"),
        usage(995, stream="stderr"),
        _recv({**_reroute(), "id": "server-request"}),
        _recv(_reroute(turnId="another")),
        _recv(_reroute(threadId="another")),
        _recv({"method": "thread/started", "params": {"thread": {"id": "other"}}}),
    )
    assert row["session_id"] == proof["session_id"] == "session"
    assert proof["event"] == "turn/started" and proof["seq"] == 7
    assert row["terminal"] and row["usage_seq"] == 10
    assert row["complete_counts"] == {
        "input_including_cache": 10,
        "cache_read": 2,
        "cache_write": 1,
        "fresh_input": 7,
        "output": 5,
        "total": 15,
    }
    assert row["reroutes"] == [
        {"seq": 8, "from": "reported-original", "to": "reported-destination"}
    ]
    assert row["reported_models"] is None and row["actual_effort"] is None


def test_foreign_completion_cannot_promote_partial_usage(native):
    row, proof = native(
        *_thread(),
        _turn_request(),
        _turn_response(),
        usage(),
        notice(turn="foreign"),
        usage(995, turn="foreign"),
    )
    assert proof["event"] == "turn/start response"
    assert row["last_reported"]["total"] == 15
    assert row["complete_counts"] is None and not row["terminal"]


def test_completion_must_not_report_a_still_running_turn(native):
    event = notice()
    event["message"]["params"]["turn"]["status"] = "inProgress"
    row, _ = native(*_thread(), _turn_request(), _turn_response(), usage(), event)
    assert row["last_reported"]["total"] == 15
    assert not row["terminal"] and row["complete_counts"] is None


@pytest.mark.parametrize(
    "records",
    [
        [_turn_request(), _turn_response(99)],
        [_turn_request(), _turn_response(process="other")],
        [_turn_request(1), _turn_response(True)],
        [_turn_request(), _turn_response(), _turn_response()],
        [_turn_request(), _turn_response(), _turn_request(6), _turn_response(6)],
        [_turn_request(), _recv({"id": 5, "error": {"message": "failed"}})],
        [_turn_request(), _recv({"id": 5, "result": {"turn": {}}})],
        [_turn_response(), _turn_request()],
        [_turn_request()],
        [_send({"id": 5, "method": "turn/start", "params": None}), _turn_response()],
    ],
)
def test_uncertain_turn_preserves_wire_send_but_never_exposes_cumulative_cost(
    native, records
):
    row, _ = native(
        *_thread(),
        _recv({"method": "thread/started", "params": {"thread": {"id": "session"}}}),
        *records,
        usage(),
        notice(),
        _recv(_reroute()),
    )
    assert row["model_request_sent"] and not row["terminal"]
    assert row["last_reported"] is row["complete_counts"] is None
    assert row["reroutes"] == []


@pytest.mark.parametrize(
    "thread",
    [
        {"id": "other"},
        {"id": "session", "turns": [{"id": "previous"}]},
        {"id": "session", "forkedFromId": "earlier"},
    ],
)
def test_wrong_or_inherited_thread_cannot_charge_a_previous_turn(native, thread):
    row, _ = native(
        _thread()[0],
        _recv({"id": 4, "result": {"thread": thread}}),
        _recv({"method": "thread/started", "params": {"thread": {"id": "session"}}}),
        _turn_request(),
        _turn_response(),
        usage(995),
        _recv(_reroute()),
        notice(),
    )
    assert row["model_request_sent"]
    assert row["complete_counts"] is row["last_reported"] is None
    if thread["id"] == "session":
        assert row["session_id"] == "session" and row["terminal"]
        assert len(row["reroutes"]) == 1
    else:
        assert row["session_id"] is None and not row["terminal"]


def test_conflicting_thread_replies_cannot_reassign_the_session(native):
    row, _ = native(
        *_thread(),
        _turn_request(),
        _turn_response(),
        usage(),
        notice(),
        _recv({"id": 4, "result": {"thread": {"id": "unrelated"}}}),
    )
    assert row["model_request_sent"] and row["session_id"] is None
    assert row["complete_counts"] is None and not row["terminal"]


@pytest.mark.parametrize(
    "reply",
    [
        notice("started", thread="other"),
        _turn_response(process="other"),
        _recv({"id": 5, "result": {"turn": {"id": "turn"}}}, stream="stderr"),
        _turn_response(5.0),
        _recv({"id": 5, "result": {"turn": {"id": ""}}}),
        _recv({"type": "assistant", "message": {"content": "wrong protocol"}}),
    ],
)
def test_unrelated_receipt_cannot_confirm_provider_dispatch(native, reply):
    row, proof = native(*_thread(), _turn_request(), reply)
    assert row["model_request_sent"] and proof is None


def test_legacy_thread_notice_can_confirm_dispatch_only(native):
    sent = _send({"id": "r", "method": "turn/start", "params": {"threadId": "session"}})
    row, proof = native(
        sent,
        _recv({"method": "turn/started", "params": {"threadId": "session"}}),
        usage(),
        notice(),
    )
    assert proof["session_id"] == "session" and proof["seq"] == 2
    assert row["complete_counts"] is None and not row["terminal"]


def test_legacy_reply_can_preserve_identity_without_charging_cumulative_usage(native):
    row, proof = native(
        _turn_request(),
        notice("started", turn="other"),
        _turn_response(),
        usage(),
        notice(),
    )
    assert proof["seq"] == 3
    assert row["session_id"] == proof["session_id"] == "session"
    assert row["terminal"] and row["complete_counts"] is None


def test_meter_preserves_historical_multi_update_totals_without_double_counting(native):
    from native_usage import dispatch, meter

    path = (
        Path(__file__).parents[1]
        / "fixtures/runtime/codex-0.169.0/codex-readonly.jsonl"
    )
    row = meter(path)
    assert row["complete_counts"]["total"] == 64166 and row["usage_seq"] == 125
    assert dispatch(path)["session_id"] == row["session_id"]
    assert dispatch(path)["seq"] == 19


@pytest.mark.parametrize(
    "override",
    [
        {"inputTokens": True, "outputTokens": 5, "totalTokens": 6},
        {"inputTokens": -1, "totalTokens": 4},
        {"cachedInputTokens": 11},
        {"cacheWriteInputTokens": -2},
        {"totalTokens": 15.0},
        {"outputTokens": 8},
    ],
)
def test_bad_counters_do_not_supply_a_cost_or_prevent_a_receipt(native, override):
    invalid = usage()
    invalid["message"]["params"]["tokenUsage"]["total"].update(override)
    row, dispatch = native(
        *_thread(), _turn_request(), _turn_response(), invalid, notice()
    )
    assert row["terminal"] and dispatch["session_id"] == "session"
    assert row["complete_counts"] is None and row["last_reported"] is None
    assert row["usage_error"]


def test_invalid_update_cannot_be_hidden_by_later_counts(native):
    row, _ = native(
        *_thread(),
        _turn_request(),
        _turn_response(),
        usage(15),
        usage(12),
        usage(20),
        notice(),
    )
    assert row["terminal"] and row["usage_error"]
    assert row["last_reported"]["total"] == 15
    assert row["complete_counts"] is None


def test_unreported_provider_is_unknown_unless_excluded_by_the_protocol(native):
    from native_usage import usage_totals

    row, _ = native(*_thread(), _turn_request(), _turn_response(), usage(), notice())
    mixed = usage_totals([row], arm="W")
    assert mixed["codex"]["total"]["complete_total"] == 15
    assert mixed["claude"]["total"]["complete_total"] is None
    assert usage_totals([row], arm="S")["claude"]["total"]["complete_total"] == 0


def test_non_numeric_claude_completion_cannot_prove_cost_or_dispatch(native, tmp_path):
    from native_usage import dispatch, meter

    path = tmp_path / ("claude-" + "b" * 32 + ".jsonl")
    messages = [
        {"kind": "spawn", "argv": ["claude", "--model", "fixture"]},
        {
            "kind": "recv",
            "message": {"type": "system", "subtype": "init", "session_id": "session"},
        },
        {
            "kind": "recv",
            "message": {
                "type": "result",
                "session_id": "session",
                "total_cost_usd": False,
                "usage": {
                    "output_tokens": True,
                    "input_tokens": 10,
                    "cache_read_input_tokens": 2,
                    "cache_creation_input_tokens": 3,
                },
            },
        },
    ]
    path.write_text(
        "".join(
            json.dumps(dict(item, seq=i)) + "\n" for i, item in enumerate(messages, 1)
        )
    )
    assert dispatch(path) is None
    row = meter(path)
    assert row["complete_counts"] is None and row["client_estimate_usd"] is None


@pytest.mark.parametrize(
    ("inputs", "outputs", "reads", "writes"),
    [(9, 9, 2, 1), (15, 4, 2, 1), (15, 5, 1, 1), (15, 5, 2, 0), (11, 5, 5, 1)],
    ids=["input", "output", "read", "write", "fresh"],
)
def test_higher_total_cannot_hide_a_decreasing_component(
    native, inputs, outputs, reads, writes
):
    from native_usage import usage_totals

    changed = usage()
    changed["message"]["params"]["tokenUsage"]["total"].update(
        inputTokens=inputs,
        outputTokens=outputs,
        totalTokens=inputs + outputs,
        cachedInputTokens=reads,
        cacheWriteInputTokens=writes,
    )
    row, proof = native(
        *_thread(),
        _turn_request(),
        _turn_response(),
        usage(),
        changed,
        usage(30),
        notice(),
    )
    assert proof["session_id"] == row["session_id"] == "session" and row["terminal"]
    assert row["complete_counts"] is None and row["usage_error"]
    assert row["last_reported"]["total"] == 15
    assert (
        usage_totals([row])["codex"]["input_including_cache"]["complete_total"] is None
    )


def test_optional_cache_count_can_be_absent_but_not_reset(native):
    start = (*_thread(), _turn_request(), _turn_response(), usage())
    gap = usage(16)
    del gap["message"]["params"]["tokenUsage"]["total"]["cacheWriteInputTokens"]
    row, _ = native(*start, gap, notice())
    assert row["complete_counts"]["total"] == 16
    assert row["complete_counts"]["cache_write"] is None
    assert row["complete_counts"]["fresh_input"] is None
    valid, _ = native(*start, gap, usage(20), usage(20), notice())
    assert valid["complete_counts"]["fresh_input"] == 12
    reset = usage(20)
    reset["message"]["params"]["tokenUsage"]["total"]["cacheWriteInputTokens"] = 0
    invalid, _ = native(*start, gap, reset, notice())
    assert invalid["complete_counts"] is None and invalid["usage_error"]
    assert invalid["last_reported"]["total"] == 16


def test_missing_cache_writes_still_have_to_fit_known_input_counts(native):
    # First update contains 7 fresh, 2 cached and 1 cache-write tokens.
    # Eleven total inputs can't cover 7 fresh, 4 cached and that earlier write.
    partial = usage(16)
    counts = partial["message"]["params"]["tokenUsage"]["total"]
    del counts["cacheWriteInputTokens"]
    counts["cachedInputTokens"] = 4
    row, _ = native(
        *_thread(), _turn_request(), _turn_response(), usage(), partial, notice()
    )
    assert row["complete_counts"] is None and row["usage_error"]
    assert row["last_reported"]["total"] == 15


@pytest.mark.parametrize("resume", [False, True])
def test_non_read_inputs_cannot_shrink_between_partial_counts(native, resume):
    # A partial count still proves the subtotal of fresh and cache-write inputs.
    first, second = usage(20), usage(21)
    del first["message"]["params"]["tokenUsage"]["total"]["cacheWriteInputTokens"]
    counts = second["message"]["params"]["tokenUsage"]["total"]
    if not resume:
        del counts["cacheWriteInputTokens"]
    start = (*_thread(), _turn_request(), _turn_response(), usage(), first)
    counts["cachedInputTokens"] = 3
    valid, _ = native(*start, second, notice())
    assert valid["complete_counts"]["total"] == 21
    counts["cachedInputTokens"] = 4
    invalid, _ = native(*start, second, notice())
    assert invalid["complete_counts"] is None and invalid["usage_error"]
    assert invalid["last_reported"]["total"] == 20
