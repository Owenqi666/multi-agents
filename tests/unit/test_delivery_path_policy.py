"""Exercise the rules file and target protections through Git, SQLite and local transports."""

import json
import sys
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest
import test_integration_cli as integrations
import test_integration_verification_cli as checks
import test_task_workflow_cli as helpers
from test_integration_repair_rebase import _commit
from test_task_batch import plan
from test_workspace_delivery import task, workspace

from multi_agent.cli import integration_cli, task_rework, workspaces
from multi_agent.cli.integration_review import check_rework_paths
from multi_agent.cli.main import main
from multi_agent.cli.task_inputs import RULES_PATH, freeze_project_rules
from multi_agent.core.integration import (
    IntegrationCandidate,
    IntegrationMember,
    IntegrationRecord,
)
from multi_agent.core.integration_rework import IntegrationRepairDelta
from multi_agent.core.task_execution import task_execution_hash
from multi_agent.core.task_state import TaskInput
from multi_agent.store.integration_store import IntegrationStore

workflow = helpers.workflow
STATUS = "frontend/status.js"
OTHER = "frontend/other.js"


def _call(capsys, *args, code=0):
    actual = main(list(map(str, args)))
    output = capsys.readouterr()
    assert actual == code, (output.out, output.err)
    return json.loads(output.out) if output.out else output.err


@pytest.mark.parametrize(
    "change", ["edit", "delete", "mode", "rename", "symlink", "repair"]
)
def test_rules_file_is_always_protected_even_with_broad_write_scope(workflow, change):
    repo, baseline = workflow.repository, workflow.baseline
    frozen = freeze_project_rules(repo, baseline)
    assert RULES_PATH not in frozen.rules.protected_paths
    card = task(baseline, ("**",))
    with workspace(repo, baseline, workflow.base / "writer") as (lease, record):
        rule = Path(record.root) / RULES_PATH
        if change == "delete":
            rule.unlink()
        elif change == "mode":
            rule.chmod(0o755)
        elif change == "rename":
            rule.rename(rule.with_name("rules.old"))
        elif change == "symlink":
            rule.unlink()
            rule.symlink_to("../frontend/status.js")
        else:
            rule.write_bytes(rule.read_bytes() + b"\n")
        with pytest.raises(workspaces.DeliveryRejected) as blocked:
            if change == "repair":
                digest = workspaces.inspect_workspace(lease, record).digest
                workspaces.freeze_integration_repair(
                    lease, record, card, frozen, digest
                )
            else:
                workspaces.freeze_delivery(lease, record, card, frozen)
        assert RULES_PATH in blocked.value.paths
    assert not helpers.git(repo, "for-each-ref", "refs/multi-agent/candidates")


@pytest.mark.parametrize("kind", ["task", "integration"])
def test_ordinary_changes_in_a_broad_scope_are_allowed_but_rework_cannot_edit_rules(
    workflow, kind
):
    repo, baseline = workflow.repository, workflow.baseline
    frozen = freeze_project_rules(repo, baseline)
    value = TaskInput(task(baseline, ("**",)), frozen, "Update status", "now")
    with workspace(repo, baseline, workflow.base / "writer") as (lease, record):
        (Path(record.root) / STATUS).write_bytes(helpers.FIXED_BYTES)
        delivered = workspaces.freeze_delivery(lease, record, value.card, frozen)
    assert delivered.changed_paths == (STATUS,)
    member = IntegrationMember("task", "plan", 1, value, delivered, ())
    source = IntegrationRecord(
        "id",
        frozen.repository,
        "refs/heads/main",
        baseline,
        (member,),
        1,
        IntegrationCandidate(delivered.ref, delivered.candidate, delivered.tree),
    )
    if kind == "task":

        def authorize(path):
            finding = {"severity": "P1", "path": path, "reference_status": "verified"}
            task_rework._actionable(
                {
                    "status": "needs_rework",
                    "reports": {"review": {"findings": [finding]}},
                },
                value,
            )
    else:

        def authorize(path):
            check_rework_paths(source, member, (path,))

    authorize(STATUS)
    authorize(".multi-agent/rules.yaml.bak")
    with pytest.raises(ValueError):
        authorize(".MULTI-AGENT/RULES.yaml")


def test_old_rules_edit_is_readable_but_invalid_for_new_tasks_and_integrations(
    workflow, capsys, monkeypatch
):
    workflow.rules["protected_paths"] = []
    workflow.rules["implementation"][0]["paths"] = ["**"]
    repo = workflow.repository
    (repo / RULES_PATH).write_text(json.dumps(workflow.rules))
    helpers.git(repo, "commit", "-qam", "Allow broad ordinary scope")
    workflow.baseline = helpers.git(repo, "rev-parse", "HEAD")
    planned = plan(workflow, "T-0814", "**")
    program = helpers.executable(
        workflow,
        "claude",
        "implementation",
        task_hash=task_execution_hash(planned["card"]),
        writes={
            STATUS: helpers.FIXED_BYTES.hex(),
            RULES_PATH: json.dumps(workflow.rules, indent=2).encode().hex(),
        },
    )
    # Recreate a real delivery with the former implicit protection omitted.
    with monkeypatch.context() as legacy:
        legacy.setattr(workspaces, "RULES_PATH", "absent-control", raising=False)
        original = _call(
            capsys,
            *helpers.run_arguments(workflow, planned["planning_run_id"], program),
        )
        assert original["verification"] == "verified"
        integration = _call(capsys, *integrations.create_args(workflow, original))
    old = _call(
        capsys,
        "task",
        "show",
        "--task",
        original["task_run_id"],
        "--database",
        workflow.database,
    )
    assert (
        old["verification"] == "unverified"
        and old["candidate"] == original["candidate"]
    )
    assert RULES_PATH in str(old["details"]["source_errors"])
    assert RULES_PATH in _call(
        capsys, *integrations.create_args(workflow, original), code=2
    )
    shown = integrations.show(workflow, integration)
    assert shown["verification"] == "unverified" and RULES_PATH in str(
        shown["source_errors"]
    )


def _target(workflow, protected, **files):
    repo = workflow.repository
    target = helpers.git(repo, "symbolic-ref", "HEAD")
    old = helpers.git(repo, "rev-parse", target)
    rules = json.loads(workflow.rules_bytes)
    rules["protected_paths"].append(protected)
    current = _commit(
        workflow,
        workflow.baseline,
        "target-" + uuid4().hex,
        {RULES_PATH: json.dumps(rules).encode(), **files},
    )
    helpers.git(repo, "update-ref", target, current, old)
    return current


def _checks(workflow):
    binary = workflow.base / "bin" / "codex-integration-test"
    binary.write_text(
        f"#!{sys.executable}\n" + (helpers.FAKES / "test_cli.py").read_text()
    )
    binary.chmod(0o755)
    reviewers = {
        p: helpers.executable(workflow, p, "review") for p in ("codex", "claude")
    }
    return binary, reviewers


def test_create_and_rebase_apply_protection_to_the_final_net_change(workflow, capsys):
    repo = workflow.repository
    member, _ = integrations.implement(
        workflow, "T-0811", STATUS, {STATUS: helpers.FIXED_BYTES}
    )
    create = integrations.create_args(workflow, member)
    original = _call(capsys, *create)
    rebase = checks._arguments(workflow, "rebase", original)
    target = _target(workflow, "FRONTEND/**")
    saved = helpers.git(repo, "for-each-ref", "refs/multi-agent/integrations")
    for request in (create, rebase):
        assert STATUS in _call(capsys, *request, code=2)
        assert (
            helpers.git(repo, "for-each-ref", "refs/multi-agent/integrations") == saved
        )
        assert helpers.git(repo, "rev-parse", "HEAD") == target
    assert integrations.show(workflow, original)["verification"] == "verified"
    existing = _target(workflow, STATUS, **{STATUS: helpers.FIXED_BYTES})
    for request in (create, rebase):
        reused = _call(capsys, *request)
        assert reused["verification"] == "verified"
        assert not helpers.git(
            repo, "diff", "--name-only", existing, reused["candidate"]["commit"]
        )
    target = _target(workflow, OTHER)
    allowed = _call(capsys, *rebase)
    assert allowed["verification"] == "verified"
    binary, reviewers = _checks(workflow)
    _call(capsys, *checks._test_arguments(workflow, allowed, binary, "new-tests"))
    review = _call(
        capsys, *checks._review_arguments(workflow, allowed, reviewers, "new-review")
    )["review"]
    receipt = _call(
        capsys,
        *checks._arguments(workflow, "accept", allowed, "--review", review["round_id"]),
    )["acceptance"]
    assert (
        receipt["candidate"] == allowed["candidate"]
        and receipt["target_baseline"] == target
    )
    assert helpers.git(repo, "rev-parse", "HEAD") == target


def test_reopen_existing_protected_integration_before_test_review_and_accept(
    workflow, capsys, monkeypatch
):
    repo = workflow.repository
    member, _ = integrations.implement(
        workflow, "T-0812", STATUS, {STATUS: helpers.FIXED_BYTES}
    )
    target = _target(workflow, STATUS)
    binary, reviewers = _checks(workflow)
    # Generate historical passing test and review evidence using the old publication
    # policy. The actual commands, target, candidate, database and refs are retained.
    with monkeypatch.context() as legacy:
        legacy.setattr(
            integration_cli,
            "_check_target_scope",
            lambda *args, **kwargs: None,
            raising=False,
        )
        old = _call(capsys, *integrations.create_args(workflow, member))
        tested = _call(
            capsys, *checks._test_arguments(workflow, old, binary, "old-tests")
        )["test"]
        reviewed = _call(
            capsys, *checks._review_arguments(workflow, old, reviewers, "old-review")
        )["review"]
        assert (
            tested["status"] == "succeeded"
            and reviewed["assessment"]["status"] == "ready"
        )
    for request in (
        checks._arguments(workflow, "accept", old, "--review", reviewed["round_id"]),
        checks._review_arguments(workflow, old, reviewers, "blocked-review"),
        checks._test_arguments(workflow, old, binary, "blocked-tests"),
    ):
        assert STATUS in _call(capsys, *request, code=2)
    shown = integrations.show(workflow, old)
    assert shown["verification"] == "unverified" and not shown["current_eligible"]
    assert shown["acceptance"] is None and STATUS in str(shown["source_errors"])
    assert shown["test"]["evidence_hash"] == tested["evidence_hash"]
    assert [row["round_id"] for row in shown["reviews"]] == [reviewed["round_id"]]
    assert helpers.git(repo, "rev-parse", "HEAD") == target

    # Previously issued receipts stay visible, without authorizing another action.
    with monkeypatch.context() as legacy:
        legacy.setattr(
            integration_cli, "_check_target_scope", lambda *args, **kwargs: None
        )
        receipt = _call(
            capsys,
            *checks._arguments(
                workflow, "accept", old, "--review", reviewed["round_id"]
            ),
        )["acceptance"]
    history = integrations.show(workflow, old)
    assert history["acceptance"] == receipt and history["verification"] == "unverified"
    assert (
        history["test_evidence_verification"] == "unverified"
        and not history["current_eligible"]
    )


def test_rebase_repair_checks_members_and_allows_already_present_repair(
    workflow, capsys, monkeypatch
):
    repo = workflow.repository
    member, _ = integrations.implement(
        workflow, "T-0813", "frontend/**", {STATUS: helpers.FIXED_BYTES}
    )
    parent = _call(capsys, *integrations.create_args(workflow, member))
    with IntegrationStore.open_readonly(workflow.database) as store:
        source = store.load_integration(parent["integration_id"])
    commit = _commit(
        workflow, source.result.commit, "repair", {OTHER: helpers.RETAINED_BYTES}
    )
    tree = helpers.git(repo, "rev-parse", commit + "^{tree}")
    identifier = uuid4().hex
    candidate = IntegrationCandidate(
        f"refs/multi-agent/integrations/{identifier}", commit, tree
    )
    helpers.git(repo, "update-ref", candidate.ref, commit)
    repaired = replace(source, integration_id=identifier, result=candidate)
    with IntegrationStore(workflow.database) as store:
        store.create_integration(repaired)
    delta = IntegrationRepairDelta(source.result.commit, commit, tree, (OTHER,))
    monkeypatch.setattr(
        IntegrationStore,
        "integration_repair_for_rebase",
        lambda *_: (source, repaired, source.members[0], delta),
    )
    rebase = checks._arguments(workflow, "rebase", {"integration_id": identifier})
    # Carrying an approved repair has always required a configured target.
    helpers.git(repo, "rm", "--", RULES_PATH)
    helpers.git(repo, "commit", "-qm", "Remove target rules")
    assert RULES_PATH in _call(capsys, *rebase, code=2)
    _target(workflow, STATUS)
    assert STATUS in _call(capsys, *rebase, code=2)
    _target(workflow, OTHER)
    assert OTHER in _call(capsys, *rebase, code=2)
    target = _target(workflow, OTHER, **{OTHER: helpers.RETAINED_BYTES})
    result = _call(capsys, *rebase)
    assert result["verification"] == "verified"
    assert (
        helpers.git(repo, "diff", "--name-only", target, result["candidate"]["commit"])
        == STATUS
    )


def test_unconfigured_target_still_allows_a_legal_member(workflow, capsys):
    repo = workflow.repository
    member, _ = integrations.implement(
        workflow, "T-0815", STATUS, {STATUS: helpers.FIXED_BYTES}
    )
    helpers.git(repo, "rm", "--", RULES_PATH)
    helpers.git(repo, "commit", "-qm", "No project rules at target")
    current = helpers.git(repo, "rev-parse", "HEAD")
    result = _call(capsys, *integrations.create_args(workflow, member))
    assert result["verification"] == "verified"
    assert (
        helpers.git(repo, "diff", "--name-only", current, result["candidate"]["commit"])
        == STATUS
    )
    assert integrations.show(workflow, result)["verification"] == "verified"
