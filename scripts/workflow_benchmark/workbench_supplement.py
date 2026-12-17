"""One additive public-evidence attempt on a frozen stage candidate and its original clock."""

import fcntl
import hashlib
import json
import os
import time
from pathlib import Path

from cohort import save
from workbench import FLAGSHIP, checked_test, require
from workbench_acceptance import (
    catalog_for,
    enroll,
    fixture_rejection,
    mapping,
    record_acceptance_review,
    selection_rejection,
    source_key,
)
from workbench_acceptance_author import SelectionProviderFailure, author_stage
from workbench_behavior import (
    _leaf_probes,
    combined_gate,
    extend_probes,
    file_hash,
    frozen_probe,
    measured_execution,
    record_packet,
    run_behavior,
)
from workbench_recovery import review_evidence

from multi_agent.core.acceptance_witnesses import scenario_key
from multi_agent.core.review_input import behavior_verdict
from multi_agent.core.task_execution import task_execution_hash, task_execution_json


def _read(path):
    return json.loads(path.read_bytes())


def _anchor(folder, state):
    data = (folder / "anchor.json").read_bytes()
    require(
        hashlib.sha256(data).hexdigest() == state["anchor_sha256"],
        "supplement parent checkpoint changed",
    )
    return json.loads(data)


def _same(left, right):
    return task_execution_json(left) == task_execution_json(right)


def _gaps(review):
    ledger = review.get("acceptance_evidence") or {}
    packet = review.get("behavior_evidence") or {}
    if (
        review.get("verification") != "verified"
        or not review.get("source_current")
        or not ledger.get("independently_reviewed")
        or "prior_criterion_review" in packet
        or packet.get("passed") is False
        or (packet.get("passed") is True and behavior_verdict(packet) is not True)
        or any(
            r["status"] == "failed"
            for r in [*ledger["rows"], *ledger["required_probes"]]
        )
    ):
        return []
    if review["assessment"]["status"] == "needs_rework":
        try:
            review_evidence(review)
        except ValueError:
            pass
        else:
            return []
    return [r for r in ledger["rows"] if r["status"] == "unverified"]


def _selection_targets(missing, catalog, gaps, ledger, evaluation):
    """Bind each selector key to its signed gap and the exact sites already measured."""
    signed = {source_key(g): g for g in gaps}
    registered = {s["id"]: s for s in ledger.get("plan", {}).get("scenarios", [])}
    observations = {
        (v["probe_sha256"], v["id"]): v["observation"]
        for v in ledger.get("observations", [])
        if "id" in v and "observation" in v
    }
    rows = []
    refusals = {}
    for source, item in zip(missing, catalog, strict=True):
        key = item["key"]
        gap = signed[source_key(source)]
        sites = {}
        for obligation in gap["obligations"]:
            for scenario in obligation["scenarios"]:
                binding = registered.get(scenario["id"], scenario)
                site = (
                    observations.get(scenario_key(binding))
                    if binding["probe_sha256"] == scenario["probe_sha256"]
                    else None
                )
                if site:
                    sites[scenario["id"]] = {
                        k: site[k]
                        for k in (
                            "public_test",
                            "candidate_file",
                            "function",
                            "action",
                            "boundary",
                            "registered_command",
                        )
                        if k in site
                    }
        rows.append(
            {
                "criterion": key,
                "task_run_id": source["task_run_id"],
                "ordinal": source["ordinal"],
                "measured_sites": sites,
            }
        )
        reason = selection_rejection(evaluation, [source])
        if reason:
            refusals.setdefault(reason, []).append(key)
    return {
        "rows": rows,
        "fixture_rejections": [
            {"criteria": keys, "reason": reason} for reason, keys in refusals.items()
        ],
    }


def _show(bench, iid, test):
    view = bench.cli("read-supplement-anchor", "integration", "show", iid, *bench.db)
    require(
        view["verification"] == "verified"
        and view["target_is_current"]
        and not view.get("superseded_by")
        and view["test_evidence_verification"] == "verified"
        and _same(view["test"]["attempt"], test["attempt"])
        and view["test"]["evidence_hash"] == test["evidence_hash"],
        "supplement no longer has its registered test attempt",
    )
    return view


def complete(bench, entry, integrated, test, review, combined):
    gate = review.get("acceptance_evidence") or {}
    evaluations = entry["acceptance_evaluations"]
    original = next(
        (
            e
            for e in reversed(evaluations)
            if e["plan_sha256"] == gate.get("plan_sha256")
        ),
        None,
    )
    require(original is not None, "stage review omitted its registered acceptance plan")
    # A repeated call can present the original round after its supplement was already sealed.
    if evaluations[-1] is original:
        record_acceptance_review(entry, review, enforce=False)
    gaps = _gaps(review)
    if not gaps:
        record_acceptance_review(entry, review)
        return combined, review

    iid = integrated["integration_id"]
    candidate = integrated["candidate"]["commit"]
    checked_test(test, candidate, bench.job["visible_command"])
    previous = gate["plan"]
    source = [
        {k: r[k] for k in ("task_run_id", "task_hash", "ordinal", "text")}
        for r in gate["rows"]
    ]
    require(
        gate["plan_sha256"] == task_execution_hash(previous)
        and previous["candidate"] == candidate
        and previous["integration_id"] == iid
        and _same(review["test_attempt"], test["attempt"])
        and _same(_read(Path(original["plan"])), previous),
        "supplement parent belongs to different stage evidence",
    )
    members = sorted({(r["task_run_id"], r["task_hash"]) for r in source})
    key = task_execution_hash([candidate, members])
    folder = bench.root / "acceptance-supplements" / key
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = folder / "attempt.json"
    with (folder / "lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(
                f"same-candidate supplement is in progress; see {path}"
            ) from exc
        identity = {
            "candidate": candidate,
            "members": [list(m) for m in members],
            "parent_round": review["round_id"],
            "parent_snapshot": review["snapshot_id"],
            "stage_id": entry["stage_id"],
            "integration_id": iid,
            "test_attempt": test["attempt"],
            "test_evidence_hash": test["evidence_hash"],
            "parent_plan_sha256": gate["plan_sha256"],
        }
        tag = task_execution_hash([key, review["round_id"]])[:32]
        if path.exists():
            state = _read(path)
            require(
                _same({k: state[k] for k in identity}, identity),
                f"same candidate already used its supplementary attempt; see {path}",
            )
        else:
            state = dict(
                identity,
                phase="reserved",
                started_epoch=time.time(),
                deadline_epoch=bench.deadline,
                selection_directory=str(bench.data / ("behavior-author-" + tag)),
                review_directory=str(bench.data / ("review-stage-" + tag)),
            )
            # The original product view stops being current when the additive registration
            # is installed. Retain its signed identity for a crash between registration and review.
            anchor = {
                "review": review,
                "evaluation": original,
                "combined": combined,
                "job_sha256": task_execution_hash(bench.job),
                "data": str(bench.data),
                "database": list(map(str, bench.db)),
                "registry": list(map(str, bench.registry)),
            }
            if entry.get("stage_workflow") is not None:
                anchor["stage_workflow"] = entry["stage_workflow"]
            state["anchor_sha256"] = record_packet(
                folder / "anchor.json",
                anchor,
                reuse=False,
                error="supplement parent checkpoint changed",
            )
            save(path, state)
        note = {
            "candidate": candidate,
            "parent_round": review["round_id"],
            "attempt": str(path),
        }
        if note not in entry.setdefault("acceptance_supplements", []):
            entry["acceptance_supplements"].append(note)
        bench.deadline = min(bench.deadline, state["deadline_epoch"])
        if state["phase"] == "provider_failed":
            raise SelectionProviderFailure(state["provider_failure_category"], path)
        if state["phase"] == "incomplete":
            # Before tri-state packets were supported a finished observer's exit 2
            # was refused here. Only replay its genuine complete receipt, never run it.
            if (
                state.get("reason") != "public behavior probe failed to return evidence"
                or not state.get("spec")
                or not state.get("plan_sha256")
                or "observation" in state
                or Path(state["review_directory"]).exists()
                or "review_requested_epoch" in state
            ):
                raise ValueError(f"{state['reason']}; see {path}")
            bench.remaining()
            recovered = run_behavior(
                bench,
                entry["stage_id"],
                candidate,
                state["spec"],
                receipt_dir=folder / "measurement",
                replay_only=True,
            )
            require(
                recovered["passed"] is None,
                "old refusal requires a complete unverified observer run",
            )
            previous_stop = folder / "previous-stop.json"
            if not previous_stop.exists():
                os.link(path, previous_stop)
            require(
                file_hash(previous_stop) == file_hash(path),
                "earlier supplementary stop was changed",
            )
            state.update(
                phase="measured",
                observation=recovered,
                recovered_epoch=time.time(),
                previous_stop_sha256=file_hash(previous_stop),
            )
            state.pop("reason")
            state.pop("finished_epoch")
            save(path, state)
        # Reject altered measurements before updating the registration or overwriting
        # the checkpoint. A fresh run still registers its plan before measuring.
        measured = (
            measured_execution(state["observation"], candidate, state["spec"])
            if state["phase"] == "measured"
            else None
        )
        try:
            bench.remaining()
            current = _show(bench, iid, test)
            effective = current["reviews"][-1]
            if effective["round_id"] == review["round_id"]:
                # The review keeps the parent plan after a supplement is registered.
                active = current.get("acceptance_evidence") or {}
                require(
                    effective["snapshot_id"] == review["snapshot_id"]
                    and (
                        (
                            effective["verification"] == "verified"
                            and effective["source_current"]
                            and _same(effective["acceptance_evidence"], gate)
                        )
                        or (
                            state.get("plan_sha256") is not None
                            and active.get("plan_sha256") == state["plan_sha256"]
                            and _same(_anchor(folder, state)["review"], review)
                        )
                    ),
                    "original independent review is no longer current",
                )
                effective = _add(
                    bench,
                    entry,
                    current,
                    source,
                    test,
                    review,
                    combined,
                    gaps,
                    state,
                    folder,
                    tag,
                    measured=measured,
                )
            return _finish(
                bench.job,
                entry,
                test,
                original,
                effective,
                combined,
                state,
                folder,
            )
        except SelectionProviderFailure as exc:
            state.update(
                phase="provider_failed",
                provider_failure_category=exc.provider_category,
                finished_epoch=time.time(),
                reason=str(exc),
            )
            save(path, state)
            raise
        except (OSError, ValueError, KeyError, TypeError) as exc:
            # Keep ambiguous native dispatch recoverable by rereading the product round,
            # never invoking a reviewer a second time for this reservation.
            if not isinstance(exc, InterruptedError) and state["phase"] not in (
                "review_dispatch",
                "completed",
                "incomplete",
            ):
                state.update(
                    phase="incomplete", finished_epoch=time.time(), reason=str(exc)
                )
            else:
                state["last_error"] = str(exc)
            save(path, state)
            raise


def resume_command(job, attempt):
    """Resume only this signed stage review. Leave acceptance and whole-arm delivery to their owners."""
    from workbench import Workbench

    bench = Workbench(job, reopen=True)
    path = attempt.resolve(strict=True)
    require(
        path.parent.parent == (bench.root / "acceptance-supplements").resolve()
        and path.name == "attempt.json",
        "supplement does not belong to this workbench job",
    )
    state = _read(path)
    anchor = _anchor(path.parent, state)
    require(
        task_execution_hash(job) == anchor["job_sha256"],
        "resume requires the original frozen job",
    )
    bench.db, bench.registry, bench.data = (
        anchor["database"],
        anchor["registry"],
        Path(anchor["data"]),
    )
    entry = {"stage_id": state["stage_id"]}
    outcome = {
        "operation": "resume-acceptance",
        "candidate": state["candidate"],
        "integration_id": state["integration_id"],
        "parent_round": state["parent_round"],
        "attempt": str(path),
    }
    try:
        _, review = resume_stage_review(bench, entry, path)
        outcome.update(
            round_id=review["round_id"],
            current_eligible=review["current_eligible"],
            assessment=review["assessment"]["status"],
        )
    except SelectionProviderFailure as exc:
        outcome.update(
            reason=str(exc),
            failure_category="infrastructure",
            provider_failure_category=exc.provider_category,
            current_eligible=False,
        )
    except (OSError, ValueError, KeyError, TypeError) as exc:
        outcome.update(reason=str(exc), current_eligible=False)
    outcome["calls"] = bench.calls
    print(json.dumps(outcome, ensure_ascii=False))
    return 0 if outcome["current_eligible"] else 1


def resume_stage_review(bench, entry, attempt):
    """Re-enter a reserved supplement from its original signed parent without a new first review."""
    path = Path(attempt).resolve(strict=True)
    require(
        path.parent.parent == (bench.root / "acceptance-supplements").resolve()
        and path.name == "attempt.json",
        "supplement checkpoint is outside this workbench run",
    )
    state = _read(path)
    require(
        state["stage_id"] == entry["stage_id"],
        "supplement parent checkpoint changed",
    )
    anchor = _anchor(path.parent, state)
    bench.deadline = min(bench.deadline, state["deadline_epoch"])
    integrated = bench.cli(
        "resume-supplement", "integration", "show", state["integration_id"], *bench.db
    )
    evaluation = anchor["evaluation"]
    if not any(
        e["plan_sha256"] == evaluation["plan_sha256"]
        for e in entry.setdefault("acceptance_evaluations", [])
    ):
        entry["acceptance_evaluations"].append(evaluation)
    return complete(
        bench,
        entry,
        integrated,
        integrated["test"],
        anchor["review"],
        anchor["combined"],
    )


def _add(
    bench,
    entry,
    integrated,
    source,
    test,
    prior,
    combined,
    gaps,
    state,
    folder,
    tag,
    *,
    measured=None,
):
    iid = integrated["integration_id"]
    candidate = state["candidate"]
    old = prior["acceptance_evidence"]["plan"]
    leaves = list(_leaf_probes(combined)) if combined else []
    current = enroll(leaves, source, integrated)
    require(
        _same(
            {k: v for k, v in current.items() if k != "required_probes"},
            {k: v for k, v in old.items() if k != "required_probes"},
        )
        and set(old.get("required_probes", [])) <= {s["sha256"] for s in leaves},
        "original executable acceptance manifests do not reproduce the signed registration",
    )
    # The product allocates this unique directory and links the round before dispatch.
    # Even competing late CLI processes cannot both reach a provider through that mkdir.
    if state["phase"] == "completed" or (
        state["phase"] == "review_dispatch" and Path(state["review_directory"]).exists()
    ):
        raise ValueError(
            f"supplementary review already requested; no additional model dispatch; see {folder}"
        )
    if "spec" not in state:
        missing = [r for r in source if source_key(r) in {source_key(g) for g in gaps}]
        catalog = catalog_for(missing)
        judgments = {
            "round_id": prior["round_id"],
            "snapshot_id": prior["snapshot_id"],
            "plan_sha256": state["parent_plan_sha256"],
            "criteria": [
                {
                    k: r[k]
                    for k in (
                        "task_run_id",
                        "task_hash",
                        "ordinal",
                        "text",
                        "missing",
                        "failed",
                        "reviewers",
                        "obligations",
                    )
                }
                for r in gaps
            ],
        }
        bench.remaining()
        anchor = _anchor(folder, state)
        judgments["targets"] = _selection_targets(
            missing, catalog, gaps, prior["acceptance_evidence"], anchor["evaluation"]
        )
        rejection = selection_rejection(anchor["evaluation"], missing)
        if rejection:
            judgments["selection_rejection"] = rejection
        selection_entry = {
            "stage_id": state["stage_id"],
            "stage_workflow": anchor.get("stage_workflow"),
        }
        spec, design = author_stage(
            bench, selection_entry, integrated, catalog, supplement=judgments, tag=tag
        )
        if spec and design.get("fixture_rejection"):
            spec["fixture_rejection"] = fixture_rejection(
                design["fixture_rejection"], missing
            )
            state["fixture_rejection"] = spec["fixture_rejection"]
            save(folder / "attempt.json", state)
        require(
            spec is not None and design["observations"],
            "no new executable public evidence selected for the signed gaps",
        )
        spec["acceptance_contract"] = mapping(design, catalog, missing, spec)
        require(
            spec["acceptance_contract"]["scenarios"],
            "no new observation maps to a missing frozen criterion",
        )
        state.update(spec=spec, phase="selected")
        save(folder / "attempt.json", state)
    spec = state["spec"]
    plan = enroll([*leaves, spec], source, integrated)
    plan["required_probes"] = list(
        dict.fromkeys([*old.get("required_probes", []), spec["sha256"]])
    )
    digest = task_execution_hash(plan)
    require(state.get("plan_sha256", digest) == digest, "supplementary plan changed")
    if measured is None and "observation" in state:
        measured = measured_execution(state["observation"], candidate, spec)
    state.update(plan_sha256=digest)
    save(folder / "plan.json", plan)
    save(folder / "attempt.json", state)
    registered = bench.cli(
        "register-supplement",
        "integration",
        "register-acceptance",
        iid,
        *bench.registry,
        "--plan",
        folder / "plan.json",
    )
    require(
        _same(registered["acceptance_criteria"], source)
        and registered["plan_sha256"] == digest,
        "supplement changed the frozen criteria or registered plan",
    )
    if measured is None:
        bench.remaining()
        observation = run_behavior(
            bench,
            entry["stage_id"],
            candidate,
            spec,
            receipt_dir=folder / "measurement",
        )
        measured = measured_execution(observation, candidate, spec)
        state.update(observation=observation, phase="measured")
        save(folder / "attempt.json", state)
    data, execution = measured
    data["acceptance_coverage"] = {
        "version": 1,
        "integration_id": iid,
        "plan_sha256": registered["plan_sha256"],
        "executions": [execution],
    }
    fresh = folder / "new-evidence.json"
    record_packet(fresh, data, reuse=False, error="supplementary measurement changed")
    limits = bench.limits()
    state.update(
        phase="review_dispatch",
        review_requested_epoch=time.time(),
        plan_sha256=registered["plan_sha256"],
    )
    save(folder / "attempt.json", state)
    result = bench.cli(
        "supplement-acceptance",
        "integration",
        "review",
        iid,
        *bench.registry,
        "--directory",
        state["review_directory"],
        "--seat",
        *FLAGSHIP,
        "--test-attempt",
        str(test["attempt"]),
        "--require-acceptance-evidence",
        "--no-auto-rework",
        "--supplement-acceptance",
        prior["round_id"],
        "--behavior-evidence",
        fresh,
        *bench.bins,
        *limits,
        recoverable=lambda v: bool((v.get("review") or {}).get("acceptance_evidence")),
    )
    return result["review"]


def _finish(job, entry, test, original, review, combined, state, folder):
    packet = review.get("behavior_evidence") or {}
    ancestor = packet.get("prior_criterion_review") or {}
    require(
        review.get("verification") == "verified"
        and review.get("source_current")
        and _same(review["test_attempt"], test["attempt"])
        and ancestor.get("round_id") == state["parent_round"]
        and ancestor.get("snapshot_id") == state["parent_snapshot"]
        and packet["candidate"] == state["candidate"]
        and review["acceptance_evidence"]["plan_sha256"] == state.get("plan_sha256"),
        "no verified supplemental review of this exact candidate, test and parent",
    )
    target = folder / "signed-evidence.json"
    digest = record_packet(
        target, packet, reuse=False, error="signed supplementary observation changed"
    )
    observation = {
        "path": str(target),
        "sha256": digest,
        "candidate": state["candidate"],
        "passed": packet["passed"],
        "probe_sha256": packet["probe_sha256"],
    }
    item = {
        **original,
        "plan": str(folder / "plan.json"),
        "plan_sha256": state["plan_sha256"],
        "observation": observation,
        "required_probes": review["acceptance_evidence"]["plan"]["required_probes"],
        "executions": packet["acceptance_coverage"]["executions"],
    }
    if state.get("fixture_rejection"):
        item["unverified_reasons"] = [
            *original.get("unverified_reasons", []),
            state["fixture_rejection"],
        ]
    if entry["acceptance_evaluations"][-1]["plan_sha256"] == state["plan_sha256"]:
        entry["acceptance_evaluations"][-1] = item
    else:
        entry["acceptance_evaluations"].append(item)
    if observation not in entry.setdefault("behavior_checks", []):
        entry["behavior_checks"].append(observation)
    spec = state["spec"]
    extend_probes(entry.setdefault("supplemental_probes", []), [spec])
    if state["observation"]["passed"] is False:
        # The first repair inherits this stage's frozen job probe. Earlier
        # stages join separately when the cumulative gate is rebuilt.
        prior = entry.get("required_behavior_probe") or frozen_probe(
            job, entry["stage_id"]
        )
        entry["required_behavior_probe"] = combined_gate(
            entry["stage_id"], list(_leaf_probes(prior)) if prior else [], spec
        )
    state.update(phase="completed", review_round=review["round_id"])
    state.setdefault("finished_epoch", time.time())
    save(folder / "attempt.json", state)
    record_acceptance_review(entry, review)
    return combined_gate(
        entry["stage_id"],
        list(_leaf_probes(combined)) if combined else [],
        state["spec"],
    ), review
