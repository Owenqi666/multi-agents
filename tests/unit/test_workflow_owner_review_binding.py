"""An unchanged commit may acquire new public evidence and a different verdict."""

import json
from fractions import Fraction
from pathlib import Path

import pytest
import test_workflow_whole_task_owner as fixtures

job = fixtures.job

ROLES = r"""
import asyncio, json, os, sys, time
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
from multi_agent.cli import project_owner
from multi_agent.cli.main import main

def reply(role, args, cwd, folder, prompt, schema, workspace=None):
    task = json.loads(prompt.rsplit("\n", 1)[1])
    if workspace is None:
        test = task.get("selected_public_tests")
        if not test:
            outcome = os.environ.get("FIRST_VERDICT", "unverified")
        else:
            outcome = "approved" if test["status"] == "passed" else "needs_work"
        note = {"approved": "OK", "unverified": "Check zero", "needs_work": "Incorrect zero"}[outcome]
        return {"outcome": outcome, "summary": note,
                "findings": [] if outcome == "approved" else [note]}, None, {}
    if folder.name == "run-2":
        bridge = args._public_test_bridge
        selection = {"python": "from consumer import feature\ndef exercise():\n    return feature(0)\n",
                     "observations": [{"id": "zero", "action": "exercise", "file": "consumer.py",
                        "function": "feature", "path": [], "select": "first", "expected_json": "true"}]}
        started = time.time()
        result = asyncio.run(bridge.selected_measure(selection, 15))
        assert result["status"] == ("passed" if os.environ.get("CORRECT_FIRST") else "failed")
        bridge.archive.mkdir(parents=True, exist_ok=True)
        with (bridge.archive / "001.json").open("x") as stream:
            json.dump({"request_id": "zero", "started_epoch": started,
                       "finished_epoch": time.time(), **result}, stream)
    else:
        assert folder.name in ("run-1", "run-3")
        op = ">" if folder.name == "run-1" and not os.environ.get("CORRECT_FIRST") else ">="
        (cwd / "consumer.py").write_text(f"ready = True\ndef feature(n):\n    return n {op} 0\n")
    return {"status": "delivered", "summary": "Ready", "support_requests": []}, None, {}

project_owner._turn = reply
raise SystemExit(main())
"""


@pytest.fixture
def bench(job):
    from workbench import Workbench

    Path(job["isolated_workbench_entry"]).write_text(ROLES)
    return Workbench(job)


def test_same_commit_can_be_signed_after_a_successful_registered_retest(
    bench, tmp_path
):
    from cohort import read
    from report import tests_and_rework
    from whole_task_delivery import publications

    bench.env["CORRECT_FIRST"] = "1"
    sha = bench.execute()
    first, same = map(read, sorted(bench.root.glob("*-owner-run.json")))
    assert first["candidate"] == same["candidate"] == sha
    assert tests_and_rework(tmp_path, {}, "W", True)[1] == 0
    signed = next(publications(bench.job, bench.started, bench.deadline))
    assert signed["review"] == "signed"
    assert signed["review_receipt"]["file"].endswith("/run-2/review.json")
    turn = same["attempts"][-1]
    registration = (
        Path(turn["receipt"]).parent
        / "public-tests"
        / turn["selected_requests"][0]["file"]
    )
    registration.unlink()
    rejected = []
    remaining = list(
        publications(bench.job, bench.started, bench.deadline, rejected=rejected)
    )
    assert [r["receipt"] for r in rejected] == [signed["receipt"]]
    assert remaining[0]["candidate"] == sha and remaining[0]["review"] == "pending"


def test_signed_review_cannot_move_between_same_commit_deliveries(bench, tmp_path):
    from cohort import digest, read, save
    from report import tests_and_rework
    from whole_task_delivery import publications, publish_whole_task
    from workbench_owner import _review

    bench.env["FIRST_VERDICT"] = "approved"
    sha = bench.execute()
    first = read(Path(bench.whole_task["receipt"]))
    assert first["review"] == "signed"
    root = bench.root
    roles = bench.job["whole_task_roles"]
    hint = tmp_path / "hint.txt"
    hint.write_text("Add the zero check.")
    view = bench.cli(
        "owner-run",
        "project",
        "owner",
        "run",
        first["goal_id"],
        "--candidate",
        sha,
        "--implementation",
        *roles["owner"],
        "--feedback",
        hint,
        "--public-test-config",
        root / "whole-task/public-test-config.json",
        *bench.bins,
        *bench.limits(),
    )
    assert view["candidate"] == sha and view["attempts"][-1]["attempt"] == 2
    second = Path(bench.calls[-1]["stdout"])
    smoke = root / first["verification_receipt"]["file"]
    folder = smoke.parent / "run-2"
    folder.mkdir()
    identity = {k: first[k] for k in ("owner_id", "candidate", "scope", "baseline")}
    _, verdict, path = _review(
        bench, first["goal_id"], identity, roles["reviewer"], folder, read(smoke)
    )
    assert verdict == "rejected"
    assert read(path)["product_review"]["selected_public_tests"]["status"] == "failed"
    params = {
        "candidate": sha,
        "owner_id": first["owner_id"],
        "verification": "passed",
        "verification_receipt": smoke,
    }
    current = read(
        publish_whole_task(
            bench.job,
            **params,
            owner_receipt=second,
            review=verdict,
            review_receipt=path,
        )
    )
    assert tests_and_rework(tmp_path, {}, "W", True)[1] == 0

    # A complete old reply can arrive late. Keep the latest delivery's verdict
    # and preserve the timeline on each side of the second implementation.
    info = second.stat()
    arrival = max(info.st_ctime_ns, info.st_mtime_ns)
    before = Fraction(arrival - 1, 1_000_000_000)
    earlier = next(publications(bench.job, bench.started, before))
    assert earlier["review"] == "signed"
    exact = Fraction(arrival, 1_000_000_000)
    at_delivery = next(publications(bench.job, bench.started, exact))
    assert at_delivery["owner_receipt"] == current["owner_receipt"]
    assert at_delivery["review"] == "pending"
    # Deliver the first reply last, with the same bytes and no newer test.
    prior = Path(bench.whole_task["receipt"])
    payload = prior.read_bytes()
    assert read(prior) == first
    save(prior, first)
    assert prior.read_bytes() == payload
    chosen = next(publications(bench.job, bench.started, bench.deadline))
    assert chosen["owner_receipt"] == current["owner_receipt"]
    assert chosen["review"] == "rejected"

    # Replay a pre-fix journal independently of the current writer.
    stale = {**current, "review": "signed", "review_receipt": first["review_receipt"]}
    key = digest(json.dumps(stale, sort_keys=True).encode())
    entry = root / "whole-task/publications" / (key + ".json")
    save(entry, stale)
    rejected = []
    history = list(
        publications(bench.job, bench.started, bench.deadline, rejected=rejected)
    )
    assert [r["receipt"] for r in rejected] == [str(entry)]
    assert {
        (r["owner_receipt"]["file"], r["review"])
        for r in history
        if r["review"] != "pending"
    } == {(first["owner_receipt"]["file"], "signed"), (second.name, "rejected")}
    for owner, review in [
        (second, first),
        (root / first["owner_receipt"]["file"], current),
    ]:
        with pytest.raises(ValueError):
            publish_whole_task(
                bench.job,
                **params,
                owner_receipt=owner,
                review=review["review"],
                review_receipt=root / review["review_receipt"]["file"],
            )
    reported = read(path)
    measured = Path(reported["product_review"]["receipt"]).with_name(
        "selected-public-tests.json"
    )
    save(measured, {**read(measured), "status": "passed"})
    with pytest.raises(ValueError):
        publish_whole_task(
            bench.job,
            **params,
            owner_receipt=second,
            review=verdict,
            review_receipt=path,
        )


@pytest.mark.parametrize("reassess", [False, True])
def test_rework_uses_the_review_consumed_by_the_owner(
    bench, tmp_path, monkeypatch, reassess
):
    import workbench_owner
    from cohort import read, save
    from report import tests_and_rework

    if reassess:
        review = workbench_owner._review

        def twice(b, gid, identity, role, folder, test):
            result = review(b, gid, identity, role, folder, test)
            if folder.name != "run-2":
                return result

            # A second request with identical smoke evidence and distinct input bytes.
            def write(path, data):
                save(path, data)
                if path.name == "review-input.json":
                    path.write_text(json.dumps(data))

            with monkeypatch.context() as patch:
                patch.setattr(workbench_owner, "save", write)
                return review(b, gid, identity, role, folder, test)

        monkeypatch.setattr(workbench_owner, "_review", twice)

    sha = bench.execute()
    owners = sorted(bench.root.glob("*-owner-run.json"))
    first, same, fixed = map(read, owners)
    prior = first["candidate"]
    assert prior == same["candidate"] != fixed["candidate"] == sha
    assert bench.whole_task["review"] == "signed"
    review_id = "review-3" if reassess else "review-2"
    assert fixed["attempts"][-1]["request"]["owner_review"] == review_id
    folder = bench.root / "whole-task/checks" / prior / "run-2"
    path = (folder / review_id if reassess else folder) / "review.json"
    assert read(path)["product_review"]["review_id"] == review_id
    duplicate = bench.root / "099-owner-run.json"
    save(duplicate, fixed)
    tests, count = tests_and_rework(tmp_path, {}, "W", True)
    assert count == 1
    assert {t["pass"] for t in tests} == {True, False}
    duplicate.unlink()
    if reassess:
        owners[-1].unlink()
        assert tests_and_rework(tmp_path, {"calls": bench.calls}, "W", True) == (
            tests,
            None,
        )
        assert tests_and_rework(tmp_path, {}, "W", True) == (tests, None)
        save(owners[-1], fixed)
    else:
        save(path, {**read(path), "owner_id": "another-owner"})
        assert tests_and_rework(tmp_path, {}, "W", True) == (tests, None)
    path.unlink()
    errors = []
    assert tests_and_rework(tmp_path, {}, "W", True, errors=errors) == (tests, None)
    assert errors


def test_product_evidence_required_for_a_registered_signature(bench):
    from cohort import read, save
    from whole_task_delivery import publish_whole_task

    bench.env["FIRST_VERDICT"] = "approved"
    sha = bench.execute()
    first = read(Path(bench.whole_task["receipt"]))
    path = bench.root / first["review_receipt"]["file"]
    original = read(path)
    params = {
        "candidate": sha,
        "owner_id": first["owner_id"],
        "verification": "passed",
        "owner_receipt": bench.root / first["owner_receipt"]["file"],
        "verification_receipt": bench.root / first["verification_receipt"]["file"],
        "review": "signed",
        "review_receipt": path,
    }
    assert publish_whole_task(bench.job, **params) == Path(bench.whole_task["receipt"])
    save(path, {**read(params["owner_receipt"]), "status": "signed"})
    with pytest.raises(ValueError):
        publish_whole_task(bench.job, **params)
    save(path, original)
    stdout = Path(original["product_stdout"])
    view = read(stdout)
    for change in (
        {"status": "unverified"},
        {"independently_reviewed": False},
        {"reviews": []},
        {"delivery_verified": False},
    ):
        save(stdout, {**view, **change})
        with pytest.raises(ValueError):
            publish_whole_task(bench.job, **params)
    save(stdout, view)
    roles = {**bench.job["whole_task_roles"], "reviewer": ["codex", "other", "high"]}
    with pytest.raises(ValueError):
        publish_whole_task({**bench.job, "whole_task_roles": roles}, **params)
    save(Path(original["product_review"]["receipt"]), {"result": None})
    with pytest.raises(ValueError):
        publish_whole_task(bench.job, **params)
