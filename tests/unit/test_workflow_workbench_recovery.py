"""W must keep the original stage, sibling candidates, seats and clock on recovery."""

import hashlib
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest


@pytest.fixture
def arm(tmp_path, monkeypatch):
    scripts = Path(__file__).resolve().parents[2] / "scripts/workflow_benchmark"
    monkeypatch.syspath_prepend(str(scripts))
    import workbench
    from test_task_workflow_cli import git

    from multi_agent.cli.acceptance_evidence import ledger, observed
    from multi_agent.cli.task_context import _json_bytes
    from multi_agent.core.acceptance_assessment import adjudicate
    from multi_agent.core.review_input import ExecutedCommand, ExecutedLog
    from multi_agent.core.task_execution import task_execution_hash

    repo = tmp_path / "source"
    repo.mkdir()
    git(repo, "init", "-q")
    (repo / "check.py").write_text("print('fixture ready')\n")
    git(repo, "add", "check.py")
    git(repo, "commit", "-qm", "Public fixture")
    head = git(repo, "rev-parse", "HEAD")

    bench = workbench.Workbench(
        {
            "python": sys.executable,
            "state_dir": str(tmp_path),
            "repo": str(repo),
            "baseline": head,
            "workbench_src": str(tmp_path),
            "deadline_epoch": time.time() + 60,
            "codex_bin": "codex",
            "claude_bin": "claude",
            "visible_command": [sys.executable, "-I", "check.py"],
        }
    )
    prior = {
        "stage_id": "prior",
        "acceptance": {
            "candidate": {"commit": "base"},
            "test_evidence_hash": "prior-test",
            "review_round_id": "prior-round",
        },
    }
    current = {
        "stage_id": "stage",
        "depends_on": ["prior"],
        "baseline": "base",
        "leaves": [],
    }
    bench.stages.extend([prior, current])
    replies = []

    real_popen = subprocess.Popen
    plan = None
    executed = None

    def popen(command, *args, **kwargs):
        nonlocal plan, executed
        if command[1:4] != ["-B", "-m", "multi_agent"]:
            return real_popen(command, *args, **kwargs)
        label, status, payload = replies.pop(0)
        assert bench.calls[-1]["label"] == label
        if label == "test":
            test = payload["test"]
            command = test["required_commands"][0]
            run = subprocess.run(
                bench.job["visible_command"], cwd=repo, capture_output=True, check=True
            )
            out = bench.root / "stdout.bin"
            out.write_bytes(run.stdout)
            manifest = {
                "candidate": head,
                "qualified": True,
                "command": command,
                "process_stopped": True,
                "actual_result": {"exit_code": run.returncode, "request_settled": True},
                "logs": [
                    {"path": str(out), "sha256": hashlib.sha256(run.stdout).hexdigest()}
                ],
            }
            path = bench.root / "command.json"
            path.write_bytes(_json_bytes(manifest))
            test["evidence_hash"] = task_execution_hash(manifest)
            test["result"] = {
                "commands": [
                    {
                        "command": command,
                        "qualified": True,
                        "manifest_path": str(path),
                        "manifest_sha256": hashlib.sha256(
                            path.read_bytes()
                        ).hexdigest(),
                    }
                ]
            }
            executed = ExecutedCommand(
                manifest=manifest,
                stdout=ExecutedLog(content=run.stdout),
                stderr=ExecutedLog(content=run.stderr),
            )
        elif label == "register-acceptance":
            plan = json.loads(Path(command[command.index("--plan") + 1]).read_bytes())
            payload["plan_sha256"] = task_execution_hash(plan)
        elif label == "review":
            assert plan and executed and "--require-acceptance-evidence" in command
            packet = json.loads(
                Path(command[command.index("--behavior-evidence") + 1]).read_bytes()
            )
            criteria = [
                {key: r[key] for key in ("task_run_id", "task_hash", "ordinal", "text")}
                for r in plan["rows"]
            ]
            values = observed(
                plan,
                {"probes": {s: 0 for s in plan["required_probes"]}},
                packet,
                repo,
                (executed,),
                task_execution_hash(executed.manifest),
            )
            gate = ledger(plan, criteria, values)
            judgments = [
                {
                    **criterion,
                    "coverage": "complete",
                    "covered": criterion["text"],
                    "scenarios": [s["id"] for s in plan["scenarios"]],
                    "missing": [],
                }
                for criterion in criteria
            ]
            gate = adjudicate(
                gate, {"reviewer": {"criterion_assessments": judgments}}, ["reviewer"]
            )
            assert gate["passed"] and all(
                row["status"] == "passed" for row in gate["rows"]
            )
            payload["review"].update(acceptance_evidence=gate, behavior_evidence=packet)
        elif label == "accept":
            payload["acceptance"]["test_evidence_hash"] = task_execution_hash(
                executed.manifest
            )
        kwargs["stdout"].write(json.dumps(payload).encode())
        return SimpleNamespace(returncode=status, wait=lambda timeout: None)

    monkeypatch.setattr(workbench.subprocess, "Popen", popen)

    def verify_ancestor(parent, candidate):
        assert (parent, candidate) == ("base", head)

    monkeypatch.setattr(bench, "verify_ancestor", verify_ancestor)
    return bench, current, replies


def split(*card_ids):
    return {
        "kind": "project_stage",
        "stage_run_id": "run",
        "execution_baseline": "base",
        "split_verified": bool(card_ids),
        "dependencies": [
            {
                "stage_id": "prior",
                "candidate": "base",
                "integration": {"test_evidence_hash": "prior-test"},
                "review_round_id": "prior-round",
            }
        ],
        "leaves": [{"definition": {"id": card, "depends_on": []}} for card in card_ids],
        "planning": {
            "phase": "failed",
            "verification": "verified",
            "details": {
                "validation_error": "a delegated stage must have at least one card"
            },
            "attempts": {
                "draft": [{"runtime": {"status": "succeeded", "result": {"cards": []}}}]
            },
            "budget": {"codex": {"remaining": 1}},
        },
    }


def rejection():
    return {
        "kind": "project_leaf",
        "planning_run_id": "rejected",
        "review_ready": False,
        "planning": {
            "phase": "revision_required",
            "attempts": {
                "review": [
                    {
                        "runtime": {
                            "status": "succeeded",
                            "result": {
                                "decision": "needs_revision",
                                "reason": "fix the task contract",
                            },
                        }
                    }
                ]
            },
            "budget": {"codex": {"remaining": 2}, "claude": {"remaining": 1}},
        },
    }


def delivered(card):
    return {
        "candidate": card,
        "task_run_id": f"task-{card}",
        "review_ready": True,
        "candidate_verified": True,
        "planning": {
            "card": {"baseline_commit": "base"},
            "attempts": {
                "review": [
                    {
                        "request": {
                            "request": {
                                "provider": "claude",
                                "model": "claude-opus-5-5",
                                "effort": "high",
                            }
                        }
                    }
                ]
            },
        },
        "implementation": {
            "attempts": [
                {
                    "request": {
                        "decision": {
                            "choice": {
                                "provider": "claude-code",
                                "model": "claude-sonnet-5-5",
                                "effort": "high",
                            }
                        },
                        "template_selection": {
                            "request": "auto",
                            "source_kind": "delegated",
                            "planner_model": "gpt-6.2-sol",
                        },
                        "prompt_template_version": "implementation-v1",
                    }
                }
            ]
        },
    }


def finish_stage(bench, *cards):
    head = bench.job["baseline"]
    cmd = bench.job["visible_command"]
    criteria = [
        {
            "task_run_id": f"task-{card}",
            "task_hash": hashlib.sha256(card.encode()).hexdigest(),
            "ordinal": 1,
            "text": "The registered public check exits 0.",
        }
        for card in cards
    ]
    return [
        (
            "integrate",
            0,
            {
                "candidate": {"commit": head},
                "integration_id": "integrated",
                "acceptance_criteria": criteria,
                "target_baseline": "base",
                "verification": "verified",
            },
        ),
        (
            "test",
            0,
            {
                "test": {
                    "attempt": 1,
                    "candidate": {"commit": head},
                    "status": "succeeded",
                    "evidence_hash": "tested",
                    "unconfirmed_commands": [],
                    "unexecuted_commands": [],
                    "required_commands": [
                        {"name": "public", "executable": cmd[0], "args": cmd[1:]}
                    ],
                }
            },
        ),
        ("register-acceptance", 0, {"acceptance_criteria": criteria}),
        (
            "review",
            0,
            {
                "review": {
                    "assessment": {"status": "ready"},
                    "round_id": "approved",
                    "current_eligible": True,
                    "verification": "verified",
                    "seats": [
                        {
                            "provider": "codex",
                            "requested_model": "gpt-6.1-terra",
                            "requested_effort": "high",
                        }
                    ],
                }
            },
        ),
        (
            "accept",
            0,
            {
                "acceptance": {
                    "candidate": {"commit": head},
                    "target_baseline": "base",
                    "review_round_id": "approved",
                    "test_evidence_hash": "tested",
                }
            },
        ),
    ]


@pytest.mark.parametrize("empty_first", [False, True])
def test_single_card_uses_normal_independent_review_and_integration(arm, empty_first):
    bench, current, replies = arm
    if empty_first:
        replies.append(("split", 1, split()))
    replies.extend(
        [
            ("resume-split" if empty_first else "split", 0, split("A")),
            ("leaf", 0, delivered("A")),
            *finish_stage(bench, "A"),
        ]
    )
    deadline = bench.deadline
    assert bench.stage("plan", current) == bench.job["baseline"]
    assert not replies and bench.deadline == deadline
    assert [leaf["card_id"] for leaf in current["leaves"]] == ["A"]
    assert current["acceptance"]["candidate"]["commit"] == bench.job["baseline"]
    if empty_first:
        assert bench.calls[1]["argv"][-4:] == ["project", "stage", "resume", "run"]


@pytest.mark.parametrize("rejected_cards", [("B",), ("A", "B")])
def test_only_rejected_leaves_get_one_revision_each(arm, rejected_cards):
    bench, current, replies = arm
    replies.append(("split", 0, split("A", "B")))
    revisions = {}
    for card in ("A", "B"):
        if card not in rejected_cards:
            replies.append(("leaf", 0, delivered(card)))
            continue
        rejected_id = f"rejected-{card}"
        revisions[card] = {
            "rejected_planning_run_id": rejected_id,
            "split_run_id": f"revision-{card}",
        }
        replies.append(("leaf", 1, dict(rejection(), planning_run_id=rejected_id)))
        replies.append(
            ("revise-leaf", 0, dict(delivered(card), leaf_revision=revisions[card]))
        )
    replies.extend(finish_stage(bench, "A", "B"))
    assert bench.stage("plan", current) == bench.job["baseline"]
    for index, call in enumerate(bench.calls):
        if call["label"] == "revise-leaf":
            assert bench.calls[index - 1]["label"] == "leaf"
            assert call["argv"] == [*bench.calls[index - 1]["argv"], "--revise"]
    assert [leaf["candidate"] for leaf in current["leaves"]] == ["A", "B"]
    assert {
        leaf["card_id"]: leaf["leaf_revision"]
        for leaf in current["leaves"]
        if "leaf_revision" in leaf
    } == revisions
    assert bench.stages[0]["acceptance"]["candidate"] == {"commit": "base"}
    assert not replies


@pytest.mark.parametrize(
    "failure", ["protocol", "budget", "provider", "signal", "singleton", "again"]
)
def test_split_failures_are_bounded_to_the_exact_empty_result(arm, failure):
    bench, current, replies = arm
    rejected = split()
    planning = rejected["planning"]
    draft = planning["attempts"]["draft"][0]["runtime"]
    if failure == "protocol":
        planning["details"]["validation_error"] = "invalid card id"
    if failure == "budget":
        planning["budget"]["codex"]["remaining"] = 0
    if failure == "provider":
        draft.update(status="failed", result=None, failure_category="rate_limited")
    if failure == "singleton":
        draft["result"] = {"cards": [{}]}
    replies.append(("split", 130 if failure == "signal" else 1, rejected))
    if failure == "again":
        replies.append(("resume-split", 1, rejected))
    with pytest.raises(ValueError, match=r"returned (1|130);"):
        bench.stage("plan", current)
    assert len(bench.calls) == (2 if failure == "again" else 1)
    assert not replies


@pytest.mark.parametrize(
    "failure", ["again", "owner", "budget", "expired", "wrong_phase"]
)
def test_rejected_card_is_never_retried_blindly(arm, monkeypatch, failure):
    bench, current, replies = arm
    rejected = rejection()
    if failure == "owner":
        rejected["leaf_revision"] = {
            "rejected_planning_run_id": "old",
            "split_run_id": "split",
        }
    if failure == "budget":
        rejected["planning"]["budget"]["claude"]["remaining"] = 0
    if failure == "wrong_phase":
        rejected["planning"]["phase"] = "failed"
    replies.extend(
        [
            ("split", 0, split("A", "B")),
            ("leaf", 0, delivered("A")),
            ("leaf", 1, rejected),
        ]
    )
    if failure == "again":
        replies.append(("revise-leaf", 1, rejected))
    if failure == "expired":
        original = bench.remaining

        def remaining():
            if len(bench.calls) == 3:
                bench.deadline = time.time() - 1
            return original()

        monkeypatch.setattr(bench, "remaining", remaining)
    with pytest.raises(
        ValueError, match="deadline expired" if failure == "expired" else "returned 1"
    ):
        bench.stage("plan", current)
    assert len(bench.calls) == (4 if failure == "again" else 3)
    assert [leaf["candidate"] for leaf in current["leaves"]] == ["A"]
    assert bench.stages[0]["acceptance"]["candidate"] == {"commit": "base"}
    assert not replies
