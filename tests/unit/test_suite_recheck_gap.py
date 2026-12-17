"""A confirmed suite stop cannot restore an obsolete whole-task approval."""

import asyncio
import json
import sys
from pathlib import Path

import pytest
import test_owner_recovery as recovery

from multi_agent.cli import integration_tests, project_owner, project_owner_work

project = recovery.project
ledger = recovery.ledger
synthetic_codex_auth_and_fake_environment = (
    recovery.synthetic_codex_auth_and_fake_environment
)


class ControllerGone(BaseException):
    pass


@pytest.fixture(autouse=True)
def expected_output(monkeypatch, tmp_path):
    runtime = tmp_path / "test-data"
    runtime.mkdir()
    expected = runtime / "expected.txt"
    expected.write_text("revision = 1\n")

    register_smoke = recovery.owners._register_smoke

    def register(project):
        repo, _, data, goals, capture = register_smoke(project)
        path = repo / ".multi-agent/rules.yaml"
        rules = json.loads(path.read_bytes())
        program = (
            "from pathlib import Path\n"
            "actual = Path('feature.py').read_text()\n"
            f"expected = Path({str(expected)!r}).read_text()\n"
            "assert actual == expected, 'current public assertion failed'\n"
        )
        rules["commands"]["verify"] = {
            "executable": sys.executable,
            "args": ["-ISB", "-c", program],
        }
        path.write_text(json.dumps(rules))
        git = recovery.projects._git
        git(
            repo,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@localhost",
            "commit",
            "-qam",
            "register two public checks",
        )
        return repo, git(repo, "rev-parse", "HEAD"), data, goals, capture

    monkeypatch.setattr(recovery.owners, "_register_smoke", register)
    return expected


@pytest.mark.parametrize("race", ["restart", "recheck", "first"])
def test_recheck_failure_cannot_restore_historical_approval(
    ledger, expected_output, monkeypatch, race
):
    options = ("--runtime-read-path", str(expected_output.parent))
    first = ledger.run("run" if race == "first" else "work", *options)
    prior = first.get("public_verification")
    if prior:
        assert first["workflow_outcome"] == "checks_and_review_passed"
        assert [v["exit_code"] for v in prior["commands"]] == [0, 0]
        path = ledger.root / "checks" / (first["candidate"] + ".json")
        # An older writer may have serialized this same record differently.
        previous = json.dumps(prior, indent=2).encode()
        path.write_bytes(previous)
        assert ledger.run("show")["workflow_outcome"] == "checks_and_review_passed"
    else:
        assert race == "first" and first["workflow_outcome"] == "open"
    check = project_owner_work._public_check
    measured = []

    def after_settlement(*args, **kwargs):
        row = check(*args, **kwargs)
        assert row["candidate"] == first["candidate"]
        assert row["status"] == "failed", row
        one, two = row["commands"]
        assert one["qualified"] and one["exit_code"] == 0
        assert two["qualified"] and two["exit_code"] == 1
        assert "AssertionError: current public assertion failed" in two["stderr"]
        for item in (one, two):
            manifest = json.loads(Path(item["manifest"]).read_bytes())
            assert manifest["candidate"] == first["candidate"]
            assert manifest["test_attempt"] == first["attempts"][-1]["attempt"]
            assert manifest["process_stopped"] is True and manifest["qualified"] is True
            assert manifest["actual_result"]["request_settled"] is True
        if prior:
            assert two["manifest"] != prior["commands"][1]["manifest"]
        measured.append(row)
        raise ControllerGone

    def lose_recheck():
        expected_output.write_text("revision = 2\n")
        with monkeypatch.context() as local:
            local.setattr(project_owner_work, "_public_check", after_settlement)
            with pytest.raises(ControllerGone):
                ledger.run("work", *options)

    if race != "restart":
        # A completed a green recheck. B measured a failure before A could
        # publish and crashed. A's delayed result must not supersede B.
        def interleave(*args, **kwargs):
            green = check(*args, **kwargs)
            assert green["status"] == "passed"
            lose_recheck()
            return green

        with monkeypatch.context() as local:
            local.setattr(project_owner_work, "_public_check", interleave)
            older = ledger.run("work", *options)
        assert older["workflow_outcome"] == "open"
    else:
        lose_recheck()
    assert len(measured) == 1
    after = ledger.run("show")
    assert (
        after["attempts"] == first["attempts"] and after["reviews"] == first["reviews"]
    )
    assert after["candidate"] == first["candidate"]
    assert after.get("failure_category") != "cleanup_incomplete"
    assert len(ledger.turns) == 1 + len(first["reviews"])
    expected_output.write_text("revision = 1\n")
    resumed = ledger.run("work", *options)
    assert resumed["workflow_outcome"] == "checks_and_review_passed"
    assert resumed["candidate"] == first["candidate"]
    assert resumed["reviews"][:-1] == first["reviews"]
    assert len(ledger.turns) == 2 + len(first["reviews"])
    assert after["workflow_outcome"] == "open" and not after["independently_reviewed"]
    assert (after.get("public_verification") or {}).get("status") != "passed"
    if prior:
        assert after["public_verification"]["check_id"] != prior["check_id"]
        assert resumed["public_verification"]["check_id"] != prior["check_id"]
        archives = ledger.root.parents[1].glob("owner-tests-*/previous-check.json")
        assert sum(archive.read_bytes() == previous for archive in archives) == 1


@pytest.mark.parametrize("action", ["run", "work"])
def test_newer_success_survives_delayed_failure(
    ledger, expected_output, monkeypatch, action
):
    options = ("--runtime-read-path", str(expected_output.parent))
    first = ledger.run(action, *options)
    expected_output.write_text("revision = 2\n")
    check = project_owner_work._public_check
    winner = []

    def interleave(*args, **kwargs):
        failed = check(*args, **kwargs)
        assert failed["status"] == "failed"
        expected_output.write_text("revision = 1\n")
        with monkeypatch.context() as local:
            local.setattr(project_owner_work, "_public_check", check)
            winner.append(ledger.run("work", *options))
        return failed

    monkeypatch.setattr(project_owner_work, "_public_check", interleave)
    stale = ledger.run("work", *options)
    assert stale["workflow_outcome"] == "open" and not stale["independently_reviewed"]
    assert "changed" in stale["workflow_note"].lower()
    current = ledger.run("show")
    assert current == winner[0]
    assert current["workflow_outcome"] == "checks_and_review_passed"
    assert current["attempts"] == first["attempts"]
    assert current["reviews"][:-1] == first["reviews"]


@pytest.mark.parametrize("preview", [False, True])
def test_second_command_missing_snapshot_holds_the_suite(
    ledger, expected_output, monkeypatch, preview
):
    options = ("--runtime-read-path", str(expected_output.parent))
    if not preview:
        assert (
            ledger.run("work", *options)["workflow_outcome"]
            == "checks_and_review_passed"
        )
    adapter = integration_tests.TaskTestRuntimeAdapter
    run = adapter.run
    calls = []

    async def lose_second(self, command, *, sequence):
        calls.append(sequence)
        if sequence == 1:
            return await run(self, command, sequence=sequence)
        raise OSError("lost response")

    def missing_snapshot(self):
        calls.append("snapshot")
        raise OSError("lost snapshot")

    turn = project_owner._turn

    def request(role, args, *rest):
        answer = turn(role, args, *rest)
        for token in ("one", "two"):
            result = asyncio.run(args._public_test_bridge.measure(token, 20))
            assert result["status"] == "unverified"
        return answer

    with monkeypatch.context() as local:
        local.setattr(adapter, "run", lose_second)
        local.setattr(adapter, "snapshot", missing_snapshot)
        if preview:
            local.setattr(project_owner, "_turn", request)
        stopped = ledger.run("run" if preview else "work", *options, status=1)
    assert calls == [1, 2, "snapshot"]
    assert stopped["failure_category"] == "cleanup_incomplete"
    assert stopped["workflow_outcome"] == "open"
    if preview:
        assert not stopped["candidate"] and (ledger.root / "run-1/workspace").is_dir()
    else:
        assert stopped["public_verification"]["process_stopped"] is None
    assert ledger.run("show")["failure_category"] == "cleanup_incomplete"
    assert "stop" in ledger.refuse("work").lower()
