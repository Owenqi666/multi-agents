"""Normal integration review/accept must qualify the frozen member criteria against real runs."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest
import test_task_workflow_cli as helpers
from test_integration_cli import show
from test_integration_verification_cli import (
    _arguments,
    _integration,
    _review_arguments,
    _test_arguments,
)

from multi_agent.cli.acceptance_evidence import (
    check_plan,
    ledger,
    permits_extension,
)
from multi_agent.cli.review_inputs import load_review_input
from multi_agent.cli.snapshot import materialize_review_input
from multi_agent.core.task_execution import task_execution_json
from multi_agent.store.integration_store import IntegrationStore

workflow = helpers.workflow


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.mark.parametrize(
    "case", ["passed", "red", "partial", "required-missing", "mixed", "supplement"]
)
def test_normal_cli_qualifies_missing_partial_and_executed_behavior(workflow, case):
    red = case == "red"
    partial = case in ("partial", "supplement")
    eligible = case == "passed"
    helpers.configure(
        workflow.executables["claude"],
        acceptance_criteria=[
            "Resolve both bare and qualified references."
            if partial
            else "Return the upper-case public name for a bare input."
        ],
    )
    (workflow.repository / "frontend/feature.py").write_text(
        "def public_name(value):\n"
        "    entry = {'hello': 'HELLO', 'pkg': {'hello': 'PKG.HELLO'}}\n"
        "    for component in value.split('.'):\n"
        "        entry = entry[component]\n"
        "    return entry\n"
    )
    helpers.git(workflow.repository, "add", "frontend/feature.py")
    helpers.git(workflow.repository, "commit", "-qm", "public API fixture")
    workflow.baseline = helpers.git(workflow.repository, "rev-parse", "HEAD")
    integration = _integration(workflow)
    iid = integration["integration_id"]
    head = integration["candidate"]["commit"]
    rows = show(workflow, integration)["acceptance_criteria"]
    assert len(rows) >= 2
    test_bin = workflow.base / "bin" / "codex-gate-test"
    test_bin.write_text(
        f"#!{sys.executable}\n" + (helpers.FAKES / "test_cli.py").read_text()
    )
    test_bin.chmod(0o755)
    helpers.successful(*_test_arguments(workflow, integration, test_bin, "gate-test"))
    reviewers = {
        provider: helpers.executable(
            workflow,
            provider,
            "review",
            report={
                "summary": "Reviewed source",
                "findings": [],
                "criterion_assessments": [],
            },
        )
        for provider in ("codex", "claude")
    }

    def review(label, *args, code=0):
        return helpers.successful(
            *_review_arguments(workflow, integration, reviewers, label),
            "--no-auto-rework",
            *args,
            code=code,
        )["review"]

    def accept(r):
        return helpers.module_cli(
            *_arguments(workflow, "accept", integration, "--review", r["round_id"])
        )

    legacy = None
    if eligible:
        helpers.configure(
            reviewers["codex"],
            report={"summary": "Original independent review", "findings": []},
        )
        legacy = review("legacy")
        assert legacy["current_eligible"]
        with IntegrationStore.open_readonly(workflow.database) as store:
            archived = load_review_input(store, legacy["snapshot_id"])
            assert archived.version == 1
            legacy_bytes = task_execution_json(archived.to_dict()).encode()
        helpers.configure(
            reviewers["codex"],
            report={"summary": "Review", "findings": [], "criterion_assessments": []},
        )
    missing = review("missing", "--require-acceptance-evidence", code=1)
    assert (
        missing["assessment"]["status"] == "ready" and not missing["current_eligible"]
    )
    assert [r["status"] for r in missing["acceptance_evidence"]["rows"]] == [
        "unverified"
    ] * len(rows)
    refused = accept(missing)
    assert refused.returncode and rows[0]["text"] in refused.stderr
    if legacy:
        assert accept(legacy).returncode != 0
        with IntegrationStore.open_readonly(workflow.database) as store:
            assert (
                task_execution_json(
                    load_review_input(store, legacy["snapshot_id"]).to_dict()
                ).encode()
                == legacy_bytes
            )

    # A deterministic external process observes the return value of a callable fixture;
    # no provider or model decides pass/fail. Registration precedes this execution.
    script = workflow.base / "observe.py"
    script.write_text(
        "import json,sys,subprocess\n"
        "p='frontend/feature.py';ns={}\n"
        "src=subprocess.check_output(['git','-C',sys.argv[3],'show',sys.argv[1]+':'+p])\n"
        "exec(compile(src,p,'exec'),ns);calls=[]\n"
        "def trace(frame,event,arg):\n"
        " if event=='return' and frame.f_code is ns['public_name'].__code__:calls.append(arg)\n"
        " return trace\n"
        "sys.settrace(trace); ns['public_name']('hello');sys.settrace(None);value,=calls\n"
        "e=dict(action='public call',candidate_file=p,function='public_name',select='first',path=[],observations=len(calls))\n"
        "checks=[dict(name='public-call',expected=sys.argv[2],actual=value,passed=value==sys.argv[2],observation=e)]\n"
        "if sys.argv[4] in ('mixed','red') and 'qualified_reference' not in ns:\n"
        " checks.append(dict(name='unrun-public-node',kind='unverified',reason='no selected public call observed'))\n"
        "print(json.dumps(dict(kind='behavior',candidate=sys.argv[1],passed=value==sys.argv[2],checks=checks)))\n"
        "raise SystemExit(0 if value==sys.argv[2] else 1)\n"
    )
    expected = "hello" if red else "HELLO"
    digest_probe = digest(script)
    scenario = {"id": "public-call", "probe_sha256": digest_probe, "expected": expected}
    plan = {
        "version": 1,
        "integration_id": iid,
        "candidate": head,
        "scenarios": [scenario],
        "rows": [
            {
                **r,
                "coverage": "partial" if case == "supplement" else "complete",
                "obligations": [
                    {
                        "id": "call",
                        "text": "Compare a public call to its frozen expectation",
                        "scenarios": ["public-call"],
                    }
                ],
            }
            for r in rows
        ],
    }
    if red:
        plan["scenarios"].append(
            {"id": "untested", "probe_sha256": digest_probe, "expected": True}
        )
        plan["rows"][0]["obligations"][0]["scenarios"].append("untested")
    plan["required_probes"] = [digest_probe] + (
        ["e" * 64] if case == "required-missing" else []
    )
    file = workflow.base / "criteria.json"
    file.write_text(json.dumps(plan))
    registered = helpers.successful(
        *_arguments(workflow, "register-acceptance", integration, "--plan", file)
    )
    assert registered["acceptance_criteria"] == rows
    # The same observation is explicitly registered as supporting both members.
    output = workflow.base / "public-run.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(script),
            head,
            expected,
            str(workflow.repository),
            case,
        ],
        capture_output=True,
        check=False,
    )
    assert proc.returncode == int(red)
    output.write_bytes(proc.stdout)
    raw = json.loads(output.read_bytes())
    packet = {
        **raw,
        "probe_sha256": digest_probe,
        "result_sha256": digest(output),
        "exit_code": proc.returncode,
        "acceptance_coverage": {
            "version": 1,
            "integration_id": iid,
            "plan_sha256": registered["plan_sha256"],
            "executions": [
                {
                    "probe_sha256": digest_probe,
                    "sha256": digest(output),
                    "path": str(output),
                }
            ],
        },
    }
    evidence = workflow.base / "behavior.json"
    evidence.write_text(json.dumps(packet))
    signed = [
        {
            **{k: r[k] for k in ("task_run_id", "task_hash", "ordinal")},
            "coverage": "partial" if partial else "complete",
            "covered": "The bare public name was called and its actual return observed.",
            "missing": ["qualified reference resolution never exercised"]
            if partial
            else [],
            "scenarios": r["obligations"][0]["scenarios"],
        }
        for r in plan["rows"]
    ]
    for executable in reviewers.values():
        helpers.configure(
            executable,
            report={
                "summary": "Independent review",
                "findings": [],
                "criterion_assessments": signed,
            },
        )
    # Reuse the independently signed empty measurement on a first-stage gap.
    parent = (
        ["--supplement-acceptance", missing["round_id"]]
        if case in ("passed", "required-missing")
        else []
    )
    result = review(
        "observed", *parent, "--behavior-evidence", evidence, code=0 if eligible else 1
    )
    if parent:
        assert (
            result["behavior_evidence"]["prior_criterion_review"]["round_id"]
            == missing["round_id"]
        )
        assert missing["acceptance_evidence"]["observations"] == []
        assert (
            len(result["behavior_evidence"]["acceptance_coverage"]["executions"]) == 1
        )
    assert (
        result["assessment"]["status"] == "ready"
        and result["current_eligible"] is eligible
    )
    evidence.unlink()
    output.unlink()
    viewed = show(workflow, integration)
    readings = viewed["reviews"][-1]["acceptance_evidence"]
    assert readings == result["acceptance_evidence"]
    assert {r["status"] for r in readings["rows"]} == (
        {"failed"} if red else {"unverified"} if partial else {"passed"}
    )
    if red:
        assert readings["rows"][0]["missing"] == ["untested"] and readings["rows"][0][
            "failed"
        ] == ["public-call"]
    with IntegrationStore.open_readonly(workflow.database) as store:
        snapshot = load_review_input(store, result["snapshot_id"])
    workspace = workflow.base / "replay-criteria"
    # Both ordinary and supplementary rounds use the version pinned at dispatch.
    # Older rounds keep their original prompt and materialized input.
    from multi_agent.cli import runner
    from multi_agent.cli.prompt import (
        ACCEPTANCE_SCENARIO_INDEX,
        ACCEPTANCE_SCENARIO_SIGNOFF,
    )

    assert result["prompt_template_version"] == "integration-review-v5"
    version, prompt = runner._review_protocol(snapshot)
    assert version == result["prompt_template_version"]
    assert ACCEPTANCE_SCENARIO_SIGNOFF in prompt
    log_dir = Path(result["execution"]["seat-1"]["1"]["log_dir"])
    native = next(
        f for f in log_dir.glob("codex-*.jsonl") if "environment" not in f.name
    )
    with native.open() as stream:
        sent = next(
            message["params"]["input"][0]["text"]
            for line in stream
            if (message := json.loads(line).get("message", {})).get("method")
            == "turn/start"
        )
    assert sent == prompt
    assert (
        "another criterion" in prompt and "identical registered obligations" in prompt
    )
    for legacy in ("integration-review-v3", "integration-review-v4"):
        version, old_prompt = runner._review_protocol(snapshot, frozen_version=legacy)
        expected = prompt.replace(ACCEPTANCE_SCENARIO_INDEX, "")
        if legacy == "integration-review-v3":
            expected = expected.replace(ACCEPTANCE_SCENARIO_SIGNOFF, "")
        assert version == legacy and old_prompt == expected
    assert ACCEPTANCE_SCENARIO_INDEX in sent
    dispatched = next(
        item["payload"]
        for item in helpers.records(workflow.base / "review-wire.jsonl")
        if item["kind"] == "review-input"
        and item["payload"]["snapshot_id"] == snapshot.snapshot_id
    )
    materialize_review_input(snapshot, workspace)
    technical = json.loads((workspace / "review-input.json").read_bytes())[
        "acceptance_evidence"
    ]
    for row, original in zip(
        dispatched["acceptance_evidence"]["rows"], technical["rows"], strict=True
    ):
        assert row.pop("registered_scenario_ids") == list(
            dict.fromkeys(
                s["id"] for o in original["obligations"] for s in o["scenarios"]
            )
        )
        assert row == original
    assert technical["observations"] == readings["observations"]
    if case == "partial":
        assert technical["passed"] and all(
            r["measured_status"] == "passed" for r in readings["rows"]
        )
    decision = accept(result)
    assert bool(decision.returncode) is not eligible
    if red:
        assert "untested" in decision.stderr
    if partial:
        assert "qualified reference resolution never exercised" in decision.stderr
    if case == "required-missing":
        assert "required probe " + "e" * 64 + " unverified" in decision.stderr
    if case in ("red", "mixed"):
        actual = readings["required_probes"][0]
        assert actual["status"] == ("failed" if red else "unverified")
        assert actual["unverified"] == [
            {"name": "unrun-public-node", "reason": "no selected public call observed"}
        ]
        assert actual["passed_checks"] == int(not red) and actual[
            "failed_checks"
        ] == int(red)

    if case == "supplement":
        extra_script = workflow.base / "qualified.py"
        extra_script.write_text(
            script.read_text()
            .replace("('hello')", "('pkg.hello')")
            .replace("name='public-call'", "name='qualified-call'")
            .replace(
                "print(json.dumps",
                "checks.append({**checks[0], 'name': 'second-registration'})\nprint(json.dumps",
            )
        )
        extra = {
            "id": "qualified-call",
            "probe_sha256": digest(extra_script),
            "expected": "PKG.HELLO",
        }
        plan["scenarios"].extend([extra, {**extra, "id": "second-registration"}])
        plan["required_probes"].append(extra["probe_sha256"])
        for r in plan["rows"]:
            r["coverage"] = "joint"
            r["obligations"][0]["scenarios"].extend(
                [extra["id"], "second-registration"]
            )
        file.write_text(json.dumps(plan))
        registration = helpers.successful(
            *_arguments(workflow, "register-acceptance", integration, "--plan", file)
        )
        # The prior files have already been deleted. Only the first signed snapshot can supply its measurement.
        pending = review(
            "no-new-receipt", "--supplement-acceptance", result["round_id"], code=1
        )
        assert not pending["current_eligible"]
        assert all(
            r["status"] == "unverified" for r in pending["acceptance_evidence"]["rows"]
        )
        assert "qualified-call" in accept(pending).stderr
        first_observation = next(
            v for v in technical["observations"] if v.get("id") == "public-call"
        )
        assert first_observation in pending["acceptance_evidence"]["observations"]
        assert (
            pending["behavior_evidence"]["prior_criterion_review"]["snapshot_id"]
            == result["snapshot_id"]
        )
        proc = subprocess.run(
            [
                sys.executable,
                str(extra_script),
                head,
                extra["expected"],
                str(workflow.repository),
                "supplement",
            ],
            capture_output=True,
            check=True,
        )
        new_output = workflow.base / "qualified.json"
        new_output.write_bytes(proc.stdout)
        new_packet = {
            **json.loads(proc.stdout),
            "exit_code": proc.returncode,
            "probe_sha256": extra["probe_sha256"],
            "result_sha256": digest(new_output),
            "acceptance_coverage": {
                "version": 1,
                "integration_id": iid,
                "plan_sha256": registration["plan_sha256"],
                "executions": [
                    {
                        "probe_sha256": extra["probe_sha256"],
                        "sha256": digest(new_output),
                        "path": str(new_output),
                    }
                ],
            },
        }
        evidence.write_text(json.dumps(new_packet))
        # The old reviewer still describes the bare case only, even after the new executable returned.
        unsigned = review(
            "still-partial",
            "--supplement-acceptance",
            pending["round_id"],
            "--behavior-evidence",
            evidence,
            code=1,
        )
        assert (
            not unsigned["current_eligible"]
            and "qualified reference resolution never exercised"
            in accept(unsigned).stderr
        )
        components = unsigned["behavior_evidence"]["component_evidence"]
        assert [p["repair_check_slice"] for p in components] == [[0, 1], [1, 3]]
        assert [
            s["status"]
            for s in unsigned["acceptance_evidence"]["rows"][0]["obligations"][0][
                "scenarios"
            ]
        ] == ["passed", "passed", "passed"]
        for reviewer in reviewers.values():
            both = [
                {
                    **r,
                    "coverage": "complete",
                    "covered": "Both bare and qualified names were resolved and their public returns measured.",
                    "missing": [],
                    "scenarios": ["public-call", "qualified-call"],
                }
                for r in signed
            ]
            helpers.configure(
                reviewer,
                report={
                    "summary": "Reviewed complementary observed cases",
                    "findings": [],
                    "criterion_assessments": both,
                },
            )
        new_output.unlink()
        evidence.unlink()
        complete = review("jointly-reviewed")
        assert complete["current_eligible"] and accept(complete).returncode == 0
        reviewed = complete["acceptance_evidence"]
        assert reviewed["passed"] and first_observation in reviewed["observations"]
        assert all(
            next(iter(row["scenario_substitutions"].values()))["second-registration"][
                "represented_by"
            ]
            == "qualified-call"
            for row in reviewed["rows"]
        )
        assert all(
            r["text"] == "Resolve both bare and qualified references."
            and r["review_required"] == "joint"
            and r["status"] == "passed"
            for r in reviewed["rows"]
        )
        assert all(item["status"] == "passed" for item in reviewed["required_probes"])


def test_registration_distinguishes_checks_with_the_same_name_on_different_probes():
    from multi_agent.core.acceptance_witnesses import substitutes
    from multi_agent.core.behavior_history import _registered_scenarios, review_verdict

    a, b = "a" * 64, "b" * 64
    criterion = {
        "task_run_id": "t",
        "ordinal": 1,
        "task_hash": "c" * 64,
        "text": "Ready",
    }
    first = {"id": "status", "probe_sha256": a, "expected": True}
    other = {**first, "id": "api", "check_name": "status", "probe_sha256": b}
    row = {
        **criterion,
        "coverage": "joint",
        "obligations": [
            {
                "id": "both",
                "text": "Both paths are ready",
                "scenarios": ["status", "api"],
            }
        ],
    }
    plan = {
        "version": 1,
        "integration_id": "i",
        "candidate": "e" * 40,
        "rows": [row],
        "scenarios": [first, other],
    }

    def register(item):
        return check_plan(
            {**plan, "scenarios": [first, item]}, "i", plan["candidate"], [criterion]
        )

    assert register(other) == plan
    for change in (
        {"check_name": "  "},
        {"check_name": True},
        {"probe_sha256": a},
        {"id": "status"},
    ):
        with pytest.raises(ValueError):
            register({**other, **change})
    assert not permits_extension(plan, register({**other, "check_name": "later"}))

    def measure(probe):
        return {
            "id": "status",
            "probe_sha256": probe,
            "result_sha256": "f" * 64,
            "expected": True,
            "actual": True,
            "passed": True,
            "observation": {
                "public_test": "x",
                "file_sha256": "1" * 64,
                "phase_results": [],
                "pytest_exit": 0,
            },
        }

    left, right = measure(a), measure(b)
    for values in (
        [left],
        [right],
        [left, {**right, "id": "api"}],
        [left, {**right, "actual": 1}],
    ):
        assert not ledger(plan, [criterion], values)["passed"]
    gate = ledger(plan, [criterion], [left, right])
    assert gate["passed"] and gate["observations"] == [left, right]
    assert [x["id"] for x in gate["rows"][0]["obligations"][0]["scenarios"]] == [
        "status",
        "api",
    ]
    packet = {
        "candidate": plan["candidate"],
        "acceptance_coverage": {
            "plan_sha256": gate["plan_sha256"],
            "integration_id": "i",
            "executions": [{"probe_sha256": p, "sha256": "f" * 64} for p in (a, b)],
        },
    }
    assert not substitutes(gate, gate["rows"][0], {"status"}, packet)
    gap = {
        "candidate": plan["candidate"],
        "probe_sha256": b,
        "passed": True,
        "exit_code": 0,
        "checks": [
            {"name": "control", "passed": True},
            {"name": "status", "kind": "unverified", "reason": "no fixture"},
        ],
    }
    assert review_verdict(gap, None) is True
    assert review_verdict(gap, gate) is None
    assert review_verdict({**gap, "probe_sha256": "d" * 64}, gate) is True
    # Report both plan IDs when the next candidate lacks both scenarios.
    cases = _registered_scenarios(plan)
    assert {item.name for item in cases} == {"status", "api"}
    assert cases == _registered_scenarios(
        {
            **plan,
            "scenarios": [first, {**other, "id": "web"}],
            "rows": [
                {
                    **row,
                    "obligations": [
                        {**row["obligations"][0], "scenarios": ["status", "web"]}
                    ],
                }
            ],
        }
    )


def test_wrong_identity_and_incomplete_scope_never_gain_credit(tmp_path):
    c = {
        "task_run_id": "first",
        "ordinal": 1,
        "task_hash": "a" * 64,
        "text": "Two required behaviors",
    }
    sc = {"id": "runtime", "probe_sha256": "b" * 64, "expected": True}
    row = {
        **c,
        "coverage": "partial",
        "obligations": [{"id": "one", "text": "first half", "scenarios": ["runtime"]}],
    }
    plan = {
        "version": 1,
        "integration_id": "integration",
        "candidate": "c" * 40,
        "rows": [row],
        "scenarios": [sc],
    }
    assert check_plan(plan, "integration", "c" * 40, [c]) == plan
    for wrong in [
        {"task_hash": "e" * 64},
        {"ordinal": 2},
        {"task_run_id": "second"},
        {"text": "one half"},
    ]:
        with pytest.raises(ValueError, match="frozen member"):
            check_plan(
                {**plan, "rows": [{**row, **wrong}]}, "integration", "c" * 40, [c]
            )
    values = [{**sc, "passed": True, "actual": True, "result_sha256": "d" * 64}]
    assert ledger(plan, [c], values)["rows"][0]["status"] == "unverified"
    assert not permits_extension(
        plan, {**plan, "rows": [{**row, "coverage": "complete"}]}
    )
    assert not permits_extension(
        plan, {**plan, "scenarios": [{**sc, "expected": False}]}
    )
    extra = {**sc, "id": "negative", "expected": False}
    more = {
        **row,
        "coverage": "complete",
        "obligations": [
            {**row["obligations"][0], "scenarios": ["runtime", "negative"]}
        ],
    }
    assert permits_extension(plan, {**plan, "scenarios": [sc, extra], "rows": [more]})
    # An unrelated result with an identical label or index is ineligible.
    full = {**plan, "rows": [{**row, "coverage": "complete"}]}
    for field, value in [("probe_sha256", "f" * 64), ("expected", 1)]:
        assert (
            ledger(full, [c], [{**values[0], field: value}])["rows"][0]["status"]
            == "unverified"
        )
    assert (
        ledger(full, [c], [{**values[0], "actual": 1}])["rows"][0]["status"] == "failed"
    )


def test_registered_command_reuses_the_verified_suite_bytes_and_exit(tmp_path):
    from multi_agent.cli.acceptance_evidence import _runtime_witness
    from multi_agent.cli.task_context import _json_bytes
    from multi_agent.core.review_input import ExecutedCommand, ExecutedLog

    candidate = "d" * 40
    manifest = {
        "candidate": candidate,
        "qualified": True,
        "command": {"name": "public", "executable": "python", "args": ["smoke.py"]},
        "actual_result": {"exit_code": 0},
    }
    stdout = ExecutedLog(content=b"registered result\n")
    command = ExecutedCommand(
        manifest=manifest, stdout=stdout, stderr=ExecutedLog(content=b"")
    )
    test_hash = "b" * 64
    observation = {
        "mode": "verified_registered_receipt",
        "registered_command": "public",
        "argv": ["python", "smoke.py"],
        "exit_code": 0,
        "workbench_stdout_sha256": stdout.sha256,
        "stdout_sha256": stdout.sha256,
        "test_evidence_hash": test_hash,
        "manifest_sha256": hashlib.sha256(_json_bytes(manifest)).hexdigest(),
    }
    row = {"observation": observation, "actual": 0, "expected": 0, "passed": True}
    assert _runtime_witness(row, tmp_path, candidate, (command,), test_hash)
    # Two individually valid receipts cannot form a single observation by
    # borrowing the public output of a different registered command.
    public = ExecutedLog(
        content=b'PUBLIC_BEHAVIOR={"actual":0,"expected":0,"passed":true}\n'
    )
    other = ExecutedCommand(manifest={}, stdout=public, stderr=ExecutedLog(content=b""))
    combined = {
        **row,
        "observation": {**observation, "command_stdout_sha256": public.sha256},
    }
    assert not _runtime_witness(
        combined, tmp_path, candidate, (command, other), test_hash
    )
    unnamed = {**combined, "observation": dict(combined["observation"])}
    del unnamed["observation"]["registered_command"]
    assert not _runtime_witness(
        unnamed, tmp_path, candidate, (command, other), test_hash
    )
    for mismatch in [
        {"registered_command": "other"},
        {"argv": ["other"]},
        {"stdout_sha256": "a" * 64},
        {"workbench_stdout_sha256": "a" * 64},
        {"manifest_sha256": "b" * 64},
        {"test_evidence_hash": "a" * 64},
        {"exit_code": 1},
        {"mode": "static"},
    ]:
        assert not _runtime_witness(
            {**row, "observation": {**observation, **mismatch}},
            tmp_path,
            candidate,
            (command,),
            test_hash,
        )


def test_pytest_phases_require_observed_non_xfailed_calls(tmp_path):
    from multi_agent.cli.acceptance_evidence import _runtime_witness

    path = tmp_path / "test_public.py"
    path.write_text("def test_form():\n    assert True\n")
    helpers.git(tmp_path, "init", "-q")
    helpers.git(tmp_path, "add", path.name)
    helpers.git(
        tmp_path,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=test@localhost",
        "commit",
        "-qm",
        "frozen public test",
    )
    candidate = helpers.git(tmp_path, "rev-parse", "HEAD")
    complete = {"setup": "passed", "call": "passed", "teardown": "passed"}
    obs = {
        "public_test": "test_public.py::test_form",
        "file_sha256": digest(path),
        "pytest_exit": 0,
        "phase_results": [complete],
    }
    row = {"expected": "passed", "actual": "passed", "passed": True, "observation": obs}
    assert _runtime_witness(row, tmp_path, candidate, ())
    for phases in [
        {**complete, "call": "unverified"},
        {**complete, "wasxfail": "expected issue"},
        {"call": "passed", "setup": "passed"},
        {"setup": "passed", "teardown": "passed"},
        {"call": "passed", "teardown": "passed"},
    ]:
        assert not _runtime_witness(
            {**row, "observation": {**obs, "phase_results": [phases]}},
            tmp_path,
            candidate,
            (),
        )


def test_coverage_judgment_cannot_move_between_member_cards_or_scenarios():
    from multi_agent.core.acceptance_assessment import adjudicate

    source = {
        "task_run_id": "A",
        "task_hash": "a" * 64,
        "ordinal": 1,
        "text": "Observe the public operation",
        "obligations": [{"scenarios": [{"id": "operation"}]}],
        "status": "passed",
        "failed": [],
        "missing": [],
    }
    other = {**source, "task_run_id": "B", "task_hash": "b" * 64}
    tech = {"passed": True, "rows": [source, other]}

    def statement(row):
        return {
            **{k: row[k] for k in ("task_run_id", "task_hash", "ordinal")},
            "coverage": "complete",
            "covered": "operation returned the registered value",
            "scenarios": ["operation"],
            "missing": [],
        }

    first, second = statement(source), statement(other)

    def run(items):
        return adjudicate(
            tech, {"reviewer": {"criterion_assessments": items}}, ("reviewer",)
        )

    assert run([first, second])["passed"]
    for wrong in [
        {**second, "task_hash": source["task_hash"]},
        {**second, "scenarios": ["different"]},
        {**second, "covered": ""},
    ]:
        result = run([first, wrong])
        assert [row["status"] for row in result["rows"]] == ["passed", "unverified"]
        assert not result["passed"]
    assert not run([])["passed"]


def test_supplement_cannot_drop_the_source_of_an_earlier_measurement():
    from multi_agent.cli.acceptance_supplement import supplement
    from multi_agent.core.task_execution import task_execution_hash

    plan = {
        "version": 1,
        "integration_id": "current",
        "candidate": "a" * 40,
        "rows": [],
        "scenarios": [],
    }
    prior = {"plan": plan, "plan_sha256": task_execution_hash(plan), "observations": []}
    signed = {**prior, "independently_reviewed": True}
    with pytest.raises(ValueError, match="new registered observation"):
        supplement(prior, None, signed, plan, None, [], round_id="r", snapshot_id="s")
    prior["observations"] = [{"id": "earlier-proof"}]
    with pytest.raises(ValueError, match="new registered observation"):
        supplement(
            prior,
            None,
            signed,
            plan,
            {"checks": ["new"]},
            [{"id": "new"}],
            round_id="r",
            snapshot_id="s",
        )
