"""Bind frozen public behavior receipts to the exact child and replay inputs."""

import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

HEAD = "a" * 40


@pytest.fixture
def behavior(monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[2] / "scripts/workflow_benchmark")
    )
    import workbench_behavior

    return workbench_behavior


def save(path, data):
    body = json.dumps(data).encode()
    path.write_bytes(body)
    return hashlib.sha256(body).hexdigest()


def child(path, result=True, letter="b"):
    check = {"name": "observed", "expected": True, "actual": result, "passed": result}
    if result is None:
        check = {"name": "observed", "kind": "unverified", "reason": "not reached"}
    identity = {"candidate": HEAD, "passed": result, "probe_sha256": letter * 64}
    packet = {
        **identity,
        "checks": [check],
        "exit_code": 2 if result is None else int(not result),
        "result_sha256": "c" * 64,
        "declarations_sha256": "d" * 64,
        "observer_execution_sha256": "e" * 64,
    }
    return {**identity, "path": str(path), "sha256": save(path, packet)}


@pytest.mark.parametrize("change", ["candidate", "passed", "probe_sha256", "exit_code"])
def test_combining_rechecks_the_second_child_itself(behavior, tmp_path, change):
    path = tmp_path / "part"
    one, two = child(tmp_path / "one"), child(path, letter="e")
    packet = json.loads(path.read_bytes())
    packet[change] = {
        "candidate": "f" * 40,
        "passed": False,
        "probe_sha256": "f" * 64,
        "exit_code": False,
    }[change]
    two["sha256"] = save(path, packet)
    with pytest.raises(ValueError):
        behavior.merge_observations(HEAD, [one, two])
    assert not list(tmp_path.glob("combined-*.json"))


@pytest.mark.parametrize("result", [True, False, None])
def test_existing_combination_requires_its_own_typed_values(behavior, tmp_path, result):
    parts = [child(tmp_path / "one"), child(tmp_path / "two", result, "e")]
    first = behavior.merge_observations(HEAD, parts)
    assert first["passed"] is result
    saved = Path(first["path"])
    merged = json.loads(saved.read_bytes())
    reordered = save(saved, dict(reversed(list(merged.items()))))
    assert reordered != first["sha256"]
    assert behavior.merge_observations(HEAD, parts)["sha256"] == reordered
    merged["checks"][0]["actual"] = 1
    wrong = save(saved, merged)
    with pytest.raises(ValueError):
        behavior.merge_observations(HEAD, parts)
    assert behavior.file_hash(saved) == wrong


def test_restoring_a_failed_child_between_reads_cannot_approve_the_other_bytes(
    behavior, monkeypatch, tmp_path
):
    path = tmp_path / "second"
    first, failed = child(tmp_path / "first"), child(path, False, "e")
    original = path.read_bytes()
    child(path, True, "e")
    read = Path.read_bytes

    def restore(self):
        data = read(self)
        if self == path:
            path.write_bytes(original)
        return data

    with monkeypatch.context() as m:
        m.setattr(Path, "read_bytes", restore)
        with pytest.raises(ValueError, match="changed"):
            behavior.merge_observations(HEAD, [first, failed])
    assert path.read_bytes() == original
    assert behavior.merge_observations(HEAD, [first, failed])["passed"] is False


def test_cached_observation_parses_the_bytes_covered_by_the_process_receipt(
    behavior, monkeypatch, tmp_path
):
    script, data = tmp_path / "program", tmp_path / "probe.json"
    script.write_text("# replay only")
    runner = [sys.executable, str(script)]
    probe = {"argv": runner, "sha256": behavior.file_hash(script)}
    bench = SimpleNamespace(repo=tmp_path / "repo", calls=[])
    argv = [
        *runner,
        "--repo",
        str(bench.repo),
        "--candidate",
        HEAD,
        "--output",
        str(data),
    ]
    checks = [{"name": "measured", "expected": True, "actual": True, "passed": True}]
    original = {"candidate": HEAD, "passed": True, "checks": checks}
    stamp = save(data, original)
    save(tmp_path / "process.json", {"argv": argv, "exit_code": 0, "raw_sha256": stamp})
    monkeypatch.setattr(behavior, "git", lambda *args: HEAD.encode())
    read = Path.read_bytes
    changed = {**original, "checks": [{**checks[0], "actual": 1, "expected": 1}]}

    def replace(self):
        current = read(self)
        if self == data:
            save(
                self,
                changed
                if json.loads(current)["checks"][0]["expected"] is True
                else original,
            )
        return current

    def replay():
        return behavior.run_behavior(
            bench, "s", HEAD, probe, receipt_dir=tmp_path, replay_only=True
        )

    with monkeypatch.context() as m:
        m.setattr(Path, "read_bytes", replace)
        measured = replay()
    record = Path(measured["path"])
    packet = json.loads(record.read_bytes())
    assert packet["result_sha256"] == stamp
    assert packet["checks"][0]["actual"] is True
    save(data, original)
    assert replay() == measured
    packet["checks"] = changed["checks"]
    wrong = save(record, packet)
    with pytest.raises(ValueError):
        replay()
    assert behavior.file_hash(record) == wrong
    assert not bench.calls


@pytest.mark.parametrize("mixed", [False, True])
def test_combined_ordinary_probes_remeasure_their_own_checks(behavior, tmp_path, mixed):
    from multi_agent.core.behavior_history import BehaviorReview, remeasured

    def observed(candidate, *, swap=False):
        folder = tmp_path / (candidate + ("-swap" if swap else ""))
        folder.mkdir()
        children = []
        for index, probe in enumerate(("1", "2")):
            ok = index == 0 or candidate != HEAD
            row = {
                "name": "limit",
                "input": 48 + (1 - index if swap else index),
                "expected": True,
                "actual": ok,
                "passed": ok,
            }
            result = {"candidate": candidate, "probe_sha256": probe * 64, "passed": ok}
            path = folder / probe
            packet = {**result, "exit_code": int(not ok), "checks": [row]}
            if mixed and index:
                packet["checks"].append(
                    {"name": "control", "expected": 1, "actual": 1, "passed": True}
                )
                packet["repair_obligations"] = {
                    "findings": {"issue": ["limit"]},
                    "controls": ["control"],
                }
                packet["finding_source_sha256"] = {"issue": "9" * 64}
            digest = save(path, packet)
            children.append({**result, "path": str(path), "sha256": digest})
        result = behavior.merge_observations(candidate, children)
        packet = behavior.observation_packet(result)
        return BehaviorReview(
            ("round",), "snapshot", None, packet, None, result["passed"]
        )

    before = observed(HEAD)
    fresh = "f" * 40
    assert not remeasured(before, observed(fresh, swap=True), fresh)
    assert remeasured(before, observed(fresh), fresh)


def test_cached_ordinary_combination_keeps_exact_pre_slice_receipt(behavior, tmp_path):
    parts = [child(tmp_path / "one"), child(tmp_path / "two", False, "e")]
    combined = behavior.merge_observations(HEAD, parts)
    target = Path(combined["path"])
    earlier = json.loads(target.read_bytes())
    for part in earlier["component_evidence"]:
        part.pop("repair_check_slice", None)
    digest = save(target, earlier)
    assert behavior.merge_observations(HEAD, parts)["sha256"] == digest
    assert behavior.file_hash(target) == digest
    earlier["component_evidence"][1]["exit_code"] = True
    invalid = save(target, earlier)
    with pytest.raises(ValueError, match="combined public receipt changed"):
        behavior.merge_observations(HEAD, parts)
    assert behavior.file_hash(target) == invalid
