"""One problem-wide product owner, with requested specialist work and independent review."""

import hashlib
import json
import re
import tempfile
import time
from pathlib import Path

from cohort import git, save
from direct import public_test, public_test_config
from isolation import protected
from whole_task_delivery import publish_whole_task
from workbench import FABLE, SOL, TERRA, require
from workbench_probe_author import export_source


def _check_candidate(bench, candidate, parent):
    require(
        isinstance(candidate, str)
        and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", candidate)
        and git(bench.repo, "rev-parse", "--verify", candidate + "^{commit}")
        .decode()
        .strip()
        == candidate,
        "whole-task owner did not produce an exact candidate commit",
    )
    bench.verify_ancestor(parent, candidate)
    paths = (
        git(
            bench.repo,
            "diff",
            "--no-renames",
            "--name-only",
            "-z",
            bench.job["baseline"],
            candidate,
        )
        .decode()
        .split("\0")[:-1]
    )
    frozen = protected(bench.job)
    require(
        paths
        and not any(
            path == p or path.startswith(p + "/") for path in paths for p in frozen
        ),
        "whole-task candidate is empty or changes a protected file",
    )


def _measure(bench, identity, folder):
    started = time.time()
    try:
        with tempfile.TemporaryDirectory(dir=bench.root / "tmp") as temporary:
            source = Path(temporary) / "candidate"
            export_source(bench.repo, identity["candidate"], source)
            result = public_test(bench.job, source, bench.remaining())
    except (OSError, TimeoutError) as exc:
        result = {"exit_code": None, "output": str(exc)}
    code = result["exit_code"]
    if code == 0:
        status = "passed"
    elif code == 1 and re.search(
        r"(?m)^FAILED[ \t]+[^\s(]+::\S+|^(?:=+ )?[1-9]\d* failed\b|^FAIL: \S|^FAILED \(failures=[1-9]",
        result["output"],
    ):
        # A nonzero runner result alone does not establish a failed test assertion.
        status = "failed"
    else:
        status = "unverified"
    path = folder / "public.json"
    save(
        path,
        {
            **identity,
            "status": status,
            "command": bench.job["visible_command"],
            "started_epoch": started,
            "finished_epoch": time.time(),
            "result": result,
        },
    )
    return path


def _support(bench, goal, candidate, questions, index, role):
    from multi_agent.core.whole_task_flow import specialist_failure

    folder = bench.root / "whole-task" / "support" / str(index)
    folder.mkdir(parents=True)
    prompt = folder / "request.txt"
    prompt.write_text(
        bench.job["problem_statement"]
        + "\n\nThe whole-task implementer requested independent "
        "help on this candidate. Read the relevant public implementation and address these "
        "questions with specific findings or checks:\n"
        + json.dumps(questions, ensure_ascii=False)
    )
    advice = bench.cli(
        "owner-support",
        "project",
        "consult",
        "--repo",
        bench.repo,
        "--baseline",
        candidate,
        "--original-goal",
        prompt,
        "--project-id",
        goal["project_id"],
        "--advisor",
        *role,
        *bench.bins,
        *bench.limits(),
        recoverable=lambda response: (
            response.get("kind") == "goal_consultation"
            and response.get("status") == "failed"
        ),
    )
    response = specialist_failure(advice, candidate, questions, goal["project_id"])
    if response is None:
        require(
            advice["status"] == "succeeded", "requested specialist did not complete"
        )
        response = {
            "candidate": candidate,
            "questions": questions,
            "consultation_id": advice["consultation_id"],
            "specialist": advice["draft"],
        }
    path = folder / "response.json"
    save(path, response)
    return path


def _publish(
    bench,
    owner_receipt,
    identity,
    *,
    pending,
    verification="pending",
    review="pending",
    test=None,
    assessment=None,
):
    bench.remaining()
    receipt = publish_whole_task(
        bench.job,
        candidate=identity["candidate"],
        owner_id=identity["owner_id"],
        owner_receipt=owner_receipt,
        verification=verification,
        review=review,
        pending=pending,
        verification_receipt=test,
        review_receipt=assessment,
    )
    bench.whole_task = {
        **identity,
        "verification": verification,
        "review": review,
        "pending": pending,
        "receipt": str(receipt),
    }


def _review(bench, gid, identity, role, folder, test, support):
    from multi_agent.core.whole_task_flow import (
        reviewer_correction_pending,
        selected_verification_passed,
    )

    feedback = folder / "review-input.json"
    review_input = {**identity, "public_test": test, "specialist": support}
    if feedback.exists() and json.loads(feedback.read_bytes()) != review_input:
        fingerprint = hashlib.sha256(
            json.dumps(review_input, sort_keys=True).encode()
        ).hexdigest()
        feedback = folder / f"review-input-{fingerprint}.json"
    save(feedback, review_input)
    view = bench.cli(
        "owner-review",
        "project",
        "owner",
        "review",
        gid,
        "--candidate",
        identity["candidate"],
        "--seat",
        *role,
        "--feedback",
        feedback,
        *bench.bins,
        *bench.limits(),
        recoverable=lambda response: isinstance(response.get("review"), dict),
    )
    review = view.get("review") or {}
    expected_seat = dict(zip(("provider", "model", "effort"), role, strict=True))
    require(
        view.get("owner_id") == identity["owner_id"]
        and view.get("independently_reviewed") is True
        and review.get("candidate") == identity["candidate"]
        and review.get("seat") == expected_seat
        and review.get("outcome") in {"approved", "needs_work", "unverified"}
        and view.get("status") == review["outcome"],
        "no independent whole-task review of this candidate",
    )
    outcome = review["outcome"]
    status = (
        "signed"
        if outcome == "approved"
        and test["status"] == "passed"
        and selected_verification_passed(review)
        else ("rejected" if outcome == "needs_work" else "unverified")
    )
    path = folder / "review.json"
    if path.exists() and json.loads(path.read_bytes()).get("product_review") != review:
        owner_attempt = view["attempts"][-1]["attempt"]
        path = (
            bench.root
            / "whole-task/checks"
            / identity["candidate"]
            / f"run-{owner_attempt}"
            / review["review_id"]
            / "review.json"
        )
    if path.exists():
        previous = json.loads(path.read_bytes())
        require(
            all(previous.get(key) == value for key, value in identity.items())
            and previous.get("status") == status
            and previous.get("product_review") == review,
            "a different whole-task review already occupies this receipt",
        )
    else:
        save(
            path,
            {
                **identity,
                "status": status,
                "product_review": review,
                "product_stdout": bench.calls[-1]["stdout"],
            },
        )
    return (
        {
            **{k: review[k] for k in ("candidate", "summary", "findings", "outcome")},
            **(
                {"next_actor": "reviewer"}
                if reviewer_correction_pending(review)
                else {}
            ),
        },
        status,
        path,
    )


def run_whole_task(bench, original):
    job = bench.job
    registered = {"owner": SOL, "support": FABLE, "reviewer": TERRA}
    roles = job.get("whole_task_roles", registered)
    require(roles == registered, "unregistered whole-task benchmark roles")
    root = bench.root / "whole-task"
    root.mkdir()
    test_config = root / "public-test-config.json"
    save(test_config, public_test_config(job))
    # A confirmed goal suffices. Stages, advice, and reviews cannot delay the first implementation.
    goal = bench.cli(
        "owner-goal",
        "project",
        "confirm",
        "--repo",
        bench.repo,
        "--baseline",
        job["baseline"],
        "--original-goal",
        original,
        "--confirmed-goal",
        original,
    )
    gid = goal["goal_id"]
    bench.plan = {"goal_id": gid, "workflow_mode": "whole_task_owner", "roles": roles}
    from multi_agent.core.whole_task_flow import run_owner_flow

    sources = {}
    turns = 0
    supports = 0

    def implement(current, feedback):
        nonlocal turns
        args = [
            "project",
            "owner",
            "run",
            gid,
            "--implementation",
            *roles["owner"],
            "--public-test-config",
            test_config,
            *bench.bins,
            *bench.limits(),
        ]
        turns += 1
        if feedback is not None:
            path = root / "feedback" / f"{turns:03}.json"
            save(path, feedback)
            args.extend(["--candidate", current, "--feedback", path])
        view = bench.cli(
            "owner-run",
            *args,
            recoverable=lambda response: response.get("status") == "needs_support",
        )
        require(
            view.get("goal_id") == gid,
            "whole-task owner belongs to a different confirmed goal",
        )
        if view.get("status") == "candidate_ready":
            sources[view["candidate"]] = Path(bench.calls[-1]["stdout"])
        return view

    def request_support(current, questions):
        nonlocal supports
        supports += 1
        path = _support(bench, goal, current, questions, supports, roles["support"])
        return json.loads(path.read_bytes())

    def identity(view):
        return {
            key: view[key] for key in ("scope", "baseline", "candidate", "owner_id")
        }

    def publish(view):
        _publish(
            bench,
            sources[view["candidate"]],
            identity(view),
            pending=["public test", "independent whole-task review"],
        )

    def verify_review(view, support):
        bound = identity(view)
        source = sources[view["candidate"]]
        folder = root / "checks" / view["candidate"]
        if folder.exists():
            # A new selection can justify another review on the same published commit.
            # Its registered smoke result is already frozen on that exact SHA.
            test_path = folder / "public.json"
            folder = folder / f"run-{view['attempts'][-1]['attempt']}"
            folder.mkdir()
        else:
            folder.mkdir(parents=True)
            test_path = _measure(bench, bound, folder)
        test = json.loads(test_path.read_bytes())
        verification = test["status"]
        outstanding = (
            [] if verification == "passed" else ["public test " + verification]
        )
        _publish(
            bench,
            source,
            bound,
            verification=verification,
            pending=[*outstanding, "independent whole-task review"],
            test=test_path,
        )
        review, verdict, review_path = _review(
            bench, gid, bound, roles["reviewer"], folder, test, support
        )
        pending = (
            []
            if verdict == "signed"
            else [
                *outstanding,
                *(
                    review["findings"]
                    or [review["summary"] or "independent acceptance remains open"]
                ),
            ]
        )
        _publish(
            bench,
            source,
            bound,
            verification=verification,
            review=verdict,
            pending=pending,
            test=test_path,
            assessment=review_path,
        )
        return verdict == "signed", {
            **bound,
            **(
                {"next_actor": "reviewer"}
                if review.get("next_actor") == "reviewer"
                else {}
            ),
            "public_test": test,
            "specialist": support,
            "independent_review": review,
        }

    return run_owner_flow(
        baseline=job["baseline"],
        implement=implement,
        support=request_support,
        verify_review=verify_review,
        publish=publish,
        tree_of=lambda commit: (
            git(bench.repo, "rev-parse", commit + "^{tree}").decode().strip()
        ),
        validate_progress=lambda parent, commit: _check_candidate(
            bench, commit, parent
        ),
    )
