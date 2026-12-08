import json
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def routing(monkeypatch):
    scripts = Path(__file__).resolve().parents[2] / "scripts/workflow_benchmark"
    monkeypatch.syspath_prepend(str(scripts))
    import quota_order

    monkeypatch.setattr(quota_order, "time", SimpleNamespace(time=lambda: 1900))
    return quota_order


@pytest.fixture
def native_log(tmp_path):
    directory = tmp_path / "runs/F01/O/state/direct/logs"
    directory.mkdir(parents=True)
    return directory / f"claude-{'1' * 32}.jsonl"


def _record(seq, message):
    return (
        json.dumps(
            {
                "proc": "claude",
                "stream": "stdout",
                "kind": "recv",
                "seq": seq,
                "message": message,
            }
        ).encode()
        + b"\n"
    )


def _limit(status):
    return {
        "type": "rate_limit_event",
        "rate_limit_info": {
            "status": status,
            "overageStatus": "rejected",
            "resetsAt": 2000,
        },
    }


def _row(idx, arm, phase="waiting", started=None):
    return {
        "idx": idx,
        "case_id": f"F{idx:02}",
        "arm": arm,
        "phase": phase,
        "started": started,
    }


def test_native_warning_then_partial_rejection_and_expiry(
    tmp_path, native_log, routing
):
    native_log.write_bytes(_record(1, _limit("allowed_warning")))
    assert routing.active_limit(tmp_path, 1900) is None
    with native_log.open("ab") as stream:
        stream.write(_record(2, _limit("rejected"))[:-1])
    assert routing.active_limit(tmp_path, 1900) is None
    with native_log.open("ab") as stream:
        stream.write(b"\n")
    evidence = {"reset_epoch": 2000, "source": str(native_log), "seq": 2}
    assert routing.active_limit(tmp_path, 1900) == evidence
    assert routing.active_limit(tmp_path, 1999) == evidence
    assert routing.active_limit(tmp_path, 2000) is None


@pytest.mark.parametrize(
    "provider_error,with_reset,confirmed",
    [(True, True, True), (True, False, False), (False, True, False)],
)
def test_api_429_needs_provider_error_and_explicit_reset(
    tmp_path, native_log, routing, provider_error, with_reset, confirmed
):
    message = {
        "type": "assistant",
        "api_error_status": 429,
        "is_api_error_message": provider_error,
    }
    if with_reset:
        message["api_error_params"] = {
            "rate_limit_info": {"status": "rejected", "resetsAt": 2000}
        }
    native_log.write_bytes(_record(1, message))
    evidence = routing.active_limit(tmp_path, 1900)
    assert evidence == (
        {"reset_epoch": 2000, "source": str(native_log), "seq": 1}
        if confirmed
        else None
    )


def test_choose_promotes_earliest_direct_s_only_during_rejection(
    tmp_path, native_log, routing
):
    w, o, s, later_s = _row(1, "W"), _row(2, "O"), _row(3, "S"), _row(4, "S")
    rows = [w, o, s, later_s]
    native_log.write_bytes(_record(1, _limit("allowed_warning")))
    assert routing.choose(tmp_path, rows) == w
    with native_log.open("ab") as stream:
        stream.write(_record(2, _limit("rejected")))
    assert routing.choose(tmp_path, rows) == s
    receipt_path = tmp_path / "operations/quota-routing-20261201/decisions/F03-S.json"
    receipt = receipt_path.read_bytes()
    record = json.loads(receipt)
    assert record["selected"] == ["F03", "S"]
    assert record["deferred"] == ["F01", "W"]
    assert record["registered_idx"] == 3
    assert record["provider_receipt"] == {
        "reset_epoch": 2000,
        "source": str(native_log),
        "seq": 2,
    }
    assert routing.choose(tmp_path, rows) == s
    assert receipt_path.read_bytes() == receipt
    assert routing.choose(tmp_path, [w, o]) is None
    assert routing.select(rows, None) == w


@pytest.mark.parametrize(
    "phase,started", [("running", None), ("sealed", None), ("reserved", 1800)]
)
def test_select_keeps_in_progress_arm_ahead_of_direct_s(routing, phase, started):
    owner = _row(3, "O", phase, started)
    rows = [_row(1, "W"), _row(2, "S"), owner]
    assert routing.select(rows, {"reset_epoch": 2000}) == owner
    assert routing.select(rows, None) == owner


def test_choose_recovers_reserved_arm_after_clock_precedes_queue_update(
    tmp_path, native_log, routing
):
    owner = _row(3, "O", "reserved")
    rows = [_row(1, "W"), _row(2, "S"), owner]
    native_log.write_bytes(_record(1, _limit("rejected")))
    directory = tmp_path / "runs/F03/O"
    directory.mkdir(parents=True)
    (directory / "clock.json").write_text('{"started":1800}\n')
    assert routing.choose(tmp_path, rows) == owner
    assert not (tmp_path / "operations").exists()
