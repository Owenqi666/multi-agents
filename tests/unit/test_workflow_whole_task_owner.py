"""Real product goal, owner, support, review, public runner and publication with local model replies."""

import json
import sys
import time
from pathlib import Path

import pytest
import test_task_workflow_cli as cli

from multi_agent.core.whole_task_flow import run_owner_flow, specialist_failure

SCRIPTS = cli.REPOSITORY / "scripts/workflow_benchmark"

LOCAL_PRODUCT = """
import json,os,sys
from pathlib import Path
sys.path.insert(0, SOURCE)
from multi_agent.cli import project_owner,project_consult
from multi_agent.cli.main import main

async def advisor(*args,**kwargs):
    if error := os.environ.get("OWNER_TEST_SUPPORT_ERROR"):
        return None,json.loads(error),{}
    return {"draft_goal":"Wire the second public module.","repository_observations":[], "assumptions":[],
            "questions":[],"remaining_disagreements":[]},None,{}

def reply(role,args,cwd,folder,prompt,schema,workspace=None):
    ctx=json.loads((folder/"input.json").read_bytes()) if (folder/"input.json").exists() else {}
    if workspace is not None:
        assert role["model"]=="gpt-6.2-sol" and "Implement both modules" in prompt
        assert "advisor can read and search frozen source" in prompt
        if not (cwd/"feature.py").exists():
            (cwd/"feature.py").write_text("ready = False\\n")
            return {"status":"needs_support","summary":"First file in progress","support_requests":["Locate second entry point"]},None,{}
        if not (cwd/"consumer.py").exists():
            if error := os.environ.get("OWNER_TEST_SUPPORT_ERROR"):
                task=json.loads(prompt.rsplit("\\n",1)[1])
                feedback=json.loads(task["public_feedback"]["text"])
                assert feedback["candidate"]==task["candidate"]!=task["original_baseline"]
                assert feedback["questions"]==task["requested_support"]==["Locate second entry point"]
                assert feedback["status"]=="failed" and feedback["seats"][0]["error"]==json.loads(error)
                guidance=feedback["owner_guidance"]
                assert "cannot run tests" in guidance and "additional checks you could not run" in guidance
                assert "continue implementing" in guidance and "explicitly report delivered" in guidance
                assert task["registered_public_commands"] and task["registered_public_commands"][0][-1]==".multi-agent/public.py"
            else:
                assert "Wire the second public module" in prompt
            (cwd/"consumer.py").write_text("from feature import ready\\n")
            return {"status":"delivered","summary":"Both modules implemented","support_requests":[]},None,{}
        assert "Check the false value" in prompt
        (cwd/"feature.py").write_text("ready = True\\n")
        return {"status":"delivered","summary":"Corrected false value","support_requests":[]},None,{}
    assert role["model"]=="gpt-6.1-terra" and "public_test" in prompt
    success = '"status":"passed"' in prompt.replace(" ","").replace('\\\\"','"')
    if success and os.environ.get("OWNER_TEST_NO_CONTRAST"):
        pairs = [{"condition":"flag","control":"unknown-control","contrast":"unknown-contrast"}] if os.environ["OWNER_TEST_NO_CONTRAST"]=="unbound" else []
        return {"outcome":"approved","summary":"The routine check passed","findings":[],
                "finding_dispositions":[{"finding":1,"kind":"dispatch","rationale":"Only the routine input was exercised.",
                "evidence":["candidate:feature.py#L1"],"contrasts":pairs}]},None,{}
    return ({"outcome":"approved","summary":"Both clear","findings":[],
             "finding_dispositions":[{"finding":1,"kind":"direct","rationale":"The public flag is a constant read by the consumer and is now True.","evidence":["candidate:feature.py#L1"],"contrasts":[]}]} if success else
            {"outcome":"needs_work","summary":"Check the false value","findings":["Check the false value"]}),None,{}

project_owner._turn=reply
project_consult.run_project_advisor=advisor
raise SystemExit(main())
"""


@pytest.fixture
def job(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    from public_runtime import clean_python

    repo = tmp_path / "repo"
    repo.mkdir()
    cli.git(repo, "init", "-q")
    conf = repo / ".multi-agent"
    conf.mkdir()
    (conf / "rules.yaml").write_text(
        json.dumps(
            {
                "version": 1,
                "commands": {},
                "implementation": [],
                "protected_paths": [".multi-agent/**"],
            }
        )
    )
    (conf / "public.py").write_text(
        "import sys\nfrom pathlib import Path\nsys.path.insert(0,str(Path.cwd()))\nfrom consumer import ready\nprint('passed' if ready else 'FAILED consumer::ready')\nraise SystemExit(0 if ready else 1)\n"
    )
    (repo / "README.md").write_text("Public test repository\n")
    cli.git(repo, "add", ".")
    cli.git(repo, "commit", "-qm", "initial candidate")
    entry = tmp_path / "models_off.py"
    entry.write_text(LOCAL_PRODUCT.replace("SOURCE", repr(str(cli.REPOSITORY / "src"))))
    python = clean_python(tmp_path)
    return {
        "repo": str(repo),
        "baseline": cli.git(repo, "rev-parse", "HEAD"),
        "arm": "W",
        "problem_statement": "Implement both modules",
        "workflow_mode": "whole_task_owner",
        "state_dir": str(tmp_path / "state"),
        "receipt": str(tmp_path / "delivery.json"),
        "workbench_src": str(cli.REPOSITORY / "src"),
        "python": sys.executable,
        "codex_bin": "not-launched",
        "claude_bin": "not-launched",
        "isolated_workbench_entry": str(entry),
        "deadline_epoch": time.time() + 90,
        "visible_command": [str(python), "-ISB", ".multi-agent/public.py"],
        "runtime_read_paths": [str(python.parent.parent)],
        "forbidden_runtime_paths": [],
    }


@pytest.mark.parametrize(
    "support_error",
    [
        None,
        {
            "detail": "401 authorization expired",
            "raw_type": "result",
            "failure_category": "auth_expired",
            "retry_after": None,
        },
        {
            "detail": "background.path is not a frozen text file: 'source/snapshot.json'",
            "raw_type": "project.validation",
            "failure_category": None,
            "retry_after": None,
        },
    ],
)
def test_real_product_owner_and_review_cross_the_benchmark_boundary(job, support_error):
    from report import tests_and_rework
    from workbench import Workbench

    b = Workbench(job)
    if support_error:
        b.env["OWNER_TEST_SUPPORT_ERROR"] = json.dumps(support_error)
    candidate = b.execute()
    assert b.whole_task["candidate"] == candidate and b.whole_task["review"] == "signed"
    rows = [
        json.loads(Path(c["stdout"]).read_bytes())
        for c in b.calls
        if c["label"] == "owner-run"
    ]
    initial, first, final = rows
    assert (
        initial["status"] == "needs_support"
        and initial["checkpoint_candidate"]
        and initial["candidate"] is None
    )
    assert first["candidate"] != final["candidate"] == candidate
    assert initial["owner_id"] == first["owner_id"] == final["owner_id"]
    if support_error:
        call = next(c for c in b.calls if c["label"] == "owner-support")
        original = json.loads(Path(call["stdout"]).read_bytes())
        response = json.loads(
            (b.root / "whole-task/support/1/response.json").read_bytes()
        )
        assert call["exit_code"] == 1 and original["status"] == "failed"
        assert response["consultation_id"] == original["consultation_id"]
        assert response["candidate"] == initial["checkpoint_candidate"]
    assert [c["label"] for c in b.calls] == [
        "owner-goal",
        "owner-run",
        "owner-support",
        "owner-run",
        "owner-review",
        "owner-run",
        "owner-review",
    ]
    assert (
        cli.git(b.repo, "show", f"{candidate}:consumer.py")
        == "from feature import ready"
    )
    assert cli.git(b.repo, "show", f"{candidate}:feature.py") == "ready = True"
    checkpoints = list((b.root / "whole-task/publications").glob("*.json"))
    published = [json.loads(p.read_bytes()) for p in checkpoints]
    assert {p["candidate"] for p in published} == {first["candidate"], candidate}
    assert any(
        p["candidate"] == first["candidate"]
        and p["review"] == "rejected"
        and p["verification"] == "failed"
        for p in published
    )
    assert any(
        p["candidate"] == first["candidate"]
        and p["review"] == "pending"
        and p["verification"] == "pending"
        for p in published
    )
    assert (b.root / "whole-task/checks" / candidate / "review.json").is_file()
    tests, rework = tests_and_rework(
        b.root.parent.parent, {"calls": b.calls}, "W", True
    )
    assert rework == 1
    assert {test["pass"] for test in tests} == {False, True}
    assert all(
        json.loads(p.read_bytes())["specialist"] is None
        for p in (b.root / "whole-task/checks").glob("*/review-input.json")
    )


@pytest.mark.parametrize("binding", ["missing", "unbound"])
def test_w_keeps_missing_contrast_unverified_after_passing_smoke(job, binding):
    from workbench import Workbench

    bench = Workbench(job)
    bench.env["OWNER_TEST_NO_CONTRAST"] = binding
    candidate = bench.execute()
    reviews = [
        json.loads(Path(c["stdout"]).read_bytes())["review"]
        for c in bench.calls
        if c["label"] == "owner-review"
    ]
    last = reviews[-1]
    assert last["candidate"] == candidate
    assert last["reviewer_response"]["outcome"] == "approved"
    assert last["finding_assessment"]["rows"][0]["status"] == "unverified"
    assert last["outcome"] == "unverified"
    if binding == "unbound":
        assert last["binding_correction"]["status"] == "unverified"
        assert not last["binding_correction"]["dispatched"]
        assert bench.calls[-1]["label"] == "owner-review"
    receipts = [
        json.loads(p.read_bytes())
        for p in (bench.root / "whole-task/publications").glob("*.json")
    ]
    assert any(
        r["candidate"] == candidate
        and r["verification"] == "passed"
        and r["review"] == "unverified"
        for r in receipts
    )
    assert all(r["review"] != "signed" for r in receipts)


def test_interrupted_public_verification_retains_only_full_candidate(job, monkeypatch):
    import workbench
    import workbench_owner

    def stopped(*_):
        raise TimeoutError("shared arm clock expired after the owner published")

    monkeypatch.setattr(workbench_owner, "_measure", stopped)
    path = Path(job["receipt"]).with_name("job.json")
    path.write_text(json.dumps(job))
    monkeypatch.setattr(sys, "argv", ["workbench.py", str(path)])
    workbench.main()
    result = json.loads(Path(job["receipt"]).read_bytes())
    assert result["status"] == "delivered" and result["candidate"]
    assert (
        result["whole_task"]["review"]
        == result["whole_task"]["verification"]
        == "pending"
    )
    assert "shared arm clock" in result["reason"]
    sources = [
        json.loads(Path(row["stdout"]).read_bytes())
        for row in result["calls"]
        if row["label"] == "owner-run"
    ]
    assert result["candidate"] == sources[-1]["candidate"]
    assert result["candidate"] != sources[0]["checkpoint_candidate"]


def test_repeat_support_on_baseline_spends_one_consultation_and_publishes_nothing():
    calls = []

    def request(sha, feedback):
        calls.append(("run", sha, feedback))
        return {
            "goal_id": "goal",
            "owner_id": "owner",
            "scope": "whole_task",
            "baseline": "base",
            "status": "needs_support",
            "candidate": None,
            "attempts": [
                {"status": "needs_support", "support_requests": ["Review API"]}
            ],
        }

    def support(sha, questions):
        calls.append(("help", sha, questions))
        return {"candidate": sha, "answer": "Use the public interface"}

    def unexpected(*_):
        pytest.fail("No whole candidate was ready to validate or publish")

    with pytest.raises(ValueError, match="without a complete candidate"):
        run_owner_flow(
            baseline="base",
            implement=request,
            support=support,
            publish=unexpected,
            verify_review=unexpected,
            tree_of=unexpected,
            validate_progress=unexpected,
        )
    assert [c[0] for c in calls] == ["run", "help", "run"]
    assert calls[-1][2]["candidate"] == "base"


@pytest.mark.parametrize("checkpoint", [None, "first"])
def test_failed_support_needs_a_checkpoint_and_progress_before_another_consult(
    checkpoint,
):
    events = []

    def implement(current, feedback):
        events.append(("run", current))
        latest = checkpoint if feedback is None else "same-content"
        question = (
            "Which method?" if feedback is None else "Which method, specifically?"
        )
        return {
            "goal_id": "goal",
            "owner_id": "owner",
            "scope": "whole_task",
            "baseline": "base",
            "status": "needs_support",
            "checkpoint_candidate": latest,
            "attempts": [{"status": "needs_support", "support_requests": [question]}],
        }

    def consult(current, questions):
        events.append(("consult", current))
        return {"candidate": current, "status": "failed", "questions": questions}

    with pytest.raises(
        ValueError,
        match="without a complete candidate"
        if checkpoint
        else "without an owner checkpoint",
    ):
        run_owner_flow(
            baseline="base",
            implement=implement,
            support=consult,
            verify_review=lambda *_: pytest.fail(),
            publish=lambda *_: pytest.fail(),
            tree_of=lambda _: "same-content-tree",
            validate_progress=lambda *_: None,
        )
    assert [kind for kind, _ in events] == (
        ["run", "consult", "run"] if checkpoint else ["run", "consult"]
    )


def test_failed_consultation_preserves_fatal_errors_and_requires_its_original_binding():
    response = {
        "kind": "goal_consultation",
        "status": "failed",
        "baseline_commit": "tip",
        "project_id": "project",
        "consultation_id": "consult",
        "seats": [
            {
                "number": 1,
                "request": {"provider": "claude"},
                "status": "failed",
                "error": {
                    "raw_type": "project.context_changed",
                    "detail": "frozen consultation input changed during execution",
                },
            }
        ],
    }
    assert specialist_failure(response, "tip", ["Explain the API"], "project") is None
    for sha, project in [("other", "project"), ("tip", "other")]:
        with pytest.raises(ValueError, match="different checkpoint or project"):
            specialist_failure(response, sha, ["Explain the API"], project)


@pytest.mark.parametrize(
    ("code", "output", "status"),
    [
        (124, "FAILED app::example", "unverified"),
        (1, "ModuleNotFoundError: missing pytest plugin", "unverified"),
        (1, "Failed to import test module\nFAILED (errors=1)", "unverified"),
        (2, "ERROR collecting test", "unverified"),
        (1, "FAIL: test_result (tests.TestResult.test_result)", "failed"),
        (1, "Ran 2 tests in 0.01s\nFAILED (failures=1)", "failed"),
        (1, "FAILED tests/test_actor.py::test_action", "failed"),
        (1, "1 failed, 4 passed in 1.23s", "failed"),
    ],
)
def test_public_command_infrastructure_is_not_a_failed_assertion(
    job, monkeypatch, code, output, status
):
    import workbench_owner as owner
    from workbench import Workbench

    bench = Workbench(job)
    monkeypatch.setattr(
        owner, "public_test", lambda *_: {"exit_code": code, "output": output}
    )
    identity = {
        "scope": "whole_task",
        "candidate": job["baseline"],
        "baseline": job["baseline"],
        "owner_id": "id",
    }
    receipt = owner._measure(bench, identity, bench.root)
    assert json.loads(receipt.read_bytes())["status"] == status


def test_owner_accounting_reads_only_native_slots(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    from native_usage import transcripts, whole_task_logs

    state = tmp_path / "state"
    product = state / "workbench-run/product"
    root = product / "project-owners" / ("goal-" + "a" * 32)
    for slot in [
        "run-1/logs",
        "review-1/logs",
        "run-1/workspace/logs",
        "unrelated/logs",
    ]:
        p = root / slot
        p.mkdir(parents=True)
        (p / ("codex-" + "a" * 32 + ".jsonl")).write_text("{}\n")
    assert {
        (p.relative_to(root).as_posix(), role) for p, role in whole_task_logs(product)
    } == {("run-1/logs", "whole_task_owner"), ("review-1/logs", "whole_task_review")}
    assert {p.parent for p in transcripts(state)} == {
        root / "run-1/logs",
        root / "review-1/logs",
    }


def test_same_thread_correction_does_not_reuse_first_turns_final_usage(
    tmp_path, monkeypatch
):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    from native_usage import meter

    log = tmp_path / "codex-usage.jsonl"
    rows = []

    def append(kind, msg):
        rows.append(json.dumps({"seq": len(rows) + 1, "kind": kind, "message": msg}))
        log.write_text("\n".join(rows) + "\n")

    def start(number):
        append(
            "send", {"id": number, "method": "turn/start", "params": {"threadId": "t"}}
        )
        append("recv", {"id": number, "result": {"turn": {"id": str(number)}}})

    def usage(number, total):
        append(
            "recv",
            {
                "method": "thread/tokenUsage/updated",
                "params": {
                    "threadId": "t",
                    "turnId": str(number),
                    "tokenUsage": {
                        "total": {
                            "totalTokens": total,
                            "inputTokens": total - 1,
                            "outputTokens": 1,
                            "cachedInputTokens": 3,
                        }
                    },
                },
            },
        )

    def finish(number):
        append(
            "recv",
            {
                "method": "turn/completed",
                "params": {"threadId": "t", "turn": {"id": str(number)}},
            },
        )

    append("recv", {"method": "thread/started", "params": {"thread": {"id": "t"}}})
    start(1)
    usage(1, 10)
    finish(1)
    assert meter(log)["complete_counts"]["total"] == 10
    start(2)
    finish(1)
    assert meter(log)["last_reported"]["total"] == 10 and not meter(log)["terminal"]
    finish(2)
    assert meter(log)["terminal"] and meter(log)["complete_counts"] is None
    usage(2, 22)
    assert meter(log)["complete_counts"]["total"] == 22
