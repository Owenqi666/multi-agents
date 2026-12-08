"""A reviewer-selected boundary follows the original owner through normal whole-task work."""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_owner_live_public_tests as live
import test_project_cli as projects
import test_project_owner as owners

from multi_agent.cli import project_owner

project = projects.project
synthetic_codex_auth_and_fake_environment = (
    live.synthetic_codex_auth_and_fake_environment
)

FINDING = "The upper limit must hold for values above the limit."


async def request(bridge, token, selection, *, owner=False):
    """A disposable transport writes/reads the real mailbox; the host runs the check."""
    request_body = (
        selection
        if owner
        else {
            "finding": 1,
            "boundary": "An input of 12 should return 10.",
            "selection": selection,
        }
    )
    program = """
import json, sys, time
from pathlib import Path
key, proposal = sys.argv[1:]
Path('.workflow-public-test-selection-' + key).write_text(proposal)
Path('.workflow-public-test-request-' + key).write_text(key)
result = Path('.workflow-public-test-result-' + key)
while not result.exists():
    time.sleep(.01)
print(result.read_text())
"""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-c",
        program,
        token,
        json.dumps(request_body),
        cwd=bridge.root,
        stdout=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    transport = SimpleNamespace(turn_process_group=lambda turn: proc.pid)
    try:
        out, _ = await asyncio.wait_for(
            bridge.during(transport, None, asyncio.create_task(proc.communicate())), 12
        )
        return json.loads(out)
    finally:
        if proc.returncode is None:
            proc.kill()
            await proc.wait()


@pytest.mark.parametrize("route", ["fix", "unreached", "correct-selection"])
def test_owner_work_reviewer_boundary_uses_real_observer(
    project, tmp_path, capsys, monkeypatch, route
):
    repo, _, data, goals, capture = project
    config = repo / ".multi-agent"
    config.mkdir()
    (config / "rules.yaml").write_text(
        json.dumps(
            {
                "version": 1,
                "implementation": [],
                "protected_paths": [".multi-agent/**"],
                "commands": {
                    "smoke": {
                        "executable": str(Path(sys.executable).resolve()),
                        "args": ["-c", "print(1)"],
                    }
                },
            }
        )
    )
    projects._git(repo, "add", ".multi-agent")
    projects._git(
        repo,
        "-c",
        "user.name=T",
        "-c",
        "user.email=t@t",
        "commit",
        "-qm",
        "registered suite",
    )
    baseline = projects._git(repo, "rev-parse", "HEAD")
    project = (repo, baseline, data, goals, capture)
    gid = projects._confirm(capsys, project)["goal_id"]
    role = ["codex", "original-owner", "high"]
    approval = {"outcome": "approved", "findings": [], "summary": "Approved."}
    calls = []
    observed = []
    selection = {
        "python": "from limit import cap\ndef exercise():\n    cap(12)",
        "observations": [
            {
                "id": "upper",
                "action": "exercise",
                "file": "limit.py",
                "function": "cap",
                "select": "first",
                "path": [],
                "expected_json": "10",
            }
        ],
    }

    def turn(seat, args, cwd, folder, prompt, schema, workspace=None):
        task = json.loads(prompt.rsplit("\n", 1)[-1])
        calls.append(folder.name)
        if workspace:
            assert seat["model"] == "original-owner"
            if folder.name == "run-1":
                implementation = "return x"
            elif folder.name == "run-2":
                assert task["last_independent_review"]["findings"] == [FINDING]
                implementation = (
                    "return min(x, 10)"
                    if route == "correct-selection"
                    else "return max(0, x)"
                )
            else:
                feedback = task["independent_public_observations"]
                assert (
                    len(feedback) == 1 and feedback[0]["candidate"] == task["candidate"]
                )
                if route == "unreached":
                    assert feedback[0]["exit_code"] == 2
                    assert feedback[0]["checks"][0]["kind"] == "unverified"
                    assert task["last_independent_review"]["outcome"] == "unverified"
                    return (
                        {
                            "status": "no_delivery",
                            "summary": "Evidence missing.",
                            "support_requests": [],
                        },
                        None,
                        {},
                    )
                assert task["last_independent_review"]["outcome"] == "needs_work"
                assert feedback[0]["boundary"] == "An input of 12 should return 10."
                assert (
                    feedback[0]["selection"] == selection
                    and feedback[0]["exit_code"] == 1
                )
                actual = feedback[0]["checks"][0]
                assert (actual["expected"], actual["actual"]) == (10, 12)
                implementation = "return min(10, max(0, x))"
            (cwd / "limit.py").write_text("def cap(x): " + implementation + "\n")
            return (
                {
                    "status": "delivered",
                    "summary": "Submitted.",
                    "support_requests": [],
                },
                None,
                {},
            )
        if folder.name == "review-1":
            return (
                {"outcome": "needs_work", "findings": [FINDING], "summary": FINDING},
                None,
                {},
            )
        assert task["revision_review"]["findings"] == [FINDING]
        if folder.name == "review-2":
            bridge = args._public_test_bridge
            if route == "correct-selection":
                bad = asyncio.run(
                    request(
                        bridge, "absent", {"pytest": ["test_absent.py::test_upper"]}
                    )
                )
                assert (
                    bad["kind"] == "rejected_public_selection"
                    and bad["exit_code"] is None
                )
                change = {
                    "attempt": 2,
                    "request_id": "absent",
                    "reason": "Use the public function for the same boundary.",
                }
                proposal = {**selection, "replaces_unverified": change}
            elif route == "unreached":
                proposal = {**selection, "python": "def exercise():\n    return 10"}
            else:
                proposal = selection
            result = asyncio.run(request(bridge, "upper", proposal))
            observed.append(result)
            assert result["candidate"] == task["candidate"]
            assert (
                result["finding_review_id"] == "review-1"
                and result["finding"] == FINDING
            )
        else:
            packet = json.loads(
                (cwd / task["selected_public_tests"]["file"]).read_bytes()
            )
            assert len(packet["runs"]) == 1
            repeated = packet["runs"][0]
            assert repeated["review_id"] == "review-2"
            assert repeated["registered_request"]["request_id"] == "upper"
            assert repeated["result"]["selection"] == selection
            assert (
                repeated["result"]["candidate"]
                == task["candidate"]
                != observed[0]["candidate"]
            )
            assert (
                repeated["result"]["checks"][0]["actual"] == 10
                and repeated["result"]["exit_code"] == 0
            )
        return approval, None, {}

    monkeypatch.setattr(project_owner, "_turn", turn)
    result = owners.sh(
        project,
        capsys,
        gid,
        "work",
        "--implementation",
        *role,
        "--seat",
        "codex",
        "independent",
        "high",
        "--timeout",
        "60",
        "--codex-bin",
        str(live._owner_transport(tmp_path)),
    )
    signed = owners.sh(project, capsys, gid, "show")
    verdicts = [row["outcome"] for row in signed["reviews"]]
    assert (
        verdicts
        == {
            "fix": ["needs_work", "needs_work", "approved"],
            "unreached": ["needs_work", "unverified"],
            "correct-selection": ["needs_work", "approved"],
        }[route]
    )
    assert result["workflow_outcome"] == (
        "open" if route == "unreached" else "checks_and_review_passed"
    )
    verdict = result["reviews"][1]
    assert json.loads(Path(verdict["receipt"]).read_bytes())["result"] == approval
    if route == "correct-selection":
        assert verdict["reviewer_public_tests"]["superseded"] == ["absent"]
    else:
        assert verdict["reviewer_response"] == approval
        assert verdict["findings"] == [FINDING]
    assert len(calls) == len(set(calls))
