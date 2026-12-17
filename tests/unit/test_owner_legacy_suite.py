"""A legacy controller can settle a later test without updating its compact record."""

import json
import os
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_suite_recheck_gap as suite

from multi_agent.cli import owner_suite_history, project_owner_work

project = suite.project
ledger = suite.ledger
expected_output = suite.expected_output
synthetic_codex_auth_and_fake_environment = (
    suite.synthetic_codex_auth_and_fake_environment
)


def test_unindexed_legacy_measurement_requires_a_new_check(
    ledger, expected_output, monkeypatch
):
    options = ("--runtime-read-path", str(expected_output.parent))
    approved = ledger.run("work", *options)
    assert approved["workflow_outcome"] == "checks_and_review_passed"
    sha = approved["candidate"]
    path = ledger.root / "checks" / (sha + ".json")
    saved = path.read_bytes()
    prior = ledger.root / "state.json"
    index = prior.read_bytes()
    expected_output.write_text("revision = 2\n")
    run = project_owner_work._run_public_suite
    check = project_owner_work._public_check
    measured = []

    async def legacy_suite(*args, **kwargs):
        # Older controllers did not invalidate the previous result before dispatch.
        kwargs.pop("before_handoff", None)
        return await run(*args, **kwargs)

    def interrupt(*args, **kwargs):
        row = check(*args, **kwargs)
        assert row["status"] == "failed"
        assert [command["exit_code"] for command in row["commands"]] == [0, 1]
        measured.append(Path(row["commands"][-1]["manifest"]))
        raise suite.ControllerGone

    with monkeypatch.context() as old:
        old.setattr(project_owner_work, "_run_public_suite", legacy_suite)
        old.setattr(project_owner_work, "_public_check", interrupt)
        with pytest.raises(suite.ControllerGone):
            ledger.run("work", *options)
    (manifest,) = measured
    actual = manifest.read_bytes()
    assert json.loads(actual)["process_stopped"] is True

    transient = manifest.parents[2] / "context/integration-test.json"
    read = Path.read_bytes
    errors = []

    def read_once(path):
        if path == transient and not errors:
            errors.append(path)
            raise OSError("temporarily unavailable")
        return read(path)

    with monkeypatch.context() as failure:
        failure.setattr(Path, "read_bytes", read_once)
        incomplete = ledger.run("show")
    assert errors == [transient]
    assert incomplete["workflow_outcome"] == "open"
    assert not incomplete["independently_reviewed"]
    assert incomplete["public_verification"]["status"] == "unverified"
    assert incomplete["reviews"] == approved["reviews"]

    reopened = ledger.run("show")
    assert reopened == ledger.run("show")
    assert path.read_bytes() == saved and prior.read_bytes() == index
    assert reopened["workflow_outcome"] == "open"
    assert not reopened["independently_reviewed"]
    assert reopened["public_verification"]["status"] == "unverified"
    assert "another public check" in reopened["workflow_note"]

    expected_output.write_text("revision = 1\n")
    fixed = ledger.run("work", *options)
    assert fixed["workflow_outcome"] == "checks_and_review_passed"
    assert fixed["candidate"] == sha and fixed["reviews"][:-1] == approved["reviews"]
    assert fixed["public_verification"] != approved["public_verification"]
    assert manifest.read_bytes() == actual
    assert ledger.run("show")["workflow_outcome"] == "checks_and_review_passed"


def test_only_equivalent_prior_successes_can_support_a_legacy_check(
    tmp_path, monkeypatch
):
    folder = tmp_path / ("owner-tests-" + "a" * 32)
    sibling = tmp_path / ("owner-tests-" + "b" * 32)
    context = dict.fromkeys(owner_suite_history._DELIVERY, "same")
    prep = sibling / "context/integration-test.json"
    prep.parent.mkdir(parents=True)
    prep.write_text(json.dumps(context))
    command = sibling / "logs/command-1/execution.json"
    command.parent.mkdir(parents=True)
    previous = {"status": "failed", "commands": [{"manifest": str(command)}]}
    view = {"reviews": [{"receipt_sha256": "available"}]}

    def signed(*args, **kwargs):
        return {"inputs": {"public_verification": previous}}, "available"

    monkeypatch.setattr(owner_suite_history, "read_receipt", signed)
    with pytest.raises(ValueError, match="another public check"):
        owner_suite_history.verify_suite_history(tmp_path, view, folder, context, {})
    previous["status"] = "passed"
    owner_suite_history.verify_suite_history(tmp_path, view, folder, context, {})


def test_indexing_an_unrelated_suite_rechecks_replaced_preparation(
    tmp_path, monkeypatch
):
    folder = tmp_path / ("owner-tests-" + "a" * 32)
    sibling = tmp_path / ("owner-tests-" + "b" * 32)
    context = dict.fromkeys(owner_suite_history._DELIVERY, "same")
    prep = sibling / "context/integration-test.json"
    prep.parent.mkdir(parents=True)
    prep.write_text(json.dumps({**context, "test_attempt": "other"}))
    (sibling / "logs/command-1").mkdir(parents=True)
    opened = []
    read = owner_suite_history.read_record

    def count(path):
        opened.append(path)
        return read(path)

    monkeypatch.setattr(owner_suite_history, "read_record", count)
    view = {"reviews": []}
    for _ in range(3):
        owner_suite_history.verify_suite_history(tmp_path, view, folder, context, {})
    assert opened == [prep]
    replacement = prep.with_suffix(".new")
    replacement.write_text(json.dumps(context))
    replacement.replace(prep)
    with pytest.raises(ValueError, match="another public check"):
        owner_suite_history.verify_suite_history(tmp_path, view, folder, context, {})
    assert opened == [prep, prep]


def test_repeated_history_and_stop_reads_reuse_preparation_headers(
    tmp_path, monkeypatch
):
    # Exercise the eviction boundary without thousands of on-disk fixtures.
    headers = lru_cache(maxsize=8)(owner_suite_history._header.__wrapped__)
    monkeypatch.setattr(owner_suite_history, "_header", headers)
    root = tmp_path / "project-owners" / "goal"
    goal = SimpleNamespace(git_common_dir="repo")
    view = {"owner_id": "current", "baseline": "base", "reviews": [], "attempts": [{}]}
    context = dict.fromkeys(owner_suite_history._DELIVERY, "same")
    context.update(
        integration_id=view["owner_id"],
        database=str(tmp_path / "reviews.sqlite3"),
        repository=goal.git_common_dir,
        rules_baseline=view["baseline"],
    )
    current = tmp_path / f"owner-tests-{0:032x}"
    for i in range(10):
        folder = tmp_path / f"owner-tests-{i:032x}"
        prep = folder / "context/integration-test.json"
        prep.parent.mkdir(parents=True)
        record = {**context, "integration_id": f"other-{i}"} if i else context
        prep.write_text(json.dumps(record))
        (folder / "logs/command-1").mkdir(parents=True)

    def inspect():
        owner_suite_history.verify_suite_history(root, view, current, context, {})
        assert owner_suite_history.legacy_suite_stop(root, goal, view) is None

    inspect()
    cold = headers.cache_info().misses
    inspect()
    assert headers.cache_info().misses - cold < 9


def test_existing_folder_can_gain_a_measurement_after_a_success(tmp_path):
    current = tmp_path / ("owner-tests-" + "a" * 32)
    sibling = tmp_path / ("owner-tests-" + "b" * 32)
    context = dict.fromkeys(owner_suite_history._DELIVERY, "same")
    for folder in (current, sibling):
        (folder / "context").mkdir(parents=True)
        (folder / "logs").mkdir()
    path = Path("context/integration-test.json")
    (current / path).write_text(json.dumps(context))
    check = {"suite_history": owner_suite_history.suite_history(current)}

    def verify():
        owner_suite_history.verify_suite_history(tmp_path, {}, current, context, check)

    verify()
    (sibling / path).write_text(json.dumps(context))
    verify()
    (sibling / "logs/command-1").mkdir()
    with pytest.raises(ValueError, match="another public check"):
        verify()
    check["suite_history"] = owner_suite_history.suite_history(current)
    verify()


@pytest.mark.parametrize("fault", ["preparation", "command", "logs"])
@pytest.mark.parametrize("error", [OSError, FileNotFoundError])
def test_unreadable_stop_history_requires_a_retry(tmp_path, monkeypatch, fault, error):
    root = tmp_path / "project-owners" / "goal"
    view = {"owner_id": "current", "baseline": "base", "attempts": [{}]}
    goal = SimpleNamespace(git_common_dir="repo")
    context = dict.fromkeys(owner_suite_history._DELIVERY, "same")
    context.update(
        integration_id=view["owner_id"],
        database=str(tmp_path / "reviews.sqlite3"),
        repository=goal.git_common_dir,
        rules_baseline=view["baseline"],
    )
    folder = tmp_path / ("owner-tests-" + "a" * 32)
    prep = folder / "context/integration-test.json"
    prep.parent.mkdir(parents=True)
    prep.write_text(json.dumps(context))
    logs = folder / "logs"
    receipt = logs / "command-1/execution.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text(
        json.dumps(
            {
                "preparation_sha256": owner_suite_history.read_record(prep)[1],
                "integration_id": "current",
                "process_stopped": True,
            }
        )
    )
    unavailable = {"preparation": prep, "command": receipt, "logs": logs}[fault]
    attempts = []

    def failing(original):
        def fail(path):
            if not isinstance(path, int) and Path(path) == unavailable:
                attempts.append(path)
                raise error("temporarily unavailable")
            return original(path)

        return fail

    with monkeypatch.context() as patch:
        if fault == "logs":
            patch.setattr(os, "scandir", failing(os.scandir))
            patch.setattr(os, "listdir", failing(os.listdir))
        else:
            patch.setattr(Path, "read_bytes", failing(Path.read_bytes))
        note = owner_suite_history.legacy_suite_stop(root, goal, view)
        assert attempts
        assert note and "stop" in note.lower()
    assert owner_suite_history.legacy_suite_stop(root, goal, view) is None
    receipt.unlink()
    assert owner_suite_history.legacy_suite_stop(root, goal, view) is None


def test_missing_preparation_with_commands_requires_attribution(tmp_path):
    current = tmp_path / ("owner-tests-" + "a" * 32)
    sibling = tmp_path / ("owner-tests-" + "b" * 32)
    context = dict.fromkeys(owner_suite_history._DELIVERY, "same")
    receipt = sibling / "logs/command-1/execution.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text(json.dumps({"integration_id": "other"}))
    owner_suite_history.verify_suite_history(
        tmp_path, {"reviews": []}, current, context, {}
    )
    receipt.write_text(json.dumps({"integration_id": "same"}))
    with pytest.raises(ValueError, match="preparation"):
        owner_suite_history.verify_suite_history(
            tmp_path, {"reviews": []}, current, context, {}
        )
