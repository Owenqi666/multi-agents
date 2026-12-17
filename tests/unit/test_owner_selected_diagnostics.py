"""Selected tests report the packet and the diagnostic stream independently."""

import io
import json

import pytest
import test_owner_selected_history as plans

from multi_agent.adapters.public_test_bridge import CONSOLE_OUTPUT_BYTES, _read_output
from multi_agent.cli import owner_selected_tests
from multi_agent.cli.behavior_evidence import MAX_BEHAVIOR_BYTES
from multi_agent.cli.owner_selected_review import selected_requests

repository = plans.repository
history = plans.history
TAIL = "first line\n第二行\n".encode()
EXACT = b"." * (CONSOLE_OUTPUT_BYTES - len(TAIL)) + TAIL


def observer(monkeypatch, log, *, passed=True, overflow=False):
    packet = json.dumps([[{"name": "test-1", "passed": passed}], None]).encode()
    if overflow:
        # The retained tail is valid JSON. It still cannot count as a complete packet.
        packet = packet.rjust(MAX_BEHAVIOR_BYTES + 1)

    def run(job, root, seconds, *, observation_limit):
        assert observation_limit == MAX_BEHAVIOR_BYTES
        return {
            "exit_code": 0 if passed else 1,
            **_read_output(io.BytesIO(packet), observation_limit),
            "diagnostics": _read_output(io.BytesIO(log), CONSOLE_OUTPUT_BYTES),
        }

    monkeypatch.setattr(owner_selected_tests, "run_public_test", run)
    return len(packet)


@pytest.mark.parametrize(
    "log,passed,overflow,status",
    [
        pytest.param(b"", True, False, "passed", id="empty"),
        pytest.param(EXACT, True, False, "passed", id="exact"),
        pytest.param("文".encode() + EXACT[2:], True, False, "passed", id="split-utf8"),
        pytest.param(b"lost\n" + EXACT, False, False, "failed", id="diagnostic-only"),
        pytest.param(TAIL, True, True, "unverified", id="packet-only"),
        pytest.param(b"lost\n" + EXACT, True, True, "unverified", id="both"),
    ],
)
def test_selected_streams(
    repository, history, monkeypatch, log, passed, overflow, status
):
    _, register, _ = history
    candidate = plans.public.commit(
        repository, **{"test_status.py": "def test_status(): pass\n"}
    )
    size = observer(monkeypatch, log, passed=passed, overflow=overflow)
    result = register(1, "test", candidate, plans.SELECT)
    assert result["status"] == status
    assert result["output_bytes"] == size and result["truncated"] is overflow
    expected = log[-CONSOLE_OUTPUT_BYTES:].decode(errors="replace")
    if overflow:
        assert result["output"].startswith(expected) and not result["checks"]
    else:
        assert result["output"] == expected
    assert result["diagnostic_bytes"] == len(log)
    assert result["diagnostic_truncated"] is (len(log) > CONSOLE_OUTPUT_BYTES)


def test_legacy_selection_keeps_its_plan_and_bytes(
    tmp_path, repository, history, monkeypatch
):
    attempts, register, review = history
    candidate = plans.public.commit(
        repository, **{"test_status.py": "def test_status(): pass\n"}
    )
    observer(monkeypatch, b"lost\n" + EXACT)
    register(1, "test", candidate, plans.SELECT)
    (current,) = attempts[0]["selected_requests"]
    path = tmp_path / "run-1/public-tests/test.json"
    old = json.loads(path.read_bytes())
    old.pop("diagnostic_bytes", None)
    old.pop("diagnostic_truncated", None)
    raw = json.dumps(old).encode()
    path.write_bytes(raw)
    attempts[0]["selected_requests"] = selected_requests(path.parents[1])
    assert attempts[0]["selected_requests"][0]["plan"] == current["plan"]
    result = review(candidate)["runs"][0]["result"]
    assert result["status"] == "passed" and result["diagnostic_truncated"] is True
    assert path.read_bytes() == raw
