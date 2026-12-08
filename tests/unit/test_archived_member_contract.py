from copy import deepcopy
from pathlib import Path

import pytest

from multi_agent.cli.continued_member import definition
from multi_agent.core.tasks import TaskCard


def test_same_scope_cannot_hide_changed_contract():
    original = TaskCard.from_dict(
        {
            "schema_version": 1,
            "id": "T-0001",
            "baseline_commit": "a" * 40,
            "goal": "Use the stored value",
            "write_scope": ["src/value.py"],
            "depends_on": [],
            "interface_contracts": [],
            "open_questions": [],
            "deliverables": ["value"],
            "acceptance_criteria": ["Existing stores are valid"],
            "test_refs": [],
        }
    )
    rejected = "b" * 40
    proof = {
        "reviewed_card": original.to_dict(),
        "source_card_sha256": original.task_hash,
        "baseline": rejected,
    }
    assert definition(proof, rejected).to_dict() == {
        **original.to_dict(),
        "baseline_commit": rejected,
    }
    changed = deepcopy(proof)
    changed["reviewed_card"]["acceptance_criteria"].append(
        "Existing stores must have a new manifest"
    )
    with pytest.raises(ValueError, match="contract"):
        definition(changed, rejected)
    with pytest.raises(ValueError, match="baseline"):
        definition(proof, "c" * 40)


def test_historical_counterexample_list_reads_back_while_new_contract_filters_unreached():
    import json
    from types import SimpleNamespace

    from multi_agent.cli.continued_member import (
        repair_contract,
        verified_repair_contract,
    )

    red = {"name": "value", "actual": 0, "passed": False}
    missing = {"kind": "unverified", "name": "control", "reason": "not reached"}
    proof = {
        "reviewed_card": {"baseline_commit": "a" * 40},
        "baseline": "b" * 40,
        "source_card_sha256": "c" * 64,
        "source": {"round_id": "original"},
        "review_findings": [],
        "behavior_sha256": "d" * 64,
        "behavior_evidence": {"checks": [red, missing]},
    }
    current = repair_contract(proof)
    assert current["observed_counterexamples"] == [red]
    old = {**current, "observed_counterexamples": [red, missing]}
    frozen = SimpleNamespace(
        planning_input=SimpleNamespace(
            requirements="original\n" + json.dumps({"repair_contract": old})
        )
    )
    assert verified_repair_contract(None, frozen, proof) == old


def test_repeated_observation_on_new_rejected_candidate_can_be_repaired(monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[2] / "scripts/workflow_benchmark")
    )
    from workbench import StageFailure
    from workbench_member import previously_handled

    history = [
        {
            "integration_id": "old",
            "round_id": "first",
            "candidate": "a" * 40,
            "signature": "red",
        }
    ]
    original = StageFailure("stage", "a" * 40, "old", {}, {"round_id": "first"})
    next_child = StageFailure("stage", "b" * 40, "child", {}, {"round_id": "second"})
    assert previously_handled(history, original, "red")
    assert not previously_handled(history, next_child, "red")


def test_child_candidate_rechecks_signed_earlier_behavior_and_current_probe(
    tmp_path, monkeypatch
):
    import hashlib
    import json
    import os
    import subprocess
    import sys
    from types import SimpleNamespace

    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[2] / "scripts/workflow_benchmark")
    )
    import workbench_behavior as behavior

    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        return subprocess.check_output(
            [
                "git",
                "-C",
                repo,
                "-c",
                "user.name=fixture",
                "-c",
                "user.email=fixture@invalid",
                *args,
            ],
            text=True,
        ).strip()

    git("init", "-q")

    def commit(earlier, current):
        (repo / "first").write_text(earlier)
        (repo / "second").write_text(current)
        git("add", ".")
        git("commit", "-qm", earlier + current)
        return git("rev-parse", "HEAD")

    old = commit("pass", "red")
    child = commit("red", "pass")

    def probe(field):
        script = tmp_path / (field + ".py")
        script.write_text(
            "import argparse,json,pathlib,subprocess\np=argparse.ArgumentParser()\n"
            "for k in ('repo','candidate','output'): p.add_argument('--'+k)\n"
            "a=p.parse_args();value=subprocess.check_output(['git','-C',a.repo,'show',"
            f"a.candidate+':{field}']).decode();ok=value=='pass'\n"
            f"pathlib.Path(a.output).write_text(json.dumps(dict(candidate=a.candidate,passed=ok,checks=[dict(name='{field}',passed=ok)])))\n"
            "raise SystemExit(0 if ok else 1)\n"
        )
        return {
            "stage_id": field,
            "argv": [sys.executable, str(script)],
            "sha256": hashlib.sha256(script.read_bytes()).hexdigest(),
        }

    first, current = probe("first"), probe("second")
    previous = {
        "stage_id": "first",
        "acceptance": {"candidate": {"commit": old}, "review_round_id": "original"},
    }
    stage = {"stage_id": "second"}
    bench = SimpleNamespace(
        root=tmp_path,
        repo=repo,
        job={},
        calls=[],
        env=dict(os.environ),
        stages=[previous, stage],
        remaining=lambda: 30,
    )
    observed = behavior.run_behavior(bench, "first", old, first)
    behavior.bind_accepted_probe(previous, first, observed)
    previous["required_behavior_probe"] = (
        current  # stale mutable selection cannot supersede the signed gate
    )
    result = behavior.run_behavior(
        bench, "second", child, behavior.cumulative_probe(bench, stage, current)
    )
    body = json.loads(Path(result["path"]).read_bytes())
    assert body["candidate"] == child and body["passed"] is False
    assert [(r["name"], r["passed"]) for r in body["checks"]] == [
        ("first", False),
        ("second", True),
    ]
    # An old checkpoint lacking the new binding can only recover the exact executable observations.
    previous.pop("accepted_behavior")
    previous["behavior_checks"] = [observed]
    previous["baseline"] = old
    bench.read_code_acceptance = lambda record, baseline: record.update(
        reviewed_behavior=observed
    )
    with pytest.raises(ValueError, match="differs from the accepted"):
        behavior.cumulative_probe(bench, stage, current)


def test_archived_amendment_preserves_every_original_field_and_rechecks_scope():
    from dataclasses import replace

    from multi_agent.core.tasks import (
        REPAIR_AMENDMENT,
        InterfaceContract,
        reviewed_amendment,
    )

    original = TaskCard.from_dict(
        {
            "schema_version": 1,
            "id": "T-0001",
            "baseline_commit": "a" * 40,
            "goal": "Repair one public interface",
            "write_scope": ["src/owned.py"],
            "depends_on": ["T-0002"],
            "interface_contracts": [{"name": "store", "definition": "Keep old data"}],
            "acceptance_criteria": ["Original behavior passes"],
            "deliverables": ["maintained interface"],
            "test_refs": ["check"],
            "open_questions": [],
        }
    )
    amended = replace(
        original,
        interface_contracts=(
            *original.interface_contracts,
            InterfaceContract(
                REPAIR_AMENDMENT,
                "Qualify only the independently disputed preservation clause.",
            ),
        ),
        acceptance_criteria=(
            *original.acceptance_criteria,
            "Observe old and new inputs using the public API.",
        ),
    )
    assert reviewed_amendment(original, amended)
    for altered in (
        replace(amended, write_scope=("src/*",)),
        replace(amended, goal="New behavior"),
        replace(amended, test_refs=()),
        replace(amended, acceptance_criteria=amended.acceptance_criteria[1:]),
        replace(amended, interface_contracts=amended.interface_contracts[1:]),
    ):
        assert not reviewed_amendment(original, altered)
