"""No-provider checks through the real queue, repository exporter and report reader."""

import importlib
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

PROJECT = Path(__file__).resolve().parents[2]


def commit(cohort, repo, path, value):
    (repo / path).write_text(value)
    cohort.git(repo, "add", "--", path)
    cohort.git(
        repo,
        "-c",
        "user.name=test",
        "-c",
        "user.email=t@example.com",
        "commit",
        "-qm",
        "change",
    )
    return cohort.git(repo, "rev-parse", "HEAD").decode().strip()


@pytest.fixture
def arm(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(PROJECT / "scripts/workflow_benchmark"))
    batch, cohort, delivery, report = (
        importlib.import_module(name)
        for name in ("batch", "cohort", "whole_task_delivery", "report")
    )
    cohort.register(tmp_path)
    db = batch.connection(tmp_path)
    idx = db.execute("SELECT idx FROM attempts WHERE arm='W' ORDER BY idx").fetchone()[
        0
    ]

    def row():
        return db.execute("SELECT * FROM attempts WHERE idx=?", (idx,)).fetchone()

    started = time.time() - 10
    batch.update(db, row(), phase="running", started=started, deadline=started + 100)
    folder = batch.path_for(tmp_path, row())
    private = folder / "state/workbench-run"
    private.mkdir(parents=True)
    clean, repo = tmp_path / "clean", tmp_path / "arena"
    clean.mkdir()
    cohort.git(clean, "init", "-q")
    baseline = commit(cohort, clean, "source", "first\n")
    cohort.git(tmp_path, "clone", "-q", str(clean), str(repo))
    case = row()["case_id"]
    ident = cohort.registered_case(tmp_path, case)["instance_id"]
    job = {
        "state_dir": str(folder / "state"),
        "problem_statement": "Change a public value",
        "arm": "W",
        "workflow_mode": delivery.MODE,
        "baseline": baseline,
        "repo": str(repo),
        "protected_paths": ["rules"],
    }
    cohort.save(folder / "job.json", job)
    cohort.save(
        tmp_path / "trusted/cases" / case / "arenas.json",
        {
            "arms": {"W": str(repo)},
            "baseline": baseline,
            "instance_id": ident,
            "official_repository": str(clean),
        },
    )
    (tmp_path / "software/checkout").mkdir(parents=True)
    (tmp_path / "software/checkout/src").symlink_to(PROJECT / "src")
    cohort.save(tmp_path / "release.json", {"python": sys.executable})
    with db:
        yield SimpleNamespace(
            batch=batch,
            cohort=cohort,
            delivery=delivery,
            report=report,
            root=tmp_path,
            folder=folder,
            private=private,
            job=job,
            row=row,
            db=db,
            repo=repo,
            ident=ident,
        )
    db.close()


def owner(arm, number, sha):
    source = arm.private / f"{number:03}-owner-run.json"
    implementation = (
        arm.private / "product/project-owners/goal" / f"run-{number}" / "receipt.json"
    )
    arm.cohort.save(
        implementation,
        {
            "scope": "whole_task",
            "owner_id": "real-owner",
            "delivery": {"candidate": sha},
            "inputs": {
                "original_baseline": arm.job["baseline"],
                "original_goal": arm.job["problem_statement"],
                "confirmed_goal": arm.job["problem_statement"],
            },
        },
    )
    attempt = {
        "attempt": number,
        "start_candidate": arm.job["baseline"],
        "status": "delivered",
        "candidate": sha,
        "receipt": str(implementation),
        "receipt_sha256": arm.cohort.digest(implementation.read_bytes()),
    }
    arm.cohort.save(
        source,
        {
            "scope": "whole_task",
            "owner_id": "real-owner",
            "goal_id": "goal",
            "attempts": [attempt],
            "status": "candidate_ready",
            "candidate": sha,
            "baseline": arm.job["baseline"],
        },
    )
    return {"owner_id": "real-owner", "owner_receipt": source, "candidate": sha}


def test_benchmark_preserves_review_mailbox_and_runtime_denials(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(PROJECT / "scripts/workflow_benchmark"))
    from isolation import install_codex_policy

    from multi_agent.adapters import codex_isolation, test_isolation

    # install_codex_policy is normally installed inside the isolated CLI subprocess.
    monkeypatch.setattr(codex_isolation, "policy_config", codex_isolation.policy_config)
    monkeypatch.setattr(
        test_isolation, "test_policy_config", test_isolation.test_policy_config
    )
    snapshot = tmp_path / "review"
    mailbox = snapshot / codex_isolation.REVIEW_REQUEST_DIR
    mailbox.mkdir(parents=True)
    forbidden = str(tmp_path / "private")
    install_codex_policy([], [forbidden])
    profile = codex_isolation.policy_config(snapshot, reviewer_tests=True)
    files = profile["permissions"][profile["default_permissions"]]["filesystem"]
    assert files[str(snapshot)] == "read"
    assert files[forbidden] == "deny"
    assert [root for root, access in files.items() if access == "write"] == [
        str(mailbox)
    ]


def test_report_counts_implementation_and_post_delivery_tests_separately(
    tmp_path, monkeypatch
):
    monkeypatch.syspath_prepend(str(PROJECT / "scripts/workflow_benchmark"))
    from cohort import save
    from report import tests_and_rework

    run = tmp_path / "state/workbench-run"
    goal = run / "product/project-owners" / ("goal-" + "a" * 32)
    candidate = "b" * 40
    for attempt, code in (("run-1", 1), ("run-2", 0)):
        save(
            goal / attempt / "public-tests/001.json",
            {
                "request_id": "check1",
                "exit_code": code,
                "started_epoch": 4,
                "finished_epoch": 7,
            },
        )
    save(
        run / "whole-task/checks" / candidate / "public.json",
        {
            "scope": "whole_task",
            "candidate": candidate,
            "status": "passed",
            "started_epoch": 12,
            "finished_epoch": 16,
        },
    )
    save(
        goal / "review-1/public-tests/001.json",
        {
            "kind": "selected_public_tests",
            "status": "unverified",
            "exit_code": 2,
            "started_epoch": 8,
            "finished_epoch": 10,
        },
    )
    tests, _ = tests_and_rework(tmp_path, {}, "W", True)
    assert sorted((row["kind"], row["pass"], row["seconds"]) for row in tests) == [
        ("owner_public_request", False, 3),
        ("owner_public_request", True, 3),
        ("reviewer_selected_public_request", None, 2),
        ("whole_task_public", True, 4),
    ]
    assert len({row["receipt"] for row in tests}) == 4


def test_pending_owner_candidate_is_exported_after_hard_stop(arm, monkeypatch):
    sha = commit(arm.cohort, arm.repo, "source", "whole change\n")
    offer = owner(arm, 1, sha)
    pending = ["boundary case"]
    path = arm.delivery.publish_whole_task(arm.job, **offer, pending=pending)
    original_stamp = path.stat().st_ctime_ns
    assert (
        arm.delivery.publish_whole_task(arm.job, **offer, pending=pending)
        .stat()
        .st_ctime_ns
        == original_stamp
    )
    # A newer prohibited edit and a post-deadline child both remain ineligible.
    bad = commit(arm.cohort, arm.repo, "rules", "unauthorized\n")
    arm.delivery.publish_whole_task(arm.job, **owner(arm, 2, bad))
    arm.cohort.git(arm.repo, "reset", "--hard", sha)
    late = commit(arm.cohort, arm.repo, "source", "late replacement\n")
    receipt = arm.delivery.publish_whole_task(arm.job, **owner(arm, 3, late))
    beyond = arm.row()["deadline"] + 60
    os.utime(receipt, (beyond, beyond))
    os.utime(arm.private / "003-owner-run.json", (beyond, beyond))
    arm.batch.finalize(arm.root, arm.row(), arm.db)
    row = arm.row()
    assert row["candidate"] == sha
    saved = arm.cohort.read(arm.folder / "terminal.json")
    arm.batch.update(arm.db, row, phase="running", ended=None, candidate=None)
    arm.batch.finalize(arm.root, arm.row(), arm.db)
    assert arm.row()["candidate"] == sha and arm.row()["ended"] == row["ended"]
    assert arm.cohort.read(arm.folder / "terminal.json") == saved
    assert saved["rejected_candidates"][0]["candidate"] == bad
    assert saved["whole_task"]["pending"] == pending
    assert (
        saved["whole_task"]["review"]
        == saved["whole_task"]["verification"]
        == "pending"
    )
    prediction = arm.batch.export(arm.root, row)
    assert "+whole change" in json.loads(prediction.read_bytes())["model_patch"]
    assert (
        arm.cohort.read(arm.folder / "export.json")["whole_task"] == saved["whole_task"]
    )
    cell = arm.report.cell(arm.root, row, arm.ident)
    assert (
        cell["scoreable"]
        and not cell["integrity_errors"]
        and cell["whole_task"]["pending"] == pending
    )

    # Capture the ordinary grader handoff without starting a real judge.
    seen = []

    def mock_judge(root, *args, log):
        seen.append(Path(args[args.index("--predictions") + 1]).read_bytes())

    monkeypatch.setattr(arm.batch, "official", mock_judge)
    arm.batch.grade(arm.root, row, arm.db)
    assert seen == [prediction.read_bytes()] * 2
    assert arm.row()["phase"] == "missing_score" and arm.row()["candidate"] == sha


def test_single_stage_or_legacy_receipt_cannot_claim_owner_delivery(arm):
    sha = commit(arm.cohort, arm.repo, "source", "leaf only\n")
    offer = owner(arm, 1, sha)
    arm.cohort.save(offer["owner_receipt"], {"scope": "stage", "candidate": sha})
    with pytest.raises(ValueError, match="does not bind"):
        arm.delivery.publish_whole_task(arm.job, **offer)
    offer = owner(arm, 1, sha)
    raw = arm.cohort.read(offer["owner_receipt"])
    raw["attempts"][-1]["status"] = "needs_support"
    arm.cohort.save(
        offer["owner_receipt"],
        {**raw, "status": "needs_support", "checkpoint_candidate": sha},
    )
    with pytest.raises(ValueError, match="No product owner implementation attempt"):
        arm.delivery.publish_whole_task(arm.job, **offer)
    arm.cohort.save(
        arm.folder / "delivery.json",
        {
            "arm": "W",
            "status": "delivered",
            "candidate": sha,
            "finished_epoch": time.time(),
        },
    )
    arm.batch.finalize(arm.root, arm.row(), arm.db)
    assert arm.row()["candidate"] is None
    prediction = arm.batch.export(arm.root, arm.row())
    assert json.loads(prediction.read_bytes())["model_patch"] == ""


def test_signature_requires_both_candidate_bound_receipts(arm):
    sha = commit(arm.cohort, arm.repo, "source", "change\n")
    offer = owner(arm, 1, sha)
    checks = arm.private / "whole-task/checks" / sha
    passed, signed = checks / "public.json", checks / "review.json"
    raw = arm.cohort.read(offer["owner_receipt"])
    arm.cohort.save(passed, {**raw, "status": "passed"})
    arm.cohort.save(signed, {**raw, "status": "signed", "candidate": "a" * 40})
    params = dict(
        **offer,
        verification="passed",
        verification_receipt=passed,
        review="signed",
        review_receipt=signed,
    )
    with pytest.raises(ValueError, match="does not bind"):
        arm.delivery.publish_whole_task(arm.job, **params)
    arm.cohort.save(signed, {**raw, "status": "signed"})
    result = arm.delivery.publish_whole_task(arm.job, **params)
    arm.batch.finalize(arm.root, arm.row(), arm.db)
    assert arm.cohort.read(arm.folder / "export.json")["whole_task"]["review_receipt"][
        "sha256"
    ] == arm.cohort.digest(signed.read_bytes())
    assert arm.cohort.read(result)["review"] == "signed"


def test_reassessment_publishes_separately_for_the_same_owner_attempt(arm):
    candidate = commit(arm.cohort, arm.repo, "source", "change\n")
    offer = owner(arm, 1, candidate)
    owner_view = arm.cohort.read(offer["owner_receipt"])
    folder = arm.private / "whole-task/checks" / candidate
    smoke = folder / "public.json"
    first = folder / "run-1/review.json"
    arm.cohort.save(smoke, {**owner_view, "status": "passed"})
    arm.cohort.save(first, {**owner_view, "status": "unverified"})
    params = {**offer, "verification": "passed", "verification_receipt": smoke}
    original = arm.delivery.publish_whole_task(
        arm.job, **params, review="unverified", review_receipt=first
    )
    assessed = arm.private / "product/project-owners/goal/review-2/receipt.json"
    decision = {
        "outcome": "approved",
        "summary": "Independent checks passed.",
        "findings": [],
    }
    arm.cohort.save(assessed, {"result": decision})
    proof = {
        **decision,
        "review_id": "review-2",
        "candidate": candidate,
        "receipt": str(assessed),
        "receipt_sha256": arm.cohort.digest(assessed.read_bytes()),
    }
    output = arm.private / "003-owner-review.json"
    reviewed = {
        **owner_view,
        "status": "approved",
        "review": proof,
        "independently_reviewed": True,
    }
    arm.cohort.save(output, reviewed)
    path = first.parent / "review-2/review.json"
    arm.cohort.save(
        path,
        {
            **owner_view,
            "status": "signed",
            "product_stdout": str(output),
            "product_review": proof,
        },
    )
    final = arm.delivery.publish_whole_task(
        arm.job, **params, review="signed", review_receipt=path
    )
    assert arm.cohort.read(final)["review"] == "signed"
    assert arm.cohort.read(original)["review_receipt"]["sha256"] == arm.cohort.digest(
        first.read_bytes()
    )
    arm.cohort.save(output, {**reviewed, "attempts": []})
    with pytest.raises(ValueError, match="does not bind this owner attempt"):
        arm.delivery.publish_whole_task(
            arm.job, **params, review="signed", review_receipt=path
        )
    # A model approval is still preserved when its executed boundary fails.
    # Citing that approval alone cannot publish a signature for the candidate.
    refused = {
        "outcome": "needs_work",
        "summary": "Boundary failed.",
        "findings": ["Limit exceeded."],
    }
    arm.cohort.save(assessed, {"result": decision, "transition": {"entry": refused}})
    proof["receipt_sha256"] = arm.cohort.digest(assessed.read_bytes())
    arm.cohort.save(output, {**reviewed, "review": proof})
    metadata = arm.cohort.read(path)
    arm.cohort.save(path, {**metadata, "product_review": proof})
    with pytest.raises(ValueError, match="does not bind this owner attempt"):
        arm.delivery.publish_whole_task(
            arm.job, **params, review="signed", review_receipt=path
        )
    proof.update(**refused, reviewer_response=decision)
    arm.cohort.save(output, {**reviewed, "review": proof, "status": "needs_work"})
    arm.cohort.save(path, {**metadata, "product_review": proof, "status": "rejected"})
    rejected = arm.delivery.publish_whole_task(
        arm.job, **params, review="rejected", review_receipt=path
    )
    assert arm.cohort.read(rejected)["review"] == "rejected"


def test_legacy_stage_uses_its_original_terminal_delivery(arm):
    del arm.job["workflow_mode"]
    arm.cohort.save(arm.folder / "job.json", arm.job)
    sha = commit(arm.cohort, arm.repo, "source", "legacy delivery\n")
    arm.cohort.save(
        arm.folder / "delivery.json",
        {
            "arm": "W",
            "status": "delivered",
            "candidate": sha,
            "finished_epoch": time.time(),
        },
    )
    arm.batch.finalize(arm.root, arm.row(), arm.db)
    assert arm.row()["candidate"] == sha
    arm.batch.export(arm.root, arm.row())
    cell = arm.report.cell(arm.root, arm.row(), arm.ident)
    assert (
        cell["scoreable"]
        and not cell["integrity_errors"]
        and cell["whole_task"] is None
    )


def test_registration_routes_only_new_workflow_jobs_to_owner(arm, monkeypatch):
    protocol = arm.cohort.read(arm.root / "registration.json")["protocol"]
    arm.cohort.register(arm.root)
    roles = protocol["W"]["whole_task_roles"]
    assert [roles[k][1] for k in ("owner", "support", "reviewer")] == [
        "gpt-6.2-sol",
        "claude-fable-5-2",
        "gpt-6.1-terra",
    ]
    path = arm.root / "trusted/cases/F01/arenas.json"
    arenas = arm.cohort.read(path)
    arenas.update(
        visible_command=["public-check"],
        protected_paths=["rules"],
        runtime_read_paths=[],
        tool_directories=[],
        forbidden_runtime_paths=[],
        problem_sha256=arm.cohort.digest(b"Change a public value"),
    )
    arenas["arms"]["S"] = str(arm.repo)
    arm.cohort.save(path, arenas)
    (arm.repo.parent / "problem.txt").write_text("Change a public value")
    arm.cohort.save(
        arm.root / "release.json",
        {"codex_bin": "unused", "claude_bin": "unused", "python": sys.executable},
    )
    monkeypatch.setattr(
        importlib.import_module("isolation"), "provider_bins", lambda job: {}
    )
    for side in ("W", "S"):
        job = arm.batch.create_job(
            arm.root, {"arm": side, "case_id": "F01"}, arm.root / ("job-" + side)
        )
        if side == "W":
            assert (
                job["workflow_mode"] == "whole_task_owner"
                and job["whole_task_roles"] == roles
            )
        else:
            assert "workflow_mode" not in job and "whole_task_roles" not in job


def test_review_rejection_still_reaches_a_separate_score(arm, monkeypatch):
    sha = commit(arm.cohort, arm.repo, "source", "test-only changed value\n")
    offer = owner(arm, 1, sha)
    raw = arm.cohort.read(offer["owner_receipt"])
    checks = arm.private / "whole-task/checks" / sha
    public, review = checks / "public.json", checks / "review.json"
    arm.cohort.save(
        public, {**raw, "status": "unverified", "started_epoch": 1, "finished_epoch": 3}
    )
    arm.cohort.save(review, {**raw, "status": "rejected"})
    arm.delivery.publish_whole_task(
        arm.job,
        **offer,
        verification="unverified",
        verification_receipt=public,
        review="rejected",
        review_receipt=review,
        pending=["unverified boundary"],
    )
    arm.batch.finalize(arm.root, arm.row(), arm.db)
    # Feed the existing score reader a synthetic raw verdict for this exact patch.
    # This tests score identity independently of the assessor's product verdict.
    candidate = arm.folder / "predictions.jsonl"
    prediction = json.loads(candidate.read_bytes())
    code = arm.row()["case_id"]
    grade = arm.root / "trusted/grading" / f"formal-{code}-W-1"
    raw_report = grade / "eval_outputs" / arm.ident / "attempt-1/report.json"
    official = {
        "n_attempt": 1,
        "featurebench_eval_completed": True,
        "resolved": True,
        "pass_rate": 1.0,
        "patch_successfully_applied": True,
        "tests_status": {"PASS_TO_PASS": {"failure": []}},
    }
    arm.cohort.save(raw_report, {arm.ident: official})
    (grade / "predictions.jsonl").write_bytes(candidate.read_bytes())
    image = "sha256:" + "d" * 64
    arm.cohort.save(
        arm.root / "trusted/registered-images.json",
        {"cases": {code: {"image_digest": image}}},
    )
    ident = {
        "case": code,
        "data_revision": arm.cohort.DATA,
        "evaluator_revision": arm.cohort.GRADER,
        "working_directory": str(grade),
        "source_predictions": str(candidate),
        "source_predictions_sha256": arm.cohort.digest(candidate.read_bytes()),
        "patch_sha256": arm.cohort.digest(prediction["model_patch"].encode()),
        "image_digest": image,
    }
    arm.cohort.save(grade / "started.json", ident)
    arm.cohort.save(
        grade / "score.json",
        {
            **ident,
            "predictions_sha256": ident["source_predictions_sha256"],
            "exit": 0,
            "verdict_available": True,
            "report": str(raw_report),
            "report_sha256": arm.cohort.digest(raw_report.read_bytes()),
            "resolved": True,
            "pass_rate": 1.0,
            "regressions": 0,
            "applied": True,
            "grader_seconds": 1,
        },
    )
    monkeypatch.setattr(
        arm.batch,
        "official",
        lambda *a, **kw: pytest.fail("existing score must be reused"),
    )
    arm.batch.grade(arm.root, arm.row(), arm.db)
    assert arm.row()["phase"] == "done" and arm.row()["resolved"] == 1
    result = arm.report.cell(arm.root, arm.row(), arm.ident)
    assert (
        result["official"]["resolved"] and result["whole_task"]["review"] == "rejected"
    )
    assert result["public_tests"][0]["pass"] is None and not result["integrity_errors"]
    snapshot = arm.batch.status(arm.root, arm.db)
    assert (
        snapshot["scoreable_owner_deliveries"] == 1
        and snapshot["independently_signed_owner_deliveries"] == 0
    )
    text = arm.report.markdown(arm.report.build(arm.root))
    assert "拒签" in text and "unverified boundary" in text


def test_kill_between_owner_stdout_and_driver_publication(arm):
    sha = commit(arm.cohort, arm.repo, "source", "whole task before kill\n")
    offer = owner(arm, 1, sha)
    arm.batch.finalize(arm.root, arm.row(), arm.db)
    receipt = arm.cohort.read(arm.folder / "export.json")["whole_task"]
    assert receipt["candidate"] == sha and receipt["receipt"] == str(
        offer["owner_receipt"]
    )
    assert receipt["verification"] == receipt["review"] == "pending"
    assert arm.report.cell(arm.root, arm.row(), arm.ident)["scoreable"]


def test_formal_service_selects_and_imports_the_frozen_driver(tmp_path, monkeypatch):
    import shutil

    monkeypatch.syspath_prepend(str(PROJECT / "scripts/workflow_benchmark"))
    cohort = importlib.import_module("cohort")
    release = importlib.import_module("release")
    service = importlib.import_module("service")
    cohort.register(tmp_path)
    checkout = tmp_path / "software/checkout"
    for directory in ("src", "scripts/workflow_benchmark"):
        shutil.copytree(
            PROJECT / directory,
            checkout / directory,
            ignore=shutil.ignore_patterns("__pycache__"),
        )
    imports = release.runtime_imports(checkout, sys.executable, whole_task=True)
    assert imports["multi_agent.core.whole_task_flow"] == str(
        checkout / "src/multi_agent/core/whole_task_flow.py"
    )
    assert all(Path(path).is_relative_to(checkout) for path in imports.values())
    registration = (tmp_path / "registration.json").read_bytes()
    cohort.save(
        tmp_path / "release.json",
        {"python": sys.executable, "registration_sha256": cohort.digest(registration)},
    )
    launched = []

    def record(argv, **kwargs):
        launched.append(Path(argv[2]))
        return SimpleNamespace(returncode=0, stdout=b"state = running")

    monkeypatch.setattr(service.subprocess, "run", record)
    service.dispatch(tmp_path)
    drivers = checkout / "scripts/workflow_benchmark"
    assert launched == [drivers / n for n in ("batch.py", "closeout.py", "report.py")]
    service.start(tmp_path)
    (plist,) = tmp_path.glob("*.plist")
    assert service.plistlib.loads(plist.read_bytes())["ProgramArguments"][4] == str(
        drivers / "service.py"
    )
