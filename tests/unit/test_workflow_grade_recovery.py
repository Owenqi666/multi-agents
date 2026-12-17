"""Offline handoffs from a durable queue seal to a synthetic grading receipt."""

import json
import time
from pathlib import Path

import pytest
import test_workflow_owner_delivery as fixtures

arm = fixtures.arm


@pytest.fixture
def submissions(arm, monkeypatch):
    sent = []

    def offline(root, *args, log):
        assert args[0] == "grade"
        sent.append(Path(args[args.index("--predictions") + 1]).read_bytes())
        return 1

    monkeypatch.setattr(arm.batch, "official", offline)
    return sent


@pytest.fixture
def sealed(arm, submissions):
    arm.arena = arm.root / "trusted/cases" / arm.row()["case_id"] / "arenas.json"
    arm.cohort.save(
        arm.arena,
        {
            **arm.cohort.read(arm.arena),
            "problem_sha256": arm.cohort.digest(arm.job["problem_statement"].encode()),
        },
    )
    logs = arm.private / "product/project-owners" / ("goal-" + "0" * 32) / "run-1/logs"
    logs.mkdir(parents=True)
    events = [
        {"kind": "send", "message": {"method": "thread/start", "id": 1}},
        {"kind": "recv", "message": {"id": 1, "result": {"thread": {"id": "session"}}}},
        {
            "kind": "send",
            "message": {
                "method": "turn/start",
                "id": 2,
                "params": {"threadId": "session"},
            },
        },
        {
            "kind": "recv",
            "message": {"id": 2, "result": {"turn": {"id": "turn"}}},
            "seq": 4,
        },
    ]
    (logs / ("codex-" + "0" * 32 + ".jsonl")).write_text(
        "".join(json.dumps(event) + "\n" for event in events)
    )
    arm.middle = fixtures.commit(arm.cohort, arm.repo, "required", "included\n")
    sha = fixtures.commit(arm.cohort, arm.repo, "source", "candidate\n")
    arm.publication = arm.delivery.publish_whole_task(
        arm.job, **fixtures.owner(arm, 1, sha), pending=["review"]
    )
    arm.batch.finalize(arm.root, arm.row(), arm.db)
    row = arm.row()
    assert row["phase"] == "sealed" and row["candidate"] == sha
    assert arm.report.cell(arm.root, row, arm.ident)["native_dispatch_confirmed"]
    arm.prediction = arm.folder / "predictions.jsonl"
    arm.original = arm.prediction.read_bytes()
    assert "required" in json.loads(arm.original)["model_patch"]
    return row


@pytest.mark.parametrize("change", ["head", "object", "reference", "dirty"])
def test_recovery_keeps_exact_sealed_prediction(arm, sealed, submissions, change):
    if change == "head":
        fixtures.commit(arm.cohort, arm.repo, "source", "next\n")
    elif change == "object":
        sha = sealed["candidate"]
        obj = arm.repo / ".git/objects" / sha[:2] / sha[2:]
        obj.rename(arm.root / "unavailable")
    elif change == "reference":
        (arm.root / "clean").rename(arm.root / "unavailable")
    else:
        (arm.root / "clean/source").write_text("unrelated edit\n")
    arm.batch.grade(arm.root, sealed, arm.db)
    arm.batch.grade(arm.root, sealed, arm.db)  # The supervisor may hold an old row.
    assert arm.row()["phase"] == "missing_score"
    assert arm.row()["candidate"] == sealed["candidate"]
    assert arm.prediction.read_bytes() == arm.original
    assert submissions == [arm.original, arm.original]
    assert not list(arm.folder.glob("prior-export-*"))


@pytest.mark.parametrize("number", [1, 2])
def test_existing_score_never_needs_a_fresh_export(arm, sealed, submissions, number):
    grade = fixtures.write_score(arm, number)
    arm.repo.rename(arm.root / "unavailable")
    arm.batch.grade(arm.root, sealed, arm.db)
    arm.batch.grade(arm.root, sealed, arm.db)
    assert not submissions
    assert arm.row()["phase"] == "done"
    assert arm.row()["grade"] == str(grade / "score.json")
    assert arm.row()["candidate"] == sealed["candidate"]
    assert arm.report.cell(arm.root, arm.row(), arm.ident)["official"]["resolved"]


def test_incomplete_later_owner_output_does_not_erase_a_prior_seal(
    arm, sealed, submissions
):
    fixtures.write_score(arm)
    arm.cohort.save(arm.private / "002-owner-run.json", [])
    arm.batch.grade(arm.root, sealed, arm.db)
    assert not submissions
    assert arm.row()["phase"] == "done"
    assert arm.report.cell(arm.root, arm.row(), arm.ident)["protocol_resolved"] is True


@pytest.mark.parametrize(
    "change",
    [
        "baseline",
        "target",
        "job",
        "version",
        "publication",
        "owner",
        "export",
        "patch",
        "coherent_replacement",
        "missing_prediction",
        "missing_export",
        "queue",
        "terminal",
        "malformed_terminal",
        "release",
        "raw_owner",
    ],
)
def test_inconsistent_seal_blocks_submission_and_report(
    arm, sealed, submissions, change
):
    read, save = arm.cohort.read, arm.cohort.save
    export = arm.folder / "export.json"
    terminal = arm.folder / "terminal.json"
    if change == "baseline":
        # The shorter patch still applies, but it would omit the first commit.
        save(arm.arena, {**read(arm.arena), "baseline": arm.middle})
    elif change == "target":
        save(arm.arena, {**read(arm.arena), "arms": {"W": str(arm.root / "clean")}})
    elif change == "job":
        save(arm.folder / "job.json", {**arm.job, "baseline": arm.middle})
    elif change == "version":
        registration = arm.root / "registration.json"
        contents = read(registration)
        contents["protocol"]["grader_version"] = "another evaluator"
        save(registration, contents)
        save(
            arm.root / "registration-seal.json",
            {"sha256": arm.cohort.digest(registration.read_bytes())},
        )
    elif change == "publication":
        arm.publication.unlink()
    elif change == "owner":
        save(arm.private / "001-owner-run.json", [])
    elif change == "export":
        save(export, {**read(export), "arm": "O"})
    elif change in ("patch", "coherent_replacement"):
        patch = arm.original.replace(b"+candidate", b"+different")
        assert patch != arm.original
        arm.prediction.write_bytes(patch)
        if change == "coherent_replacement":
            save(
                export,
                {
                    **read(export),
                    "sha256": arm.cohort.digest(patch),
                    "patch_sha256": arm.cohort.digest(
                        json.loads(patch)["model_patch"].encode()
                    ),
                },
            )
    elif change == "missing_prediction":
        arm.prediction.unlink()
    elif change == "missing_export":
        export.unlink()
    elif change == "queue":
        arm.batch.update(arm.db, sealed, candidate=arm.middle)
    elif change == "release":
        release = arm.root / "release.json"
        save(release, {**read(release), "registration_sha256": "0" * 64})
    elif change == "raw_owner":
        save(
            arm.private / "001-owner-run.json",
            {"status": "candidate_ready", "attempts": []},
        )
    elif change == "malformed_terminal":
        save(terminal, [])
    else:
        save(terminal, {**read(terminal), "candidate": arm.middle})
    before = {
        path: path.read_bytes() if path.exists() else None
        for path in (arm.prediction, export, terminal)
    }
    row = arm.row()
    arm.batch.grade(arm.root, row, arm.db)
    result = arm.report.cell(arm.root, arm.row(), arm.ident)
    assert not submissions
    assert arm.row()["candidate"] == row["candidate"]
    assert arm.row()["phase"] == "missing_score"
    assert result["protocol_resolved"] is None and not result["scoreable"]
    assert result["integrity_errors"]
    assert {
        path: path.read_bytes() if path.exists() else None for path in before
    } == before
    if change in ("queue", "terminal", "malformed_terminal"):
        assert not arm.batch.status(arm.root, arm.db)["scoreable_owner_deliveries"]


@pytest.mark.parametrize(
    "field,value", [("resolved", 0), ("grade", "/different/score.json")]
)
def test_recovery_never_overwrites_an_inconsistent_queue_verdict(
    arm, sealed, submissions, field, value
):
    score = fixtures.write_score(arm) / "score.json"
    original = score.read_bytes()
    arm.batch.update(arm.db, sealed, **{field: value})
    arm.batch.grade(arm.root, arm.row(), arm.db)
    assert arm.row()["phase"] == "missing_score" and arm.row()[field] == value
    assert score.read_bytes() == original and not submissions
    result = arm.report.cell(arm.root, arm.row(), arm.ident)
    assert result["official"] is None and result["integrity_errors"]


@pytest.mark.parametrize("changed", ["patch", "queue_clock"])
def test_grade_rechecks_prediction_before_infrastructure_retry(
    arm, sealed, monkeypatch, changed
):
    calls = []

    def corrupt(root, *args, log):
        calls.append(arm.prediction.read_bytes())
        if changed == "patch":
            arm.prediction.write_bytes(arm.original.replace(b"+candidate", b"+changed"))
        else:
            arm.batch.update(arm.db, sealed, deadline=sealed["deadline"] + 1)
        return 1

    monkeypatch.setattr(arm.batch, "official", corrupt)
    arm.batch.grade(arm.root, sealed, arm.db)
    assert calls == [arm.original]
    assert arm.row()["phase"] == "missing_score"
    assert arm.row()["candidate"] == sealed["candidate"]


def _direct_trial(arm, case="delivered", side="S"):
    original = arm.row()

    def row():
        return arm.db.execute(
            "SELECT * FROM attempts WHERE case_id=? AND arm=?",
            (original["case_id"], side),
        ).fetchone()

    arm.batch.update(
        arm.db,
        row(),
        phase="running",
        started=original["started"],
        deadline=original["deadline"],
    )
    folder = arm.batch.path_for(arm.root, row())
    (folder / "state").mkdir(parents=True)
    job = {**arm.job, "arm": side, "state_dir": str(folder / "state")}
    del job["workflow_mode"]
    path = arm.root / "trusted/cases" / original["case_id"] / "arenas.json"
    arena = arm.cohort.read(path)
    arena["arms"][side] = str(arm.repo)
    if case == "unapplicable":
        # This public-only file has no counterpart on the masked baseline.
        job["baseline"] = arena["baseline"] = fixtures.commit(
            arm.cohort, arm.repo, "public", "base\n"
        )
    arm.cohort.save(folder / "job.json", job)
    arm.cohort.save(path, arena)
    sha = None
    if case != "missing":
        changed = {"unapplicable": "public", "protected": "rules"}.get(case, "source")
        sha = fixtures.commit(arm.cohort, arm.repo, changed, "new\n")
        arm.cohort.save(
            folder / "delivery.json",
            {
                "candidate": sha,
                "status": "delivered",
                "arm": side,
                "finished_epoch": time.time(),
            },
        )
    return row, folder, sha


@pytest.mark.parametrize("case", ["delivered", "protected", "missing", "unapplicable"])
def test_first_direct_delivery_uses_the_same_protocol(arm, submissions, case):
    row, folder, sha = _direct_trial(arm, case)
    arm.batch.finalize(arm.root, row(), arm.db)
    arm.batch.grade(arm.root, row(), arm.db)
    assert row()["candidate"] == (sha if case == "delivered" else None)
    if case == "unapplicable":
        assert row()["cause"] == "invalid_delivery"
        assert arm.cohort.read(folder / "invalid-delivery.json")["candidate"] == sha
    assert len(submissions) == 2
    assert submissions[0] == submissions[1]
    assert json.loads(submissions[0])["success"] is (case == "delivered")
    assert not arm.report.cell(arm.root, row(), arm.ident)["integrity_errors"]
    if case == "unapplicable":
        archive = folder / "invalid-delivery.json"
        original = archive.read_bytes()
        arm.cohort.save(archive, {"candidate": "a" * 40})
        assert arm.report.cell(arm.root, row(), arm.ident)["integrity_errors"]
        archive.write_bytes(original)
        assert not arm.report.cell(arm.root, row(), arm.ident)["integrity_errors"]


@pytest.mark.parametrize(
    "defect",
    [
        "absent_arm",
        "other_arm",
        "missing_time",
        "boolean",
        "nan",
        "pre_start",
        "inverted",
        "reported_start",
        "different_job",
        "different_deadline",
        "empty_different_deadline",
        "missing_candidate",
        "empty_with_candidate",
        "unknown_status",
        "future_delivery",
        "future_finish",
        "future_after_deadline",
        "future_after_deadline_explicit",
        "empty_absent_arm",
        "empty_other_arm",
        "empty_missing_time",
        "empty_pre_start",
        "empty_different_job",
        "empty_future_delivery",
    ],
)
def test_damaged_direct_receipt_is_not_a_gradeable_submission(
    arm, submissions, defect, monkeypatch
):
    row, folder, sha = _direct_trial(arm)
    path = folder / "delivery.json"
    receipt = arm.cohort.read(path)
    assert receipt["candidate"] == sha
    if defect.startswith("empty_"):
        receipt["status"] = "no_delivery"
        del receipt["candidate"]
        defect = defect.removeprefix("empty_")
    if defect == "absent_arm":
        del receipt["arm"]
    elif defect == "other_arm":
        receipt["arm"] = "O"
    elif defect == "missing_time":
        del receipt["finished_epoch"]
    elif defect == "boolean":
        receipt["finished_epoch"] = False
    elif defect == "nan":
        receipt["finished_epoch"] = float("nan")
    elif defect == "pre_start":
        receipt["finished_epoch"] = row()["started"] - 1
    elif defect == "inverted":
        receipt["delivered_epoch"] = receipt["finished_epoch"] + 1
    elif defect == "reported_start":
        receipt["started_epoch"] = receipt["finished_epoch"] + 1
    elif defect == "different_job":
        receipt["job_sha256"] = "0" * 64
    elif defect == "different_deadline":
        receipt["deadline_epoch"] = row()["deadline"] + 1
    elif defect == "missing_candidate":
        del receipt["candidate"]
    elif defect == "with_candidate":
        receipt["candidate"] = sha
    elif defect == "unknown_status":
        receipt["status"] = "partial"
    elif defect == "future_delivery":
        receipt["finished_epoch"] = row()["deadline"] - 1
    elif defect == "future_finish":
        receipt["delivered_epoch"] = receipt["finished_epoch"]
        receipt["finished_epoch"] = row()["deadline"] + 1
    elif defect in ("future_after_deadline", "future_after_deadline_explicit"):
        receipt["finished_epoch"] = row()["deadline"] + 1
        if defect == "future_after_deadline_explicit":
            receipt["delivered_epoch"] = receipt["finished_epoch"]
    raw = json.dumps(receipt).encode()
    path.write_bytes(raw)
    arm.batch.finalize(arm.root, row(), arm.db)
    arm.batch.grade(arm.root, row(), arm.db)
    assert not submissions
    assert row()["phase"] == "missing_score" and row()["resolved"] is None
    assert row()["candidate"] is None and row()["cause"] == "unverified_delivery"
    assert not (folder / "predictions.jsonl").exists()
    cell = arm.report.cell(arm.root, row(), arm.ident)
    assert cell["official"] is None and cell["protocol_resolved"] is None
    assert not cell["scoreable"] and cell["integrity_errors"]
    # Even proof of dispatch would not establish a valid empty submission.
    monkeypatch.setattr(arm.report, "native_proof", lambda *args: True)
    dispatched = arm.report.cell(arm.root, row(), arm.ident)
    assert dispatched["native_dispatch_confirmed"]
    assert dispatched["protocol_resolved"] is None and dispatched["integrity_errors"]
    arm.batch.finalize(arm.root, row(), arm.db)
    arm.batch.grade(arm.root, row(), arm.db)
    assert path.read_bytes() == raw and not submissions


@pytest.mark.parametrize("side", ["S", "O"])
def test_empty_receipt_is_still_bound_when_read_back(arm, submissions, side):
    row, folder, _ = _direct_trial(arm, "missing", side=side)
    path = folder / "delivery.json"
    receipt = {"arm": side, "status": "no_delivery", "finished_epoch": time.time()}
    arm.cohort.save(path, receipt)
    original = path.read_bytes()
    arm.batch.finalize(arm.root, row(), arm.db)

    def errors():
        return arm.report.cell(arm.root, row(), arm.ident)["integrity_errors"]

    assert not errors()
    arm.cohort.save(path, {**receipt, "arm": "W"})
    assert errors()
    arm.batch.grade(arm.root, row(), arm.db)
    assert not submissions and row()["phase"] == "missing_score"
    path.unlink()
    assert errors()
    arm.cohort.save(path, {**receipt, "reason": "changed"})
    assert errors()
    path.write_bytes(original)
    assert not errors()
    terminal = folder / "terminal.json"
    old = arm.cohort.read(terminal)
    del old["empty_delivery_sha256"]
    arm.cohort.save(terminal, old)
    assert not errors()
    arm.cohort.save(path, {**receipt, "status": "delivered", "candidate": "b" * 40})
    assert errors()
    arm.cohort.save(path, {**receipt, "arm": "W"})
    assert errors()
    path.write_bytes(original)
    arm.batch.update(arm.db, row(), phase="sealed")
    arm.batch.grade(arm.root, row(), arm.db)
    assert len(submissions) == 2 and submissions[0] == submissions[1]
    assert not json.loads(submissions[0])["success"]


@pytest.mark.parametrize(
    ("time_field", "label"),
    [
        ("receipt_mtime_ns", "missing"),
        ("receipt_ctime_ns", "null"),
        ("receipt_publication_ns", "empty"),
    ],
)
def test_historical_empty_submission_keeps_the_observed_driver(
    arm, submissions, time_field, label
):
    row, folder, _ = _direct_trial(arm, "missing")
    path = folder / "delivery.json"
    receipt = {"arm": "S", "status": "no_delivery", "finished_epoch": time.time()}
    arm.cohort.save(path, receipt)
    original = path.read_bytes()
    arm.batch.finalize(arm.root, row(), arm.db)
    terminal = folder / "terminal.json"
    old = arm.cohort.read(terminal)
    del old["empty_delivery_sha256"]
    del old["receipt"]
    if label != "missing":
        old["receipt"] = None if label == "null" else ""
    for key in ("receipt_mtime_ns", "receipt_ctime_ns", "receipt_publication_ns"):
        assert old[key] is not None
        if key != time_field:
            del old[key]
    arm.cohort.save(terminal, old)

    def errors():
        return arm.report.cell(arm.root, row(), arm.ident)["integrity_errors"]

    assert not errors()
    path.unlink()
    assert errors()
    arm.cohort.save(path, {**receipt, "arm": "O"})
    assert errors()
    path.write_bytes(original)
    assert not errors()
    arm.cohort.save(path, {**receipt, "status": "delivered", "candidate": "b" * 40})
    assert errors()
    arm.batch.grade(arm.root, row(), arm.db)
    assert not submissions and row()["phase"] == "missing_score"


@pytest.mark.parametrize(
    "reason,replacement",
    [
        ("invalid_candidate_identifier", "valid"),
        ("candidate_sealed_outside_deadline", "valid"),
        ("protected_content_changed", "baseline"),
        ("protected_content_changed", "short"),
        ("protected_content_changed", "late"),
    ],
)
def test_historical_free_text_cannot_explain_an_impossible_rejection(
    arm, submissions, monkeypatch, reason, replacement
):
    row, folder, sha = _direct_trial(arm)
    path = folder / "delivery.json"
    other = arm.cohort.read(path)
    if replacement == "baseline":
        other["candidate"] = arm.job["baseline"]
    elif replacement == "short":
        other["candidate"] = sha[:8]
    elif replacement == "late":
        arm.batch.update(arm.db, row(), deadline=time.time() - 2)
        other["finished_epoch"] = row()["deadline"] + 1
    arm.cohort.save(
        path,
        {
            "arm": "S",
            "status": "no_delivery",
            "reason": reason,
            "finished_epoch": other["finished_epoch"],
        },
    )
    arm.batch.finalize(arm.root, row(), arm.db)
    terminal = folder / "terminal.json"
    old = arm.cohort.read(terminal)
    del old["empty_delivery_sha256"]
    arm.cohort.save(terminal, old)
    assert old["candidate"] is None and old["reason"] == row()["cause"] == reason
    monkeypatch.setattr(arm.report, "native_proof", lambda *args: True)
    assert arm.report.cell(arm.root, row(), arm.ident)["protocol_resolved"] is False

    arm.cohort.save(path, other)
    arm.batch.grade(arm.root, row(), arm.db)
    cell = arm.report.cell(arm.root, row(), arm.ident)
    assert not submissions and row()["phase"] == "missing_score"
    assert cell["protocol_resolved"] is None and cell["integrity_errors"]
    assert arm.cohort.read(terminal) == old and arm.cohort.read(path) == other


@pytest.mark.parametrize("case", ["protected", "short", "published_late"])
def test_historical_first_rejections_preserve_empty_predictions(arm, submissions, case):
    row, folder, sha = _direct_trial(arm, "protected")
    path = folder / "delivery.json"
    if case == "short":
        arm.cohort.save(path, {**arm.cohort.read(path), "candidate": sha[:8]})
    elif case == "published_late":
        arm.batch.update(arm.db, row(), deadline=time.time() - 2)
        arm.cohort.save(
            path, {**arm.cohort.read(path), "finished_epoch": row()["deadline"] - 1}
        )
    arm.batch.finalize(arm.root, row(), arm.db)
    terminal = folder / "terminal.json"
    old = arm.cohort.read(terminal)
    del old["empty_delivery_sha256"]
    arm.cohort.save(terminal, old)
    arm.batch.grade(arm.root, row(), arm.db)
    assert len(submissions) == 2 and submissions[0] == submissions[1]
    assert not json.loads(submissions[0])["success"]
    assert not arm.report.cell(arm.root, row(), arm.ident)["integrity_errors"]


def test_historical_rejected_candidate_still_requires_a_delivery(arm, submissions):
    row, folder, sha = _direct_trial(arm, "unapplicable")
    arm.batch.finalize(arm.root, row(), arm.db)
    assert row()["candidate"] is None and row()["cause"] == "invalid_delivery"
    # The old first export cleared the queue candidate but left the terminal intact.
    terminal = folder / "terminal.json"
    old = arm.cohort.read(terminal)
    del old["empty_delivery_sha256"]
    old["candidate"] = sha
    arm.cohort.save(terminal, old)
    path = folder / "delivery.json"
    receipt = arm.cohort.read(path)
    assert not arm.report.cell(arm.root, row(), arm.ident)["integrity_errors"]
    del receipt["candidate"]
    receipt["status"] = "no_delivery"
    arm.cohort.save(path, receipt)
    assert arm.report.cell(arm.root, row(), arm.ident)["integrity_errors"]
    arm.batch.grade(arm.root, row(), arm.db)
    assert not submissions and row()["phase"] == "missing_score"


def test_empty_submission_does_not_adopt_later_evidence(arm, submissions):
    row, folder, _ = _direct_trial(arm, "missing")
    arm.batch.update(arm.db, row(), deadline=time.time() - 1)
    arm.batch.finalize(arm.root, row(), arm.db)
    assert row()["cause"] == "deadline"
    terminal = (folder / "terminal.json").read_bytes()
    assert json.loads(terminal)["receipt"] is None
    arm.cohort.save(
        folder / "delivery.json",
        {
            "arm": "S",
            "status": "delivered",
            "candidate": "a" * 40,
            "finished_epoch": time.time(),
        },
    )
    assert not arm.report.cell(arm.root, row(), arm.ident)["integrity_errors"]
    arm.batch.grade(arm.root, row(), arm.db)
    assert len(submissions) == 2 and submissions[0] == submissions[1]
    assert not json.loads(submissions[0])["success"]
    assert (folder / "terminal.json").read_bytes() == terminal
    assert row()["candidate"] is None


@pytest.mark.parametrize("present", [False, True])
def test_terminal_records_the_receipt_observed_before_usage(
    arm, submissions, monkeypatch, present
):
    row, folder, _ = _direct_trial(arm, "missing")
    path = folder / "delivery.json"
    saved = folder / "saved.json"
    if present:
        arm.cohort.save(
            path, {"arm": "S", "status": "no_delivery", "finished_epoch": time.time()}
        )
    else:
        arm.batch.update(arm.db, row(), deadline=time.time() - 1)
    summarize = arm.batch.summarize

    def change_receipt(*args, **kwargs):
        usage = summarize(*args, **kwargs)
        if present:
            path.rename(saved)
        else:
            arm.cohort.save(
                path,
                {
                    "arm": "S",
                    "status": "delivered",
                    "candidate": "a" * 40,
                    "finished_epoch": time.time(),
                },
            )
        return usage

    monkeypatch.setattr(arm.batch, "summarize", change_receipt)
    arm.batch.finalize(arm.root, row(), arm.db)
    terminal = arm.cohort.read(folder / "terminal.json")
    if present:
        assert arm.report.cell(arm.root, row(), arm.ident)["integrity_errors"]
        assert terminal["receipt"] == str(path)
        assert terminal["empty_delivery_sha256"] == arm.batch.digest(saved.read_bytes())
        saved.rename(path)
    else:
        assert row()["cause"] == "deadline"
        assert path.is_file() and terminal["receipt"] is None
        assert terminal["receipt_publication_ns"] is None
        assert "empty_delivery_sha256" not in terminal
    assert not arm.report.cell(arm.root, row(), arm.ident)["integrity_errors"]
    arm.batch.grade(arm.root, row(), arm.db)
    assert len(submissions) == 2 and submissions[0] == submissions[1]
    assert not json.loads(submissions[0])["success"]


def test_empty_submission_reason_alone_does_not_prove_a_candidate(arm, submissions):
    row, folder, _ = _direct_trial(arm, "missing")
    arm.cohort.save(
        folder / "delivery.json",
        {
            "arm": "S",
            "status": "no_delivery",
            "reason": "invalid_delivery",
            "finished_epoch": time.time(),
        },
    )
    arm.batch.finalize(arm.root, row(), arm.db)
    terminal = folder / "terminal.json"
    old = arm.cohort.read(terminal)
    del old["receipt"]
    arm.cohort.save(terminal, old)
    assert not arm.report.cell(arm.root, row(), arm.ident)["integrity_errors"]
    arm.batch.grade(arm.root, row(), arm.db)
    assert len(submissions) == 2 and submissions[0] == submissions[1]
    assert not json.loads(submissions[0])["success"]


@pytest.mark.parametrize("limit", [200, 7200])
def test_stage_driver_deadline_respects_the_job_and_its_own_hour(arm, limit):
    started = time.time() - 10
    row = {"arm": "W", "started": started - 1, "deadline": started + limit}
    receipt = {
        "status": "no_delivery",
        "arm": "W",
        "started_epoch": started,
        "finished_epoch": time.time(),
    }
    check = arm.batch.driver_receipt_error
    assert check(row, receipt, {}) is None  # Historical field absent.
    receipt["deadline_epoch"] = started + min(limit, 3600)
    assert check(row, receipt, {}) is None
    receipt["deadline_epoch"] -= 1
    assert check(row, receipt, {})


def test_actual_late_delivery_still_counts_as_no_delivery(arm, submissions):
    row, folder, _ = _direct_trial(arm)
    path = folder / "delivery.json"
    receipt = arm.cohort.read(path)
    # Keep the same one-second overrun, with both events in the past.
    arm.batch.update(arm.db, row(), deadline=time.time() - 2)
    late = row()["deadline"] + 1
    assert row()["started"] < row()["deadline"] < late < time.time()
    arm.cohort.save(path, {**receipt, "delivered_epoch": late, "finished_epoch": late})
    arm.batch.finalize(arm.root, row(), arm.db)
    assert row()["candidate"] is None
    assert row()["cause"] == "candidate_sealed_outside_deadline"
    arm.batch.grade(arm.root, row(), arm.db)
    assert len(submissions) == 2 and submissions[0] == submissions[1]
    assert not json.loads(submissions[0])["success"]
    assert not arm.report.cell(arm.root, row(), arm.ident)["integrity_errors"]


@pytest.mark.parametrize("side", ["S", "O"])
def test_pre_seal_driver_receipt_requires_explicit_arm_and_time(arm, submissions, side):
    row, folder, sha = _direct_trial(arm, side=side)
    receipt = folder / "delivery.json"
    original = arm.cohort.read(receipt)
    original.update(started_epoch=row()["started"], delivered_epoch=row()["started"])
    arm.cohort.save(receipt, original)
    arm.batch.finalize(arm.root, row(), arm.db)
    assert row()["candidate"] == sha
    terminal = folder / "terminal.json"
    record = arm.cohort.read(terminal)
    del record["prediction_seal"]
    arm.cohort.save(terminal, record)
    assert arm.report.cell(arm.root, row(), arm.ident)["scoreable"]
    for key in ("arm", "finished_epoch"):
        damaged = original.copy()
        del damaged[key]
        arm.cohort.save(receipt, damaged)
        assert not arm.report.cell(arm.root, row(), arm.ident)["scoreable"]
    arm.cohort.save(receipt, {**original, "finished_epoch": row()["deadline"] + 100})
    assert not arm.report.cell(arm.root, row(), arm.ident)["scoreable"]
    arm.cohort.save(receipt, original)
    arm.batch.grade(arm.root, row(), arm.db)
    assert len(submissions) == 2
    assert submissions[0] == submissions[1]
    assert json.loads(submissions[0])["success"]


def test_invalid_or_duplicate_score_is_not_a_reason_to_submit_again(
    arm, sealed, submissions
):
    grade = fixtures.write_score(arm)
    launch = grade / "started.json"
    original = launch.read_bytes()
    arm.cohort.save(launch, {})
    arm.batch.grade(arm.root, sealed, arm.db)
    assert arm.row()["phase"] == "missing_score" and arm.row()["resolved"] is None
    assert not submissions
    launch.write_bytes(original)
    fixtures.write_score(arm, 2)
    arm.batch.update(arm.db, sealed, phase="sealed")
    arm.batch.grade(arm.root, arm.row(), arm.db)
    result = arm.report.cell(arm.root, arm.row(), arm.ident)
    assert arm.row()["phase"] == "missing_score" and arm.row()["resolved"] is None
    assert not submissions
    assert result["integrity_errors"] and result["official"] is None


def test_legacy_and_current_score_receipts_require_typed_identity(arm, sealed):
    from score_identity import verified_score

    read, save = arm.cohort.read, arm.cohort.save
    grade = fixtures.write_score(arm)
    launch, score = grade / "started.json", grade / "score.json"
    minimal, completion = read(launch), read(score)
    report = Path(completion["report"])
    raw = read(report)[arm.ident]

    def verified():
        return verified_score(arm.root, sealed, arm.prediction, grade.name)

    assert verified()["pass_rate"] == 1.0 and len(minimal) == 8
    full = {
        **minimal,
        "predictions_sha256": completion["predictions_sha256"],
        "argv": [
            "fb",
            "eval",
            "--data-version",
            arm.cohort.DATA,
            "--split",
            "fast",
            "--include-failed",
            "--n-concurrent",
            "1",
            "-p",
            str(grade / "predictions.jsonl"),
        ],
        "started_utc": "2026-01-01T00:00:00+00:00",
        "daemon_image_id": minimal["image_digest"],
        "pure_official_baseline_check": {
            "baseline": arm.job["baseline"],
            "patch_present": True,
            "applicable": True,
            "protected_rules_touched": False,
            "changed_file_count": 2,
        },
    }
    save(launch, full)
    save(score, {**completion, **full, "finished_utc": "2026-01-01T00:00:01Z"})
    assert verified()["resolved"]
    save(score, {**completion, **full, "finished_utc": "2025-12-31T23:00:00-01:00"})
    assert verified()[
        "resolved"
    ]  # Equal instants are valid, including different offsets.
    invalid = []

    def must_reject(label):
        try:
            result = verified()
        except (OSError, ValueError, KeyError, TypeError):
            result = None
        official, _, _, errors = arm.report.grade_fields(
            arm.root, sealed, arm.folder, arm.ident
        )
        if result is not None or official is not None or not errors:
            invalid.append(label)

    save(score, {**completion, **full, "finished_utc": "2026-01-01T00:00:59+01:00"})
    must_reject("finished before grader started")
    save(score, {**completion, **full, "finished_utc": "2026-01-01T00:00:01Z"})
    for key in minimal:
        save(launch, {k: v for k, v in full.items() if k != key})
        must_reject("missing " + key)
    for wrong in ({}, [], None):
        save(launch, wrong)
        must_reject(f"launch {wrong!r}")
    for field, bad in [
        ("argv", []),
        ("predictions_sha256", "broken"),
        ("pure_official_baseline_check", {}),
        ("started_utc", "bad"),
        ("daemon_image_id", ""),
    ]:
        save(launch, {**full, field: bad})
        save(score, {**completion, **full, field: bad})
        must_reject("invalid " + field)
    save(launch, minimal)
    for field, bad in [
        ("verdict_available", "false"),
        ("exit", False),
        ("applied", 1),
        ("resolved", 1),
        ("regressions", False),
        ("pass_rate", True),
        ("grader_seconds", True),
        ("finished_utc", "not a timestamp"),
    ]:
        save(score, {**completion, field: bad})
        must_reject("score " + field)
    for field, bad in [
        ("n_attempt", True),
        ("resolved", 1),
        ("patch_successfully_applied", 1),
        ("pass_rate", True),
        ("featurebench_eval_completed", 1),
    ]:
        save(report, {arm.ident: {**raw, field: bad}})
        save(
            score,
            {**completion, "report_sha256": arm.cohort.digest(report.read_bytes())},
        )
        must_reject("report " + field)
    for value in (float("inf"), float("-inf"), float("nan")):
        report.write_text(json.dumps({arm.ident: {**raw, "pass_rate": value}}))
        score.write_text(
            json.dumps(
                {
                    **completion,
                    "pass_rate": value,
                    "report_sha256": arm.cohort.digest(report.read_bytes()),
                }
            )
        )
        must_reject(f"non-finite rate {value!r}")
    # Numeric equality is intentional. In JSON, 1 and 1.0 describe the same pass rate.
    save(report, {arm.ident: {**raw, "pass_rate": 1}})
    save(score, {**completion, "report_sha256": arm.cohort.digest(report.read_bytes())})
    assert verified()["pass_rate"] == 1
    save(score, {**completion, "verdict_available": False})
    must_reject("unavailable verdict with a stale report digest")
    save(report, {arm.ident: raw})
    assert verified() is None
    assert not invalid


def test_restored_binding_recovers_existing_score_without_another_submission(
    arm, sealed, submissions
):
    score = fixtures.write_score(arm) / "score.json"
    original, arena = score.read_bytes(), arm.arena.read_bytes()
    arm.cohort.save(arm.arena, {**arm.cohort.read(arm.arena), "baseline": arm.middle})
    arm.batch.grade(arm.root, sealed, arm.db)
    unknown = arm.report.cell(arm.root, arm.row(), arm.ident)
    assert unknown["protocol_resolved"] is None and unknown["official"] is None
    assert unknown["class"] == "dispatch_unconfirmed"
    assert not submissions and arm.prediction.read_bytes() == arm.original
    arm.arena.write_bytes(arena)
    arm.batch.grade(arm.root, arm.row(), arm.db)
    assert not submissions and score.read_bytes() == original
    assert arm.row()["phase"] == "done"
    assert arm.report.cell(arm.root, arm.row(), arm.ident)["protocol_resolved"] is True


@pytest.mark.parametrize("state", ["scored", "intact", "replacement"])
def test_pre_seal_format_keeps_the_original_patch(arm, sealed, submissions, state):
    terminal = arm.folder / "terminal.json"
    value = arm.cohort.read(terminal)
    value.pop("prediction_seal", None)
    arm.cohort.save(terminal, value)
    if state == "scored":
        fixtures.write_score(arm)
        arm.repo.rename(arm.root / "unavailable")
    elif state == "replacement":
        export = arm.folder / "export.json"
        new = arm.original.replace(b"+candidate", b"+replaced")
        arm.prediction.write_bytes(new)
        arm.cohort.save(
            export,
            {
                **arm.cohort.read(export),
                "sha256": arm.cohort.digest(new),
                "patch_sha256": arm.cohort.digest(
                    json.loads(new)["model_patch"].encode()
                ),
            },
        )
    before = arm.prediction.read_bytes()
    arm.batch.grade(arm.root, sealed, arm.db)
    assert submissions == ([arm.original, arm.original] if state == "intact" else [])
    assert arm.row()["phase"] == ("done" if state == "scored" else "missing_score")
    assert (
        arm.prediction.read_bytes() == before
        and arm.row()["candidate"] == sealed["candidate"]
    )


@pytest.mark.parametrize(
    "state",
    ["interrupted", "failed", "failed_with_report", "inconsistent", "changed_report"],
)
def test_only_an_infrastructure_failure_consumes_the_remaining_retry(
    arm, sealed, submissions, state
):
    grade = fixtures.write_score(arm)
    if state in ("failed", "failed_with_report", "changed_report"):
        score = grade / "score.json"
        raw = Path(arm.cohort.read(score)["report"])
        arm.cohort.save(
            score,
            {
                **arm.cohort.read(score),
                "verdict_available": False,
                "exit": 1,
                "resolved": None,
                "pass_rate": None,
                "applied": None,
                "regressions": None,
            },
        )
        if state == "failed":
            raw.unlink()
            arm.cohort.save(
                score, {**arm.cohort.read(score), "report": None, "report_sha256": None}
            )
        elif state == "changed_report":
            raw.write_text("{}")
    else:
        (grade / "score.json").unlink()
        if state == "inconsistent":
            arm.cohort.save(grade / "started.json", {})
    arm.batch.grade(arm.root, sealed, arm.db)
    assert submissions == (
        [] if state in ("inconsistent", "changed_report") else [arm.original]
    )
    assert arm.row()["phase"] == "missing_score"


def test_release_image_drift_prevents_grading_until_the_receipts_agree(
    arm, submissions
):
    read, save, digest = arm.cohort.read, arm.cohort.save, arm.cohort.digest
    case = arm.row()["case_id"]
    protocol = arm.cohort.active_protocol(arm.root)
    arm.job.update(arm.batch.job_protocol(protocol, "W"))
    job = arm.folder / "job.json"
    save(job, arm.job)
    save(
        arm.folder / "permit.json",
        {"idx": arm.row()["idx"], "job_sha256": digest(job.read_bytes())},
    )
    image = "sha256:" + "d" * 64
    registry = arm.root / "trusted/registered-images.json"
    save(registry, {"cases": {case: {"image_digest": image}}})
    arena = arm.root / "trusted/cases" / case / "arenas.json"
    save(arena, {**read(arena), "image_digest": image, "case": case})
    prepared = arena.with_name("prepared.json")
    save(prepared, {"official_baseline": arm.job["baseline"], "image_digest": image})
    release = arm.root / "release.json"
    save(
        release,
        {
            **read(release),
            "registration_sha256": digest(
                (arm.root / "registration.json").read_bytes()
            ),
            "cases": [
                {
                    "case": case,
                    "baseline": arm.job["baseline"],
                    "arenas_sha256": digest(arena.read_bytes()),
                    "prepared_sha256": digest(prepared.read_bytes()),
                }
            ],
        },
    )
    sha = fixtures.commit(arm.cohort, arm.repo, "source", "café\n")
    arm.delivery.publish_whole_task(arm.job, **fixtures.owner(arm, 1, sha))
    arm.batch.finalize(arm.root, arm.row(), arm.db)
    assert arm.report.cell(arm.root, arm.row(), arm.ident)["scoreable"]
    save(registry, {"cases": {case: {"image_digest": "sha256:" + "f" * 64}}})
    arm.batch.grade(arm.root, arm.row(), arm.db)
    assert not submissions and arm.row()["phase"] == "missing_score"
    # Restore the registered image. The official wrapper uses UTF-8, the CLI
    # escapes non-ASCII, and the two files have separate trustworthy hashes.
    grade = fixtures.write_score(arm)
    local = grade / "predictions.jsonl"
    local.write_text(json.dumps(read(local), ensure_ascii=False) + "\n")
    local_digest = digest(local.read_bytes())
    assert local_digest != digest((arm.folder / "predictions.jsonl").read_bytes())
    for name in ("started.json", "score.json"):
        path = grade / name
        save(path, {**read(path), "predictions_sha256": local_digest})
    arm.batch.grade(arm.root, arm.row(), arm.db)
    assert arm.row()["phase"] == "done" and not submissions
