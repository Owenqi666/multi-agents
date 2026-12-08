"""Rebind an imported member when declared in a workbench job.

Map the original integration ID to a registration file in archived_member_reworks.
The file supplies source_setup and target_setup (provider-tools/setup.json), the
original member object and role choice, the released native binary/SHA and the
preflighted target_wrapper_sha256. An optional review_round pins a known signed
round; otherwise the normal integration verifier checks the requested round.
A prior_actor_receipt, when available, must match the complete original binding.
"""

import hashlib
import json
import runpy
import sys
from dataclasses import replace
from pathlib import Path

from isolation import _publish


def read(path):
    return json.loads(Path(path).read_bytes())


def sha(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def install_member(binding, argv):
    source_setup = Path(binding["source_setup"])
    target_setup = Path(binding["target_setup"])
    old, new = read(source_setup), read(target_setup)
    state = target_setup.parent.parent
    repo = Path(new["policy"]["repo"])
    db = state / "workbench-run/product/reviews.sqlite3"
    iid = binding["integration_id"]
    review = argv[argv.index("--review") + 1]
    if argv[:5] != ["--data-dir", str(db.parent), "integration", "rework", iid] or (
        argv[argv.index("--database") + 1] != str(db)
        or argv[argv.index("--repository") + 1] != str(repo)
        or binding.get("review_round", review) != review
    ):
        raise ValueError("Archived member registration differs from the rework request")
    for setup, record in ((source_setup, old), (target_setup, new)):
        if (
            setup != Path(record["policy"]["state"]) / "provider-tools/setup.json"
            or sha(setup.parent / "isolation-policy.py") != record["module_sha256"]
        ):
            raise ValueError(
                "Archived provider setup differs from its registered policy"
            )
    if old["module_sha256"] != new["module_sha256"] or any(
        old["policy"][k] != new["policy"][k] for k in ("protected", "forbidden")
    ):
        raise ValueError(
            "Relocated isolation policy differs from the registered policy"
        )
    # The verification module binds the test policy on import. Install the arm's
    # exact frozen policy before importing either the verifier or its consumers.
    if "multi_agent.cli.task_test_evidence" in sys.modules:
        raise RuntimeError(
            "Archived member launcher must run before test verification imports"
        )
    policy = new["policy"]
    runpy.run_path(str(target_setup.parent / "isolation-policy.py"))[
        "install_codex_policy"
    ](policy["protected"], policy["forbidden"])

    from multi_agent.cli import integration_autorework, integration_rework_runtime
    from multi_agent.cli.task_context import _policy, capture_task_policy
    from multi_agent.cli.task_inputs import freeze_project_rules
    from multi_agent.core.task_execution import task_execution_value

    original_actor = integration_rework_runtime.prepare_integration_rework_actor
    original_freeze = integration_rework_runtime.freeze_integration_repair
    member = binding["member"]
    release = binding["native"]
    audit = target_setup.parent / f"rework-{iid}-{review}.json"

    def rebound_actor(store, selected):
        actor = original_actor(store, selected)
        prior = actor.policy
        provider = prior.provider
        choice = actor.decision.choice
        if (
            task_execution_value(selected) != member
            or task_execution_value(choice) != binding["choice"]
            or prior.executable != str(source_setup.parent / provider)
            or old["native"][provider] != new["native"][provider]
            or new["native"][provider] != release["binary"]
            or sha(release["binary"]) != release["sha256"]
        ):
            raise ValueError("Archived member, native binary or actor identity changed")
        _policy(prior)
        effective = capture_task_policy(
            provider,
            target_setup.parent / provider,
            max_attempts=prior.max_attempts,
            timeout=prior.timeout,
            grace=prior.grace,
        )
        _policy(effective)
        if effective.executable_sha256 != binding["target_wrapper_sha256"]:
            raise ValueError(
                "Relocated provider wrapper differs from the registered wrapper"
            )
        # Archived receipts contain JSON arrays; captured executable identities are tuples.
        receipt = {
            "original_task_run_id": selected.task_run_id,
            "attempt": selected.attempt,
            "old_wrapper_policy": task_execution_value(prior),
            "new_wrapper_policy": task_execution_value(effective),
            **task_execution_value(choice),
            "native": release,
            "old_isolation_sha256": old["module_sha256"],
            "new_isolation_sha256": new["module_sha256"],
            "protected": policy["protected"],
            "forbidden": policy["forbidden"],
        }
        canonical = json.dumps(receipt, sort_keys=True)
        previous = binding.get("prior_actor_receipt")
        if previous and json.dumps(read(previous), sort_keys=True) != canonical:
            raise ValueError(
                "Archived actor receipt differs from the selected member and policy"
            )
        _publish(audit, (canonical + "\n").encode(), 0o400)
        return replace(actor, policy=effective)

    def freeze_relocated(lease, workspace, card, rules, digest):
        original_repo = Path(old["policy"]["repo"])
        if (
            task_execution_value(card) != member["task_input"]["card"]
            or task_execution_value(rules) != member["task_input"]["frozen_rules"]
            or Path(lease.repository) != repo / ".git"
            or Path(workspace.repository) != lease.repository
            or not Path(workspace.root).resolve(strict=True).is_relative_to(state)
            or Path(rules.repository) != original_repo / ".git"
            or rules != freeze_project_rules(original_repo, card.baseline_commit)
        ):
            raise ValueError(
                "Repair does not belong to the original member and its registered rules"
            )
        local = freeze_project_rules(repo, card.baseline_commit)
        if local != replace(rules, repository=workspace.repository):
            raise ValueError(
                "Relocated public rules differ from their original frozen bytes"
            )
        return original_freeze(lease, workspace, card, local, digest)

    integration_rework_runtime.prepare_integration_rework_actor = rebound_actor
    integration_autorework.prepare_integration_rework_actor = rebound_actor
    integration_rework_runtime.freeze_integration_repair = freeze_relocated


def main():
    source, declaration, *argv = sys.argv[1:]
    sys.path.insert(0, source)
    install_member(read(declaration), argv)
    sys.argv[1:] = argv
    runpy.run_module("multi_agent", run_name="__main__", alter_sys=True)


if __name__ == "__main__":
    main()
