"""Continue a source-verified rejection belonging to a single current integration member."""

import hashlib
import json
from copy import deepcopy
from pathlib import Path

from cohort import git, save
from workbench import (
    FLAGSHIP,
    StageFailure,
    check_test_infrastructure,
    checked_test,
    require,
    unqualified_test_failure,
)
from workbench_behavior import (
    _leaf_probes,
    accept_stage,
    combined_gate,
    cumulative_probe,
    frozen_probe,
    observation_packet,
    record_packet,
    run_behavior,
)

# A frozen implementation actor and a new independent review have separate identities.
REGISTERED_EXECUTOR = FLAGSHIP


def previously_handled(history, failure, signature):
    return any(
        (note["integration_id"], note["round_id"], note["candidate"], note["signature"])
        == (
            failure.integration_id,
            failure.review["round_id"],
            failure.candidate,
            signature,
        )
        for note in history
    )


def _reproduced_packet(observed, facts):
    if observed["passed"] is not False:
        return None
    from multi_agent.core.review_input import has_measured_counterexample

    packet = observation_packet(observed)
    return packet if has_measured_counterexample(packet, facts) else None


def reproduces_findings(observed, facts):
    return _reproduced_packet(observed, facts) is not None


def _legacy_authored(probe):
    argv = probe["argv"]
    return (
        "finding_ids" in probe
        and "finding_observations" not in probe
        and argv[2::2] == ["--program", "--runtime"]
        and argv[3] == probe.get("review_program")
    )


def measure_targeted_repair(bench, entry, failure, member, facts):
    """Keep each registered measurement and share one correction across syntax and execution."""
    from workbench_acceptance_author import authored_repair_probe

    def measure(probe):
        return run_behavior(
            bench,
            entry["stage_id"],
            failure.candidate,
            probe,
            receipt_dir=Path(probe["review_program"]).parent / "measurement",
        )

    probe = authored_repair_probe(bench, entry, failure, member, facts)
    before = measure(probe)
    if Path(
        probe["review_program"]
    ).parent.name != "projection-revision" and not reproduces_findings(before, facts):
        revised = authored_repair_probe(
            bench, entry, failure, member, facts, measurement=before
        )
        if revised != probe:
            return revised, measure(revised)
    return probe, before


def repair_current(bench, plan_id, entry, failure, current, member, facts):
    from multi_agent.core.review_input import repair_finding_hash

    bench.remaining()
    card = member["task_input"]["card"]
    archived = entry.get("source_database")
    previous = current.get("rework") or {}
    if previous:
        request = previous["request"]
        require(
            previous["child_id"] == failure.integration_id
            and previous["result"]["status"] == "succeeded"
            and request["member"] == member,
            "rejection is not the current original member's repaired child",
        )
        choice = request["requested_actor"]["decision"]["choice"]
        require(
            tuple(choice[k] for k in ("provider", "model", "effort"))
            == REGISTERED_EXECUTOR,
            "original member actor differs from registered executor",
        )
    elif archived:
        raise ValueError(
            "archived continuation must bind its original completed rework"
        )
    probe = entry.get("required_behavior_probe") or frozen_probe(
        bench.job, entry["stage_id"]
    )
    selected = entry.get("stage_acceptance_probe")
    if probe is None and selected and entry.get("acceptance_evaluations"):
        observed = entry["acceptance_evaluations"][-1].get("observation") or {}
        if any(
            item.get("candidate") == failure.candidate
            and item.get("probe_sha256") == selected["sha256"]
            and item.get("passed") is False
            for item in observed.get("components", [observed])
        ):
            probe = selected
    if probe and any(_legacy_authored(leaf) for leaf in _leaf_probes(probe)):
        # Keep the historical observations on their original SHA. A new repair
        # needs a fresh host measurement, or an independent pre-registered test.
        probe = combined_gate(
            entry["stage_id"],
            [p for p in _leaf_probes(probe) if not _legacy_authored(p)],
            None,
        )

    history = entry.setdefault("current_repairs", [])
    if probe:
        require(probe["stage_id"] == entry["stage_id"], "behavior probe stage mismatch")

    # Stage gates (including legacy preregistrations) still run on the repaired
    # candidate. Only a probe registered for this source finding can justify dispatch.
    wanted = {(f["id"], repair_finding_hash(f)) for f in facts}
    repair_probe = combined_gate(
        entry["stage_id"],
        [
            leaf
            for leaf in _leaf_probes(probe or {})
            if wanted.intersection(leaf.get("finding_source_sha256", {}).items())
            and leaf.get("finding_observations")
        ],
        None,
    )
    before = (
        run_behavior(bench, entry["stage_id"], failure.candidate, repair_probe)
        if repair_probe
        else None
    )
    raw = _reproduced_packet(before, facts) if before is not None else None
    if raw is None:
        targeted, before = measure_targeted_repair(bench, entry, failure, member, facts)
        raw = _reproduced_packet(before, facts)
        require(
            raw is not None,
            f"public probe did not reproduce the current finding with passing controls; see {before['path']}",
        )
        probe = combined_gate(
            entry["stage_id"], list(_leaf_probes(probe)) if probe else [], targeted
        )
    # Extra rounds consume the original arm clock. Repeating the same evidence gets no new implementation.
    witness = [(f["path"], f["title"], f["quote"]) for f in facts]
    signature = hashlib.sha256(
        json.dumps(
            [
                witness,
                [
                    (c.get("name"), c.get("passed"), c.get("expected"), c.get("actual"))
                    if isinstance(c, dict)
                    else c
                    for c in raw["checks"]
                ],
            ],
            sort_keys=True,
        ).encode()
    ).hexdigest()
    require(
        not previously_handled(history, failure, signature),
        "current-owner repair has already handled this rejected candidate, review and evidence",
    )
    note = {
        "signature": signature,
        "before": before,
        "source_database": archived,
        "original_stage_run_id": entry["stage_run_id"],
        "integration_id": failure.integration_id,
        "round_id": failure.review["round_id"],
        "test_evidence_hash": failure.test["evidence_hash"],
        "candidate": failure.candidate,
        "baseline": entry["baseline"],
        "owner_task_run_id": member["task_run_id"],
        "card": card,
        "findings": facts,
    }
    # Both CLI paths reopen their input. Preserve the measured packet used by the
    # signature separately from the observer's mutable output.
    frozen = Path(before["path"]).with_name("rework-" + before["sha256"] + ".json")
    digest = record_packet(
        frozen, raw, reuse=True, error="current repair evidence changed"
    )
    note["rework_evidence"] = {"path": str(frozen), "sha256": digest}
    history.append(note)
    entry["required_behavior_probe"] = probe
    if archived:
        return portable(bench, plan_id, entry, note, member)
    args = [
        "integration",
        "rework",
        failure.integration_id,
        *bench.registry,
        "--review",
        note["round_id"],
        "--defer-verification",
        "--behavior-evidence",
        note["rework_evidence"]["path"],
    ]
    if previous:
        args.append("--continue-current")
    full = bench.cli(
        "current-rework",
        *args,
        recoverable=lambda view: unqualified_test_failure(
            (view.get("retest") or {}).get("test")
        ),
    )
    delta = full["rework"]["result"]["delta"]
    child = full["revision"]
    candidate = child["candidate"]["commit"]
    iid = child["integration_id"]
    require(
        delta["base"] == failure.candidate
        and delta["commit"] == candidate
        and full["rework"]["request"]["member"] == member
        and full["rework"]["source_id"] == failure.integration_id,
        "repair lost its actual starting point or original frozen member",
    )
    require(
        git(bench.repo, "rev-parse", candidate + "^{tree}").strip()
        != git(bench.repo, "rev-parse", failure.candidate + "^{tree}").strip(),
        "current-owner repair did not change the candidate tree",
    )
    bench.verify_ancestor(failure.candidate, candidate)
    test = full["retest"]["test"]
    require(
        test["candidate"]["commit"] == candidate, "retest is for a different candidate"
    )
    note["child_integration"] = iid
    check_test_infrastructure(entry, iid, test)
    checked_test(test, candidate, bench.job["visible_command"])
    from workbench_acceptance import finish_stage_review, prepare_stage_acceptance

    combined = cumulative_probe(bench, entry, probe)
    source_review = current["reviews"][-1]
    gated = source_review.get("acceptance_evidence") is not None or source_review.get(
        "prompt_template_version"
    ) not in ("integration-review-v1", "integration-review-v2")
    if gated:
        combined, after = prepare_stage_acceptance(
            bench, entry, child, test, combined, repair_parent=failure.integration_id
        )
    else:
        after = run_behavior(bench, entry["stage_id"], candidate, combined)
    if after:
        note["after"] = after
    review = bench.cli(
        "current-rereview",
        "integration",
        "review",
        iid,
        *bench.registry,
        "--directory",
        bench.data / (f"review-{entry['stage_run_id']}-current-{len(history)}"),
        "--seat",
        *FLAGSHIP,
        "--test-attempt",
        str(test["attempt"]),
        "--no-auto-rework",
        *(["--require-acceptance-evidence"] if gated else []),
        *(["--behavior-evidence", after["path"]] if after else []),
        *bench.bins,
        *bench.limits(),
        recoverable=lambda v: (
            bool((v.get("review") or {}).get("acceptance_evidence"))
            or (v.get("review", {}).get("assessment") or {}).get("status")
            == "needs_rework"
        ),
    )["review"]
    if gated:
        combined, review = finish_stage_review(
            bench, entry, child, test, review, combined
        )
        after = entry["acceptance_evaluations"][-1]["observation"]
        if after:
            note["after"] = after
    note["child_round_id"] = review["round_id"]
    if (
        review["verification"] == "verified"
        and review["assessment"]["status"] == "needs_rework"
    ):
        return bench.resume_rejected(
            plan_id,
            entry,
            StageFailure(entry["stage_id"], candidate, iid, test, review),
        )
    require(
        after
        and after["passed"]
        and review["verification"] == "verified"
        and review["current_eligible"]
        and review["assessment"]["status"] == "ready"
        and [
            [s["provider"], s["requested_model"], s["requested_effort"]]
            for s in review["seats"]
        ]
        == [list(FLAGSHIP)],
        "current-owner repair lacks a passing behavior check and eligible independent review",
    )
    accept_stage(
        bench,
        entry,
        iid,
        candidate,
        test,
        review,
        combined,
        after,
        label="accept-current",
    )
    return plan_id, candidate


def portable(bench, plan_id, entry, note, member):
    plan = bench.cli("read-continuation-plan", "project", "show", plan_id)
    require(
        Path(plan["goal"]["repository"]).resolve() == bench.repo
        and Path(entry["source_database"]).resolve() != Path(bench.db[1]).resolve(),
        "archived correction needs an independent project and database",
    )
    document = deepcopy(plan["document"])
    stage = next(s for s in document["stages"] if s["stage_id"] == entry["stage_id"])
    card = member["task_input"]["card"]
    source = {
        "source_database": entry["source_database"],
        "integration_id": note["integration_id"],
        "round_id": note["round_id"],
        "task_run_id": member["task_run_id"],
        "behavior_evidence": note["rework_evidence"]["path"],
    }
    source_path = bench.root / ("continue-source-" + note["integration_id"] + ".json")
    save(source_path, source)
    stage["approach"] += (
        "\nContinue the archived member on the rejected cumulative candidate. The host will project "
        "the existing reviewed card from its original split. The observed failures identify work under that contract. "
        f"Source integration {note['integration_id']}, review {note['round_id']}, member {member['task_run_id']}."
    )
    path = bench.root / ("continue-member-" + note["integration_id"] + ".json")
    save(path, document)
    revised = bench.cli(
        "revise-current-stage", "project", "revise", plan_id, "--document", path
    )
    require(
        revised["source_plan_id"] == plan_id and revised["document"] == document,
        "current-stage amendment not frozen",
    )
    entry.update(
        archived_baseline=entry["baseline"],
        baseline=note["candidate"],
        leaves=[],
        disable_auto_rework=True,
        continued_card=card,
        continued_source=str(source_path),
    )
    entry.pop("source_database")
    entry.pop("stage_run_id")
    entry.pop("rework", None)
    new_id = revised["plan_id"]
    note["continued_plan_id"] = new_id
    try:
        result = bench.stage(new_id, entry)
    except StageFailure as failure:
        return bench.resume_rejected(new_id, entry, failure)
    return new_id, result
