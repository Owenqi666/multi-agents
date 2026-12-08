"""A reviewer-selected boundary follows the original owner through normal whole-task work."""

import asyncio
import hashlib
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


def direct(ref):
    return {
        "finding": 1,
        "kind": "direct",
        "rationale": "The cited result directly checks the reported upper limit.",
        "evidence": [ref],
        "contrasts": [],
    }


def product_red(ref):
    return {
        "red": ref,
        "kind": "product",
        "replacement": "",
        "corroboration": "",
        "contract": "contract:original#L1-L2",
        "rationale": "The reported public input must have the value asserted at the reached boundary.",
    }


async def request(
    bridge, token, selection, *, owner=False, condition=None, finding_number=1
):
    """A disposable transport writes/reads the real mailbox; the host runs the check."""
    request_body = (
        selection
        if owner
        else {
            "finding": finding_number,
            "boundary": "An input of 12 should return 10.",
            "selection": selection,
            **({"condition": condition} if condition else {}),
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
    project[3][0].write_text(">>> cap(12)\n10\n")
    gid = projects._confirm(capsys, project)["goal_id"]
    role = ["codex", "gpt-6.2-sol", "high"]
    approval = {
        "outcome": "approved",
        "findings": [],
        "summary": "Approved.",
        "finding_dispositions": [direct("reviewer/review-2/upper/upper")],
    }
    calls = []
    observed = []
    assigned_owner_ids = []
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
            assert (seat["model"], seat["effort"]) == (role[1], role[2])
            if folder.name == "run-1":
                implementation = "return x"
            elif folder.name == "run-2":
                assigned_owner_ids.append(task["repair_evidence"]["owner_id"])
                assert task["last_independent_review"]["findings"] == [FINDING]
                implementation = (
                    "return min(x, 10)"
                    if route == "correct-selection"
                    else "return max(0, x)"
                )
            else:
                packet = task["repair_evidence"]
                assert packet["review_id"] == "review-2"
                assert assigned_owner_ids == [packet["owner_id"]]

                def read_ref(ref):
                    raw = (cwd / ref["file"]).read_bytes()
                    assert hashlib.sha256(raw).hexdigest() == ref["sha256"]
                    return json.loads(raw)

                index = read_ref(packet["index"])["records"]
                feedback = read_ref(index["reviewer/review-2/upper"])
                assert feedback["candidate"] == task["candidate"]
                assert route == "fix"
                assert task["last_independent_review"]["outcome"] == "needs_work"
                assert feedback["boundary"] == "An input of 12 should return 10."
                assert feedback["selection"] == selection and feedback["exit_code"] == 1
                red_id = "reviewer/review-2/upper/upper"
                confirmed = packet["confirmed_counterexamples"][red_id]
                record_id, check_id = red_id.rsplit("/", 1)
                selected = read_ref(index[record_id])
                [actual] = [
                    check for check in selected["checks"] if check["name"] == check_id
                ]
                assert (confirmed["expected"], confirmed["actual"]) == (10, 12)
                assert (actual["expected"], actual["actual"]) == (10, 12)
                assert confirmed["contract"] == "contract:original#L1-L2"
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
        if route == "fix" and folder.name == "review-2":
            return (
                {
                    **approval,
                    "red_attributions": [product_red("reviewer/review-2/upper/upper")],
                },
                None,
                {},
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
    if route == "fix":
        approval["red_attributions"] = [product_red("reviewer/review-2/upper/upper")]
    assert json.loads(Path(verdict["receipt"]).read_bytes())["result"] == approval
    if route == "correct-selection":
        assert verdict["reviewer_public_tests"]["superseded"] == ["absent"]
    else:
        assert verdict["reviewer_response"] == approval
        assert verdict["findings"] == [FINDING]
    if route == "unreached":
        assert "run-3" not in calls
    assert len(calls) == len(set(calls))


@pytest.mark.parametrize(
    "route",
    [
        "omitted",
        "static",
        "source-only",
        "unrelated",
        "bad-fixture",
        "corrected-fixture",
        "independent-defect",
        "no-source",
        "missing-pair",
        "downgrade",
        "matched",
        "repair",
    ],
)
def test_detailed_revision_settlement(project, tmp_path, capsys, monkeypatch, route):
    repo, baseline, _, _, _ = project
    project[3][0].write_text(
        ">>> unit_label()\n'units/s'\n"
        if route == "independent-defect"
        else ">>> quantity(3, scale=2)\n6\n"
    )
    gid = projects._confirm(capsys, project)["goal_id"]
    policy = tmp_path / "public-policy.json"
    import time

    policy.write_text(
        json.dumps(
            {
                "repo": str(repo),
                "baseline": baseline,
                "visible_command": [sys.executable, "-V"],
                "runtime_read_paths": [],
                "forbidden_runtime_paths": [],
                "protected_paths": [],
                "deadline_epoch": time.time() + 60,
            }
        )
    )
    finding = (
        "Publish the unit label."
        if route == "static"
        else "Honor the chosen quantity scale."
    )
    independent = "The registered output label is missing its suffix."
    findings = [finding, independent] if route == "independent-defect" else [finding]
    pair = {
        "condition": "scale",
        "control": "reviewer/review-2/ordinary/value",
        "contrast": "reviewer/review-2/doubled/value",
    }
    signed = []
    physical = []

    def turn(seat, args, cwd, folder, prompt, schema, workspace=None):
        task = json.loads(prompt.rsplit("\n", 1)[-1])
        if workspace:
            assert seat["model"] == "original-owner"
            if folder.name == "run-3":
                assert task["last_independent_review"]["findings"] == [finding]
            expression = (
                "x * scale" if route != "repair" or folder.name == "run-3" else "x"
            )
            (cwd / "units.py").write_text(
                f'LABEL = "units"\ndef quantity(x, scale=1): return {expression}\n# {folder.name}\n'
            )
            if route in ("bad-fixture", "corrected-fixture", "independent-defect"):
                with (cwd / "units.py").open("a") as f:
                    f.write("def unit_label(): return LABEL\n")
                (cwd / "test_units.py").write_text(
                    "from units import quantity\ndef test_quantity():\n"
                    "    inputs = {}\n    quantity(inputs['missing'])\n    assert False\n"
                )
            if route == "unrelated" and folder.name == "run-2":
                unrelated = {
                    "python": "from units import ping\ndef exercise():\n    ping()",
                    "observations": [
                        {
                            "id": "health",
                            "action": "exercise",
                            "file": "units.py",
                            "function": "ping",
                            "select": "first",
                            "path": [],
                            "expected_json": "true",
                        }
                    ],
                }
                with (cwd / "units.py").open("a") as handle:
                    handle.write("def ping(): return True\n")
                result = asyncio.run(
                    request(args._public_test_bridge, "ping", unrelated, owner=True)
                )
                assert result["status"] == "passed"
            return (
                {
                    "status": "delivered",
                    "summary": "Submitted the changed module.",
                    "support_requests": [],
                },
                None,
                {},
            )
        approval = {"outcome": "approved", "summary": "Ready to use.", "findings": []}
        if folder.name == "review-1":
            return (
                {"outcome": "needs_work", "summary": finding, "findings": findings},
                None,
                {},
            )
        assert "finding_dispositions" in schema["required"]
        assert task["revision_review"]["findings"] == findings
        if route != "omitted":
            disposition = direct("candidate:units.py#L1")
            disposition["rationale"] = (
                "The public label is present in this frozen module."
            )
            approval["finding_dispositions"] = [disposition]
        if route in ("bad-fixture", "corrected-fixture", "independent-defect"):
            bad = asyncio.run(
                request(
                    args._public_test_bridge,
                    "invalid",
                    {"pytest": ["test_units.py::test_quantity"]},
                )
            )
            assert bad["status"] == "failed" and bad["exit_code"] == 1
            if route != "corrected-fixture":
                approval.update(outcome="needs_work", findings=[finding])
                if route == "independent-defect":
                    approval["findings"].append(independent)
                    label = {
                        "python": "from units import unit_label\ndef exercise(): unit_label()",
                        "observations": [
                            {
                                "id": "label",
                                "action": "exercise",
                                "file": "units.py",
                                "function": "unit_label",
                                "path": [],
                                "select": "first",
                                "expected_json": json.dumps("units/s"),
                            }
                        ],
                    }
                    observed = asyncio.run(
                        request(
                            args._public_test_bridge, "label", label, finding_number=2
                        )
                    )
                    assert (
                        observed["status"] == "failed"
                        and observed["checks"][0]["actual"] == "units"
                    )
                    approval["finding_dispositions"].append(
                        {**direct("reviewer/review-2/label/label"), "finding": 2}
                    )
            disposition["evidence"] = ["reviewer/review-2/ordinary/value"]
        if folder.name == "review-2" and route not in (
            "omitted",
            "static",
            "bad-fixture",
            "independent-defect",
        ):
            choices = [("ordinary", 1)]
            if route in ("repair", "matched", "no-source"):
                choices.append(("doubled", 2))
            for tag, scale in choices:
                selection = {
                    "python": "from units import quantity\ndef exercise(scale, x):\n    quantity(x, scale=scale)",
                    "inputs": {"scale": scale, "x": 3},
                    "observations": [
                        {
                            "id": "value",
                            "action": "exercise",
                            "file": "units.py",
                            "function": "quantity",
                            "select": "first",
                            "path": [],
                            "expected_json": str(3 * scale),
                        }
                    ],
                }
                if route == "corrected-fixture":
                    selection["replaces_unverified"] = {
                        "attempt": 2,
                        "request_id": "invalid",
                        "reason": "Execute the actual public operation.",
                    }
                record = asyncio.run(
                    request(
                        args._public_test_bridge,
                        tag,
                        selection,
                        condition=None
                        if route in ("source-only", "unrelated", "corrected-fixture")
                        else "scale",
                    )
                )
                assert record["kind"] == "selected_public_tests"
                physical.append((folder.name, tag, record["checks"][0]["actual"]))
        if route == "unrelated":
            disposition["evidence"].append("owner/2/ping/health")
            check = json.loads((cwd / task["finding_evidence"]["file"]).read_text())[
                "checks"
            ]
            assert check["owner/2/ping/health"]["status"] == "passed"
        if (
            route in ("matched", "repair", "missing-pair", "no-source")
            or route == "downgrade"
            and folder.name == "review-2"
        ):
            disposition.update(
                kind="dispatch",
                rationale="The same public call honors the scale argument.",
                evidence=[] if route == "no-source" else ["candidate:units.py#L2"],
                contrasts=[pair],
            )
        if folder.name == "review-3":
            opened = task["revision_review"]["open_finding_evidence"][finding]
            assert opened["requires_dispatch"] and opened["conditions"] == ["scale"]
            if route == "repair":
                assert opened["required_contrasts"] == [pair]
                index = json.loads(
                    (cwd / task["finding_evidence"]["file"]).read_text()
                )["checks"]
                assert (
                    index[pair["control"]]["actual"] == 3
                    and index[pair["contrast"]]["actual"] == 6
                )
        if folder.name == "review-2" and route in ("repair", "independent-defect"):
            red_ref = (
                pair["contrast"]
                if route == "repair"
                else "reviewer/review-2/label/label"
            )
            approval["red_attributions"] = [product_red(red_ref)]
        signed.append(approval)
        return approval, None, {}

    monkeypatch.setattr(project_owner, "_turn", turn)

    def run():
        return owners.sh(
            project,
            capsys,
            gid,
            "run",
            "--implementation",
            "codex",
            "original-owner",
            "high",
            "--public-test-config",
            str(policy),
        )

    def review():
        return owners.sh(
            project,
            capsys,
            gid,
            "review",
            "--seat",
            "codex",
            "independent",
            "high",
            "--timeout",
            "20",
        )

    run()
    review()
    delivered = run()["candidate"]
    second = review()["review"]
    expected = {
        "static": "approved",
        "matched": "approved",
        "repair": "needs_work",
    }.get(route, "unverified")
    if route == "corrected-fixture":
        expected = "approved"
    elif route == "independent-defect":
        expected = "needs_work"
    assert second["outcome"] == expected, second
    if route in ("bad-fixture", "corrected-fixture", "independent-defect"):
        tests = second["reviewer_public_tests"]
        ref = tests["requests"][0]
        assert (ref["observed_status"], ref["raw_status"]) == ("unverified", "failed")
        retained = project_owner.reviewer_counterexamples([second])
        assert [entry["request_id"] for _, entry in retained.values()] == (
            ["label"] if route == "independent-defect" else []
        )
        if route == "corrected-fixture":
            assert tests["superseded"] == ["invalid"]
        if route == "independent-defect":
            assert second["finding_assessment"]["rows"][0]["status"] == "unverified"
            assert (
                "The registered output label is missing its suffix."
                in second["findings"]
            )
    assert json.loads(Path(second["receipt"]).read_bytes())["result"] == signed[-1]
    assert (
        second["finding_assessment"]["rows"][0]["status"]
        == {"needs_work": "failed", "approved": "verified", "unverified": "unverified"}[
            "unverified" if route == "independent-defect" else expected
        ]
    )
    if route == "downgrade":
        # The incomplete measured pair has no eligible partner. Preserve the
        # accepted delivery and open condition instead of dispatching the owner.
        held = run()
        assert (
            held["candidate"] == delivered and held["review"]["outcome"] == "unverified"
        )
        assert held["review"]["finding_assessment"]["rows"][0]["requires_dispatch"]
        assert held["review"]["binding_correction"]["dispatched"] is False
    if route == "repair":
        assert run()["candidate"] != delivered
        third = review()["review"]
        assert third["outcome"] == ("approved" if route == "repair" else "unverified")
        assert third["finding_assessment"]["rows"][0]["requires_dispatch"]
    if route == "repair":
        assert physical == [("review-2", "ordinary", 3), ("review-2", "doubled", 3)]
