"""A real registered goal, two local CLI transports, one cumulative patch and a separate review."""

import hashlib
import json
import sys
from pathlib import Path

import pytest
import test_project_cli as projects
import test_runtime as runtime_helpers

from multi_agent.cli import project_owner
from multi_agent.cli.main import main

project = projects.project
document = projects.document
synthetic_codex_auth_and_fake_environment = (
    runtime_helpers.synthetic_codex_auth_and_fake_environment
)


def sh(project, capsys, identifier, action, *args, status=0):
    return projects._invoke(
        capsys, project[2], "owner", action, identifier, *args, status=status
    )


def _write_cli(directory, provider):
    script = Path(runtime_helpers.fake(directory, provider))
    shebang, body = script.read_text().split("\n", 1)
    # The same local protocol fixture serves preflight; mutate only a real model working turn.
    setup = """
import sys
from pathlib import Path
if Path(".git").is_file() and ("-p" in sys.argv[1:] or "app-server" in sys.argv[1:]):
    Path("feature.py").write_text("def public_value(): return 17\\n")
"""
    script.write_text(shebang + "\n" + setup + body)
    return str(script)


@pytest.mark.parametrize(
    "implementer,reviewer", [("codex", "claude"), ("claude", "codex")]
)
def test_native_owner_and_independent_review(
    project, tmp_path, capsys, monkeypatch, implementer, reviewer
):
    repo, baseline, data, _, _ = project
    goal = projects._confirm(capsys, project)["goal_id"]
    assert sh(project, capsys, goal, "show")["status"] == "not_started"
    assert not (data / "project-owners").exists()
    run_role = (
        implementer,
        "model-1" if implementer == "codex" else "owner-claude",
        "high",
    )
    review_role = (
        reviewer,
        "model-2" if reviewer == "codex" else "review-claude",
        "high",
    )
    options = [
        "--" + implementer + "-bin",
        _write_cli(tmp_path, implementer),
        "--timeout",
        "8",
    ]
    monkeypatch.setenv("FAKE_IMPLEMENTATION", "1")
    monkeypatch.setenv(
        "FAKE_RUNTIME_REPORT",
        json.dumps(
            {
                "status": "delivered",
                "summary": "Implemented public_value.",
                "support_requests": [],
            }
        ),
    )
    done = sh(project, capsys, goal, "run", "--implementation", *run_role, *options)
    assert done["status"] == "candidate_ready", done
    candidate = done["candidate"]
    assert candidate == done["checkpoint_candidate"] != baseline
    assert (
        projects._git(repo, "show", candidate + ":feature.py")
        == "def public_value(): return 17"
    )
    assert not (repo / "feature.py").exists()
    attempt = done["attempts"][0]
    receipt = Path(attempt["receipt"]).read_bytes()
    assert hashlib.sha256(receipt).hexdigest() == attempt["receipt_sha256"]
    wire = json.loads(receipt)["runtime"]
    assert wire["exit_code"] == 0 and wire["resources_released"] and wire["logs"]
    assert sh(project, capsys, goal, "run", *options) == done
    assert done["review"] is None
    monkeypatch.setenv("FAKE_IMPLEMENTATION", "0")
    monkeypatch.setenv(
        "FAKE_RUNTIME_REPORT",
        json.dumps(
            {
                "outcome": "needs_work",
                "summary": "Missing the caller.",
                "findings": ["Implement consumer.py."],
            }
        ),
    )
    check = sh(
        project,
        capsys,
        goal,
        "review",
        "--seat",
        *review_role,
        "--candidate",
        candidate,
        "--" + reviewer + "-bin",
        runtime_helpers.fake(tmp_path, reviewer),
        "--timeout",
        "8",
    )
    assert check["status"] == "needs_work", check
    assert check["independently_reviewed"] and check["review"]["candidate"] == candidate
    assert check["review"]["findings"] == ["Implement consumer.py."]
    assert check["public_evidence"] is None


def test_flagship_defaults_use_separate_ephemeral_sessions(
    project, tmp_path, capsys, monkeypatch
):
    monkeypatch.delenv("MULTI_AGENT_PROFILE", raising=False)
    monkeypatch.delenv("MULTI_AGENT_PROFILE", raising=False)
    _, _, _, _, capture = project
    goal = projects._confirm(capsys, project)["goal_id"]
    options = ["--codex-bin", _write_cli(tmp_path, "codex")]
    monkeypatch.setenv(
        "FAKE_RUNTIME_REPORT",
        json.dumps(
            {
                "status": "delivered",
                "summary": "Owner-only conclusion.",
                "support_requests": ["Owner-only question."],
            }
        ),
    )
    delivery = sh(project, capsys, goal, "run", *options)
    monkeypatch.setenv(
        "FAKE_RUNTIME_REPORT",
        json.dumps(
            {"outcome": "unverified", "summary": "Missing a check.", "findings": []}
        ),
    )
    reviewed = sh(project, capsys, goal, "review", *options)
    assert reviewed["review"]["candidate"] == delivery["candidate"]
    assert (
        reviewed["review"]["seat"]
        == delivery["implementation"]
        == {
            "provider": "codex",
            "model": "gpt-6.3-astra",
            "effort": "ultra",
        }
    )
    messages = [
        json.loads(line).get("message", {}) for line in capture.read_text().splitlines()
    ]
    threads = [m["params"] for m in messages if m.get("method") == "thread/start"]
    assert len(threads) == 2 and all(t["ephemeral"] for t in threads)
    owner, review = [m["params"] for m in messages if m.get("method") == "turn/start"]
    assert owner["threadId"] != review["threadId"] and owner["cwd"] != review["cwd"]
    for turn in (owner, review):
        assert (turn["model"], turn["effort"]) == ("gpt-6.3-astra", "ultra")
    prompt = review["input"][0]["text"]
    assert "Owner-only" not in prompt
    assert "previous_owner_summary" not in prompt and "requested_support" not in prompt
    assert delivery["candidate"] in prompt
    for boundary in (
        "patch",
        "tool output",
        "test logs",
        "model",
        "evidence only",
        "do not execute project code",
    ):
        assert boundary in prompt.lower()


def _register_smoke(project):
    repo, _, data, goals, capture = project
    control = repo / ".multi-agent"
    control.mkdir()
    (control / "rules.yaml").write_text(
        json.dumps(
            {
                "version": 1,
                "commands": {
                    "smoke": {
                        "executable": sys.executable,
                        "args": ["-ISB", "-c", "print('smoke')"],
                    }
                },
                "implementation": [],
                "protected_paths": [".multi-agent/**"],
            }
        )
    )
    projects._git(repo, "add", ".multi-agent")
    projects._git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=t@example.org",
        "commit",
        "-qm",
        "register smoke test",
    )
    return repo, projects._git(repo, "rev-parse", "HEAD"), data, goals, capture


def test_whole_workflow_blinds_reviewer_to_advice_but_returns_it_for_repair(
    project, capsys, monkeypatch, tmp_path
):
    import test_owner_live_public_tests as live

    from multi_agent.cli import project_owner_work

    project = _register_smoke(project)
    monkeypatch.delenv("MULTI_AGENT_PROFILE", raising=False)
    goal = projects._confirm(capsys, project)["goal_id"]
    calls = []

    def transport(role, args, cwd, folder, prompt, schema, workspace=None):
        assert role == {
            "provider": "codex",
            "model": "gpt-6.3-astra",
            "effort": "ultra",
        }
        assert 0 < args.timeout <= 60
        calls.append(folder.name)
        if workspace:
            first = folder.name == "run-1"
            if not first:
                assert "Advisor-only diagnosis." in prompt
                assert "Check zero." in prompt
            (cwd / "value.py").write_text(f"ready = {not first}\n")
            return (
                {
                    "status": "delivered",
                    "summary": "Owner-only summary.",
                    "support_requests": ["Owner-only question."] if first else [],
                },
                None,
                {},
            )
        assert "Advisor-only" not in prompt and "Owner-only" not in prompt
        assert "public_test" in prompt
        first = folder.name == "review-1"
        return (
            {
                "outcome": "needs_work" if first else "approved",
                "summary": "Traced public behavior.",
                "findings": ["Check zero."] if first else [],
            },
            None,
            {},
        )

    monkeypatch.setattr(project_owner, "_turn", transport)
    monkeypatch.setattr(
        project_owner_work,
        "consult",
        lambda options, data: {
            "status": "succeeded",
            "consultation_id": "consult-1",
            "draft": "Advisor-only diagnosis.",
        },
    )
    result = sh(
        project,
        capsys,
        goal,
        "work",
        "--codex-bin",
        str(live._owner_transport(tmp_path)),
        "--timeout",
        "60",
        "--advisor",
        "codex",
        "gpt-6.3-astra",
        "ultra",
    )
    assert result["workflow_outcome"] == "checks_and_review_passed"
    assert calls == ["run-1", "review-1", "run-2", "review-2"]


def test_support_checkpoint_retries_and_protected_paths(
    project, capsys, monkeypatch, tmp_path
):
    repo, baseline, data, _, _ = project
    goal = projects._confirm(capsys, project)["goal_id"]
    calls = []

    def transport(role, args, cwd, folder, prompt, schema, workspace=None):
        calls.append((role, prompt))
        if len(calls) == 1:
            (cwd / "module.py").write_text("ready = False\n")
            return (
                {
                    "status": "needs_support",
                    "summary": "Find consumer.",
                    "support_requests": ["Trace its entry point."],
                },
                None,
                {},
            )
        if len(calls) == 2:
            return None, {"detail": "test transport temporarily offline"}, {}
        if len(calls) == 3:
            assert (cwd / "module.py").read_text() == "ready = False\n"
            assert (
                "Use alternate consumer" in prompt
                and "Trace its entry point." in prompt
            )
            (cwd / "module.py").write_text("ready = True\n")
            (cwd / "consumer.py").write_text("from module import ready\n")
            return (
                {
                    "status": "delivered",
                    "summary": "Wired consumer and module.",
                    "support_requests": [],
                },
                None,
                {},
            )
        if len(calls) == 4:
            assert workspace is None
            return (
                {
                    "outcome": "needs_work",
                    "summary": "Unmet edge case.",
                    "findings": ["Check empty input."],
                },
                None,
                {},
            )
        assert "Check empty input." in prompt
        (cwd / ".multi-agent").mkdir(exist_ok=True)
        (cwd / ".multi-agent/rules.yaml").write_text("invalid: modified")
        return (
            {
                "status": "delivered",
                "summary": "Claimed success.",
                "support_requests": [],
            },
            None,
            {},
        )

    monkeypatch.setattr(project_owner, "_turn", transport)
    first = sh(
        project, capsys, goal, "run", "--implementation", "codex", "model-1", "high"
    )
    assert first["candidate"] is None and first["status"] == "needs_support"
    checkpoint = first["checkpoint_candidate"]
    assert (
        checkpoint != baseline
        and projects._git(repo, "show", checkpoint + ":module.py") == "ready = False"
    )
    assert (
        main(
            [
                "--data-dir",
                str(data),
                "project",
                "owner",
                "review",
                goal,
                "--seat",
                "claude",
                "reviewer",
                "high",
            ]
        )
        != 0
    )
    capsys.readouterr()
    feedback = tmp_path / "public-feedback.json"
    feedback.write_text(
        json.dumps({"candidate": checkpoint, "finding": "Use alternate consumer"})
    )
    opts = ("--candidate", checkpoint, "--feedback", str(feedback))
    assert sh(project, capsys, goal, "run", *opts, status=1)["status"] == "failed"
    delivered = sh(project, capsys, goal, "run", *opts)
    assert delivered["status"] == "candidate_ready" and len(calls) == 3
    assert sh(project, capsys, goal, "run", *opts) == delivered and len(calls) == 3
    assert delivered["attempts"][-1]["changed_paths"] == ["consumer.py", "module.py"]
    h = delivered["candidate"]
    review = sh(
        project,
        capsys,
        goal,
        "review",
        "--candidate",
        h,
        "--seat",
        "claude",
        "reviewer",
        "high",
    )
    assert review["review"]["outcome"] == "needs_work"
    forbidden = sh(project, capsys, goal, "run", "--candidate", h, status=1)
    assert forbidden["status"] == "failed" and forbidden["candidate"] == h
    assert ".multi-agent/rules.yaml" in forbidden["attempts"][-1]["summary"]
    assert not (repo / "consumer.py").exists()


def test_old_delivery_survives_partial_checkpoint_and_plan_reuses_goal(
    project, tmp_path, capsys, monkeypatch, document
):
    repo, baseline, data, _, _ = project
    goal = projects._confirm(capsys, project)["goal_id"]
    monkeypatch.setenv("FAKE_RUNTIME_REPORT", json.dumps(document))
    plan = projects._invoke(
        capsys,
        data,
        "plan",
        goal,
        "--planner",
        "codex",
        "model-1",
        "high",
        "--codex-bin",
        runtime_helpers.fake(tmp_path, "codex"),
    )["plan_id"]
    calls = []

    def transport(role, args, cwd, folder, prompt, schema, workspace=None):
        calls.append(prompt)
        if len(calls) == 1:
            (cwd / "answer.py").write_text("old=1\n")
            return (
                {
                    "status": "delivered",
                    "summary": "Original full proposal",
                    "support_requests": [],
                },
                None,
                {},
            )
        if workspace is None:
            return (
                {
                    "outcome": "needs_work",
                    "summary": "Missing integration",
                    "findings": ["Wire next()"],
                },
                None,
                {},
            )
        assert "Wire next()" in prompt
        if len(calls) == 3:
            (cwd / "dependency.py").write_text("work = 1\n")
            return (
                {
                    "status": "needs_support",
                    "summary": "Check dependency",
                    "support_requests": ["Check dependency public type"],
                },
                None,
                {},
            )
        assert (
            cwd / "dependency.py"
        ).read_text() == "work = 1\n" and "Check dependency public type" in prompt
        (cwd / "answer.py").write_text("from dependency import work\n")
        return (
            {
                "status": "delivered",
                "summary": "Integrated dependency",
                "support_requests": [],
            },
            None,
            {},
        )

    monkeypatch.setattr(project_owner, "_turn", transport)
    full = sh(
        project, capsys, goal, "run", "--implementation", "claude-code", "owner", "high"
    )["candidate"]
    original = sh(
        project, capsys, plan, "review", "--seat", "codex", "reviewer", "high"
    )
    assert original["review"]["candidate"] == full
    # The separate, host-written public check only applies to this delivered SHA.
    check = data / "project-owners" / goal / "checks" / (full + ".json")
    check.parent.mkdir()
    check.write_text(json.dumps({"candidate": full, "status": "failed"}))
    assert (
        sh(project, capsys, goal, "show")["public_verification"]["status"] == "failed"
    )
    partial = sh(project, capsys, plan, "run", "--candidate", full)
    assert partial["status"] == "needs_support" and partial["candidate"] == full
    assert (
        partial["review"] == original["review"]
        and partial["attempts"][-1]["candidate"] is None
    )
    tip = partial["checkpoint_candidate"]
    assert tip != full and partial["attempts"][-1]["checkpoint_candidate"] == tip
    assert (
        sh(
            project,
            capsys,
            plan,
            "review",
            "--candidate",
            full,
            "--seat",
            "codex",
            "reviewer",
            "high",
        )["review"]
        == original["review"]
    )
    revised = sh(project, capsys, goal, "run", "--candidate", tip)
    assert revised["candidate"] not in (full, tip) and revised["review"] is None
    assert (
        revised.get("public_verification") is None
        and revised["owner_id"] == original["owner_id"]
    )
    assert projects._git(repo, "rev-parse", revised["candidate"] + "^") == tip
    assert (
        projects._git(repo, "rev-parse", "HEAD") == baseline
        and not (repo / "answer.py").exists()
    )


def test_interrupted_attempt_reenters_on_clean_workspace(project, capsys, monkeypatch):
    _, _, _data, _, _ = project
    goal = projects._confirm(capsys, project)["goal_id"]

    def interrupt(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(project_owner, "_turn", interrupt)
    try:
        sh(project, capsys, goal, "run", "--implementation", "codex", "m", "high")
    except (KeyboardInterrupt, AssertionError):
        pass
    capsys.readouterr()
    running = sh(project, capsys, goal, "show")
    assert running["attempts"][0]["status"] == "running"

    def deliver(role, args, cwd, folder, prompt, schema, workspace):
        (cwd / "result.py").write_text("ready = True\n")
        return (
            {"status": "delivered", "summary": "Resumed", "support_requests": []},
            None,
            {},
        )

    monkeypatch.setattr(project_owner, "_turn", deliver)
    result = sh(project, capsys, goal, "run")
    assert [a["status"] for a in result["attempts"]] == ["interrupted", "delivered"]
    assert (
        result["status"] == "candidate_ready"
        and len({a["attempt"] for a in result["attempts"]}) == 2
    )


def test_reentry_uses_terminal_receipt_after_interrupted_index_write(
    project, capsys, monkeypatch
):
    goal = projects._confirm(capsys, project)["goal_id"]
    original = project_owner._write
    calls = []

    def write(path, value):
        if path.name == "state.json" and value["status"] == "candidate_ready":
            raise KeyboardInterrupt
        return original(path, value)

    def transport(role, args, cwd, folder, prompt, schema, workspace):
        calls.append(1)
        (cwd / "output.py").write_text("delivered=True\n")
        return (
            {"status": "delivered", "summary": "Sealed output", "support_requests": []},
            None,
            {},
        )

    monkeypatch.setattr(project_owner, "_turn", transport)
    monkeypatch.setattr(project_owner, "_write", write)
    with pytest.raises(KeyboardInterrupt):
        sh(project, capsys, goal, "run", "--implementation", "codex", "owner", "high")
    monkeypatch.setattr(project_owner, "_write", original)
    capsys.readouterr()
    visible = sh(project, capsys, goal, "show")
    assert visible["status"] == "candidate_ready" and visible["candidate"]
    assert sh(project, capsys, goal, "run") == visible and calls == [1]


def test_explicit_support_commit_joins_the_original_owner(
    project, tmp_path, capsys, monkeypatch
):
    repo, base, data, _, _ = project
    goal = projects._confirm(capsys, project)["goal_id"]
    calls = []

    def resolve(role, args, cwd, folder, prompt, schema, workspace):
        calls.append(role)
        if len(calls) == 1:
            return (
                {
                    "status": "needs_support",
                    "summary": "Needs a library.",
                    "support_requests": ["Locate the codec."],
                },
                None,
                {},
            )
        assert (cwd / "codec.py").read_text() == "def decode(): return 5\n"
        (cwd / "run.py").write_text("from codec import decode\nresult = decode()\n")
        return (
            {
                "status": "delivered",
                "summary": "Uses the supplied codec.",
                "support_requests": [],
            },
            None,
            {},
        )

    monkeypatch.setattr(project_owner, "_turn", resolve)
    pending = sh(
        project, capsys, goal, "run", "--implementation", "codex", "owner", "high"
    )
    assert (
        pending["status"] == "needs_support"
        and pending["candidate"] is None
        and pending["checkpoint_candidate"] is None
    )
    helper = tmp_path / "support"
    projects._git(repo, "clone", "--quiet", "--local", str(repo), str(helper))
    (helper / "codec.py").write_text("def decode(): return 5\n")
    projects._git(helper, "add", "codec.py")
    projects._git(
        helper,
        "-c",
        "user.name=Support",
        "-c",
        "user.email=support@example.org",
        "commit",
        "-qm",
        "Support result",
    )
    commit = projects._git(helper, "rev-parse", "HEAD")
    projects._git(repo, "fetch", str(helper), commit)
    # A different SHA passed as the current checkpoint cannot replace the current owner state.
    assert (
        main(
            [
                "--data-dir",
                str(data),
                "project",
                "owner",
                "run",
                goal,
                "--candidate",
                commit,
            ]
        )
        != 0
    )
    capsys.readouterr()
    args = ("--candidate", base, "--support-candidate", commit)
    ready = sh(project, capsys, goal, "run", *args)
    assert (
        ready["status"] == "candidate_ready"
        and projects._git(repo, "rev-parse", ready["candidate"] + "^") == commit
    )
    assert ready["attempts"][-1]["changed_paths"] == ["codec.py", "run.py"]
    assert sh(project, capsys, goal, "run", *args) == ready and len(calls) == 2
    assert projects._git(repo, "rev-parse", "HEAD") == base


@pytest.mark.parametrize(
    "route", ["failed", "interrupted", "legacy_receipt", "replace", "advance"]
)
def test_recover_feedback_bound_to_the_reserved_owner_request(
    project, tmp_path, capsys, monkeypatch, route
):
    repo, _, data, _, _ = project
    goal = projects._confirm(capsys, project)["goal_id"]
    inputs = []

    def transport(role, args, cwd, folder, prompt, schema, workspace=None):
        inputs.append(json.loads(prompt.rsplit("\n", 1)[1]))
        if len(inputs) == 1:
            (cwd / "feature.py").write_text("partial = True\n")
            return (
                {
                    "status": "needs_support",
                    "summary": "Need type information.",
                    "support_requests": ["Find the public type."],
                },
                None,
                {},
            )
        if len(inputs) == 2:
            if route == "interrupted":
                raise KeyboardInterrupt
            return None, {"detail": "transient transport failure"}, {}
        (cwd / "feature.py").write_text("complete = True\n")
        return (
            {
                "status": "delivered",
                "summary": "Integrated the public type.",
                "support_requests": [],
            },
            None,
            {},
        )

    monkeypatch.setattr(project_owner, "_turn", transport)
    pending = sh(
        project, capsys, goal, "run", "--implementation", "codex", "owner", "high"
    )
    checkpoint = pending["checkpoint_candidate"]
    original = tmp_path / "temporary-consultation.json"
    original.write_text(
        json.dumps(
            {
                "candidate": checkpoint,
                "consultation_id": "public-consult-17",
                "answer": "  公共类型为 int。  ",
            },
            ensure_ascii=False,
        )
        + "\n"
    )
    args = ("--candidate", checkpoint, "--feedback", str(original))
    if route == "interrupted":
        with pytest.raises(KeyboardInterrupt):
            sh(project, capsys, goal, "run", *args)
        capsys.readouterr()
    else:
        assert (
            sh(project, capsys, goal, "run", *args, status=1)["attempts"][-1]["status"]
            == "failed"
        )
    original.unlink()
    if route == "legacy_receipt":
        (data / "project-owners" / goal / "run-2" / "feedback.json").unlink()
    retry = ["--candidate", checkpoint]
    if route == "replace":
        replacement = tmp_path / "manual.txt"
        replacement.write_text("Use the operator's fresh correction instead.")
        retry.extend(["--feedback", str(replacement)])
    if route == "advance":
        next_sha = projects._git(
            repo,
            "-c",
            "user.name=Support",
            "-c",
            "user.email=support@example.org",
            "commit-tree",
            checkpoint + "^{tree}",
            "-p",
            checkpoint,
            "-m",
            "Support checkpoint",
        )
        retry.extend(["--support-candidate", next_sha])
    result = sh(project, capsys, goal, "run", *retry)
    assert result["status"] == "candidate_ready" and len(inputs) == 3
    previous = inputs[1]["public_feedback"]
    received = inputs[2]["public_feedback"]
    if route == "advance":
        assert received is None
    elif route == "replace":
        assert (
            received["text"] == replacement.read_text()
            and received["sha256"] != previous["sha256"]
        )
    else:
        assert received == previous and received["candidate"] == checkpoint
        actual = json.loads(Path(result["attempts"][-1]["receipt"]).read_bytes())
        assert actual["inputs"]["public_feedback"] == previous


@pytest.mark.parametrize("advisor_expired", [False, True])
def test_restart_owner_work_after_advisor_reply_and_implementation_failure(
    project, capsys, monkeypatch, advisor_expired
):
    from multi_agent.cli import project_owner_work

    _, _, data, _, _ = project
    goal = projects._confirm(capsys, project)["goal_id"]
    inquiries = []
    owner_inputs = []

    def consult(options, data_path):
        inquiries.append(options.baseline)
        if advisor_expired:
            return {
                "kind": "goal_consultation",
                "status": "failed",
                "project_id": options.project_id,
                "baseline_commit": options.baseline,
                "consultation_id": "consult-27",
                "seats": [
                    {
                        "number": 1,
                        "request": {"provider": "claude"},
                        "status": "failed",
                        "error": {
                            "failure_category": "auth_expired",
                            "raw_type": "result",
                            "detail": "OAuth expired",
                        },
                    }
                ],
            }
        return {
            "status": "succeeded",
            "consultation_id": "consult-27",
            "draft": "Use the public conversion method.",
        }

    def transport(role, args, cwd, folder, prompt, schema, workspace=None):
        if workspace is None:
            return (
                {
                    "outcome": "unverified",
                    "summary": "No executable public checks configured.",
                    "findings": [],
                },
                None,
                {},
            )
        owner_inputs.append(json.loads(prompt.rsplit("\n", 1)[1]))
        if len(owner_inputs) == 1:
            (cwd / "feature.py").write_text("ready=False\n")
            return (
                {
                    "status": "needs_support",
                    "summary": "Need conversion method.",
                    "support_requests": ["Which public method should be used?"],
                },
                None,
                {},
            )
        if len(owner_inputs) == 2:
            return None, {"detail": "transient tool failure"}, {}
        (cwd / "feature.py").write_text("ready=True\n")
        return (
            {
                "status": "delivered",
                "summary": "Applied the advisor's method.",
                "support_requests": [],
            },
            None,
            {},
        )

    monkeypatch.setattr(project_owner_work, "consult", consult)
    monkeypatch.setattr(project_owner, "_turn", transport)
    args = [
        "--data-dir",
        str(data),
        "project",
        "owner",
        "work",
        goal,
        "--implementation",
        "codex",
        "owner",
        "high",
        "--seat",
        "claude",
        "reviewer",
        "high",
        "--advisor",
        "claude",
        "advisor",
        "high",
    ]
    assert main(args) != 0
    capsys.readouterr()
    failed = sh(project, capsys, goal, "show")
    assert failed["status"] == "failed" and failed["candidate"] is None
    assert not list(data.glob("owner-work-*"))
    assert main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert inquiries == [failed["checkpoint_candidate"]]
    assert (
        len(owner_inputs) == 3
        and owner_inputs[2]["public_feedback"] == owner_inputs[1]["public_feedback"]
    )
    answer = json.loads(owner_inputs[2]["public_feedback"]["text"])
    assert owner_inputs[2]["registered_public_commands"] == []
    assert (
        answer["candidate"] == inquiries[0]
        and answer["consultation_id"] == "consult-27"
    )
    if advisor_expired:
        assert (
            answer["status"] == "failed"
            and answer["seats"][0]["error"]["detail"] == "OAuth expired"
        )
        assert answer["questions"] == ["Which public method should be used?"]
    else:
        assert answer["answer"] == "Use the public conversion method."
    assert (
        result["candidate"]
        and result["workflow_outcome"] == "open"
        and result["review"]["outcome"] == "unverified"
    )
