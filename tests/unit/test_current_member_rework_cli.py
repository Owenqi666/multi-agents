"""A current owner can repair its rejected child with the original actor and exact test coordinates."""

import hashlib
import json
import sys
import time
from pathlib import Path
from textwrap import dedent

import test_integration_rework_cli as fixtures
import test_task_workflow_cli as cli
from test_integration_cli import create_args, show
from test_integration_verification_cli import (
    _arguments,
    _review_arguments,
    _test_arguments,
)

from multi_agent.core.review_input import repair_finding_hash

workflow = cli.workflow


def status_probe(directory):
    script = directory / "registered-probe.py"
    script.write_text(
        dedent("""\
        import argparse
        import json
        import subprocess
        from pathlib import Path

        parser = argparse.ArgumentParser()
        for name in ("repo", "candidate", "output"):
            parser.add_argument("--" + name, required=True)
        args = parser.parse_args()

        def blob(path):
            return subprocess.check_output(
                ["git", "-C", args.repo, "show", args.candidate + ":" + path], text=True
            )

        def check(name, expected, actual):
            return dict(kind="behavior", name=name, expected=expected, actual=actual,
                        passed=(actual == expected))

        # This fixture exports a literal string. Measure its value, including spelling.
        declaration = blob("frontend/status.js").strip()
        prefix = "export const status = "
        assert declaration.startswith(prefix) and declaration.endswith(";")
        status = json.loads(declaration[len(prefix):-1])
        retained = "/* retain the initial implementation's other change */"
        checks = [check("exported-status", "ready", status),
                  check("sibling-content", [retained], blob("frontend/other.js").splitlines())]
        passed = all(row["passed"] for row in checks)
        Path(args.output).write_text(json.dumps(
            dict(candidate=args.candidate, passed=passed, checks=checks)
        ))
        raise SystemExit(0 if passed else 1)
    """)
    )
    return {
        "stage_id": "status-public",
        "argv": [sys.executable, str(script)],
        "sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
    }


def test_second_repair_stays_on_original_member_and_keeps_old_receipts(
    workflow, monkeypatch
):
    test_bin = fixtures._structural_suite(workflow)
    members, writer, task_hash = fixtures._parallel_members(workflow)
    parent = cli.successful(*create_args(workflow, *members))
    cli.successful(*_test_arguments(workflow, parent, test_bin, "first-test"))
    cand = parent["candidate"]["commit"]
    reviewers = fixtures._reviewers(workflow, cand)
    first = cli.successful(
        *_review_arguments(workflow, parent, reviewers, "first-review"),
        "--no-auto-rework",
        code=1,
    )["review"]
    halfway = b'export const status = "waiting";\n'
    cli.configure(
        writer,
        dispatches=None,
        task_hash=task_hash,
        writes={fixtures._STATUS: halfway.hex()},
    )
    firstwork = cli.successful(
        *_arguments(
            workflow,
            "rework",
            parent,
            "--review",
            first["round_id"],
            "--defer-verification",
        )
    )
    middle = firstwork["revision"]
    assert (
        "rereview" not in firstwork
        and firstwork["retest"]["test"]["status"] == "succeeded"
    )
    issue = cli.blocking_report()
    issue["findings"][0].update(
        quote=halfway.decode().strip(), title="Waiting is not ready"
    )
    m = middle["candidate"]["commit"]
    cli.configure(reviewers["codex"], reports_by_candidate={m: issue})

    monkeypatch.syspath_prepend(str(cli.REPOSITORY / "scripts/workflow_benchmark"))
    import workbench as w
    import workbench_member as repair
    from workbench_behavior import run_behavior
    from workbench_recovery import review_evidence

    actor = firstwork["rework"]["request"]["requested_actor"]["decision"]["choice"]
    monkeypatch.setattr(
        repair, "SONNET", [actor[k] for k in ("provider", "model", "effort")]
    )
    monkeypatch.setattr(repair, "TERRA", ["codex", "model-1", "high"])

    probe = status_probe(workflow.base)
    test = firstwork["retest"]["test"]
    cap = test["required_commands"][0]
    entry = {
        "stage_id": "status-public",
        "stage_run_id": "stage-" + "a" * 32,
        "baseline": parent["target_baseline"],
        "leaves": [],
    }
    bench = w.Workbench(
        {
            "state_dir": workflow.base,
            "repo": workflow.repository,
            "workbench_src": cli.REPOSITORY,
            "python": sys.executable,
            "codex_bin": str(reviewers["codex"]),
            "claude_bin": str(reviewers["claude"]),
            "visible_command": [cap["executable"], *cap["args"]],
            "deadline_epoch": time.time() + 70,
            "behavior_probe": probe,
        }
    )
    bench.data = workflow.base
    bench.db = ["--database", workflow.database]
    bench.registry = [*bench.db, "--repository", bench.repo]
    bench.stages = [entry]
    # Old reviews can retain a stage-level failure. Reusing it for a new
    # source finding requires a measured target and a passing control.
    stage_failure = run_behavior(bench, entry["stage_id"], m, probe)
    red = Path(stage_failure["path"])
    stage_packet = json.loads(red.read_bytes())
    assert not stage_packet["passed"] and "repair_obligations" not in stage_packet
    second = cli.successful(
        *_review_arguments(workflow, middle, reviewers, "second-review"),
        "--no-auto-rework",
        "--behavior-evidence",
        red,
        code=1,
    )["review"]
    (finding,) = review_evidence(second)
    assert finding["id"] == issue["findings"][0]["id"]
    assert finding["quote"] == halfway.decode().strip()
    binding = {finding["id"]: repair_finding_hash(finding)}
    args = _arguments(
        workflow,
        "rework",
        middle,
        "--review",
        second["round_id"],
        "--continue-current",
        "--defer-verification",
        "--behavior-evidence",
        red,
    )
    wire = workflow.base / "implementation-wire.jsonl"
    prior_calls = cli.records(wire)
    for invocation in (args, args[:-2]):
        refusal = cli.successful(*invocation, code=1)["rework"]
        assert refusal["status"] == "user_decision"
        assert "finding-bound measured public counterexample" in refusal["reason"]

    control_only = run_behavior(
        bench,
        entry["stage_id"],
        m,
        {
            **probe,
            "finding_source_sha256": binding,
            "finding_observations": {finding["id"]: ["sibling-content"]},
            "control_observations": ["exported-status"],
        },
    )
    refusal = cli.successful(*args[:-1], control_only["path"], code=1)["rework"]
    assert "finding-bound" in refusal["reason"]
    assert cli.records(wire) == prior_calls
    original = show(workflow, middle)
    assert original["rework"]["rework_id"] == firstwork["rework"]["rework_id"]
    archived = next(
        r for r in original["reviews"] if r["round_id"] == second["round_id"]
    )
    assert (
        archived["verification"] == "verified"
        and archived["snapshot_id"] == second["snapshot_id"]
    )
    assert archived["behavior_evidence"] == stage_packet

    cli.configure(writer, writes={fixtures._STATUS: cli.FIXED_BYTES.hex()})
    bench.job["behavior_probe"] = {
        **probe,
        "finding_source_sha256": binding,
        "finding_observations": {finding["id"]: ["exported-status"]},
        "control_observations": ["sibling-content"],
    }
    plan, result = bench.resume_rejected(
        "p",
        entry,
        w.StageFailure(entry["stage_id"], m, middle["integration_id"], test, second),
    )
    assert plan == "p" and result == entry["acceptance"]["candidate"]["commit"]
    assert [r["label"] for r in bench.calls] == [
        "behavior",
        "behavior",
        "inspect-failure",
        "behavior",
        "current-rework",
        "behavior",
        "current-rereview",
        "accept-current",
    ]

    def returned(label):
        return json.loads(
            Path(
                next(row["stdout"] for row in bench.calls if row["label"] == label)
            ).read_bytes()
        )

    carry = returned("current-rework")
    assert (
        carry["rework"]["request"]["member"] == firstwork["rework"]["request"]["member"]
    )
    assert (
        carry["rework"]["request"]["requested_actor"]
        == firstwork["rework"]["request"]["requested_actor"]
    )
    assert carry["rework"]["result"]["delta"]["base"] == m
    assert carry["retest"]["test"]["candidate"] == carry["revision"]["candidate"]
    assert (
        show(workflow, parent)["rework"]["rework_id"]
        == firstwork["rework"]["rework_id"]
    )
    assert cli.successful(*args, code=1)["rework"]["status"] == "budget_exhausted"
    note = entry["current_repairs"][0]
    assert (
        not note["before"]["passed"]
        and note["after"]["passed"]
        and note["after"]["candidate"] == result
    )
    for phase, status_value in (("before", "waiting"), ("after", "ready")):
        packet = json.loads(Path(note[phase]["path"]).read_bytes())
        assert packet["finding_source_sha256"] == binding
        target, control = packet["checks"]
        assert (target["name"], target["expected"], target["actual"]) == (
            "exported-status",
            "ready",
            status_value,
        )
        assert target["passed"] == (phase == "after")
        assert control["name"] == "sibling-content" and control["passed"]
    assert (
        returned("current-rereview")["review"]["round_id"]
        == entry["acceptance"]["review_round_id"]
    )
    observed = next(
        f
        for f in carry["rework"]["request"]["findings"]
        if "host_behavior_observation" in f
    )
    supplied = json.loads(Path(note["before"]["path"]).read_bytes())
    assert observed["host_behavior_observation"] == supplied
    assert observed["repair_checks"] == supplied["checks"]
    assert bench.read_code_acceptance(entry, entry["baseline"]) == result
