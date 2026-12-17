"""Recover an attributable upstream defect in the blind W arm through the product's normal stage chain."""

import hashlib
import json
import re
from copy import deepcopy
from pathlib import Path, PurePosixPath

from cohort import git, save
from workbench import check_test_infrastructure, qualified_nonzero

from multi_agent.core.path_patterns import path_matches
from multi_agent.core.task_execution import task_execution_json


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def read_bound(path, expected, root):
    path = Path(path).resolve(strict=True)
    require(path.is_relative_to(root), "test evidence is outside its owned directory")
    data = path.read_bytes()
    require(hashlib.sha256(data).hexdigest() == expected, "test evidence hash differs")
    return data


def candidate_paths(text, checkout):
    """Use source frames from the failed public command, ignoring its test driver."""
    paths = []
    for line in text.splitlines():
        match = re.match(
            r'^\s*(?:File "([^"]+)", line \d+|([^:\s]+\.py):\d+: in )', line
        )
        if not match:
            continue
        path = PurePosixPath(match.group(1) or match.group(2))
        if path.is_absolute():
            if not path.is_relative_to(checkout):
                continue
            path = path.relative_to(checkout)
        if ".." in path.parts or not path.parts or path.parts[0] == ".multi-agent":
            continue
        if any(
            x in ("test", "tests", "testing") for x in path.parts[:-1]
        ) or path.name.startswith("test_"):
            continue
        paths.append(str(path))
    return list(dict.fromkeys(paths))


def failed_command_evidence(bench, failure):
    test = failure.test
    require(
        test and test["status"] == "failed" and test.get("evidence_hash"),
        "no completed failing test from the workbench",
    )
    require(
        test["candidate"]["commit"] == failure.candidate,
        "test failure is for a different candidate",
    )
    root = Path(test["directory"]).resolve(strict=True)
    require(root.is_relative_to(bench.data.resolve()), "unexpected test directory")
    result = test["result"]
    prep = json.loads(
        read_bound(result["preparation_path"], result["preparation_sha256"], root)
    )
    require(
        prep["candidate"]["commit"] == failure.candidate
        and prep["integration_id"] == failure.integration_id
        and prep["test_attempt"] == test["attempt"],
        "test preparation is for a different integration",
    )
    checkout = PurePosixPath(prep["checkout"]["root"])
    failures = []
    for command in result["commands"]:
        if [command["command"]["executable"], *command["command"]["args"]] != bench.job[
            "visible_command"
        ]:
            continue
        if not qualified_nonzero(command):
            continue
        manifest = json.loads(
            read_bound(command["manifest_path"], command["manifest_sha256"], root)
        )
        require(
            manifest["qualified"]
            and manifest["candidate"] == failure.candidate
            and manifest["integration_id"] == failure.integration_id
            and manifest["test_attempt"] == test["attempt"]
            and manifest["command"] == command["command"]
            and manifest["preparation_sha256"] == result["preparation_sha256"]
            and manifest["process_stopped"]
            and manifest["actual_result"]["exit_code"] == command["exit_code"],
            "command identity differs",
        )
        for log in manifest["logs"]:
            if Path(log["path"]).name not in {"stdout.bin", "stderr.bin"}:
                continue
            data = read_bound(
                log["path"],
                log["sha256"],
                Path(command["manifest_path"]).resolve().parent,
            )
            message = data.decode("utf-8", "replace")
            for path in candidate_paths(message, checkout):
                failures.append(
                    {
                        "path": path,
                        "command": command["command"],
                        "exit_code": command["exit_code"],
                        "test_attempt": test["attempt"],
                        "log_sha256": log["sha256"],
                        "output_tail": message[-1800:],
                    }
                )
    require(
        failures,
        "the verified failing command has no attributable product source frame",
    )
    return failures


def review_evidence(review):
    require(
        review["verification"] == "verified"
        and review["source_current"]
        and review["assessment"]["status"] == "needs_rework",
        "no verified current blocking review",
    )
    evidence = []
    for group in review["assessment"]["groups"]:
        if not group["blocking"]:
            continue
        for member in group["members"]:
            finding = member["finding"]
            if finding["severity"] not in ("P0", "P1"):
                continue
            require(
                finding["side"] == "candidate"
                and finding["reference_status"] == "verified",
                "blocking finding has no verified candidate source",
            )
            evidence.append(
                {
                    k: finding[k]
                    for k in (
                        "path",
                        "id",
                        "line_start",
                        "line_end",
                        "title",
                        "quote",
                        "impact",
                        "rationale",
                    )
                }
            )
    require(evidence, "review has no source-located blocking findings")
    return evidence


def unique_owner(integrations, current_stage, paths, *, include_current=False):
    """Resolve every path to one frozen leaf in an already accepted stage."""
    selected = None
    for path in paths:
        concrete = PurePosixPath(path)
        require(
            bool(path)
            and not concrete.is_absolute()
            and ".." not in concrete.parts
            and str(concrete) == path,
            "failure path must be relative to the candidate",
        )
        owners = []
        for stage_id, record in integrations:
            for member in record["members"]:
                card = member["task_input"]["card"]
                if any(path_matches(path, pattern) for pattern in card["write_scope"]):
                    owners.append((stage_id, member))
        current_owners = [item for item in owners if item[0] == current_stage]
        if (
            include_current
            and len(current_owners) == 1
            and path
            in current_owners[0][1].get("delivery", {}).get("changed_paths", [])
        ):
            owners = current_owners
        require(
            len(owners) == 1 and (include_current or owners[0][0] != current_stage),
            f"{path} has no unique upstream owner in the frozen cards",
        )
        if selected is not None:
            require(selected == owners[0], "blocking paths belong to multiple leaves")
        selected = owners[0]
    require(selected is not None, "no upstream source paths")
    return selected


def recover_stage(bench, plan_id, entry, failure):
    """Return the effective plan and downstream acceptance after one upstream correction."""
    require(
        failure.stage_id == entry["stage_id"] and not entry.get("upstream_corrections"),
        "downstream recovery already used or stage identity differs",
    )
    historical_db = entry.get("source_database")
    current = bench.cli(
        "inspect-failure",
        "integration",
        "show",
        failure.integration_id,
        *(["--database", historical_db] if historical_db else bench.db),
    )
    require(
        current["integration_id"] == failure.integration_id
        and current["target_is_current"]
        and current["verification"] == "verified"
        and not current["acceptance"]
        and not current["superseded_by"]
        and current["candidate"]["commit"] == failure.candidate
        and task_execution_json(current["test"]) == task_execution_json(failure.test),
        "integration failure is no longer current",
    )
    if failure.review is not None:
        require(
            current["reviews"]
            and current["reviews"][-1]["round_id"] == failure.review["round_id"],
            "review differs from the failed stage",
        )
        facts = review_evidence(current["reviews"][-1])
    else:
        check_test_infrastructure(entry, failure.integration_id, failure.test)
        facts = failed_command_evidence(bench, failure)
    paths = sorted({f["path"] for f in facts})
    tracked = set(
        git(bench.repo, "ls-tree", "-r", "--name-only", "-z", failure.candidate)
        .decode()
        .split("\0")
    )
    require(
        all(p in tracked for p in paths),
        "failure references a path outside the candidate tree",
    )
    integrations = [(entry["stage_id"], current)]
    prior = {}
    for previous in bench.stages:
        if previous is entry:
            break
        if not previous.get("acceptance"):
            continue
        record = bench.cli(
            "inspect-upstream",
            "integration",
            "show",
            previous["integration_id"],
            *(
                ["--database", previous["source_database"]]
                if previous.get("source_database")
                else bench.db
            ),
        )
        require(
            record["integration_id"] == previous["integration_id"]
            and record["verification"] == "verified"
            and task_execution_json(record["acceptance"])
            == task_execution_json(previous["acceptance"])
            and record["candidate"]["commit"]
            == record["acceptance"]["candidate"]["commit"],
            "upstream acceptance differs from its frozen receipt",
        )
        bench.verify_ancestor(record["candidate"]["commit"], failure.candidate)
        prior[previous["stage_id"]] = previous
        integrations.append((previous["stage_id"], record))
    owner_id, member = unique_owner(
        integrations,
        entry["stage_id"],
        paths,
        include_current=failure.review is not None,
    )
    if owner_id == entry["stage_id"]:
        from workbench_member import repair_current

        return repair_current(bench, plan_id, entry, failure, current, member, facts)
    owner = prior[owner_id]
    require(
        not owner.get("rework")
        and not owner.get("upstream_recovery_for")
        and not owner.get("upstream_corrections"),
        "upstream stage has spent its correction budget",
    )
    original = bench.cli("read-failed-plan", "project", "show", plan_id)
    document = deepcopy(original["document"])
    stages = document["stages"]
    index = next(
        i for i, stage in enumerate(stages) if stage["stage_id"] == entry["stage_id"]
    )
    downstream = stages[index]
    card = member["task_input"]["card"]
    correction_id = (
        "upstream-"
        + hashlib.sha256(
            (failure.integration_id + owner_id + member["task_run_id"]).encode()
        ).hexdigest()[:16]
    )
    require(
        correction_id not in {stage["stage_id"] for stage in stages},
        "correction stage already exists",
    )
    deps = list(dict.fromkeys([*downstream["depends_on"], owner_id]))
    evidence = {
        "failed_plan_id": plan_id,
        "failed_stage_run_id": entry["stage_run_id"],
        "integration_id": failure.integration_id,
        "candidate": failure.candidate,
        "test_evidence_hash": failure.test["evidence_hash"],
        "review_round_id": failure.review["round_id"]
        if failure.review is not None
        else None,
        "owner_stage_id": owner_id,
        "owner_card_id": card["id"],
        "owner_task_run_id": member["task_run_id"],
        "owner_integration_id": owner["integration_id"],
        "evidence": facts,
    }
    encoded = json.dumps(evidence, ensure_ascii=False)
    correction = {
        "stage_id": correction_id,
        "title": "Correct the verified upstream delivery",
        "depends_on": deps,
        "goal": card["goal"],
        "approach": "Correct only the recorded failure on the cumulative candidate. Retain the original "
        "leaf requirements and all completed downstream work. "
        + json.dumps(card, ensure_ascii=False)
        + "\nFrozen failure evidence:\n"
        + encoded,
        "workflow": [
            "Split a single targeted correction owned by the original leaf. "
            "Restrict repository writes to these evidenced files: " + json.dumps(paths)
        ],
        "acceptance_criteria": [
            *card["acceptance_criteria"],
            "Resolve the supplied failure and pass the registered public check and independent review.",
        ],
        "deliverables": list(card["deliverables"]),
    }
    stages.insert(index, correction)
    downstream["depends_on"] = [*downstream["depends_on"], correction_id]
    downstream["workflow"].append(
        "Resume this stage on the accepted correction, preserving its earlier cumulative "
        "delivery. Recheck the actual failure and deliver the combined candidate. "
        + encoded
    )
    bench.verify_ancestor(entry["baseline"], failure.candidate)
    path = bench.root / (correction_id + "-plan.json")
    save(path, document)
    revised = bench.cli(
        "revise-upstream-plan", "project", "revise", plan_id, "--document", path
    )
    require(
        revised["source_plan_id"] == plan_id and revised["document"] == document,
        "host did not bind the upstream correction plan",
    )
    plan_id = revised["plan_id"]
    failed_entry = deepcopy(entry)
    repair = {
        "stage_id": correction_id,
        "depends_on": deps,
        "baseline": failure.candidate,
        "leaves": [],
        "recovery_write_paths": paths,
        "disable_auto_rework": True,
    }
    note = {
        "parent_failure": failed_entry | evidence,
        "revised_plan_id": plan_id,
        "stage_entry": repair,
    }
    entry["upstream_corrections"] = [note]
    owner["upstream_recovery_for"] = correction_id
    repaired = bench.stage(plan_id, repair)
    bench.verify_ancestor(failure.candidate, repaired)
    entry.clear()
    entry.update(
        stage_id=downstream["stage_id"],
        depends_on=downstream["depends_on"],
        baseline=repaired,
        leaves=[],
        upstream_corrections=[note],
        disable_auto_rework=True,
    )
    result = bench.stage(plan_id, entry)
    bench.verify_ancestor(repaired, result)
    return plan_id, result
