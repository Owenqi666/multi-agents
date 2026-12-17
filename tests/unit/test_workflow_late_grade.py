"""Offline supervisor recovery with competing and damaged durable receipts."""

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import test_workflow_grade_recovery as recovery
import test_workflow_owner_delivery as fixtures

arm = fixtures.arm
sealed = recovery.sealed
submissions = recovery.submissions


def set_result(arm, grade, *, resolved=False, rate=0.0):
    read, save = arm.cohort.read, arm.cohort.save
    score = grade / "score.json"
    value = read(score)
    report = Path(value["report"])
    raw = read(report)
    raw[arm.ident].update(resolved=resolved, pass_rate=rate)
    save(report, raw)
    value.update(
        resolved=resolved,
        pass_rate=rate,
        report_sha256=arm.cohort.digest(report.read_bytes()),
    )
    save(score, value)
    return score


def assert_unknown(arm):
    row = arm.row()
    assert row["phase"] == "missing_score"
    assert row["grade"] is row["resolved"] is None
    assert arm.batch.status(arm.root, arm.db)["official_scored"] == 0


@pytest.mark.parametrize("late", ["pass", "fail", "absent", "duplicate"])
def test_supervisor_reconciles_terminal_queue_without_relaunching(
    arm, sealed, submissions, late
):
    # The two synthetic infrastructure attempts ended without a verdict.
    arm.batch.grade(arm.root, sealed, arm.db)
    assert_unknown(arm)
    assert submissions == [arm.original, arm.original]
    arm.db.execute("UPDATE attempts SET phase='done' WHERE phase='waiting'")
    arm.db.commit()
    original = arm.row()
    if late != "absent":
        slot = fixtures.write_score(arm, 2)
        if late == "fail":
            set_result(arm, slot)
        if late == "duplicate":
            fixtures.write_score(arm)
    valid = late in ("pass", "fail")
    before = arm.report.cell(arm.root, original, arm.ident)
    assert (before["official"] is not None) is valid
    assert arm.batch.status(arm.root, arm.db)["official_scored"] == 0
    assert arm.row() == original

    arm.batch.supervise(arm.root)
    current = arm.row()
    assert current["phase"] == ("done" if valid else "missing_score")
    if valid:
        assert current["resolved"] == (late == "pass")
        assert current["grade"] == str(slot / "score.json")
        summary = arm.cohort.read(arm.root / "report/comparison.json")
        assert summary["rows"][current["idx"]]["official"] == before["official"]
        assert (
            arm.cohort.read(arm.root / "status.json")["counts"]["official_scored"] == 1
        )
    else:
        assert current == original
    arm.batch.supervise(arm.root)
    assert arm.row() == current and current["candidate"] == sealed["candidate"]
    assert arm.prediction.read_bytes() == arm.original
    assert submissions == [arm.original, arm.original]


@pytest.mark.parametrize("late_conflict", [True, False])
def test_supervisor_refreshes_completed_queue_without_relaunching(
    arm, sealed, monkeypatch, late_conflict
):
    # The first grader has started but only the retry has returned a verdict.
    first = set_result(arm, fixtures.write_score(arm))
    late = first.read_bytes()
    first.unlink()
    fixtures.write_score(arm, 2)
    arm.db.execute("UPDATE attempts SET phase='done' WHERE phase='waiting'")
    arm.db.commit()
    refresh = Mock(wraps=arm.batch._refresh_reports)
    official = Mock(return_value=0)
    monkeypatch.setattr(arm.batch, "_refresh_reports", refresh)
    monkeypatch.setattr(arm.batch, "official", official)
    arm.batch.supervise(arm.root)
    refresh.assert_called_once()
    completed = arm.row()
    assert completed["phase"] == "done" and completed["resolved"] == 1
    status = arm.root / "status.json"
    report = arm.root / "report/comparison.json"
    read = arm.cohort.read
    assert read(status)["counts"]["official_scored"] == 1
    assert read(report)["rows"][sealed["idx"]]["protocol_resolved"] is True

    if late_conflict:
        first.write_bytes(late)
    arm.batch.supervise(arm.root)
    cell = read(report)["rows"][sealed["idx"]]
    assert read(status)["counts"]["official_scored"] == (not late_conflict)
    assert cell["protocol_resolved"] is (None if late_conflict else True)
    assert bool(cell["integrity_errors"]) == late_conflict
    assert arm.row() == completed and arm.prediction.read_bytes() == arm.original
    assert refresh.call_count == 2
    official.assert_called_once_with(
        arm.root, "release", "--case", sealed["case_id"], log=arm.root / "prepare.log"
    )


def test_stale_reconciliation_cannot_spend_a_fresh_slot(arm, sealed, submissions):
    original = arm.row()
    arm.batch.grade(arm.root, {**dict(sealed), "phase": "missing_score"}, arm.db)
    assert submissions == []
    assert arm.row() == original


@pytest.mark.parametrize("when", ["before", "during", "damaged", "absent", "sole"])
def test_grade_rechecks_both_slots_after_restart(arm, sealed, monkeypatch, when):
    first = fixtures.write_score(arm)
    score = set_result(arm, first)
    late = score.read_bytes()
    if when != "before":
        score.unlink()
    calls = []

    def finish(root, *args, log):
        calls.append(args[-1])
        assert args[-1] == first.name[:-1] + "2"
        if when != "sole":
            fixtures.write_score(arm, 2)
        if when in ("during", "sole"):
            score.write_bytes(late)
        if when == "damaged":
            arm.cohort.save(first / "started.json", {})
        return int(when == "sole")

    monkeypatch.setattr(arm.batch, "official", finish)
    db = arm.batch.connection(arm.root)
    try:
        arm.batch.grade(arm.root, sealed, db)
    finally:
        db.close()
    assert len(calls) == (when != "before")
    if when in ("during", "damaged"):
        assert_unknown(arm)
        assert arm.report.cell(arm.root, arm.row(), arm.ident)["official"] is None
    else:
        assert arm.row()["phase"] == "done"
        assert arm.row()["resolved"] == (when == "absent")
        assert arm.row()["grade"].endswith(
            ("-2" if when == "absent" else "-1") + "/score.json"
        )


@pytest.mark.parametrize("outcome", ["pass", "fail", "absent", "custom", "damaged"])
def test_formal_retry_rechecks_the_first_slot_under_the_case_lock(
    arm, sealed, monkeypatch, capsys, outcome
):
    import official

    trusted = arm.root / "trusted"
    first = fixtures.write_score(arm)
    score = set_result(arm, first, resolved=outcome == "pass")
    late = score.read_bytes()
    score.unlink()
    case = sealed["case_id"]
    run = first.name[:-1] + "2"
    if outcome == "custom":
        run = "smoke-2"
    registry = {"cases": {case: {"instance_id": arm.ident}}}
    monkeypatch.setitem(
        sys.modules, "official_registry", SimpleNamespace(register=lambda _: registry)
    )
    monkeypatch.setattr(sys, "prefix", str(trusted / "dependencies/official-venv"))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "official.py",
            "--trusted",
            str(trusted),
            "grade",
            "--case",
            case,
            "--predictions",
            str(arm.prediction),
            "--run",
            run,
        ],
    )
    monkeypatch.setattr(official, "configure", Mock())
    monkeypatch.setattr(official, "daemon", Mock())
    monkeypatch.setattr(official.os, "umask", Mock())
    grade = Mock(return_value={"verdict_available": True, "resolved": True})
    monkeypatch.setattr(official, "grade", grade)
    flock = official.fcntl.flock

    def wait(lock, mode):
        assert not score.exists()
        if outcome != "absent":
            score.write_bytes(b"{}" if outcome == "damaged" else late)
        flock(lock, mode)

    monkeypatch.setattr(official.fcntl, "flock", wait)
    if outcome == "damaged":
        with pytest.raises(ValueError, match="launch fields"):
            official.main()
        grade.assert_not_called()
        return
    official.main()
    if outcome in ("pass", "fail"):
        grade.assert_not_called()
        assert f"{score} True {outcome == 'pass'}" in capsys.readouterr().out
        assert not (trusted / "grading" / run).exists()
    else:
        grade.assert_called_once()


def test_completed_during_export_does_not_consume_a_retry(
    arm, sealed, submissions, monkeypatch
):
    first = fixtures.write_score(arm)
    score = set_result(arm, first)
    late = score.read_bytes()
    score.unlink()
    original = arm.batch.export

    def recover(*args, **kwargs):
        result = original(*args, **kwargs)
        score.write_bytes(late)
        return result

    monkeypatch.setattr(arm.batch, "export", recover)
    arm.batch.grade(arm.root, sealed, arm.db)
    assert not submissions
    assert arm.row()["phase"] == "done" and arm.row()["resolved"] == 0


@pytest.mark.parametrize("phase", ["sealed", "done"])
def test_old_supervisor_cannot_change_a_replaced_row(arm, sealed, monkeypatch, phase):
    changed = []

    def replace(root, *args, log):
        fixtures.write_score(arm)
        arm.batch.update(
            arm.db,
            sealed,
            candidate=arm.middle,
            started=sealed["started"] + 1,
            phase=phase,
        )
        changed.append(dict(arm.row()))

    monkeypatch.setattr(arm.batch, "official", replace)
    arm.batch.grade(arm.root, sealed, arm.db)
    assert changed == [dict(arm.row())]


def test_replaced_terminal_clock_survives_old_supervisor(arm, sealed, monkeypatch):
    def replace(root, *args, log):
        new_deadline = sealed["deadline"] + 1
        target = arm.folder / "terminal.json"
        arm.cohort.save(
            target, {**arm.cohort.read(target), "deadline_epoch": new_deadline}
        )
        arm.batch.update(arm.db, sealed, deadline=new_deadline)

    monkeypatch.setattr(arm.batch, "official", replace)
    arm.batch.grade(arm.root, sealed, arm.db)
    assert dict(arm.row()) == {**dict(sealed), "deadline": sealed["deadline"] + 1}


def test_queue_replacement_between_validation_and_commit(arm, sealed, submissions):
    fixtures.write_score(arm)
    changed = []
    other = arm.batch.connection(arm.root)

    def race(sql):
        if sql.startswith("UPDATE attempts SET") and not changed:
            arm.batch.update(other, sealed, candidate=arm.middle)
            changed.append(True)

    arm.db.set_trace_callback(race)
    try:
        arm.batch.grade(arm.root, sealed, arm.db)
    finally:
        arm.db.set_trace_callback(None)
        other.close()
    assert changed and not submissions
    assert dict(arm.row()) == {**dict(sealed), "candidate": arm.middle}


def test_crash_after_grader_receipt_recovers_without_dispatch(arm, sealed, monkeypatch):
    class Stopped(BaseException):
        pass

    calls = []

    def stop(root, *args, log):
        calls.append(args[-1])
        fixtures.write_score(arm)
        raise Stopped

    monkeypatch.setattr(arm.batch, "official", stop)
    with pytest.raises(Stopped):
        arm.batch.grade(arm.root, sealed, arm.db)
    assert arm.row() == sealed
    arm.batch.grade(arm.root, sealed, arm.db)
    assert len(calls) == 1 and arm.row()["phase"] == "done"


@pytest.mark.parametrize(
    "change", ["flag", "null", "negative", "excess", "registry", "infra"]
)
def test_retry_requires_a_consistent_unavailable_verdict(
    arm, sealed, submissions, change
):
    read, save = arm.cohort.read, arm.cohort.save
    grade = fixtures.write_score(arm)
    score = set_result(
        arm, grade, rate={"negative": -0.1, "excess": 1.1}.get(change, 0)
    )
    if change in ("flag", "null", "infra"):
        value = read(score)
        value.update(verdict_available=False)
        if change != "flag":
            value.update(resolved=None, pass_rate=None, regressions=None, applied=None)
        if change == "infra":
            value.update(exit=1)
        save(score, value)
    if change == "registry":
        path = arm.root / "trusted/registered-images.json"
        value = read(path)
        value["cases"][sealed["case_id"]]["instance_id"] = "another-instance"
        save(path, value)
    arm.batch.grade(arm.root, sealed, arm.db)
    assert submissions == ([arm.original] if change == "infra" else [])
    assert_unknown(arm)


def reject_fifo_read(path, monkeypatch):
    os.mkfifo(path)
    original = Path.read_bytes

    def guarded(self):
        if self == path:
            pytest.fail(f"Blocking read of FIFO: {path}")
        return original(self)

    monkeypatch.setattr(Path, "read_bytes", guarded)


@pytest.mark.parametrize("damage", ["attempt", "delivery", "link", "fifo", "forged"])
def test_bad_child_cannot_erase_or_supersede_a_timely_publication(
    arm, monkeypatch, damage
):
    read, save = arm.cohort.read, arm.cohort.save
    parent = fixtures.commit(arm.cohort, arm.repo, "source", "parent\n")
    publication = arm.delivery.publish_whole_task(
        arm.job, **fixtures.owner(arm, 1, parent)
    )
    child = fixtures.commit(arm.cohort, arm.repo, "source", "child\n")
    source = fixtures.owner(arm, 2, child)["owner_receipt"]
    view = read(source)
    if damage == "attempt":
        save(source, {**view, "attempts": [None]})
    elif damage == "delivery":
        implementation = Path(view["attempts"][-1]["receipt"])
        save(implementation, {**read(implementation), "delivery": None})
        view["attempts"][-1]["receipt_sha256"] = arm.cohort.digest(
            implementation.read_bytes()
        )
        save(source, view)
    else:
        source.unlink()
        if damage == "link":
            source.symlink_to("missing")
        elif damage == "fifo":
            reject_fifo_read(source, monkeypatch)
        else:
            record = {**read(publication), "candidate": child}
            key = arm.cohort.digest(json.dumps(record, sort_keys=True).encode())
            save(publication.with_name(key + ".json"), record)
    arm.batch.finalize(arm.root, arm.row(), arm.db)
    assert arm.row()["candidate"] == parent
    terminal = read(arm.folder / "terminal.json")
    assert terminal["whole_task"]["receipt"] == str(publication)
    assert terminal["rejected_candidates"]


@pytest.mark.parametrize("damage", ["truncated", "list", "reason"])
def test_damaged_driver_summary_cannot_erase_owner_publication(arm, damage):
    candidate = fixtures.commit(arm.cohort, arm.repo, "source", "candidate\n")
    arm.delivery.publish_whole_task(arm.job, **fixtures.owner(arm, 1, candidate))
    summary = arm.folder / "delivery.json"
    summary.write_bytes(
        {"truncated": b'{"calls":', "list": b"[]", "reason": b'{"reason": {}}'}[damage]
    )
    arm.batch.finalize(arm.root, arm.row(), arm.db)
    assert arm.row()["candidate"] == candidate
    assert arm.row()["cause"] == "driver_stopped_without_terminal_receipt"
    rejected = arm.cohort.read(arm.folder / "terminal.json")["rejected_candidates"]
    assert rejected[0]["receipt"] == str(summary)
    usage = arm.cohort.read(arm.folder / "usage.json")
    assert usage["sessions"] == []
    assert usage["totals"]["codex"]["total"]["complete_total"] is None


def test_damaged_later_attempt_leaves_an_existing_score_recoverable(
    arm, sealed, submissions
):
    grade = fixtures.write_score(arm)
    source = fixtures.owner(arm, 2, arm.middle)["owner_receipt"]
    arm.cohort.save(source, {**arm.cohort.read(source), "attempts": [None]})
    arm.batch.grade(arm.root, sealed, arm.db)
    assert not submissions and arm.row()["grade"] == str(grade / "score.json")
    assert arm.report.cell(arm.root, arm.row(), arm.ident)["protocol_resolved"] is True


@pytest.mark.parametrize("file", ["score", "prediction", "report", "implementation"])
def test_nonregular_evidence_never_blocks_or_authorizes_grading(
    arm, sealed, submissions, monkeypatch, file
):
    grade = fixtures.write_score(arm)
    path = {
        "score": grade / "score.json",
        "prediction": arm.prediction,
        "report": Path(arm.cohort.read(grade / "score.json")["report"]),
        "implementation": arm.private
        / arm.cohort.read(arm.publication)["implementation_receipt"]["file"],
    }[file]
    path.unlink()
    reject_fifo_read(path, monkeypatch)
    arm.batch.grade(arm.root, sealed, arm.db)
    assert not submissions
    assert_unknown(arm)


@pytest.mark.parametrize("damage", ["publication", "duplicate", "score", "none"])
def test_status_reconciles_late_evidence_without_changing_queue(
    arm, sealed, submissions, damage
):
    grade = fixtures.write_score(arm)
    arm.batch.grade(arm.root, sealed, arm.db)
    completed = arm.row()
    assert completed["phase"] == "done"
    if damage == "publication":
        arm.publication.unlink()
    elif damage == "duplicate":
        fixtures.write_score(arm, 2)
    elif damage == "score":
        (grade / "score.json").unlink()
    arm.repo.rename(arm.root / "unavailable")
    snapshot = arm.batch.status(arm.root, arm.db)
    assert snapshot["official_scored"] == (damage == "none")
    assert snapshot["missing_official_score"] == (damage != "none")
    assert snapshot["scoreable_owner_deliveries"] == (damage != "publication")
    assert arm.row() == completed and not submissions


@pytest.mark.parametrize("change", ["first", "grade", "resolved", "none"])
def test_report_and_status_reconcile_the_same_slots(arm, sealed, submissions, change):
    read, save = arm.cohort.read, arm.cohort.save
    first = set_result(arm, fixtures.write_score(arm))
    unavailable = {
        **read(first),
        "verdict_available": False,
        "exit": 1,
        "resolved": None,
        "applied": None,
        "pass_rate": None,
        "regressions": None,
    }
    save(first, unavailable)
    fixtures.write_score(arm, 2)
    arm.batch.grade(arm.root, sealed, arm.db)
    completed = arm.row()
    assert completed["phase"] == "done" and completed["resolved"] == 1
    if change == "first":
        # A successful exit and a completed report contradict "unavailable".
        save(first, {**unavailable, "exit": 0})
    elif change != "none":
        arm.batch.update(arm.db, completed, **{change: None})
    current = arm.row()
    snapshot = arm.batch.status(arm.root, arm.db)
    row = arm.report.cell(arm.root, current, arm.ident)
    assert row["scoreable"] and len(row["grader_attempts"]) == 2
    assert snapshot["official_scored"] == (change == "none")
    assert row["protocol_resolved"] is (True if change == "none" else None)
    assert bool(row["integrity_errors"]) == (change != "none")
    assert arm.row() == current and not submissions
