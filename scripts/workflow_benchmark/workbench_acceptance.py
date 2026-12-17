"""Register public acceptance obligations before measuring the first cumulative candidate."""

import hashlib
import json
import subprocess
from collections import Counter
from itertools import groupby
from operator import itemgetter
from pathlib import Path

from cohort import save
from workbench import checked_test, require
from workbench_acceptance_author import (
    FixtureSelectionRejected,
    SelectionProviderFailure,
    author_stage,
)
from workbench_behavior import (
    _leaf_probes,
    combined_gate,
    extend_probes,
    file_hash,
    measured_execution,
    merge_observations,
    observation_packet,
    record_packet,
    run_behavior,
)
from workbench_registered_probe import command_probe

from multi_agent.core.task_execution import task_execution_hash, task_execution_json


def catalog_for(source):
    return [
        {"key": "criterion-" + str(i), "text": r["text"]}
        for i, r in enumerate(source, 1)
    ]


def uncited_passages(text, quotes):
    """Return original text still missing a registered quote, ignoring bare punctuation."""
    covered = [False] * len(text)
    for quote in filter(None, quotes):
        start = 0
        while (index := text.find(quote, start)) != -1:
            covered[index : index + len(quote)] = [True] * len(quote)
            start = index + len(quote)
    passages = []
    for cited, group in groupby(zip(text, covered, strict=True), key=itemgetter(1)):
        if not cited:
            passage = "".join(char for char, _ in group).strip()
            if any(char.isalnum() for char in passage):
                passages.append(passage)
    return passages


def full_text_cited(text, quotes):
    return not uncited_passages(text, quotes)


def mapping(design, catalog, source, spec):
    """Only source-supported obligations with a preregistered observable can contribute."""
    refs = {r["key"]: (r, s) for r, s in zip(catalog, source, strict=True)}
    tests = {r["id"]: r for r in design["observations"]}
    used = set()
    rows = []
    for row in design["coverage"]:
        c, s = refs[row["criterion"]]
        mapped = {}
        require(row["extent"] in {"partial", "complete"}, "unknown acceptance extent")
        for item in row["parts"]:
            quote = item["part"]
            ids = item["observations"]
            require(
                isinstance(quote, str) and quote.strip() and quote in c["text"],
                "obligation must cite the unchanged original criterion",
            )
            key = "obligation-" + hashlib.sha256(quote.encode()).hexdigest()[:16]
            require(
                key not in mapped
                and isinstance(ids, list)
                and all(i in tests for i in ids)
                and len(set(ids)) == len(ids),
                "invalid acceptance subcriterion association",
            )
            if ids:
                mapped[key] = {"id": key, "text": quote, "scenarios": ids}
                used.update(ids)
        if mapped:
            rows.append(
                {
                    **s,
                    "coverage": "complete"
                    if row["extent"] == "complete"
                    and all(p["observations"] for p in row["parts"])
                    and full_text_cited(c["text"], [o["text"] for o in mapped.values()])
                    else "partial",
                    "obligations": list(mapped.values()),
                }
            )
    scenarios = [
        {
            "id": r["id"],
            "probe_sha256": spec["sha256"],
            "expected": json.loads(r["expected_json"]),
        }
        for r in tests.values()
        if r["id"] in used
    ]
    return {"scenarios": scenarios, "rows": rows}


def source_key(row):
    require(type(row["ordinal"]) is int, "invalid acceptance criterion identity")
    return (row["task_run_id"], row["task_hash"], row["ordinal"], row["text"])


def unique_probes(bench, specs):
    """Run identical commands once, sealing distinct inputs to a shared runner separately."""
    unique = {}
    for spec in specs:
        identity = json.dumps(
            [
                spec["argv"],
                spec.get("files", {}),
                spec.get("review_program"),
                spec["sha256"],
            ],
            sort_keys=True,
        )
        if identity not in unique:
            unique[identity] = dict(spec)
            continue
        prior = unique[identity].get("acceptance_contract", {})
        more = spec.get("acceptance_contract", {})
        if more and task_execution_json(prior) != task_execution_json(more):
            unique[identity]["acceptance_contract"] = {
                key: [*prior.get(key, []), *more.get(key, [])]
                for key in ("scenarios", "rows")
            }
    shared = Counter(s["sha256"] for s in unique.values())
    for identity, spec in unique.items():
        original = spec["sha256"]
        if shared[original] == 1:
            continue
        sig = hashlib.sha256(identity.encode()).hexdigest()
        root = bench.root / "acceptance-executables" / sig
        root.mkdir(parents=True, exist_ok=True)
        file = root / "run.py"
        source = (
            "import os,sys\nargv="
            + repr(spec["argv"])
            + "\nos.execv(argv[0], [*argv,*sys.argv[1:]])\n# sealed input identity: "
            + sig
            + "\n"
        )
        if file.exists():
            require(file.read_text() == source, "registered probe launcher changed")
        else:
            file.write_text(source)
        files = {**spec.get("files", {}), spec["argv"][1]: original}
        spec.update(
            argv=[str(bench.job["python"]), str(file)],
            files=files,
            sha256=file_hash(file),
            source_probe_sha256=original,
        )
        if "acceptance_contract" in spec:
            c = spec["acceptance_contract"]
            require(
                all(t["probe_sha256"] == original for t in c["scenarios"]),
                "registered original runner changed",
            )
            spec["acceptance_contract"] = {
                **c,
                "scenarios": [
                    {**t, "probe_sha256": spec["sha256"]} for t in c["scenarios"]
                ],
            }
    return list(unique.values())


def enroll(specs, source, integrated):
    from multi_agent.cli.acceptance_evidence import check_plan

    keys = {source_key(r) for r in source}
    tests = {}
    rows = {}
    partial_probes = {}
    for spec in specs:
        contract = spec.get("acceptance_contract", {})
        relevant = [r for r in contract.get("rows", []) if source_key(r) in keys]
        if not relevant:
            continue
        for r in relevant:
            key = source_key(r)
            if r["coverage"] == "partial" and r["obligations"]:
                partial_probes.setdefault(key, set()).add(spec["sha256"])
            if key not in rows:
                rows[key] = {**r, "obligations": []}
            dest = rows[key]
            known = {o["id"]: o for o in dest["obligations"]}
            for obligation in r["obligations"]:
                oid = obligation["id"]
                if oid in known:
                    require(
                        {k: v for k, v in known[oid].items() if k != "scenarios"}
                        == {k: v for k, v in obligation.items() if k != "scenarios"},
                        "conflicting registered obligation",
                    )
                    known[oid] = {
                        **known[oid],
                        "scenarios": list(
                            dict.fromkeys(
                                known[oid]["scenarios"] + obligation["scenarios"]
                            )
                        ),
                    }
                else:
                    known[oid] = obligation
            dest["obligations"] = list(known.values())
            if r["coverage"] == "complete":
                dest["coverage"] = "complete"
        relevant_ids = {
            i for row in relevant for o in row["obligations"] for i in o["scenarios"]
        }
        for t in contract.get("scenarios", []):
            if t["id"] not in relevant_ids:
                continue
            require(
                t["probe_sha256"] == spec["sha256"]
                and (
                    t["id"] not in tests
                    or task_execution_json(tests[t["id"]]) == task_execution_json(t)
                ),
                "conflicting executable or expected behavior",
            )
            tests[t["id"]] = t
    for key, probes in partial_probes.items():
        if rows[key]["coverage"] == "partial" and len(probes) > 1:
            # Competing or complementary examples are both possible. Only the
            # independent reviewer can judge the whole criterion on these runs.
            rows[key]["coverage"] = "joint"
    used = {i for r in rows.values() for o in r["obligations"] for i in o["scenarios"]}
    iid = integrated["integration_id"]
    candidate = integrated["candidate"]["commit"]
    plan = {
        "version": 1,
        "candidate": candidate,
        "integration_id": iid,
        "required_probes": list(dict.fromkeys(s["sha256"] for s in specs)),
        "scenarios": [t for name, t in tests.items() if name in used],
        "rows": list(rows.values()),
    }
    return check_plan(plan, iid, candidate, source)


def selection_rejection(evaluation, missing):
    """Return only a host validation error for still-applicable frozen card criteria."""
    criteria = {(r["task_hash"], r["ordinal"]) for r in missing}
    return next(
        (
            item["error"]
            for item in reversed(evaluation.get("unverified_reasons", []))
            if item["phase"] == "public_fixture_validation"
            and any(tuple(key) in criteria for key in item["criteria"])
        ),
        None,
    )


def fixture_rejection(reason, criteria):
    return {
        "phase": "public_fixture_validation",
        "error": reason,
        "criteria": [[r["task_hash"], r["ordinal"]] for r in criteria],
    }


def prepare_stage_acceptance(
    bench, entry, integrated, test, probe=None, *, generate=True, repair_parent=None
):
    """Shared W entry for inventory-only evidence and the normal missing-evidence authoring path."""
    iid = integrated["integration_id"]
    candidate = integrated["candidate"]["commit"]
    stage_id = entry["stage_id"]
    checked_test(test, candidate, bench.job["visible_command"])
    source = integrated.get("acceptance_criteria")
    if source is None:
        source = bench.cli(
            "read-acceptance-criteria", "integration", "show", iid, *bench.db
        )["acceptance_criteria"]
    specs = list(_leaf_probes(probe)) if probe else []
    previous = entry.get("stage_acceptance_probe")
    restored = [previous] if previous else []
    restored.extend(entry.get("supplemental_probes", []))
    if restored:
        extend_probes(specs, restored)
    registered_command = command_probe(bench, entry, test, source)
    if registered_command:
        specs.append(registered_command)
    specs = unique_probes(bench, specs)
    plan = enroll(specs, source, integrated)
    covered = {source_key(r) for r in plan["rows"] if r["coverage"] == "complete"}
    missing = [r for r in source if source_key(r) not in covered]
    folder = bench.root / "acceptance" / iid / str(len(bench.calls) + 1)
    errors = []
    if generate and missing and not previous:
        catalog = catalog_for(missing)
        try:
            selection_entry = entry
            if repair_parent is not None:
                parent = next(
                    (
                        e
                        for e in reversed(entry.get("acceptance_evaluations", []))
                        if e["integration_id"] == repair_parent
                        and e["stage_id"] == stage_id
                    ),
                    {},
                )
                selection_entry = {
                    **entry,
                    "selection_rejection": selection_rejection(parent, missing),
                }
            generated, design = author_stage(
                bench, selection_entry, integrated, catalog
            )
            if generated:
                if design.get("fixture_rejection"):
                    generated["fixture_rejection"] = fixture_rejection(
                        design["fixture_rejection"], missing
                    )
                generated["acceptance_contract"] = mapping(
                    design, catalog, missing, generated
                )
                enrolled = enroll([*specs, generated], source, integrated)
                plan = enrolled
                specs.append(generated)
                entry["stage_acceptance_probe"] = generated
        except SelectionProviderFailure:
            raise
        except FixtureSelectionRejected as exc:
            errors.append(fixture_rejection(str(exc), missing))
        except (
            OSError,
            ValueError,
            TypeError,
            KeyError,
            subprocess.CalledProcessError,
        ) as exc:
            errors.append({"phase": "public_test_selection", "error": str(exc)})
    for spec in specs:
        if spec.get("fixture_rejection") and spec["fixture_rejection"] not in errors:
            errors.append(spec["fixture_rejection"])
    folder.mkdir(parents=True, exist_ok=False)
    path = folder / "plan.json"
    save(path, plan)
    registered = bench.cli(
        "register-acceptance",
        "integration",
        "register-acceptance",
        iid,
        *bench.registry,
        "--plan",
        path,
    )
    require(
        task_execution_json(registered["acceptance_criteria"])
        == task_execution_json(source)
        and registered["plan_sha256"] == task_execution_hash(plan),
        "registered stage criteria or plan changed",
    )
    records = []
    executions = []
    eligible = set(plan["required_probes"])
    for spec in specs:
        try:
            record = run_behavior(bench, stage_id, candidate, spec)
        except (OSError, ValueError, TypeError, subprocess.CalledProcessError) as exc:
            errors.append(
                {
                    "phase": "public_test_execution",
                    "probe": spec["sha256"],
                    "error": str(exc),
                }
            )
            continue
        records.append(record)
        if spec["sha256"] in eligible:
            _, execution = measured_execution(record, candidate, spec)
            executions.append(execution)
    observation = (
        merge_observations(candidate, records)
        if len(records) > 1
        else records[0]
        if records
        else None
    )
    if observation:
        raw = observation_packet(observation)
        raw["acceptance_coverage"] = {
            "version": 1,
            "integration_id": iid,
            "plan_sha256": registered["plan_sha256"],
            "executions": executions,
        }
        bound = folder / "review-evidence.json"
        digest = record_packet(
            bound, raw, reuse=False, error="registered behavior observation changed"
        )
        observation = {**observation, "path": str(bound), "sha256": digest}
    outcome = {
        "stage_id": stage_id,
        "integration_id": iid,
        "candidate": candidate,
        "plan": str(path),
        "plan_sha256": registered["plan_sha256"],
        "executions": executions,
        "required_probes": plan["required_probes"],
        "unverified_reasons": errors,
        "observation": observation,
    }
    save(folder / "evidence.json", outcome)
    entry.setdefault("acceptance_evaluations", []).append(outcome)
    return combined_gate(stage_id, specs, None), observation


def finish_stage_review(bench, entry, integrated, test, review, combined=None):
    """Complete the initial independent review, also used after a genuine code repair."""
    from workbench_supplement import complete

    return complete(bench, entry, integrated, test, review, combined)


def record_acceptance_review(entry, review, *, enforce=True):
    item = entry["acceptance_evaluations"][-1]
    ledger = review.get("acceptance_evidence") or {}
    require(
        ledger.get("plan_sha256") == item["plan_sha256"],
        "stage review omitted its registered acceptance plan",
    )
    item["review_round_id"] = review["round_id"]
    item["criterion_results"] = ledger["rows"]
    item["required_probe_results"] = ledger.get("required_probes", [])
    save(Path(item["plan"]).with_name("evidence.json"), item)
    if not enforce:
        return
    if (
        review.get("verification") == "verified"
        and review.get("source_current")
        and review.get("assessment", {}).get("status") == "needs_rework"
    ):
        from workbench_recovery import review_evidence

        # A source-located defect can still be reproduced and repaired when unrelated
        # obligations lack evidence. Neither the rejection nor the missing tests pass.
        try:
            review_evidence(review)
        except ValueError:
            pass
        else:
            return
    missing_runs = [
        r for r in item["unverified_reasons"] if r["phase"] == "public_test_execution"
    ]
    if missing_runs:
        raise ValueError(
            f"mandatory stage probes were not verified; see {item['plan']}"
        )
    if (
        ledger.get("required_probes")
        and not ledger["passed"]
        and not any(r["status"] != "passed" for r in ledger["rows"])
    ):
        raise ValueError(
            f"mandatory cumulative evidence is not passing; see {item['plan']}"
        )
    if (
        item.get("observation")
        and item["observation"]["passed"] is False
        and review.get("assessment", {}).get("status") != "needs_rework"
    ):
        raise ValueError(
            f"stage contains measured public behavior failures; see {item['plan']}"
        )
    failed = [r for r in ledger["rows"] if r["status"] == "failed"]
    missing = [r for r in ledger["rows"] if r["status"] == "unverified"]
    if not failed and missing:
        ids = ", ".join(
            f"{row.get('task_run_id', '?')} #{row.get('ordinal', '?')}"
            for row in missing
        )
        details = Path(item["plan"]).with_name("evidence.json")
        raise ValueError(
            f"stage acceptance evidence is incomplete for {len(missing)} frozen criteria ({ids}); see {details}"
        )
    if failed and review.get("assessment", {}).get("status") != "needs_rework":
        raise ValueError(
            f"stage has {len(failed)} criteria with a measured failure; see {item['plan']}"
        )
