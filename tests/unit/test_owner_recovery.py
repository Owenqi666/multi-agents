"""Faults at the boundaries between Git publication, evidence and owner retries."""

import argparse
import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_owner_live_public_tests as live
import test_project_cli as projects
import test_project_owner as owners

from multi_agent.cli import (
    project_consult,
    project_owner,
    project_owner_work,
    workspaces,
)
from multi_agent.cli.main import main

project = projects.project
synthetic_codex_auth_and_fake_environment = (
    live.synthetic_codex_auth_and_fake_environment
)


@pytest.fixture
def ledger(project, tmp_path, capsys, monkeypatch):
    source = owners._register_smoke(project)
    repo, base, data, _, _ = source
    gid = projects._confirm(capsys, source)["goal_id"]
    cli = str(live._owner_transport(tmp_path))

    def run(action, *args, status=0):
        options = () if action == "show" else ("--codex-bin", cli, "--timeout", "60")
        return owners.sh(source, capsys, gid, action, *options, *args, status=status)

    def refuse(action="run", *extra):
        assert (
            main(
                [
                    "--data-dir",
                    str(data),
                    "project",
                    "owner",
                    action,
                    gid,
                    "--codex-bin",
                    cli,
                    *extra,
                ]
            )
            == 2
        )
        return capsys.readouterr().err

    def git(*args):
        return projects._git(repo, *args)

    session = SimpleNamespace(
        run=run,
        refuse=refuse,
        git=git,
        repo=repo,
        native_turn=project_owner._turn,
        base=base,
        root=data / "project-owners" / gid,
        turns=[],
        snapshots=[],
        help=False,
        question="Check the public type.",
        error=None,
        stopped=True,
        change=True,
    )

    def transport(role, args, cwd, folder, prompt, schema, workspace=None):
        inputs = json.loads(prompt.rsplit("\n", 1)[1])
        session.turns.append((folder.name, inputs))
        if workspace is None:
            session.snapshots.append(cwd)
        runtime = {"processes_stopped": session.stopped}
        if session.error:
            return None, session.error, runtime
        if workspace is not None:
            if session.change:
                (cwd / "feature.py").write_text(f"revision = {len(session.turns)}\n")
            return (
                {
                    "status": "needs_support" if session.help else "delivered",
                    "summary": "Private owner text.",
                    "support_requests": [session.question] if session.help else [],
                },
                None,
                runtime,
            )
        return (
            {"outcome": "approved", "summary": "Independent.", "findings": []},
            None,
            runtime,
        )

    monkeypatch.setattr(project_owner, "_turn", transport)
    return session


def interrupt_publication(monkeypatch, ledger, when, *command):
    original_git, original_write = workspaces._git, project_owner._write

    def git(repo, *args, **kwargs):
        publish = args[0] == "update-ref" and "candidates/" in args[2]
        if publish and when == "before_ref":
            raise KeyboardInterrupt
        result = original_git(repo, *args, **kwargs)
        if publish and when == "after_ref":
            raise KeyboardInterrupt
        return result

    def write(path, value):
        if path.name == "receipt.json" and when == "before_receipt":
            raise KeyboardInterrupt
        return original_write(path, value)

    with monkeypatch.context() as local:
        local.setattr(workspaces, "_git", git)
        local.setattr(project_owner, "_write", write)
        with pytest.raises(KeyboardInterrupt):
            ledger.run(*(command or ("run",)))


@pytest.mark.parametrize(
    "when, support",
    [
        ("before_ref", False),
        ("after_ref", False),
        ("before_receipt", False),
        ("after_ref", True),
    ],
)
def test_publication_resumes_the_reserved_attempt(ledger, monkeypatch, when, support):
    ledger.help = support
    interrupt_publication(monkeypatch, ledger, when)
    index = ledger.root / "state.json"
    original = index.read_bytes()
    ledger.run("show")
    assert index.read_bytes() == original
    assert not (ledger.root / "run-1" / "receipt.json").exists()
    recovered = ledger.run("run")
    assert len(ledger.turns) == len(recovered["attempts"]) == 1
    assert recovered["status"] == ("needs_support" if support else "candidate_ready")
    attempt = recovered["attempts"][0]
    saved = json.loads(Path(attempt["receipt"]).read_bytes())
    delivery = saved["delivery"]
    assert delivery["candidate"] == recovered["checkpoint_candidate"]
    assert recovered["candidate"] == (None if support else delivery["candidate"])
    assert ledger.git("rev-parse", delivery["candidate"] + "^") == ledger.base
    assert ledger.git("rev-parse", "HEAD") == ledger.base
    assert (
        ledger.git(
            "for-each-ref", "--format=%(refname)", "refs/multi-agent/candidates/"
        )
        == delivery["ref"]
    )
    assert ledger.git("worktree", "list", "--porcelain").count("worktree ") == 1
    assert ledger.run("show") == recovered
    assert ledger.run("run") == recovered
    assert len(ledger.turns) == 1


@pytest.mark.parametrize("conflict", ["ref", "request", "symbolic"])
def test_unproven_publication_is_neither_adopted_nor_replaced(
    ledger, monkeypatch, conflict
):
    interrupt_publication(monkeypatch, ledger, "after_ref")
    path = ledger.root / "state.json"
    index = json.loads(path.read_bytes())
    ref = ledger.git(
        "for-each-ref", "--format=%(refname)", "refs/multi-agent/candidates/"
    )
    if conflict == "ref":
        ledger.git("update-ref", ref, ledger.base)
    elif conflict == "symbolic":
        ledger.git("update-ref", "refs/heads/alias", ledger.git("rev-parse", ref))
        ledger.git("symbolic-ref", ref, "refs/heads/alias")
    else:
        index["attempts"][0]["request"]["feedback"] = "0" * 64
        path.write_text(json.dumps(index))
    state = path.read_bytes()
    assert ledger.refuse()
    assert state == path.read_bytes()
    assert len(ledger.turns) == 1
    assert (
        ledger.git(
            "for-each-ref", "--format=%(refname)", "refs/multi-agent/candidates/"
        )
        == ref
    )


def test_cleanup_failure_preserves_an_already_published_result(
    ledger, monkeypatch, capsys
):
    def defer(*args):
        raise ValueError("Temporary cleanup failure")

    with monkeypatch.context() as local:
        local.setattr(project_owner, "remove_workspace", defer)
        assert ledger.refuse()
    capsys.readouterr()
    workspace = ledger.root / "run-1" / "workspace"
    assert workspace.is_dir()
    result = ledger.run("run")
    assert result["status"] == "candidate_ready" and len(ledger.turns) == 1
    assert not workspace.exists()
    assert ledger.git("worktree", "list", "--porcelain").count("worktree ") == 1


@pytest.mark.parametrize("action", ["run", "work"])
def test_unconfirmed_stop_pins_the_workspace_and_prevents_reentry(ledger, action):
    ledger.stopped = False
    ledger.error = {"detail": "Still active", "raw_type": "adapter.cleanup_incomplete"}
    result = ledger.run(action, status=1)
    workspace = ledger.root / "run-1" / "workspace"
    assert workspace.is_dir() and result["candidate"] is None
    assert result["failure_category"] == "cleanup_incomplete"
    assert ledger.run("show")["workflow_outcome"] == "open"
    assert not ledger.git("for-each-ref", "refs/multi-agent/candidates/")
    ledger.error = None
    ledger.stopped = True
    for command in ("run", "work"):
        assert "stop" in ledger.refuse(command).lower()
    assert workspace.exists() and len(ledger.turns) == 1


@pytest.mark.parametrize("action", ["run", "work"])
@pytest.mark.parametrize("category, exit_code", [("cancelled", 130), ("timeout", 1)])
def test_confirmed_stop_retains_the_actual_failure_and_allows_retry(
    ledger, action, category, exit_code
):
    ledger.error = {"detail": "Transport ended", "failure_category": category}
    stopped = ledger.run(action, status=exit_code)
    assert stopped["status"] == "failed" and stopped["failure_category"] == category
    assert stopped["attempts"][0]["failure_category"] == category
    assert not (ledger.root / "run-1" / "workspace").exists()
    ledger.error = None
    success = ledger.run("run")
    assert success["status"] == "candidate_ready"
    assert not success.get("failure_category") and len(ledger.turns) == 2


def test_same_commit_review_reuses_only_the_same_public_verification(
    ledger, monkeypatch
):
    sha = ledger.run("run")["candidate"]
    original = ledger.run("review")
    assert original["status"] == "approved" and not original.get("public_verification")
    assert ledger.run("review") == original
    write = project_owner_work._write

    def stop(path, value):
        result = write(path, value)
        if path.parent.name == "checks":
            raise KeyboardInterrupt
        return result

    for n in (2, 3):
        with monkeypatch.context() as local:
            local.setattr(project_owner_work, "_write", stop)
            with pytest.raises(KeyboardInterrupt):
                ledger.run("work")
        pending = ledger.run("show")
        assert (
            not pending["independently_reviewed"]
            and pending["workflow_outcome"] == "open"
        )
        latest = ledger.run("review", "--candidate", sha)
        assert len(latest["reviews"]) == n
        assert latest["reviews"][0] == original["review"]
        assert latest["review"]["review_id"] == f"review-{n}"
        assert (
            latest["public_verification"] == ledger.turns[-1][1]["public_verification"]
        )
        assert ledger.run("review") == latest
    assert len(ledger.turns) == 4


def test_approval_needs_intact_host_receipts_and_current_private_ref(ledger):
    done = ledger.run("work")
    assert done["workflow_outcome"] == "checks_and_review_passed"
    sha = done["candidate"]
    command = Path(done["public_verification"]["commands"][0]["manifest"])
    delivery = Path(done["attempts"][0]["receipt"])
    ref = json.loads(delivery.read_bytes())["delivery"]["ref"]
    clean = ledger.run("show")
    for path in (
        command,
        command.parent / "stdout.bin",
        command.parent / "stderr.bin",
        command.parents[2] / "context",
        ledger.root / "checks" / (sha + ".json"),
        Path(done["review"]["receipt"]),
        delivery,
    ):
        hidden = path.with_suffix(".away")
        path.rename(hidden)
        try:
            stale = ledger.run("show")
            assert not stale["independently_reviewed"], path
            assert stale["workflow_outcome"] == "open"
            assert stale["reviews"] == done["reviews"]
        finally:
            hidden.rename(path)
    ledger.git("update-ref", "--no-deref", ref, ledger.base, sha)
    try:
        stale = ledger.run("show")
        assert stale["status"] != "approved" and stale["workflow_outcome"] == "open"
    finally:
        ledger.git("update-ref", "--no-deref", ref, sha, ledger.base)
    assert ledger.run("show") == clean


@pytest.mark.parametrize("mutation", ["new_check", "new_owner", "lost_log"])
def test_work_cannot_claim_an_interleaved_result(
    ledger, monkeypatch, tmp_path, mutation
):
    invoke = project_owner_work.dispatch_owner
    published = []

    def interleave(args, store, database):
        result = invoke(args, store, database)
        if args.owner_action == "review" and not published:
            published.append(result)
            if mutation == "lost_log":
                record = Path(result["public_verification"]["commands"][0]["manifest"])
                record.with_name("stdout.bin").unlink()
                return result
            if mutation == "new_owner":
                feedback = tmp_path / "feedback"
                feedback.write_text("Confirm another revision.")
            else:
                feedback = None
            other = argparse.Namespace(
                **(vars(args) | {"owner_action": "work", "feedback": feedback})
            )
            published.append(invoke(other, store, database))
        return result

    monkeypatch.setattr(project_owner_work, "dispatch_owner", interleave)
    answer = ledger.run("work")
    assert answer["workflow_outcome"] == "open" and answer["workflow_note"]
    assert answer["candidate"] == published[0]["candidate"]
    assert answer["review"]["review_id"] == published[0]["review"]["review_id"]
    if mutation != "lost_log":
        assert published[1]["workflow_outcome"] == "checks_and_review_passed"
        assert answer["public_verification"] == published[0]["public_verification"]
        assert (
            published[1]["public_verification"] != published[0]["public_verification"]
        )
        assert ledger.run("show")["review"] == published[1]["review"]


@pytest.mark.parametrize("changed_role", [False, True])
def test_resume_only_the_completed_advice_for_the_same_request(
    ledger, monkeypatch, changed_role
):
    ledger.help = True
    requests = []

    async def answer(request, **kwargs):
        requests.append(request)
        return {"draft_goal": f"Use {request.effort}."}, None, {}

    consult = project_owner_work.consult
    monkeypatch.setattr(project_consult, "run_project_advisor", answer)

    def interrupt_after_advice(args, data):
        assert consult(args, data)["status"] == "succeeded"
        raise KeyboardInterrupt

    advisor = ("--advisor", "codex", "gpt-6.3-astra")
    with monkeypatch.context() as local:
        local.setattr(project_owner_work, "consult", interrupt_after_advice)
        with pytest.raises(KeyboardInterrupt):
            ledger.run("work", *advisor, "ultra")
    ledger.help = False
    effort = "high" if changed_role else "ultra"
    resumed = ledger.run("work", *advisor, effort)
    assert len(requests) == (2 if changed_role else 1)
    assert resumed["workflow_outcome"] == "checks_and_review_passed"
    assert len(ledger.turns) == 3
    feedback = json.loads(ledger.turns[1][1]["public_feedback"]["text"])
    assert feedback["candidate"] == resumed["attempts"][0]["checkpoint_candidate"]
    assert feedback["answer"] == {"draft_goal": f"Use {effort}."}
    assert "Check the public type." not in json.dumps(ledger.turns[2][1])


def test_new_delivery_with_identical_contents_needs_its_own_review(ledger, tmp_path):
    first = ledger.run("work")
    assert first["workflow_outcome"] == "checks_and_review_passed"
    feedback = tmp_path / "same"
    feedback.write_text("Confirm this revision explicitly.")
    ledger.change = False
    repeated = ledger.run("run", "--feedback", str(feedback))
    assert (
        repeated["candidate"] == first["candidate"] and len(repeated["attempts"]) == 2
    )
    assert (
        repeated["status"] == "candidate_ready"
        and not repeated["independently_reviewed"]
    )
    assert repeated["reviews"] == first["reviews"]
    assert (repeated.get("public_verification") or {}).get("status") != "passed"
    renewed = ledger.run("work")
    assert renewed["workflow_outcome"] == "checks_and_review_passed"
    assert renewed["reviews"][-1]["review_id"] != first["review"]["review_id"]


def test_a_success_flag_cannot_replace_execution_evidence(ledger, monkeypatch):
    monkeypatch.setattr(
        project_owner_work,
        "_public_check",
        lambda args, view, *_: {"candidate": view["candidate"], "status": "passed"},
    )
    result = ledger.run("work")
    assert result["workflow_outcome"] == "open"
    assert (result.get("public_verification") or {}).get("status") != "passed"
    assert ledger.run("show")["workflow_outcome"] == "open"


def test_selected_reruns_and_registered_receipts_both_remain_required(
    ledger, monkeypatch
):
    from multi_agent.cli.owner_selected_tests import selected_runtime

    original = project_owner._turn

    def turn(role, args, cwd, folder, prompt, schema, workspace=None):
        if workspace:
            archive = folder / "public-tests"
            archive.mkdir()
            (cwd / "feature.py").write_text("def value(): return 7\n")
            selected = {
                "kind": "selected_public_tests",
                "selection": {
                    "python": "from feature import value\ndef exercise():\n    value()",
                    "observations": [
                        {
                            "id": "value",
                            "file": "feature.py",
                            "action": "exercise",
                            "function": "value",
                            "path": [],
                            "select": "last",
                            "expected_json": "7",
                        }
                    ],
                },
                "runtime": selected_runtime([[sys.executable]], []),
                "candidate": ledger.base,
                "request_id": "public",
                "status": "unverified",
                "test_sources": {},
            }
            (archive / "001.json").write_text(json.dumps(selected))
            ledger.change = False
        return original(role, args, cwd, folder, prompt, schema, workspace)

    monkeypatch.setattr(project_owner, "_turn", turn)
    result = ledger.run("work")
    assert result["workflow_outcome"] == "checks_and_review_passed"
    assert result["review"]["selected_public_tests"]["status"] == "passed"
    for path in (
        ledger.root / "review-1" / "selected-public-tests.json",
        ledger.root / "run-1" / "public-tests" / "001.json",
    ):
        saved = path.read_bytes()
        path.write_bytes(saved + b" ")
        try:
            pending = ledger.run("show")
            assert not pending["independently_reviewed"]
            assert pending["workflow_outcome"] == "open"
        finally:
            path.write_bytes(saved)
    assert ledger.run("show")["workflow_outcome"] == "checks_and_review_passed"


def test_explicit_unconfirmed_stop_overrides_a_claimed_success(ledger):
    ledger.stopped = False
    unconfirmed = ledger.run("run", status=1)
    assert unconfirmed["failure_category"] == "cleanup_incomplete"
    assert unconfirmed["candidate"] is None
    assert (ledger.root / "run-1" / "workspace" / "feature.py").exists()
    assert not ledger.git("for-each-ref", "refs/multi-agent/candidates/")


def test_confirmed_review_cancellation_is_not_a_generic_refusal(ledger):
    first = ledger.run("run")
    ledger.error = {"failure_category": "cancelled", "detail": "Review cancelled"}
    stopped = ledger.run("work", status=130)
    assert (
        stopped["failure_category"] == "cancelled"
        and stopped["workflow_outcome"] == "open"
    )
    assert stopped["reviews"][-1]["failure_category"] == "cancelled"
    assert stopped["candidate"] == first["candidate"]
    assert not ledger.snapshots[0].exists()
    ledger.error = None
    assert ledger.run("work")["workflow_outcome"] == "checks_and_review_passed"


def test_recovery_never_deletes_a_replaced_workspace(ledger, monkeypatch):
    original = project_owner.remove_workspace

    def changed(lease, workspace):
        root = Path(workspace.root)
        root.rename(root.with_name("original"))
        root.mkdir()
        (root / "untouched").write_text("not owned")
        original(lease, workspace)

    with monkeypatch.context() as local:
        local.setattr(project_owner, "remove_workspace", changed)
        assert ledger.refuse()
    assert ledger.refuse()
    workspace = ledger.root / "run-1" / "workspace"
    assert (workspace / "untouched").read_text() == "not owned"
    assert len(ledger.turns) == 1
    workspace.joinpath("untouched").unlink()
    workspace.rmdir()
    workspace.with_name("original").rename(workspace)
    assert ledger.run("run")["status"] == "candidate_ready"
    assert len(ledger.turns) == 1


def test_current_evidence_never_reads_an_aliased_receipt(ledger, tmp_path):
    success = ledger.run("work")
    receipt = Path(success["review"]["receipt"])
    moved = tmp_path / "outside.json"
    receipt.rename(moved)
    receipt.symlink_to(moved)
    stale = ledger.run("show")
    assert not stale["independently_reviewed"] and stale["workflow_outcome"] == "open"
    receipt.unlink()
    moved.rename(receipt)
    assert ledger.run("show")["workflow_outcome"] == "checks_and_review_passed"


def test_nonmatching_test_measurement_cannot_replace_a_new_delivery(
    ledger, monkeypatch, tmp_path
):
    check = project_owner_work._public_check
    newer = []

    def interleave(args, view, repo, database, seconds):
        old = check(args, view, repo, database, seconds)
        feedback = tmp_path / "change"
        feedback.write_text("Update the public implementation.")
        # Another controller wins the lease between the measurement and its publication.
        from multi_agent.store.project_store import ProjectStore

        with ProjectStore(database) as store:
            options = argparse.Namespace(
                **(
                    vars(args)
                    | {
                        "owner_action": "run",
                        "candidate": view["candidate"],
                        "review": None,
                        "feedback": feedback,
                    }
                )
            )
            newer.append(project_owner.dispatch_owner(options, store, database))
        return old

    monkeypatch.setattr(project_owner_work, "_public_check", interleave)
    answer = ledger.run("work")
    assert answer["workflow_outcome"] == "open"
    assert answer["candidate"] != newer[0]["candidate"]
    assert not list((ledger.root / "checks").glob("*.json"))
    assert len(ledger.turns) == 2
    assert ledger.run("show")["candidate"] == newer[0]["candidate"]


def test_explicit_work_retry_continues_the_matching_publication(
    ledger, monkeypatch, tmp_path
):
    feedback = tmp_path / "operator"
    feedback.write_text(
        json.dumps({"candidate": ledger.base, "request": "Implement it."})
    )
    command = ("work", "--candidate", ledger.base, "--feedback", str(feedback))
    interrupt_publication(monkeypatch, ledger, "after_ref", *command)
    after = ledger.git(
        "for-each-ref", "--format=%(objectname)", "refs/multi-agent/candidates/"
    )
    done = ledger.run(*command)
    assert after == done["candidate"]
    assert done["workflow_outcome"] == "checks_and_review_passed"
    assert [turn[0] for turn in ledger.turns] == ["run-1", "review-1"]
    # The same expected checkpoint is now obsolete outside the recovery window.
    assert "changed" in ledger.refuse(*command)


def test_unknown_shutdown_after_transport_loss_retains_files(ledger, monkeypatch):
    def lose_transport(role, args, cwd, folder, prompt, schema, workspace):
        (folder / "logs").mkdir()
        (cwd / "pending").write_text("owned edits")
        raise RuntimeError("transport disappeared after starting")

    with monkeypatch.context() as local:
        local.setattr(project_owner, "_turn", lose_transport)
        failed = ledger.run("run", status=1)
    assert (
        ledger.root / "run-1" / "workspace" / "pending"
    ).read_text() == "owned edits"
    assert failed["failure_category"] == "cleanup_incomplete"
    assert "stop" in ledger.refuse("work").lower()


def test_reentry_cannot_use_a_moved_help_checkpoint(ledger):
    ledger.help = True
    initial = ledger.run("run", "--candidate", ledger.base)
    assert initial["status"] == "needs_support"
    sha = initial["checkpoint_candidate"]
    ref = json.loads(Path(initial["attempts"][0]["receipt"]).read_bytes())["delivery"][
        "ref"
    ]
    ledger.git("update-ref", ref, ledger.base, sha)
    try:
        assert ledger.refuse("run", "--candidate", sha)
        assert len(ledger.turns) == 1
    finally:
        ledger.git("update-ref", ref, sha, ledger.base)
    assert ledger.run("run", "--candidate", ledger.base) == initial
    ledger.help = False
    assert ledger.run("run", "--candidate", sha)["status"] == "candidate_ready"


def test_confirmed_suite_cancellation_keeps_the_publication_without_a_review(
    ledger, monkeypatch
):
    import asyncio

    async def interrupt(execute):
        stop = asyncio.Event()
        stop.set()
        return await execute(stop), True

    monkeypatch.setattr(project_owner_work, "_interruptible", interrupt)
    try:
        cancelled = ledger.run("work", status=130)
    except KeyboardInterrupt:
        pytest.fail("the host accepted cancellation but dropped the owner result")
    assert cancelled["failure_category"] == "cancelled"
    assert cancelled["candidate"] and cancelled["reviews"] == []
    assert cancelled["workflow_outcome"] == "open"
    assert ledger.run("show")["public_verification"]["status"] == "unverified"


@pytest.mark.parametrize("missing", ["review", "independent", "candidate"])
def test_a_missing_current_review_cannot_leave_an_approval(ledger, missing):
    reviewed = ledger.run("work")
    state = ledger.root / "state.json"
    original = state.read_bytes()
    replacement = json.loads(original)
    if missing == "review":
        replacement["review"] = None
    elif missing == "candidate":
        replacement.update(candidate=None, checkpoint_candidate=None)
    else:
        replacement.update(independently_reviewed=False)
    state.write_text(json.dumps(replacement))
    try:
        current = ledger.run("show")
        assert current["status"] != "approved" and not current["independently_reviewed"]
        assert current["reviews"] == reviewed["reviews"]
    finally:
        state.write_bytes(original)
    assert ledger.run("show")["workflow_outcome"] == "checks_and_review_passed"


def test_legacy_orphan_cannot_be_claimed_from_the_tree_alone(ledger, monkeypatch):
    interrupt_publication(monkeypatch, ledger, "before_receipt")
    path = ledger.root / "state.json"
    record = json.loads(path.read_bytes())
    for key in ("workspace_sha256", "workspace_token", "publication_sha256"):
        record["attempts"][0].pop(key, None)
    path.write_text(json.dumps(record))
    for name in ("workspace.json", "publication.json"):
        (ledger.root / "run-1" / name).unlink(missing_ok=True)
    before = ledger.git("for-each-ref", "refs/multi-agent/candidates/")
    assert before and ledger.refuse()
    assert before == ledger.git("for-each-ref", "refs/multi-agent/candidates/")
    assert len(ledger.turns) == 1


def test_the_same_help_checkpoint_with_a_new_question_gets_new_advice(
    ledger, monkeypatch
):
    ledger.help = True
    heard = []

    async def answer(request, **kwargs):
        packet = json.loads((kwargs["cwd"] / "consultation-input.json").read_text())
        heard.append(packet["original_goal"])
        return {"draft_goal": heard[-1]}, None, {}

    consult = project_owner_work.consult
    monkeypatch.setattr(project_consult, "run_project_advisor", answer)

    def interrupt(args, data):
        assert consult(args, data)["status"] == "succeeded"
        raise KeyboardInterrupt

    command = ("work", "--advisor", "codex", "gpt-6.3-astra", "ultra")
    with monkeypatch.context() as local:
        local.setattr(project_owner_work, "consult", interrupt)
        with pytest.raises(KeyboardInterrupt):
            ledger.run(*command)
    before = ledger.run("show")
    ledger.question = "What is the return value?"
    ledger.change = False
    second = ledger.run("run", "--candidate", before["checkpoint_candidate"])
    assert second["checkpoint_candidate"] == before["checkpoint_candidate"]
    ledger.help = False
    ledger.change = True
    assert ledger.run(*command)["workflow_outcome"] == "checks_and_review_passed"
    assert len(heard) == 2 and heard[0] != heard[1]
    assert ledger.question in heard[-1]


def test_show_locks_the_index_and_its_current_evidence_together(ledger, monkeypatch):
    before = ledger.run("work")
    state = ledger.root / "state.json"
    original = Path.read_bytes
    observations = []

    def read(path):
        contents = original(path)
        if path == state:
            try:
                with workspaces.existing_executor_lease(
                    ledger.repo / ".git", source=ledger.repo
                ):
                    observations.append("writer could advance the candidate")
            except BlockingIOError:
                observations.append("locked")
        return contents

    with monkeypatch.context() as local:
        local.setattr(Path, "read_bytes", read)
        shown = ledger.run("show")
    assert observations == ["locked"]
    assert shown["review"] == before["review"]
    assert shown["workflow_outcome"] == "checks_and_review_passed"
    with workspaces.existing_executor_lease(ledger.repo / ".git", source=ledger.repo):
        busy = ledger.run("show")
        assert not busy["independently_reviewed"] and busy["workflow_outcome"] == "open"
    assert ledger.run("show") == shown


def test_a_lost_runtime_without_its_first_log_is_not_proof_of_stop(ledger, monkeypatch):
    async def lose_reply(*args, cwd, **kwargs):
        (cwd / "pending").write_text("unconfirmed")
        raise RuntimeError("transport disappeared before the first recorded event")

    with monkeypatch.context() as local:
        local.setattr(project_owner, "_turn", ledger.native_turn)
        local.setattr(project_owner.project_planner, "_run_project_turn", lose_reply)
        failed = ledger.run("run", status=1)
    checkout = ledger.root / "run-1" / "workspace"
    assert (checkout / "pending").read_text() == "unconfirmed"
    assert failed["failure_category"] == "cleanup_incomplete"
    assert "stop" in ledger.refuse("work").lower()


def test_controlled_non_delivery_keeps_the_actual_owner_diagnosis(ledger, monkeypatch):
    def decline(*args):
        return (
            {
                "status": "no_delivery",
                "summary": "No implementation.",
                "support_requests": [],
            },
            None,
            {"processes_stopped": True},
        )

    monkeypatch.setattr(project_owner, "_turn", decline)
    view = ledger.run("work")
    assert view["workflow_outcome"] == "open" and not view["candidate"]
    assert view["status"] == "no_delivery" and not view.get("failure_category")
    assert view["workflow_note"] == "No implementation."
    assert not (ledger.root / "run-1" / "workspace").exists()


def test_failed_support_cannot_supply_an_answer_on_retry(ledger, monkeypatch):
    ledger.help = True
    requests = []

    async def answer(request, **kwargs):
        packet = json.loads((kwargs["cwd"] / "consultation-input.json").read_text())
        requests.append(packet["consultation_id"])
        if len(requests) == 1:
            return (
                None,
                {"detail": "Wait expired", "failure_category": "timeout"},
                {"processes_stopped": True},
            )
        return {"draft_goal": "Use the public return type."}, None, {}

    monkeypatch.setattr(project_consult, "run_project_advisor", answer)
    command = ("work", "--advisor", "codex", "gpt-6.3-astra", "ultra")
    unavailable = ledger.run(*command, status=1)
    assert unavailable["workflow_outcome"] == "open"
    assert unavailable["failure_category"] == "timeout" and len(ledger.turns) == 1
    ledger.help = False
    result = ledger.run(*command)
    assert result["workflow_outcome"] == "checks_and_review_passed"
    assert len(requests) == 2 and requests[0] != requests[1]
    feedback = json.loads(ledger.turns[1][1]["public_feedback"]["text"])
    assert feedback["consultation_id"] == requests[1]
    assert feedback["answer"] == {"draft_goal": "Use the public return type."}


@pytest.mark.parametrize("previously_cancelled", [False, True])
def test_late_interrupt_keeps_the_measurement_without_borrowing_a_review(
    ledger, monkeypatch, previously_cancelled
):
    import asyncio

    ledger.run("run")
    if previously_cancelled:
        ledger.error = {
            "detail": "Previous cancellation",
            "failure_category": "cancelled",
        }
    initial = ledger.run("review", status=130 if previously_cancelled else 0)
    ledger.error = None

    async def interrupt_after_completion(execute):
        return await execute(asyncio.Event()), True

    monkeypatch.setattr(
        project_owner_work, "_interruptible", interrupt_after_completion
    )
    try:
        answer = ledger.run("work")
    except KeyboardInterrupt:
        pytest.fail("late cancellation discarded a completed measurement")
    assert answer["workflow_outcome"] == "open" and not answer.get("failure_category")
    assert answer["status"] == "candidate_ready"
    assert answer["public_verification"]["status"] == "passed"
    assert answer["public_verification"]["review_deferred"] is True
    assert answer["review"] is None and not answer["independently_reviewed"]
    assert len(ledger.turns) == 2
    assert ledger.run("show")["review"] == initial["review"]


def test_a_failed_work_request_cannot_report_an_earlier_check_and_approval(
    ledger, tmp_path
):
    first = ledger.run("work")
    feedback = tmp_path / "feedback"
    feedback.write_text("Deliver a different revision.")
    ledger.error = {"detail": "Time expired", "failure_category": "timeout"}
    answer = ledger.run("work", "--feedback", str(feedback), status=1)
    assert answer["status"] == "failed" and answer["workflow_outcome"] == "open"
    assert not answer.get("public_verification") and answer["review"] is None
    assert not answer["independently_reviewed"]
    assert answer["reviews"] == first["reviews"] and answer["public_evidence"] is None
    historical = ledger.run("show")
    assert historical["review"] == first["review"]
    assert historical["public_verification"] == first["public_verification"]


@pytest.mark.parametrize("fault", ["moved_ref", "wrong_transition"])
def test_a_terminal_receipt_cannot_advance_a_conflicting_index(
    ledger, monkeypatch, fault
):
    write = project_owner._write

    def interrupt(path, value):
        if path.name == "state.json" and value["status"] == "candidate_ready":
            raise KeyboardInterrupt
        return write(path, value)

    with monkeypatch.context() as local:
        local.setattr(project_owner, "_write", interrupt)
        with pytest.raises(KeyboardInterrupt):
            ledger.run("run")
    state = ledger.root / "state.json"
    pending = state.read_bytes()
    path = ledger.root / "run-1" / "receipt.json"
    original = path.read_bytes()
    receipt = json.loads(original)
    ref, sha = receipt["delivery"]["ref"], receipt["delivery"]["candidate"]
    if fault == "moved_ref":
        ledger.git("update-ref", ref, ledger.base, sha)
    else:
        receipt["transition"]["view"]["candidate"] = None
        path.write_text(json.dumps(receipt))
    try:
        assert ledger.refuse()
        assert state.read_bytes() == pending and len(ledger.turns) == 1
    finally:
        if fault == "moved_ref":
            ledger.git("update-ref", ref, sha, ledger.base)
        else:
            path.write_bytes(original)
    resumed = ledger.run("run")
    assert resumed["candidate"] == sha and resumed["status"] == "candidate_ready"
    assert state.read_bytes() != pending and len(ledger.turns) == 1


@pytest.mark.parametrize("action", ["review", "work"])
def test_an_unconfirmed_reviewer_retains_its_snapshot_and_prevents_reentry(
    ledger, action
):
    first = ledger.run("run")
    ledger.stopped = False
    ledger.error = {"detail": "Reader still active", "failure_category": "cancelled"}
    try:
        failed = ledger.run(action, status=1)
        snapshot = ledger.snapshots[0]
        assert (snapshot / "review-input.json").is_file()
        assert failed["candidate"] == first["candidate"] and failed["review"] is None
        assert failed["failure_category"] == "cleanup_incomplete"
        receipt = json.loads(Path(failed["reviews"][-1]["receipt"]).read_bytes())
        assert receipt["retained_workspace"] == str(snapshot)
        ledger.stopped = True
        ledger.error = None
        for command in ("review", "run", "work"):
            assert "stop" in ledger.refuse(command).lower()
        assert snapshot.exists() and len(ledger.turns) == 2
    finally:
        for snapshot in ledger.snapshots:
            if snapshot.exists():
                assert snapshot.name.startswith("project-owner-review-")
                for path in (snapshot, *snapshot.rglob("*")):
                    if path.is_dir() and not path.is_symlink():
                        path.chmod(0o700)
                shutil.rmtree(snapshot)


@pytest.mark.parametrize("when", ["work", "before_index", "preview"])
def test_an_unconfirmed_suite_cannot_start_a_reviewer_or_another_turn(
    ledger, monkeypatch, when
):
    import asyncio

    from multi_agent.cli import owner_selected_tests
    from multi_agent.core.integration_testing import IntegrationTestResult

    runs = []

    async def interrupted(**kwargs):
        runs.append(kwargs["attempt"])
        return IntegrationTestResult(
            status="cancelled",
            process_stopped=None if when == "preview" else False,
            commands=(),
            reason="The public runner is still active",
            preparation_path=None,
            preparation_sha256=None,
        )

    check = project_owner_work._public_check

    def interrupt_after_check(*args):
        check(*args)
        raise KeyboardInterrupt

    turn = project_owner._turn

    def preview(role, args, cwd, folder, prompt, schema, workspace):
        result = turn(role, args, cwd, folder, prompt, schema, workspace)
        for request in ("first", "second"):
            report = asyncio.run(args._public_test_bridge.measure(request, 20))
            assert report["status"] == "unverified"
        selected = asyncio.run(args._public_test_bridge.selected_measure({}, 20))
        assert selected["kind"] == "rejected_public_selection"
        assert "stop" in selected["output"].lower()
        return result

    def forbidden_selection(**kwargs):
        pytest.fail("a selected test started before the public runner stopped")

    with monkeypatch.context() as local:
        local.setattr(project_owner_work, "execute_integration_tests", interrupted)
        if when == "before_index":
            local.setattr(project_owner_work, "_public_check", interrupt_after_check)
            with pytest.raises(KeyboardInterrupt):
                ledger.run("work")
            blocked = ledger.run("show")
        elif when == "preview":
            local.setattr(
                owner_selected_tests, "run_selected_tests", forbidden_selection
            )
            local.setattr(project_owner, "_turn", preview)
            blocked = ledger.run("run", status=1)
            assert (ledger.root / "run-1" / "workspace").is_dir() and not blocked[
                "candidate"
            ]
        else:
            blocked = ledger.run("work", status=1)
            assert blocked["public_verification"]["process_stopped"] is False
    assert blocked["failure_category"] == "cleanup_incomplete"
    assert blocked["workflow_outcome"] == "open" and not blocked["reviews"]
    assert ledger.run("show")["workflow_outcome"] == "open"
    for command in ("review", "run", "work"):
        assert "stop" in ledger.refuse(command).lower()
    assert len(ledger.turns) == 1 and runs == [1]


@pytest.mark.parametrize("category, code", [("cancelled", 130), ("timeout", 1)])
@pytest.mark.parametrize("failed, replay", [("run", "review"), ("review", "run")])
def test_reusing_a_receipt_does_not_inherit_the_other_actions_failure(
    ledger, tmp_path, failed, replay, category, code
):
    initial = ledger.run("run")
    extra = []
    if failed == "run":
        initial = ledger.run("review")
        feedback = tmp_path / "feedback"
        feedback.write_text("Try one more implementation.")
        extra = ["--feedback", str(feedback)]
    ledger.error = {"detail": "Previous interruption", "failure_category": category}
    interrupted = ledger.run(failed, *extra, status=code)
    ledger.error = None
    count = len(ledger.turns)
    answer = ledger.run(replay)
    assert answer["candidate"] == initial["candidate"]
    assert (
        answer["review"] == initial["review"] and answer["status"] == initial["status"]
    )
    assert not answer.get("failure_category") and answer["workflow_note"]
    assert answer["workflow_outcome"] == "open" and len(ledger.turns) == count
    assert ledger.run("show") == interrupted
