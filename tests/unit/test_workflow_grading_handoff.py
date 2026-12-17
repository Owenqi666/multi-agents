"""Only the registered submission may cross a queued grading request."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import test_workflow_grade_recovery as recovery
import test_workflow_owner_delivery as fixtures

arm = fixtures.arm
sealed = recovery.sealed


@pytest.fixture
def submissions(arm, monkeypatch):
    # Keep the actual supervisor and wrapper on both sides of the process boundary.
    import official

    trusted = arm.root / "trusted"
    registry = {
        "cases": {
            arm.row()["case_id"]: {
                "instance_id": arm.ident,
                "image_digest": "sha256:" + "d" * 64,
            }
        }
    }
    arm.cohort.save(trusted / "registered-images.json", registry)
    monkeypatch.setitem(
        sys.modules,
        "official_registry",
        SimpleNamespace(
            register=lambda _: registry,
            DATA=arm.cohort.DATA,
            EVALUATOR=arm.cohort.GRADER,
        ),
    )
    monkeypatch.setattr(official, "configure", Mock())
    monkeypatch.setattr(official, "daemon", Mock())
    monkeypatch.setattr(official.os, "umask", Mock())
    launched = []

    arm.real_grade = official.grade

    def grade(root, case, row, client, predictions, run_name, **kwargs):
        assert root == trusted and predictions == arm.prediction
        launched.append(predictions.read_bytes())
        fixtures.write_score(arm, int(run_name.rsplit("-", 1)[1]))
        return {"verdict_available": True, "resolved": True}

    def wrapper(argv, **kwargs):
        assert Path(argv[2]) == Path(official.__file__)
        assert argv[3:6] == ["--trusted", str(trusted), "grade"]
        with monkeypatch.context() as local:
            local.setattr(sys, "prefix", str(trusted / "dependencies/official-venv"))
            local.setattr(sys, "argv", argv[2:])
            try:
                official.main()
            except ValueError as exc:
                return SimpleNamespace(returncode=1, error=str(exc))
            except SystemExit as exc:
                assert exc.code == 1
                return SimpleNamespace(returncode=1)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(official, "grade", grade)
    return wrapper, launched


@pytest.mark.parametrize("slot", [1, 2])
@pytest.mark.parametrize("available", [False, True])
def test_waiting_grader_never_reuses_an_occupied_or_earlier_slot(
    arm, sealed, submissions, monkeypatch, slot, available
):
    import official

    wrapper, launched = submissions
    flock = official.fcntl.flock
    first, second = arm.batch.grading_folders(arm.root, sealed)
    waiting = []

    def wait(lock, mode):
        flock(lock, mode)
        if waiting:
            return
        assert not first.exists() and not second.exists()
        score = fixtures.write_score(arm, slot) / "score.json"
        if not available:
            result = arm.cohort.read(score)
            result.update(
                verdict_available=False,
                exit=1,
                resolved=None,
                applied=None,
                pass_rate=None,
                regressions=None,
            )
            arm.cohort.save(score, result)
        waiting.append((score, score.read_bytes()))

    monkeypatch.setattr(official.fcntl, "flock", wait)
    monkeypatch.setattr(arm.batch.subprocess, "run", wrapper)
    arm.batch.grade(arm.root, sealed, arm.db)
    (prior,) = waiting
    assert prior[0].read_bytes() == prior[1]
    retry = not available and slot == 1
    assert launched == ([arm.original] if retry else [])
    if slot == 2:
        assert not first.exists()
    if available or retry:
        assert arm.row()["grade"] == str(second / "score.json" if retry else prior[0])
        assert arm.row()["phase"] == "done"
    else:
        assert arm.row()["phase"] == "missing_score"
        assert arm.row()["grade"] is arm.row()["resolved"] is None


@pytest.mark.parametrize(
    "change", ["unchanged", "prediction", "phase", "candidate", "ended", "cause"]
)
def test_dispatch_rechecks_after_acquiring_case_lock(
    arm, sealed, submissions, monkeypatch, change
):
    import official

    wrapper, launched = submissions
    flock = official.fcntl.flock
    visits = []

    def wait(lock, mode):
        flock(lock, mode)
        visits.append(lock.name)
        if len(visits) != 1:
            return
        assert dict(arm.row()) == dict(sealed)
        if change == "prediction":
            entry = json.loads(arm.original)
            entry["model_patch"] = entry["model_patch"].replace(
                "+candidate", "+different"
            )
            assert entry != json.loads(arm.original)
            arm.prediction.write_text(json.dumps(entry) + "\n")
        elif change != "unchanged":
            replacement = {
                "phase": "missing_score",
                "candidate": arm.middle,
                "ended": sealed["ended"] + 1,
                "cause": "restarted",
            }[change]
            arm.batch.update(arm.db, sealed, **{change: replacement})

    monkeypatch.setattr(official.fcntl, "flock", wait)
    monkeypatch.setattr(arm.batch.subprocess, "run", wrapper)
    arm.batch.grade(arm.root, sealed, arm.db)
    row = arm.row()
    assert visits
    if change == "unchanged":
        assert launched == [arm.original]
        assert row["phase"] == "done" and row["resolved"] == 1
    else:
        assert row["grade"] is None and row["resolved"] is None
        assert not launched
        assert not list((arm.root / "trusted/grading").glob("formal-*"))


@pytest.mark.parametrize(
    "change", ["unchanged", "local", "prediction", "queue", "started"]
)
def test_dispatch_after_grader_preparation(
    arm, sealed, submissions, monkeypatch, change
):
    import official

    wrapper, launches = submissions
    first, second = arm.batch.grading_folders(arm.root, sealed)
    monkeypatch.setattr(official, "grade", arm.real_grade)
    checked = {
        "baseline": arm.job["baseline"],
        "patch_present": True,
        "applicable": True,
        "protected_rules_touched": False,
        "changed_file_count": 2,
    }
    monkeypatch.setattr(official, "check_pure_baseline", Mock(return_value=checked))
    prepared = []
    save = official.save

    def save_launch(path, obj):
        save(path, obj)
        if change == "started" and path.name == "started.json":
            arm.batch.update(arm.db, sealed, cause="replaced")

    def prepare(*_):
        folder = second if prepared else first
        prepared.append(folder)
        local = folder / "predictions.jsonl"
        assert json.loads(local.read_bytes()) == json.loads(arm.original)
        if change == "queue":
            arm.batch.update(arm.db, sealed, cause="replaced")
        elif change in ("local", "prediction"):
            path = local if change == "local" else arm.prediction
            entry = json.loads(path.read_bytes())
            entry["model_patch"] += "different patch\n"
            path.write_text(json.dumps(entry) + "\n")
        return SimpleNamespace(id="sha256:" + "d" * 64)

    def run(argv, **kwargs):
        if argv[1] != "eval":
            return wrapper(argv, **kwargs)
        assert Path(argv[0]).name == "fb"
        launches.append(json.loads(Path(argv[-1]).read_bytes()))
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(official, "ensure_image", prepare)
    monkeypatch.setattr(official, "save", save_launch)
    monkeypatch.setattr(arm.batch.subprocess, "run", run)
    arm.batch.grade(arm.root, sealed, arm.db)
    assert prepared
    if change == "unchanged":
        assert launches == [json.loads(arm.original)] * 2
        assert arm.row()["phase"] == "missing_score"
    else:
        assert not launches
        assert prepared == [first]
        assert (first / "started.json").exists() is (change == "started")
    assert arm.row()["grade"] is None and arm.row()["resolved"] is None
