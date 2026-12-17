"""Preserve failed checks on their actual delivery, even when commits repeat."""

import json
from pathlib import Path

import pytest
import test_suite_recheck_gap as suite

from multi_agent.cli import project_owner_work

project = suite.project
ledger = suite.ledger
expected_output = suite.expected_output
synthetic_codex_auth_and_fake_environment = (
    suite.synthetic_codex_auth_and_fake_environment
)


@pytest.mark.parametrize(
    "case", ["earlier", "latest", "only", "no_measurement", "explicit"]
)
def test_failed_check_requires_its_own_delivery(
    ledger, expected_output, monkeypatch, tmp_path, case
):
    options = ("--runtime-read-path", str(expected_output.parent))
    first = ledger.run("run", *options)
    sha = first["candidate"]
    ledger.change = False
    feedback = tmp_path / "repeat"
    feedback.write_text("Reconfirm this exact proposal without any further edits.")

    def another_delivery():
        newer = ledger.run("run", "--feedback", str(feedback), *options)
        assert len(newer["attempts"]) == 2 and newer["candidate"] == sha
        refs = {
            json.loads(Path(entry["receipt"]).read_bytes())["delivery"]["ref"]
            for entry in newer["attempts"]
        }
        assert len(refs) == 2

    if case == "latest":
        another_delivery()
    expected_output.write_text("revision = 2\n")
    saved = ledger.root / "checks" / (sha + ".json")
    write = project_owner_work._write

    def legacy_write(path, row):
        if path == saved and row.get("status") == "failed":
            assert [r["exit_code"] for r in row["commands"]] == [0, 1]
            old = {k: row[k] for k in ("candidate", "status", "commands", "reason")}
            if case == "no_measurement":
                old = {
                    "candidate": sha,
                    "status": "unverified",
                    "reason": "Earlier diagnostic",
                }
            write(path, row if case == "explicit" else old)
            raise suite.ControllerGone
        return write(path, row)

    with monkeypatch.context() as old:
        old.setattr(project_owner_work, "_write", legacy_write)
        with pytest.raises(suite.ControllerGone):
            ledger.run("work", *options)
    original = saved.read_bytes()
    repeated = case in {"earlier", "no_measurement", "explicit"}
    if repeated:
        another_delivery()
    displayed = ledger.run("show")
    check = displayed["public_verification"]
    assert displayed["workflow_outcome"] == "open"
    if repeated:
        assert check["status"] == "unverified"
        assert "delivery" in check["reason"] and "commands" not in check
        assert check != json.loads(original)
    else:
        assert check["status"] == "failed" and check == json.loads(original)

    opinion = ledger.run("review", "--candidate", sha)
    assert ledger.turns[-1][1]["public_verification"] == check
    assert opinion["review"]["request"]["delivery_attempt"] == len(
        displayed["attempts"]
    )
    assert opinion["workflow_outcome"] == "open"
    assert saved.read_bytes() == original
    assert ledger.run("show")["public_verification"] == check
    before = len(ledger.turns)
    same = ledger.run("review", "--candidate", sha)
    assert len(ledger.turns) == before
    assert same["independently_reviewed"]
    assert same["review"] == opinion["review"]
    assert same["workflow_outcome"] == "open"
    expected_output.write_text("revision = 1\n")
    verified = ledger.run("work", *options)
    assert verified["workflow_outcome"] == "checks_and_review_passed"
    assert verified["candidate"] == sha
    assert verified["attempts"] == displayed["attempts"]
    assert verified["reviews"][:-1] == opinion["reviews"]
    folder = Path(verified["public_verification"]["commands"][0]["manifest"]).parents[2]
    assert (folder / "previous-check.json").read_bytes() == original


def test_review_of_repeated_commit_with_old_success_is_idempotent(
    ledger, expected_output, tmp_path
):
    options = ("--runtime-read-path", str(expected_output.parent))
    first = ledger.run("work", *options)
    assert first["workflow_outcome"] == "checks_and_review_passed"
    sha = first["candidate"]
    feedback = tmp_path / "repeat"
    feedback.write_text("Deliver this exact proposal once more.")
    ledger.change = False
    current = ledger.run("run", "--feedback", str(feedback), *options)
    assert current["candidate"] == sha and len(current["attempts"]) == 2
    before = len(ledger.turns)
    review = ledger.run("review", "--candidate", sha)
    assert review["review"]["request"]["delivery_attempt"] == 2
    assert ledger.turns[-1][1]["public_verification"]["status"] == "unverified"
    again = ledger.run("review", "--candidate", sha)
    assert len(ledger.turns) == before + 1
    assert again["reviews"] == first["reviews"] + [review["review"]]
    assert again["independently_reviewed"]
    assert again["public_verification"]["status"] == "unverified"
    assert again["workflow_outcome"] == "open"

    # A conflict within the record is not a confirmed earlier check.
    path = ledger.root / "checks" / (sha + ".json")
    previous = path.read_bytes()
    mismatched = json.loads(previous)
    assert mismatched["delivery_attempt"] == 1
    mismatched["delivery_attempt"] = 2
    try:
        path.write_text(json.dumps(mismatched))
        damaged = ledger.run("show")
        assert damaged["workflow_outcome"] == "open"
        assert not damaged["independently_reviewed"]
        assert "another delivery" in damaged["workflow_note"]
    finally:
        path.write_bytes(previous)
    assert ledger.run("show")["independently_reviewed"]
