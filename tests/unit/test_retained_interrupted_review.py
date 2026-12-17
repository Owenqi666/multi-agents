"""Finished host measurements survive a lost reviewer without replacing its opinion."""

import asyncio
import hashlib
import json

import pytest
import test_owner_measured_calls as measured_calls
import test_owner_recovery as recovery

from multi_agent.cli import owner_selected_review, project_owner

ledger = recovery.ledger
project = recovery.project
synthetic_codex_auth_and_fake_environment = (
    recovery.synthetic_codex_auth_and_fake_environment
)


def test_ordinary_reviews_and_known_summaries_need_no_recovery(tmp_path, monkeypatch):
    def unexpected_read(*args):
        pytest.fail("An indexed or ordinary review opened an orphan measurement")

    monkeypatch.setattr(owner_selected_review, "read_record", unexpected_read)
    planned = {"selected_public_plans": ["test"]}
    entries = [
        {"status": "running", "request": {}},
        {"status": "approved", "request": planned},
        {"status": "interrupted", "request": planned, "selected_public_tests": {}},
    ]
    prior = json.dumps(entries)
    owner_selected_review.restore_selected_measurements(tmp_path, {"reviews": entries})
    assert json.dumps(entries) == prior


def test_old_measurement_cannot_predate_its_registration(ledger, monkeypatch, tmp_path):
    fake = project_owner._turn

    def register(role, args, cwd, folder, prompt, schema, workspace=None):
        if folder.name == "run-1":
            (cwd / "test_feature.py").write_text(
                "from feature import revision\ndef test_value(): assert revision == 2\n"
            )
            return fake(role, args, cwd, folder, prompt, schema, workspace)
        result = asyncio.run(
            args._public_test_bridge.selected_measure(
                {"pytest": ["test_feature.py::test_value"]}, 20
            )
        )
        assert result["status"] == "failed"
        tests = folder / "public-tests"
        tests.mkdir(exist_ok=True)
        (tests / "001.json").write_text(json.dumps({**result, "request_id": "second"}))
        return fake(role, args, cwd, folder, prompt, schema, workspace)

    feedback = tmp_path / "new-feedback.txt"
    feedback.write_text("Check the same delivery against another public example.")
    with monkeypatch.context() as local:
        local.setattr(project_owner, "_turn", register)
        first = ledger.run("run")
        ledger.change = False
        second = ledger.run("run", "--feedback", str(feedback))
    assert second["candidate"] == first["candidate"]
    assert len(second["attempts"]) == 2
    write = project_owner._write

    def stop(path, value):
        if path.name == "selected-public-tests.json":
            value.pop("review_binding", None)
            write(path, value)
            raise KeyboardInterrupt
        return write(path, value)

    with monkeypatch.context() as local:
        local.setattr(project_owner, "_write", stop)
        with pytest.raises(KeyboardInterrupt):
            ledger.run("review")
    view = json.loads((ledger.root / "state.json").read_bytes())
    (entry,) = view["reviews"]
    for key in ("delivery_attempt", "delivery_receipt_sha256"):
        entry["request"].pop(key)
    owner_selected_review.restore_selected_measurements(ledger.root, view)
    assert entry["selected_public_tests"]["status"] == "failed"
    assert not view["independently_reviewed"]


def _check_old_review(root, before, digest):
    # Simulate a pre-binding writer with no delivery number. It may be
    # possible to identify the delivery, but never to infer an opinion.
    view = json.loads(before)
    (entry,) = view["reviews"]
    entry["status"] = "interrupted"
    entry["request"].pop("delivery_attempt")
    entry["request"]["delivery_receipt_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="delivery"):
        owner_selected_review.restore_selected_measurements(root, view)
    entry["request"].pop("delivery_receipt_sha256")
    owner_selected_review.restore_selected_measurements(root, view)
    assert entry["selected_public_tests"]["sha256"] == digest
    assert not view["independently_reviewed"] and view["review"] is None
    entry.pop("selected_public_tests")
    # A markerless record for the same candidate still needs the original test.
    archive = "selected-public-tests.json"
    other = json.loads((root / "review-1" / archive).read_bytes())
    other["runs"][0]["registered_request"]["sha256"] = "0" * 64
    (root / "review-99").mkdir()
    (root / "review-99" / archive).write_text(json.dumps(other))
    entry["attempt"] = 99
    with pytest.raises(ValueError, match="registration"):
        owner_selected_review.restore_selected_measurements(root, view)
    entry["attempt"] = 1
    view["attempts"].append({**view["attempts"][0], "attempt": 2})
    with pytest.raises(ValueError, match="identify the delivery"):
        owner_selected_review.restore_selected_measurements(root, view)


@pytest.mark.parametrize(
    "boundary,repair",
    [
        ("not_measured", False),
        ("published", False),
        ("legacy", False),
        ("before_handoff", False),
        ("settled", False),
        ("settled", True),
        ("passed", False),
        ("receipt", False),
    ],
)
def test_finished_rerun_survives_an_interrupted_review(
    ledger, tmp_path, monkeypatch, boundary, repair
):
    fake_turn = project_owner._turn
    ledger.change = False

    def turn(role, args, cwd, folder, prompt, schema, workspace=None):
        if workspace:
            file = cwd / "feature.py"
            if folder.name == "run-1":
                (cwd / "test_status.py").write_text(measured_calls.SOURCE)
                file.write_text("value = 0\n")
                selection = {"pytest": ["test_status.py::test_status"]}
                token = "first"
            elif folder.name == "run-2":
                if repair:
                    file.write_text("value = 2\n")
                elif boundary == "passed":
                    file.write_text("value = 1\n")
                selection = {
                    "pytest": ["test_status.py::test_control"],
                    "replaces_unverified": {
                        "attempt": 1,
                        "request_id": "first",
                        "reason": "Replace a skipped test with a control.",
                    },
                }
                token = "control"
            else:
                return (
                    {
                        "status": "no_delivery",
                        "summary": "Stop.",
                        "support_requests": [],
                    },
                    None,
                    {"processes_stopped": True},
                )
            record = asyncio.run(
                args._public_test_bridge.selected_measure(selection, 20)
            )
            expected = "unverified" if token == "first" else "passed"
            assert record["status"] == expected, record
            directory = folder / "public-tests"
            directory.mkdir(exist_ok=True)
            (directory / "001.json").write_text(
                json.dumps({**record, "request_id": token})
            )
            if token == "first":
                # Only the review rerun observes the owner's final edit.
                file.write_text(
                    "value = 2\n" if boundary == "passed" else "value = 1\n"
                )
        return fake_turn(role, args, cwd, folder, prompt, schema, workspace)

    monkeypatch.setattr(project_owner, "_turn", turn)
    first = ledger.run("run")
    write = project_owner._write
    original = ledger.root / "review-1" / "selected-public-tests.json"

    def interrupt(path, value):
        if boundary in ("published", "legacy") and path == original:
            if boundary == "legacy":
                value.pop("review_binding", None)
                measured_calls.earlier_result(value["runs"][0]["result"])
                value["status"] = "unverified"
            write(path, value)
            raise KeyboardInterrupt
        if boundary == "before_handoff" and path.name == "handoff.json":
            raise KeyboardInterrupt
        if boundary in ("settled", "passed") and path.name == "receipt.json":
            raise KeyboardInterrupt
        if (
            boundary == "receipt"
            and path.name == "state.json"
            and value["status"] == "approved"
        ):
            raise KeyboardInterrupt
        return write(path, value)

    def stop_before_measurement(*args):
        raise KeyboardInterrupt

    with monkeypatch.context() as local:
        local.setattr(project_owner, "_write", interrupt)
        if boundary == "not_measured":
            local.setattr(
                project_owner, "review_selected_tests", stop_before_measurement
            )
        with pytest.raises(KeyboardInterrupt):
            ledger.run("review")
    index = ledger.root / "state.json"
    before = index.read_bytes()
    shown = ledger.run("show")
    assert ledger.run("show") == shown
    assert index.read_bytes() == before
    assert shown["independently_reviewed"] is (boundary == "receipt")
    if boundary == "published":
        # The same delivery may be reviewed again with different public inputs.
        other = json.loads(before)
        other["reviews"][0]["request"]["feedback"] = "0" * 64
        with pytest.raises(ValueError, match="reservation"):
            owner_selected_review.restore_selected_measurements(ledger.root, other)
    if boundary == "not_measured":
        assert not original.exists()
    else:
        raw = original.read_bytes()
        stored = json.loads(raw)
        assert stored["candidate"] == first["candidate"]
        call = "passed" if boundary == "passed" else "failed"
        assert stored["status"] == ("unverified" if boundary == "legacy" else call)
        digest = hashlib.sha256(raw).hexdigest()
        assert shown["reviews"][0]["selected_public_tests"]["sha256"] == digest
        if boundary == "legacy":
            _check_old_review(ledger.root, before, digest)
        (check,) = stored["runs"][0]["result"]["checks"]
        assert check["observation"]["phase_results"][0]["call"] == call
    feedback = tmp_path / "follow-up.txt"
    feedback.write_text("Submit an explicit correction for the skipped check.")
    result = ledger.run("work", "--feedback", str(feedback))
    after = index.read_bytes()
    current = ledger.run("show")
    assert ledger.run("show") == current
    assert index.read_bytes() == after
    second = json.loads((ledger.root / "review-2" / original.name).read_bytes())
    assert (second["candidate"] != first["candidate"]) is (
        repair or boundary == "passed"
    )
    if boundary == "not_measured":
        assert not original.exists()
        assert second["replacement_requests"][0]["applied"]
        assert result["workflow_outcome"] == "checks_and_review_passed"
        return
    assert original.read_bytes() == raw
    expected = "checks_and_review_passed" if repair else "open"
    runs = ["passed" if repair else "failed", "passed"]
    assert (
        result["workflow_outcome"],
        current["workflow_outcome"],
        second["replacement_requests"][0]["applied"],
        [row["result"]["status"] for row in second["runs"]],
    ) == (expected, expected, False, runs)
