"""Associate the common native usage readings with their actual workbench seats."""

import hashlib
import json
import math
import re
from pathlib import Path

from native_usage import (
    NATIVE,
    meter,
    targeted_selections,
    unique_sessions,
    usage_totals,
    whole_task_logs,
)

PHASE_LOGS = re.compile(
    r"(?:stage-[0-9a-f]{32}-planning-[0-9a-f]{32}|leaf-(?:review|revision|work)-[0-9a-f]{32}|"
    r"behavior-author-[0-9a-f]{32}|review-stage-[0-9a-f]{32}(?:-current-\d+)?(?:-rework|-rereview)*)"
)


def _supplement_slots(data):
    """Read only the model slots identified by a workbench-owned attempt."""
    slots = {}
    attempts = []
    errors = []
    for path in sorted((data.parent / "acceptance-supplements").glob("*/attempt.json")):
        try:
            attempt = json.loads(path.read_bytes())
            start = attempt["started_epoch"]
            end = attempt.get("finished_epoch")
            for key, role in (
                ("selection_directory", "supplement_selection"),
                ("review_directory", "supplement_review"),
            ):
                slots[Path(attempt[key]) / "logs"] = role
            # A managed parent may have a caller-chosen directory. Its exact round
            # was recorded before the supplemental dispatch, including on replay.
            parent = attempt["parent_round"]
            if re.fullmatch(r"[0-9a-f]{32}", parent):
                for logs in data.glob(f"review-stage-*/logs/{parent}"):
                    if not any(
                        p.is_symlink() for p in (logs, logs.parent, logs.parent.parent)
                    ):
                        slots.setdefault(logs, "integration_review")
            attempts.append(
                {
                    "receipt": str(path),
                    "parent_round": attempt["parent_round"],
                    "candidate": attempt["candidate"],
                    "started_epoch": start,
                    "finished_epoch": end,
                    "wall_seconds": end - start if end is not None else None,
                }
            )
        except (OSError, KeyError, ValueError, TypeError) as exc:
            errors.append({"receipt": str(path), "reason": str(exc)})
    return slots, attempts, errors


def _measurement_references(observation):
    if observation.get("components"):
        for child in observation["components"]:
            yield from _measurement_references(child)
    elif observation.get("raw"):
        yield observation


def host_measurements(run, errors, targeted=()):
    """Account for physical public-probe processes, independently of model or outer clocks."""
    initial, supplemental, external = {}, {}, {}
    targeted_rows = {"targeted_selection": {}, "targeted_projection_revision": {}}
    delivery = run.parent.parent / "delivery.json"

    def read(path):
        return json.loads(path.read_bytes())

    def issue(path, exc):
        errors.append({"receipt": str(path), "reason": str(exc)})

    def entry(candidate, raw, receipt):
        return {
            "candidate": candidate,
            "raw": str(raw),
            "reference": str(receipt),
            "seconds": None,
        }

    def timed(row, call, journal):
        argv = call["argv"]
        if (
            argv[-4:] != ["--candidate", row["candidate"], "--output", row["raw"]]
            or call.get("label") != "behavior"
        ):
            raise ValueError("process identity differs from the referenced measurement")
        start, end = call.get("start_epoch"), call.get("end_epoch")
        row.update(
            clock_receipt=str(journal),
            exit_code=call.get("exit_code"),
            operation="registered_command_receipt_read"
            if argv[1] == str(run / "registered-public-command/run.py")
            else "public_probe",
        )
        if start is None or end is None or call.get("exit_code") is None:
            return
        if (
            not all(type(v) in (int, float) and math.isfinite(v) for v in (start, end))
            or end < start
        ):
            raise ValueError("invalid measurement clock")
        if row["seconds"] is not None and (start, end) != (
            row["start_epoch"],
            row["end_epoch"],
        ):
            raise ValueError("conflicting clocks for the same measurement output")
        row.update(start_epoch=start, end_epoch=end, seconds=end - start)

    def read_process(row, receipt):
        process = read(receipt)
        if (
            process.get("raw_sha256")
            and hashlib.sha256(Path(row["raw"]).read_bytes()).hexdigest()
            != process["raw_sha256"]
        ):
            raise ValueError("measurement raw digest differs from its process receipt")
        timed(row, process, receipt)

    job = delivery.with_name("job.json")
    if job.is_file():
        try:
            config = read(job)
            if Path(config["state_dir"]).resolve() == run.parent.resolve():
                delivery = Path(config["receipt"])
        except (OSError, KeyError, TypeError, ValueError) as exc:
            issue(job, exc)

    for path in sorted((run / "acceptance").glob("*/*/evidence.json")):
        try:
            evidence = read(path)
            rows = list(_measurement_references(evidence.get("observation") or {}))
            # Some historical receipts retain the registered execution inventory alone.
            if not rows:
                rows = [
                    {**item, "raw": item["path"], "candidate": evidence["candidate"]}
                    for item in evidence.get("executions", [])
                ]
            for measurement in rows:
                raw = Path(measurement["raw"])
                candidate = evidence["candidate"]
                if measurement["candidate"] != candidate:
                    raise ValueError(
                        "acceptance observation belongs to a different candidate"
                    )
                group = initial if raw.is_relative_to(run / "behavior") else external
                group.setdefault(
                    raw,
                    {
                        **entry(candidate, raw, path),
                        "probe_sha256": measurement["probe_sha256"],
                        "integration_id": evidence["integration_id"],
                    },
                )
        except (KeyError, ValueError, TypeError, OSError) as exc:
            issue(path, exc)

    # The original W driver saves its invocation journal in the delivery receipt.
    # Include failed invocations after registration even when no usable probe.json exists.
    live_behavior = {}
    if delivery.is_file():
        try:
            registered = None
            for call in read(delivery).get("calls", []):
                argv = call["argv"]
                if call["label"] != "behavior":
                    registered = (
                        argv[argv.index("register-acceptance") + 1]
                        if call["label"] == "register-acceptance"
                        and "register-acceptance" in argv
                        else None
                    )
                    continue
                raw = Path(argv[-1])
                live_behavior[raw] = call
                if not raw.is_relative_to(run / "behavior") or not (
                    registered or raw in initial
                ):
                    continue
                row = initial.setdefault(
                    raw,
                    {**entry(argv[-3], raw, delivery), "integration_id": registered},
                )
                timed(row, call, delivery)
        except (OSError, KeyError, ValueError, TypeError, IndexError) as exc:
            issue(delivery, exc)

    # Only this stable process receipt records the execution. Re-entering its reservation
    # or reopening a sealed raw packet consumes no second measurement interval.
    for attempt in sorted((run / "acceptance-supplements").glob("*/attempt.json")):
        receipt = attempt.parent / "measurement/process.json"
        raw = receipt.with_name("probe.json")
        try:
            state = read(attempt)
            if not receipt.is_file() and not state.get("observation"):
                continue
            row = supplemental[raw] = {
                **entry(state["candidate"], raw, attempt),
                "integration_id": state.get("integration_id"),
                "probe_sha256": (state.get("spec") or {}).get("sha256"),
                "parent_round": state["parent_round"],
            }
            if state.get("previous_stop_sha256"):
                row["reused_after_stop_sha256"] = state["previous_stop_sha256"]
            if receipt.is_file():
                read_process(row, receipt)
        except (OSError, KeyError, ValueError, TypeError, IndexError) as exc:
            issue(receipt, exc)

    for directory, phase in targeted:
        receipt = directory / "measurement/process.json"
        if receipt.parent.is_symlink() or receipt.is_symlink() or not receipt.is_file():
            continue
        raw = receipt.with_name("probe.json")
        attempt = directory / "repair-attempt.json"
        try:
            state = read(attempt)
            row = {
                **entry(state["candidate"], raw, attempt),
                "integration_id": state["integration_id"],
            }
            if delivery.is_file() and raw not in live_behavior:
                external.setdefault(raw, row)
                continue
            external.pop(raw, None)
            targeted_rows[phase][raw] = row
            if raw in live_behavior:
                timed(row, live_behavior[raw], delivery)
            read_process(row, receipt)
        except (OSError, KeyError, ValueError, TypeError, IndexError) as exc:
            row = targeted_rows[phase].get(raw)
            if row is not None:
                row["seconds"] = None
            issue(receipt, exc)

    def group(rows):
        known = [r["seconds"] for r in rows.values() if r["seconds"] is not None]
        return {
            "processes": list(rows.values()),
            "known_seconds": sum(known),
            "missing_clocks": len(rows) - len(known),
            "total_seconds": sum(known) if known and len(known) == len(rows) else None,
        }

    return {
        "initial": group(initial),
        "supplement": group(supplemental),
        **{phase: group(rows) for phase, rows in targeted_rows.items()},
        "external_receipts": list(external.values()),
        "clock": "Elapsed host subprocess seconds. External or historical receipts have no current-run clock. Reopening a receipt adds no new process. A registered-command receipt read measures only that verification.",
    }


def attribute_acceptance(data, sessions, journal=None):
    """Identify actual acceptance work from the host attempt journal and original log slots."""
    slots, attempts, errors = (
        journal if journal is not None else _supplement_slots(data)
    )
    targeted = list(targeted_selections(data))
    slots.update({directory / "logs": phase for directory, phase in targeted})
    slots.update(
        (directory, phase)
        for directory, phase in whole_task_logs(data)
        if phase == "whole_task_review"
    )
    for session in sessions:
        native = Path(session["native"])
        if not native.is_relative_to(data):
            continue
        root = data / native.relative_to(data).parts[0]
        phase = next((slots[p] for p in native.parents if p in slots), None)
        if phase is None and PHASE_LOGS.fullmatch(root.name):
            if (
                root.name.startswith("behavior-author-")
                and (root / "attempt.json").is_file()
            ):
                phase = "initial_selection"
            elif root.name.startswith("review-stage-") and not root.name.endswith(
                "-rework"
            ):
                phase = "integration_review"
        if phase is not None:
            session["acceptance_phase"] = phase
    measured = unique_sessions(sessions)
    groups = {}
    for phase in (
        "initial_selection",
        "integration_review",
        "supplement_selection",
        "supplement_review",
        "targeted_selection",
        "targeted_projection_revision",
        *(("whole_task_review",) if (data.parent / "whole-task").is_dir() else ()),
    ):
        rows = [r for r in measured if r.get("acceptance_phase") == phase]
        durations = [r["recorded_seconds"] for r in rows]
        groups[phase] = {
            "sessions": [r["sha256"] for r in rows],
            "tokens": usage_totals(rows),
            "recorded_seconds": sum(durations)
            if rows and None not in durations
            else None,
        }
    return {
        "phases": groups,
        "host_measurements": host_measurements(data.parent, errors, targeted),
        "supplement_attempts": attempts,
        "read_errors": errors,
        "clock": "Recorder durations are first to last recorded event, including incomplete recordings. Attempt wall time includes all steps and waits. Ordinary integration review is reported in full. A counterfactual time saving or increase was not measured.",
    }


def collect_usage(data):
    sessions = []
    errors = []
    roots = [
        (
            data / "logs" / "consultations",
            "whole_task_support"
            if (data.parent / "whole-task").is_dir()
            else "requirements",
        ),
        (data / "logs" / "projects", "formal_plan"),
    ]
    roots.extend(whole_task_logs(data))
    for stage in data.glob("stage-*-scratch"):
        if not stage.is_symlink() and re.fullmatch(
            r"stage-[0-9a-f]{32}-scratch", stage.name
        ):
            roots.extend(
                (leaf / "logs", "scratch_implementation")
                for leaf in stage.glob("leaf-*")
                if not leaf.is_symlink()
                and re.fullmatch(r"leaf-[0-9a-f]{32}", leaf.name)
            )
    for review in data.glob("scratch-review-stage-*"):
        if not review.is_symlink() and re.fullmatch(
            r"scratch-review-stage-[0-9a-f]{32}", review.name
        ):
            roots.append((review / "logs", "scratch_stage_review"))
    for phase in data.iterdir() if data.is_dir() else ():
        if not PHASE_LOGS.fullmatch(phase.name) or phase.is_symlink():
            continue
        if phase.name.startswith("behavior-author-"):
            role = "public_probe_author"
        elif phase.name.startswith("stage-"):
            role = "stage_split"
        elif phase.name.startswith("leaf-revision-"):
            role = "card_revision"
        elif phase.name.startswith("leaf-review-"):
            role = "card_review"
        elif phase.name.startswith("leaf-work-"):
            role = "implementation"
        elif phase.name.endswith("-rework"):
            role = "integration_rework"
        elif phase.name.endswith("-rereview"):
            role = "integration_rereview"
        else:
            role = "integration_review"
        roots.append((phase / "logs", role))
    roots.extend(
        (directory / "logs", "public_probe_author")
        for directory, phase in targeted_selections(data)
        if phase == "targeted_projection_revision"
    )
    journal = _supplement_slots(data)
    for logs, phase in journal[0].items():
        if phase == "integration_review" and not PHASE_LOGS.fullmatch(
            logs.parent.parent.name
        ):
            roots.append((logs, phase))
    for root, role in roots:
        if root.is_symlink():
            continue
        for path in root.rglob("*.jsonl"):
            if not NATIVE.fullmatch(path.name) or path.is_symlink():
                continue
            try:
                item = meter(path)
                if item is not None:
                    sessions.append({"role": role, **item})
            except (ValueError, OSError, KeyError, TypeError) as error:
                errors.append({"native": str(path), "reason": str(error)})
    acceptance = attribute_acceptance(data, sessions, journal)
    return {
        "acceptance": acceptance,
        "sessions": sorted(unique_sessions(sessions), key=lambda item: item["native"]),
        "read_errors": errors,
        "cost_source": "provider CLI estimate when reported",
        "unreported_usage_is_unknown": True,
    }
