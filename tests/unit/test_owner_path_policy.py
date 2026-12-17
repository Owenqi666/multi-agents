"""Check actual whole-task edits against the original Git rules, including checkpoints."""

import asyncio
import json
import sys
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_project_cli as projects
import test_task_workflow_cli as helpers
from test_integration_repair_rebase import _commit
from test_owner_recovery import interrupt_publication
from test_workspace_delivery import workspace as owner_workspace

from multi_agent.cli import (
    owner_selected_tests,
    project_owner,
    project_owner_work,
    task_inputs,
    workspaces,
)
from multi_agent.cli.main import main
from multi_agent.core.model_policy import MODEL

workflow = helpers.workflow
STATUS = "frontend/status.js"
OTHER = "frontend/other.js"
CODEX = {"provider": "codex", "default_model": MODEL, "default_effort": "medium"}
OTHER_PROVIDER = {**CODEX, "provider": "claude-code"}
OTHER_MODEL = {**CODEX, "default_model": "other"}


@pytest.mark.parametrize(
    "policy,permitted",
    [("explicit", False), ("default", False), ("unrelated", True), ("missing", True)],
)
def test_legacy_owner_helpers_require_identity_only_for_configured_paths(
    workflow, policy, permitted
):
    repo = workflow.repository
    path = repo / task_inputs.RULES_PATH
    if policy == "missing":
        path.unlink()
    else:
        workflow.rules["implementation"] = [
            dict(CODEX, paths=[STATUS if policy == "explicit" else OTHER])
        ]
        if policy == "default":
            workflow.rules["default_implementation"] = CODEX
        path.write_text(json.dumps(workflow.rules))
    helpers.git(repo, "commit", "-qam", "Check old owner helper")
    base = helpers.git(repo, "rev-parse", "HEAD")
    rules = task_inputs.freeze_project_rules(repo, base) if path.exists() else None
    with owner_workspace(repo, base, workflow.base / "writer") as (lease, record):
        (Path(record.root) / STATUS).write_bytes(helpers.FIXED_BYTES)
        if permitted:
            snapshot = workspaces.snapshot_owner_test_tree(
                lease, record, frozen_rules=rules
            )
            delivery = workspaces.freeze_owner_delivery(lease, record, "owner", ())
            assert delivery.tree == snapshot.tree
        else:
            with pytest.raises(workspaces.DeliveryRejected, match=STATUS):
                workspaces.freeze_owner_delivery(lease, record, "owner", ())
            with pytest.raises(workspaces.DeliveryRejected, match=STATUS):
                workspaces.snapshot_owner_test_tree(lease, record, frozen_rules=rules)


def _owner(workflow, capsys, monkeypatch, rules, *, default=None, strict=True):
    if strict:
        monkeypatch.delenv("MULTI_AGENT_PROFILE", raising=False)
    repo = workflow.repository
    config = dict(workflow.rules, implementation=rules)
    if default:
        config["default_implementation"] = default
    (repo / task_inputs.RULES_PATH).write_text(json.dumps(config))
    helpers.git(repo, "commit", "--allow-empty", "-qam", "Frozen path policy")
    workflow.baseline = helpers.git(repo, "rev-parse", "HEAD")
    data = workflow.base / "owner-data"
    goal = projects._confirm(
        capsys,
        (repo, workflow.baseline, data, (workflow.requirements,) * 2, None),
    )["goal_id"]

    def run(action="run", *extra, code=0):
        args = ["--data-dir", str(data), "project", "owner", action, goal]
        if action != "show":
            args += ["--codex-bin", str(workflow.executables["codex"]), *extra]
        actual = main(args)
        output = capsys.readouterr()
        assert actual == code, (output.out, output.err)
        return json.loads(output.out) if output.out else output.err

    return run


def _turn(path, status="delivered"):
    def implement(role, args, cwd, folder, prompt, schema, workspace):
        (cwd / path).write_bytes(helpers.FIXED_BYTES)
        return (
            {
                "status": status,
                "summary": "Changed status.",
                "support_requests": ["Check it."],
            },
            None,
            {},
        )

    return implement


@pytest.mark.parametrize(
    "rules,default,path,permitted",
    [
        ([dict(OTHER_PROVIDER, paths=[STATUS])], CODEX, STATUS, False),
        ([dict(OTHER_MODEL, paths=["frontend/**"])], None, STATUS, False),
        (
            [
                dict(CODEX, paths=["frontend/**"]),
                dict(OTHER_MODEL, paths=["**/STATUS.?s"]),
            ],
            None,
            STATUS,
            False,
        ),
        ([dict(CODEX, paths=[OTHER])], OTHER_PROVIDER, STATUS, False),
        ([dict(CODEX, paths=[OTHER])], None, STATUS, True),
        ([dict(OTHER_PROVIDER, paths=["frontend"])], None, STATUS, True),
        ([dict(OTHER_PROVIDER, paths=[OTHER])], CODEX, "frontend/*", True),
        (
            [
                dict(CODEX, paths=["frontend/**"]),
                dict(OTHER_MODEL, paths=[STATUS], allowed_models=["other", MODEL]),
            ],
            OTHER_PROVIDER,
            STATUS,
            True,
        ),
    ],
)
def test_owner_requires_every_matching_provider_and_model(
    workflow, capsys, monkeypatch, rules, default, path, permitted
):
    run = _owner(workflow, capsys, monkeypatch, rules, default=default)
    monkeypatch.setattr(project_owner, "_turn", _turn(path))
    result = run(code=0 if permitted else 1)
    assert result["implementation"]["effort"] == "ultra"
    assert result["implementation"]["provider"] == "codex"
    refs = helpers.git(
        workflow.repository, "for-each-ref", "refs/multi-agent/candidates"
    )
    if permitted:
        assert result["delivery_verified"] and result["candidate"] in refs
        assert result["attempts"][-1]["changed_paths"] == [path]
    else:
        assert (
            not result["candidate"] and not result["checkpoint_candidate"] and not refs
        )
        assert path in result["attempts"][-1]["summary"]
        assert (
            not Path(result["attempts"][-1]["receipt"])
            .with_name("publication.json")
            .exists()
        )


def test_support_cannot_publish_disallowed_checkpoint(workflow, capsys, monkeypatch):
    run = _owner(workflow, capsys, monkeypatch, [dict(OTHER_PROVIDER, paths=[STATUS])])
    monkeypatch.setattr(project_owner, "_turn", _turn(STATUS, "needs_support"))
    blocked = run(code=1)
    assert (
        not blocked["checkpoint_candidate"]
        and STATUS in blocked["attempts"][-1]["summary"]
    )


def test_support_adoption_and_continuation_cannot_hide_disallowed_changes(
    workflow, capsys, monkeypatch
):
    run = _owner(workflow, capsys, monkeypatch, [dict(OTHER_PROVIDER, paths=[STATUS])])
    monkeypatch.setattr(project_owner, "_turn", _turn(OTHER, "needs_support"))
    checkpoint = run()["checkpoint_candidate"]
    assert checkpoint
    repo = workflow.repository
    saved = helpers.git(repo, "for-each-ref", "refs/multi-agent/candidates")
    support = _commit(
        workflow, checkpoint, "outside-owner-scope", {STATUS: helpers.FIXED_BYTES}
    )
    with monkeypatch.context() as patch:
        patch.setattr(
            project_owner,
            "_turn",
            lambda *args: pytest.fail("adopted disallowed support"),
        )
        assert STATUS in run(
            "run", "--candidate", checkpoint, "--support-candidate", support, code=2
        )
    monkeypatch.setattr(project_owner, "_turn", _turn(STATUS))
    failed = run("run", "--candidate", checkpoint, code=1)
    assert failed["checkpoint_candidate"] == checkpoint and failed["candidate"] is None
    assert helpers.git(repo, "for-each-ref", "refs/multi-agent/candidates") == saved


@pytest.mark.parametrize("configured", [False, True])
@pytest.mark.parametrize("selected", [False, True])
def test_owner_test_snapshots_reject_disallowed_edits_before_execution(
    workflow, capsys, monkeypatch, configured, selected
):
    run = _owner(workflow, capsys, monkeypatch, [dict(OTHER_PROVIDER, paths=[STATUS])])
    extra = []
    if configured:
        policy = workflow.base / "registered.json"
        policy.write_text(
            json.dumps(
                {
                    "repo": str(workflow.repository),
                    "baseline": workflow.baseline,
                    "visible_command": [
                        workflow.rules["commands"]["test"]["executable"],
                        "-IB",
                        "checks/test.py",
                    ],
                    "deadline_epoch": time.time() + 60,
                    "protected_paths": ["checks"],
                    "forbidden_runtime_paths": [],
                }
            )
        )
        extra = ["--public-test-config", str(policy)]

    def unexpected(*args, **kwargs):
        pytest.fail("out-of-policy test input was executed")

    monkeypatch.setattr(project_owner_work, "_run_public_suite", unexpected)
    monkeypatch.setattr(
        "multi_agent.adapters.public_test_bridge.run_public_test", unexpected
    )
    monkeypatch.setattr(
        "multi_agent.cli.owner_selected_tests.run_selected_tests", unexpected
    )

    def transport(role, args, cwd, folder, prompt, schema, workspace):
        (cwd / STATUS).write_bytes(helpers.FIXED_BYTES)
        bridge = args._public_test_bridge
        assert bridge.selected_measure is not None
        if selected:
            measured = asyncio.run(bridge.selected_measure({"pytest": ["test.py"]}, 10))
            assert measured["kind"] == "rejected_public_selection"
            assert STATUS in measured["output"]
        else:
            suite = asyncio.run(bridge.measure("one", 10))
            assert suite["status"] == "unverified" and STATUS in suite["output"]
        (cwd / STATUS).write_bytes((workflow.repository / STATUS).read_bytes())
        return _turn(OTHER)(role, args, cwd, folder, prompt, schema, workspace)

    monkeypatch.setattr(project_owner, "_turn", transport)
    result = run("run", *extra)
    assert result["delivery_verified"] and result["attempts"][-1]["changed_paths"] == [
        OTHER
    ]


@pytest.mark.parametrize("status", ["delivered", "needs_support"])
def test_historical_owner_cannot_reuse_a_disallowed_checkpoint(
    workflow, capsys, monkeypatch, status
):
    run = _owner(workflow, capsys, monkeypatch, [dict(OTHER_PROVIDER, paths=[STATUS])])
    monkeypatch.setattr(project_owner, "_turn", _turn(STATUS, status))
    # Simulate the former publisher which ignored implementation rules.
    parse = task_inputs.parse_project_rules
    with monkeypatch.context() as patch:
        patch.setattr(
            task_inputs,
            "parse_project_rules",
            lambda raw: replace(parse(raw), implementation=()),
        )
        original = run()
    receipt = Path(original["attempts"][0]["receipt"])
    saved = receipt.read_bytes()
    shown = run("show")
    assert shown["checkpoint_candidate"] == original["checkpoint_candidate"]
    assert shown["delivery_verified"] is False and shown["workflow_outcome"] == "open"
    assert STATUS in shown["workflow_note"]
    assert STATUS in run(code=2)
    assert receipt.read_bytes() == saved


def test_owner_rules_do_not_constrain_the_independent_reviewer(
    workflow, capsys, monkeypatch
):
    run = _owner(
        workflow, capsys, monkeypatch, [dict(CODEX, paths=[STATUS])], strict=False
    )
    monkeypatch.setattr(project_owner, "_turn", _turn(STATUS))
    original = run()

    def review(*args):
        return {"summary": "Reviewed.", "outcome": "approved", "findings": []}, None, {}

    monkeypatch.setattr(project_owner, "_turn", review)
    assert (
        run("review", "--seat", "claude", "other", "high")["review"]["candidate"]
        == original["candidate"]
    )


@pytest.mark.parametrize(
    "provider,permitted", [("claude-code", True), ("codex", False)]
)
def test_legacy_owner_checks_requested_provider_not_global_default(
    workflow, capsys, monkeypatch, provider, permitted
):
    run = _owner(
        workflow,
        capsys,
        monkeypatch,
        [dict(OTHER_PROVIDER, paths=[STATUS])],
        strict=False,
    )
    monkeypatch.setattr(project_owner, "_turn", _turn(STATUS))
    result = run(
        "run", "--implementation", provider, MODEL, "high", code=0 if permitted else 1
    )
    assert bool(result["candidate"]) is permitted


def test_historical_pending_publication_cannot_resume_disallowed_edits(
    workflow, capsys, monkeypatch
):
    run = _owner(workflow, capsys, monkeypatch, [dict(OTHER_PROVIDER, paths=[STATUS])])
    monkeypatch.setattr(project_owner, "_turn", _turn(STATUS))
    parse = task_inputs.parse_project_rules
    with monkeypatch.context() as patch:
        patch.setattr(
            task_inputs,
            "parse_project_rules",
            lambda raw: replace(parse(raw), implementation=()),
        )
        interrupt_publication(patch, SimpleNamespace(run=run), "before_ref")
    capsys.readouterr()
    assert STATUS in run(code=2)
    assert not helpers.git(
        workflow.repository, "for-each-ref", "refs/multi-agent/candidates"
    )
    assert run("show")["status"] == "running"


@pytest.mark.parametrize(
    "allowed,prior", [(False, False), (False, True), (True, True), (True, False)]
)
def test_legacy_selected_test_removed_before_delivery_cannot_escape_the_policy(
    workflow, capsys, monkeypatch, allowed, prior
):
    # The old implementation froze a temporary test, then delivered a clean
    # application patch. Only the archived test's source violates the rule.
    test_path = "test_hidden.py"
    workflow.rules["commands"]["build"]["executable"] = sys.executable
    binary = workflow.base / "bin" / "codex-suite"
    binary.write_text(
        f"#!{sys.executable}\n" + (helpers.FAKES / "test_cli.py").read_text()
    )
    binary.chmod(0o755)
    workflow.executables["codex"] = binary
    run = _owner(
        workflow,
        capsys,
        monkeypatch,
        [dict(CODEX if allowed else OTHER_PROVIDER, paths=[test_path])],
    )
    published = []
    reviewed = []

    def transport(role, args, cwd, folder, prompt, schema, workspace=None):
        if workspace:
            (cwd / STATUS).write_bytes(helpers.FIXED_BYTES)
            path = cwd / test_path
            path.write_text("def test_ready(): assert True\n")
            snapshot = asyncio.run(
                args._public_test_bridge.selected_measure({"pytest": [test_path]}, 10)
            )
            assert snapshot["status"] == "passed", snapshot
            assert (
                snapshot["test_sources"][test_path]["source_kind"]
                == "candidate-authored"
            )
            path.unlink()
            archive = folder / "public-tests"
            archive.mkdir()
            published.append(archive / "001.json")
            published[-1].write_text(json.dumps(dict(snapshot, request_id="check")))
            return (
                {
                    "status": "delivered",
                    "summary": "Changed status.",
                    "support_requests": [],
                },
                None,
                {},
            )
        reviewed.append(json.loads((cwd / "selected-public-tests.json").read_bytes()))
        return {"summary": "Reviewed.", "outcome": "approved", "findings": []}, None, {}

    monkeypatch.setattr(project_owner, "_turn", transport)
    parse = task_inputs.parse_project_rules
    with monkeypatch.context() as legacy:
        legacy.setattr(
            task_inputs,
            "parse_project_rules",
            lambda raw: replace(parse(raw), implementation=()),
        )
        delivery = run()
        assert delivery["attempts"][0]["changed_paths"] == [STATUS]
        if prior:
            assert run("work")["workflow_outcome"] == "checks_and_review_passed"
            assert reviewed[-1]["status"] == "passed"
    initial = published[0].read_bytes()

    measure = owner_selected_tests.run_selected_tests
    reruns = []

    def record(**kwargs):
        measured = measure(**kwargs)
        reruns.append((measured["status"], measured.get("test_sources")))
        return measured

    monkeypatch.setattr(owner_selected_tests, "run_selected_tests", record)
    reopened = run("show")
    assert reopened["delivery_verified"] and reopened["independently_reviewed"] is (
        allowed and prior
    )
    if prior:
        assert reopened["public_verification"]["status"] == "passed"
        assert (reopened["workflow_outcome"] == "checks_and_review_passed") is allowed
    result = run("review")
    assert (
        result["independently_reviewed"] and result["review"]["outcome"] == "approved"
    )
    assert run("review") == result
    assert len(reviewed) == 1 + prior
    if allowed:
        assert result["review"]["selected_public_tests"]["status"] == "passed"
        if prior:
            assert result["workflow_outcome"] == "checks_and_review_passed"
    else:
        assert not reruns
        assert result["review"]["selected_public_tests"]["status"] == "unverified"
        assert set(
            result["review"]["selected_public_tests"]["plan_statuses"].values()
        ) == {"unverified"}
        assert test_path in reviewed[-1]["runs"][0]["result"]["output"]
        assert result["workflow_outcome"] == "open"
    assert published[0].read_bytes() == initial
