"""Seal the owner's chosen public checks and repeat them on an explicit delivery."""

from __future__ import annotations

import hashlib
import os
import stat
import time
from pathlib import Path
from typing import Any, NamedTuple

from multi_agent.adapters.runtime_decode import strict_json_loads
from multi_agent.core.integration import IntegrationCandidate
from multi_agent.core.planning import planning_json
from multi_agent.core.review_input import failed_pytest_call
from multi_agent.core.whole_task_flow import (
    Registration,
    selected_evidence_key,
    selection_history,
)

from .owner_data_inputs import control_settings
from .owner_records import (
    attempt_folder,
    check_owner_commit,
    read_receipt,
    read_record,
    review_handoff_binding,
)
from .workspaces import DeliveryRejected

_Controls = dict[tuple[int, str], dict[tuple[str, str], dict[str, Any]]]
_Aliases = dict[str, dict[tuple[int, str], dict[str, Any]]]


def _selection_bytes(path: Path) -> bytes:
    """Bind the check to the opened file, without following aliases or waiting on a pipe."""
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode) or path.resolve(strict=True) != path:
        raise ValueError("expected a regular owner public test record")
    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), "rb"
    ) as stream:
        if not os.path.samestat(before, os.fstat(stream.fileno())):
            raise ValueError("owner public test record changed while opening")
        return stream.read()


def _request(raw: bytes) -> dict[str, Any]:
    value = strict_json_loads(raw.decode())
    if not isinstance(value, dict):
        raise TypeError("owner public test request must be an object")
    return value


def _registration(
    file: str,
    raw: bytes,
    row: dict[str, Any],
    *,
    legacy: bool = False,
    stored: bool = False,
) -> dict[str, Any]:
    reference = {
        "file": file,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "request_id": row["request_id"],
    }
    if row.get("kind") == "rejected_public_selection":
        rejection = planning_json([row.get("selection"), row.get("output")])
        return {
            **reference,
            "kind": "rejected_public_selection",
            "plan": "rejected:" + hashlib.sha256(rejection.encode()).hexdigest(),
            "observed_status": "not_registered",
        }
    if row.get("kind") != "selected_public_tests":
        raise ValueError("unrecognized owner public test registration")
    plan = dict(row["selection"])
    replaces = plan.pop("replaces_unverified", None)
    identity = [plan, row["runtime"]]
    if not legacy and (sources := row.get("test_sources")):
        # A later implementation commit can keep the exact same test. Bind its
        # origin and bytes, independent of the checkout and execution timestamps.
        identity.append(
            {
                path: [source["source_kind"], source["file_sha256"]]
                for path, source in sources.items()
            }
        )
        if "test_context_sha256" in row:
            identity.append(row["test_context_sha256"])
        if not stored and "test_context_version" in row:
            # Version the review obligation, keeping the on-disk reference readable
            # across upgrades. An empty helper set can grow on a later delivery.
            identity.append({"test_context_version": row["test_context_version"]})
        # Dynamic parameters can come from application code outside the fixture
        # directories. A broader registration carries its own coverage obligation.
        identity.append(sorted(_cases(row)))
    if not legacy and "runtime_inputs_sha256" in row:
        identity.append({"runtime_inputs_sha256": row["runtime_inputs_sha256"]})
    if not legacy and row.get("runtime_inputs_incomplete"):
        identity.append({"runtime_inputs_incomplete": True})
    return {
        **reference,
        "plan": hashlib.sha256(planning_json(identity).encode()).hexdigest(),
        "observed_status": row["status"],
        **({"replaces_unverified": replaces} if replaces else {}),
    }


def selected_requests(folder: Path) -> list[dict[str, Any]]:
    """Only the host writes these receipts. Legacy fixed-command requests have no selection."""
    refs = []
    directory = folder / "public-tests"
    if directory.resolve() != directory:
        raise ValueError("invalid owner selected public test directory")
    for path in sorted(directory.glob("*.json")):
        raw = _selection_bytes(path)
        row = _request(raw)
        if row.get("kind") in ("rejected_public_selection", "selected_public_tests"):
            refs.append(_registration(path.name, raw, row, stored=True))
    return refs


def measured_status(result: dict[str, Any]) -> str:
    """Older observers could label a real call failure unverified after teardown."""
    if any(
        failed_pytest_call(check)
        for source in (
            result,
            result.get("input_control", {}),
            *result.get("reference_controls", ()),
        )
        for check in source.get("checks", ())
    ):
        return "failed"
    return str(result["status"])


def selected_measurement_summary(
    measured: dict[str, Any], digest: str
) -> dict[str, Any]:
    return {
        "candidate": measured["candidate"],
        "tree": measured["tree"],
        "status": measured["status"],
        "plan_statuses": {
            row["registered_request"]["plan"]: row["result"]["status"]
            for row in measured["runs"]
        },
        "file": "selected-public-tests.json",
        "sha256": digest,
    }


def restore_selected_measurements(root: Path, view: dict[str, Any]) -> None:
    """Recover an atomically published measurement, never the lost reviewer's opinion."""
    for entry in view["reviews"]:
        if (
            entry["status"] not in ("running", "interrupted")
            or "selected_public_tests" in entry
        ):
            continue
        request = entry.get("request", {})
        plans = set(request.get("selected_public_plans", ()))
        if not plans:
            continue
        path = attempt_folder(root, entry, review=True) / "selected-public-tests.json"
        try:
            measured, digest = read_record(path)
        except FileNotFoundError:
            continue  # The controller can stop before the first measurement.
        candidate = request["candidate"]
        # Earlier writers did not bind the review number in the report. Check
        # the delivery receipt and each original registration in either case.
        number = request.get("delivery_attempt")
        delivery_sha = request.get("delivery_receipt_sha256")
        # Before explicit delivery IDs, identical commits could be delivered
        # again. No review can precede a registration it actually exercised.
        earliest = max((row["owner_attempt"] for row in measured["runs"]), default=0)
        matches = [
            attempt
            for attempt in view["attempts"]
            if attempt["status"] == "delivered"
            and attempt["candidate"] == candidate
            and attempt["attempt"] >= earliest
            and ("delivery_attempt" not in request or attempt["attempt"] == number)
            and (
                "delivery_receipt_sha256" not in request
                or attempt["receipt_sha256"] == delivery_sha
            )
        ]
        if len(matches) != 1 or ("delivery_attempt" in request and not delivery_sha):
            raise ValueError(
                "cannot identify the delivery for interrupted public tests"
            )
        turn = matches[0]
        receipt, _ = read_receipt(root, view, turn, review=False)
        delivery = receipt["delivery"]
        registered = {
            (owner["attempt"], ref["request_id"]): ref["sha256"]
            for owner in view["attempts"]
            if owner["attempt"] <= turn["attempt"]
            for ref in owner.get("selected_requests", ())
        }
        summary = selected_measurement_summary(measured, digest)
        if (
            (
                "review_binding" in measured
                and measured["review_binding"] != review_handoff_binding(view, entry)
            )
            or entry["start_candidate"] != candidate
            or delivery["candidate"] != candidate
            or measured["candidate"] != candidate
            or measured["tree"] != delivery["tree"]
            or len(summary["plan_statuses"]) != len(measured["runs"])
        ):
            raise ValueError(
                "interrupted public tests differ from the review reservation"
            )
        for row in measured["runs"]:
            ref, result = row["registered_request"], row["result"]
            if (
                registered.get((row["owner_attempt"], ref["request_id"]))
                != ref["sha256"]
                or ref["plan"] not in plans
                or result["candidate"] != candidate
                or result["tree"] != delivery["tree"]
            ):
                raise ValueError(
                    "interrupted public test differs from its registration"
                )
        entry["selected_public_tests"] = summary


def registered_attempts(
    root: Path,
    attempts: list[dict[str, Any]],
    repo: Path | None = None,
    *,
    aliases: _Aliases | None = None,
    external_inputs: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Check every receipt, including duplicates. Derive new keys without rewriting history."""
    result = []
    checked: dict[tuple[str, str, str], str | None] = {}
    for turn in attempts:
        if not turn.get("selected_requests"):
            result.append(turn)
            continue
        refs = []
        for ref in turn["selected_requests"]:
            raw = _receipt(root, turn["attempt"], ref)
            observed = _request(raw)
            current = _registration(ref["file"], raw, observed, stored=True)
            names = {ref["plan"], current["plan"]}
            if ref != current and ref != _registration(
                ref["file"], raw, observed, legacy=True
            ):
                raise ValueError(
                    "owner selected public test differs from its registration"
                )
            if repo is not None and observed.get("test_sources"):
                # A temporary test or fixture can disappear from the delivery but
                # still be restored from the owner's original frozen selection.
                role = turn.get("request", {}).get("role")
                baseline, candidate = observed["baseline"], observed["candidate"]
                key = (baseline, candidate, planning_json(role))
                if key not in checked:
                    try:
                        check_owner_commit(repo, baseline, candidate, role)
                    except DeliveryRejected as error:
                        checked[key] = str(error)
                    else:
                        checked[key] = None
                from .owner_selected_tests import registration_contexts

                scoped, *previous = registration_contexts(repo, observed)
                if scoped is not observed or "test_context_version" in scoped:
                    if aliases is not None:
                        names.update(
                            _registration(ref["file"], raw, older)["plan"]
                            for older in previous
                        )
                    current = _registration(ref["file"], raw, scoped)
                if checked[key]:
                    # Keep this obligation registered. An earlier approval based
                    # on the out-of-scope source cannot attest to the new check.
                    current["scope_error"] = checked[key]
            if observed.get("kind") == "selected_public_tests":
                current["observed_status"] = measured_status(observed)
                if external_inputs is not None:
                    from .owner_selected_tests import runtime_reference_paths

                    if runtime_reference_paths(observed["runtime"]):
                        external_inputs.add(ref["sha256"])
            if aliases is not None:
                for name in names - {current["plan"]}:
                    aliases.setdefault(name, {})[turn["attempt"], ref["request_id"]] = (
                        current
                    )
            refs.append(current)
        result.append({**turn, "selected_requests": refs})
    return result


def registered_key(root: Path, attempts: list[dict[str, Any]], repo: Path) -> list[str]:
    """Use the same inputs for progress detection and review, even for old registrations."""
    return selected_evidence_key(registered_attempts(root, attempts, repo))


def _receipt(root: Path, attempt: int, ref: dict[str, Any]) -> bytes:
    file: str = ref["file"]
    path = root / f"run-{attempt}" / "public-tests" / file
    if (
        Path(file).name != file
        or path.resolve() != root.resolve() / f"run-{attempt}" / "public-tests" / file
    ):
        raise ValueError("invalid owner selected public test receipt path")
    raw = _selection_bytes(path)
    if hashlib.sha256(raw).hexdigest() != ref["sha256"]:
        raise ValueError(
            "owner selected public test receipt differs from its registration"
        )
    return raw


def _read_request(root: Path, attempt: int, ref: dict[str, Any]) -> dict[str, Any]:
    return _request(_receipt(root, attempt, ref))


def verify_input_control(root: Path, repo: Path, row: dict[str, Any]) -> None:
    """An earlier passed control may have restored the implementation too."""
    from .owner_selected_tests import earlier_control_covers_delivery

    result = row["result"]
    control = result["input_control"]
    if control["status"] != "passed" or any(
        control[key] != result[key] for key in ("candidate", "tree", "source_candidate")
    ):
        raise ValueError("public input control does not cover the delivered candidate")
    version = control.get("input_control_version")
    if type(version) is int and version == 1:
        if changed := control.get("changed_data"):
            required, overlap = control_settings(changed, result, control)
            if overlap or required != control.get("configuration_inputs", []):
                raise ValueError("the delivered configuration needs a fresh review")
        if settings := control.get("configuration_inputs"):
            extra = control.get("configuration_control", {})
            original = _read_request(
                root, row["owner_attempt"], row["registered_request"]
            )
            if (
                original["candidate"] != result["source_candidate"]
                or not isinstance(extra, dict)
                or extra.get("configuration_inputs") != settings
                or control_settings(
                    control.get("changed_data", []), result, control, extra
                )
                != (settings, False)
                or extra.get("status") != "passed"
                or type(extra.get("exit_code")) is not int
                or extra.get("exit_code") != 0
                or not extra.get("checks")
                or not all(c.get("passed") is True for c in extra["checks"])
                or any(
                    extra.get(k) != control[k]
                    for k in ("candidate", "tree", "source_candidate")
                )
                or extra.get("missing_cases")
                or _cases(original) - _cases(extra)
                or not earlier_control_covers_delivery(
                    repo, original, result, configuration=True
                )
            ):
                raise ValueError("the delivered configuration needs a fresh review")
        return
    if version is None:
        original = _read_request(root, row["owner_attempt"], row["registered_request"])
        if original["candidate"] == result[
            "source_candidate"
        ] and earlier_control_covers_delivery(repo, original, result):
            return
    raise ValueError(
        "the input control cannot confirm the delivered implementation. Request a fresh review"
    )


def _cases(record: dict[str, Any]) -> set[str]:
    return {
        phase["nodeid"]
        for check in record.get("checks", ())
        for phase in check.get("observation", {}).get("phase_results", ())
        if phase.get("call") and "nodeid" in phase
    }


class ControlSource(NamedTuple):
    candidate: str
    tests: frozenset[str]


def _replacement_controls(
    changes: list[dict[str, Any]],
) -> dict[str, dict[ControlSource, set[str]]]:
    """Carry unresolved inputs across corrections, including duplicate plans."""
    active: dict[str, dict[ControlSource, set[str]]] = {}
    for change in changes:
        if not change["applied"] or change["target_kind"] != "registered_selection":
            continue
        inherited = active.pop(change["target_plan"], {})
        prior = change.get("prior_measurement", {}).get("result", {})
        control = prior.get("input_control", {})
        if paths := control.get("displaced_modules"):
            source = ControlSource(
                control["source_candidate"], frozenset(prior.get("test_sources", paths))
            )
            inherited.setdefault(source, set()).update(paths)
        for saved in change.get("earlier_controls", ()):
            source = ControlSource(saved["source_candidate"], frozenset(saved["tests"]))
            inherited.setdefault(source, set()).add(saved["module"])
        for source, affected in inherited.items():
            current = active.setdefault(change["replacement_plan"], {})
            current.setdefault(source, set()).update(affected)
    return active


def _measure(
    repo: Path,
    baseline: str,
    candidate: IntegrationCandidate,
    original: dict[str, Any],
    deadline: float,
    *,
    restore: bool,
    context: ControlSource | None = None,
    delivered_settings: tuple[str, ...] = (),
) -> dict[str, Any]:
    from .owner_selected_tests import run_selected_tests

    result = run_selected_tests(
        repo=repo,
        baseline=baseline,
        candidate=candidate,
        selection=original["selection"],
        runtime=original["runtime"],
        source_candidate=original["candidate"],
        seconds=deadline - time.monotonic(),
        restore_context=restore,
        context_candidate=context.candidate if context else None,
        context_tests=context.tests if context else frozenset(),
        delivered_settings=delivered_settings,
    )
    if (
        result.get("candidate") != candidate.commit
        or result.get("tree") != candidate.tree
    ):
        raise ValueError(
            "selected public test result differs from the delivered candidate"
        )
    if result["status"] == "passed" and (
        original.get("runtime_inputs_incomplete")
        or result.get("runtime_inputs_sha256") != original.get("runtime_inputs_sha256")
    ):
        result["delivered_inputs"] = {
            key: result.get(key) for key in ("status", "exit_code", "output")
        }
        result.update(
            status="unverified",
            exit_code=None,
            output="The registered public runtime inputs cannot be confirmed. Restore the original references before review.",
        )
    return result


def _control(
    repo: Path,
    baseline: str,
    candidate: IntegrationCandidate,
    original: dict[str, Any],
    deadline: float,
    context: ControlSource | None = None,
    *,
    delivery: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Require the original control before comparing a mixed set of inputs."""
    primary = _measure(
        repo, baseline, candidate, original, deadline, restore=True, context=context
    )
    current = delivery or {}
    changed = primary.get("changed_data", [])
    if changed:
        settings, overlap = control_settings(changed, current, primary)
        if settings:
            primary["configuration_inputs"] = settings
    else:
        settings = primary.get("configuration_inputs", [])
        overlap = False
    if primary["status"] != "passed" or _cases(original) - _cases(primary):
        if settings or (changed and not primary.get("displaced_modules")):
            primary["displaced_modules"] = sorted(
                set(primary.get("displaced_modules", ())) | set(settings or changed)
            )
        return primary
    if not settings:
        return primary
    if not overlap and time.monotonic() < deadline:
        extra = _measure(
            repo,
            baseline,
            candidate,
            original,
            deadline,
            restore=True,
            context=context,
            delivered_settings=tuple(settings),
        )
        if missing := _cases(original) - _cases(extra):
            extra["missing_cases"] = sorted(missing)
        primary["configuration_control"] = {
            k: v
            for k, v in extra.items()
            if k not in {"runtime", "selection", "test_sources"}
        }
        if (
            extra["status"] == "passed"
            and not missing
            and extra.get("configuration_inputs") == settings
            and control_settings(changed, current, primary, extra) == (settings, False)
        ):
            return primary
    # A mixed set of files can be incompatible even for a correct migration.
    primary.update(
        status="unverified",
        exit_code=None,
        displaced_modules=settings,
        output="Could not verify the delivered configuration against the registered test inputs.",
    )
    return primary


def _repeat(
    repo: Path,
    baseline: str,
    candidate: IntegrationCandidate,
    original: dict[str, Any],
    deadline: float,
) -> dict[str, Any]:
    from .owner_selected_tests import registration_contexts

    current = _measure(repo, baseline, candidate, original, deadline, restore=False)
    if current["status"] != "passed" or not original.get("test_sources"):
        return current
    required = _cases(original)
    missing = required - _cases(current)
    delivered = {key: current.get(key) for key in ("status", "exit_code", "output")}
    registered = registration_contexts(repo, original)[0]
    expected = registered["test_context_sha256"]
    if current.get("test_context_sha256") != expected:
        # Check both input sets on the delivered implementation under one deadline.
        # A refreshed oracle cannot approve its own new answer.
        control = _control(
            repo,
            baseline,
            candidate,
            original,
            deadline,
            delivery=current,
        )
        current["input_control"] = {
            k: v
            for k, v in control.items()
            if k not in {"runtime", "selection", "test_sources"}
        }
        if control["status"] == "passed":
            restored = control.get("retained_implementation", {}).get(
                "registered_context_sha256", control.get("test_context_sha256")
            )
            if expected is not None and restored != expected:
                raise ValueError("registered pytest input digest changed")
            missing.update(required - _cases(control))
        else:
            message = "The registered pytest inputs did not pass on this delivery."
            if (
                control["status"] == "unverified"
                and control.get("displaced_modules")
                and not control.get("changed_data")
                and not missing
                and required <= _cases(control)
                and control.get("checks")
                and all(check.get("passed") is True for check in control["checks"])
            ):
                message = (
                    "The recorded assertions passed, but restoring registered inputs "
                    "may have replaced implementation code. Compare the files in "
                    "input_control.displaced_modules with input_control.source_candidate "
                    "and review the fix with its original reference inputs."
                )
            current.update(
                status=control["status"], exit_code=control["exit_code"], output=message
            )
    if missing:
        current["missing_cases"] = sorted(missing)
        if current["status"] == "passed":
            current.update(
                status="unverified",
                exit_code=None,
                output="Previously exercised pytest cases are missing. Restore their coverage before review.",
            )
    if missing or "input_control" in current:
        current["delivered_inputs"] = delivered
    return current


def _check_replacement(
    repo: Path,
    candidate: IntegrationCandidate,
    original: dict[str, Any],
    result: dict[str, Any],
    origins: dict[ControlSource, set[str]],
    deadline: float,
) -> None:
    """A fresh registration must not silently establish a new expected answer."""
    from .owner_selected_tests import replacement_inputs

    try:
        conflicts, rechecks = replacement_inputs(repo, result, origins, deadline)
        for origin, changed in rechecks.items():
            if deadline <= time.monotonic():
                raise TimeoutError("Review budget expired checking replacement inputs")
            control = _control(
                repo,
                result["baseline"],
                candidate,
                original,
                deadline,
                delivery=result,
                context=origin,
            )
            if missing := _cases(original) - _cases(control):
                control["missing_cases"] = sorted(missing)
                if control["status"] == "passed":
                    control.update(
                        status="unverified",
                        exit_code=None,
                        output="Previously exercised pytest cases are missing from the control.",
                    )
            result.setdefault("reference_controls", []).append(
                {
                    k: v
                    for k, v in control.items()
                    if k not in {"runtime", "selection", "test_sources"}
                }
            )
            if control["status"] != "passed":
                conflicts.update(changed)
    except (OSError, ValueError) as error:
        reason = str(error)
    else:
        if not conflicts:
            return
        result["replacement_conflicts"] = sorted(conflicts)
        reason = (
            "The replacement did not verify the delivered implementation against "
            "the original inputs. Check against an independent expected value."
        )
    failed = any(
        measured_status(c) == "failed" for c in result.get("reference_controls", ())
    )
    result.setdefault(
        "delivered_inputs",
        {k: result.get(k) for k in ("status", "exit_code", "output")},
    )
    result.update(
        status="failed" if failed else "unverified",
        exit_code=1 if failed else None,
        output=reason,
    )


def _summary_plan(
    current: list[dict[str, Any]],
    measured: dict[int, list[tuple[str, str]]],
    delivery: int,
    key: str,
    candidates: dict[tuple[int, str], dict[str, Any]],
) -> str:
    """Reunite former duplicates to replay the retirement of a shared key."""
    prefix = []
    for turn in current:
        attempt = turn["attempt"]
        if delivery and attempt > delivery:
            break
        refs = [
            {**ref, "plan": key} if (attempt, ref["request_id"]) in candidates else ref
            for ref in turn.get("selected_requests", ())
        ]
        prefix.append({"attempt": attempt, "selected_requests": refs})
    plans = {r["plan"] for r in candidates.values()}
    prior = {
        number: [(key, status) for plan, status in rows if plan in plans]
        for number, rows in measured.items()
    }
    active, _, _ = selection_history(prefix, prior)
    for attempt, ref in active:
        if ref["plan"] == key:
            return str(candidates[attempt, ref["request_id"]]["plan"])
    raise ValueError("historical measurement has no active selection")


def _review_measurements(
    root: Path,
    current: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
    aliases: _Aliases,
    *,
    details: dict[tuple[int, str], dict[str, Any]] | None = None,
    controls: _Controls | None = None,
) -> dict[int, list[tuple[str, str]]]:
    """Tie historical outcomes to the request still active at the reviewed delivery."""
    measured: dict[int, list[tuple[str, str]]] = {}
    registered = {
        (turn["attempt"], ref["request_id"]): ref
        for turn in current
        for ref in turn.get("selected_requests", ())
    }
    for review in reviews:
        delivery = review.get("request", {}).get("delivery_attempt", 0)
        info = review.get("selected_public_tests", {})
        runs = None
        for key, status in info.get("plan_statuses", {}).items():
            plan = key
            run = None
            candidates = {
                pair: ref
                for pair, ref in aliases.get(key, {}).items()
                if not delivery or pair[0] <= delivery
            }
            plans = {ref["plan"] for ref in candidates.values()}
            ambiguous = key in aliases and len(plans) != 1
            if info.get("sha256") and (status == "unverified" or ambiguous):
                if info.get("file") != "selected-public-tests.json":
                    raise ValueError("invalid selected public test receipt")
                if runs is None:
                    folder = attempt_folder(root, review, review=True)
                    record, _ = read_record(folder / info["file"], info["sha256"])
                    runs = record["runs"]
                (run,) = [r for r in runs if r["registered_request"]["plan"] == key]
                old = run["registered_request"]
                pair = (run["owner_attempt"], old["request_id"])
                ref = registered.get(pair)
                if (
                    not ref
                    or (delivery and pair[0] > delivery)
                    or (ref["plan"] != key and pair not in candidates)
                    or ref["sha256"] != old["sha256"]
                    or run["result"]["status"] != status
                ):
                    raise ValueError(
                        "historical measurement differs from its registration"
                    )
                plan = ref["plan"]
                status = measured_status(run["result"])
            elif ambiguous:
                plan = _summary_plan(current, measured, delivery, key, candidates)
            elif plans:
                plan = plans.pop()
            measured.setdefault(delivery, []).append((plan, status))
            if details is not None and status == "unverified":
                # The owner registration can have passed. Preserve the actual
                # blocker, without copying other checks or the prior opinion.
                prior = {
                    "review_attempt": review.get("attempt"),
                    "delivery_attempt": delivery or None,
                    "plan": key,
                    "status": status,
                }
                if run is None:
                    prior["summary_only"] = True
                else:
                    original = run["registered_request"]
                    prior.update(
                        sha256=info["sha256"],
                        owner_attempt=run["owner_attempt"],
                        request_id=original["request_id"],
                        registration_sha256=original["sha256"],
                        result={
                            k: v for k, v in run["result"].items() if k != "runtime"
                        },
                    )
                    control = run["result"].get("input_control", {})
                    if controls is not None and control.get("displaced_modules"):
                        # A later collection error or timeout cannot clear a measured
                        # conflict. Key it to the active registration, not the plan.
                        saved = controls.setdefault(
                            (run["owner_attempt"], original["request_id"]), {}
                        )
                        source = control["source_candidate"]
                        for path in control["displaced_modules"]:
                            saved[source, path] = {
                                "review_attempt": review.get("attempt"),
                                "sha256": info["sha256"],
                                "source_candidate": source,
                                "tests": sorted(
                                    run["result"].get("test_sources", [path])
                                ),
                                "module": path,
                            }
                details[delivery, plan] = prior
    return measured


def review_plan(
    root: Path,
    attempts: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
    repo: Path,
    *,
    external_inputs: set[str] | None = None,
) -> tuple[
    list[dict[str, Any]], list[Registration], list[Registration], list[dict[str, Any]]
]:
    """Recover the same active obligations for execution and approval readback."""
    aliases: _Aliases = {}
    current = registered_attempts(
        root, attempts, repo, aliases=aliases, external_inputs=external_inputs
    )
    # Prior outcomes only affect explicit corrections. Otherwise every
    # distinct registered plan remains active and must be checked again.
    corrections = any(
        ref.get("replaces_unverified")
        for turn in current
        for ref in turn.get("selected_requests", ())
    )
    details: dict[tuple[int, str], dict[str, Any]] = {}
    controls: _Controls = {}
    prior = (
        _review_measurements(
            root, current, reviews, aliases, details=details, controls=controls
        )
        if corrections
        else {}
    )
    active, retired, decisions = selection_history(
        current, prior, measurement_details=details
    )
    # The request can name an alias. The original active registration is
    # the one that ran, including after duplicates and re-registration.
    applied = (
        d
        for d in decisions
        if d["applied"] and d["target_kind"] == "registered_selection"
    )
    for (attempt, ref), change in zip(retired, applied, strict=True):
        latest = change.get("prior_measurement", {}).get("sha256")
        saved = controls.get((attempt, ref["request_id"]), {})
        if saved:
            # Older approvals checked only whether the old module was displaced.
            # Only decisions with displacement need the new reference replay.
            change["reference_control_version"] = 1
        earlier = [v for v in saved.values() if v["sha256"] != latest]
        if earlier:
            change["earlier_controls"] = earlier
    return current, active, retired, decisions


def review_progress_key(
    root: Path,
    attempts: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
    repo: Path,
) -> list[str]:
    """Observe obligations reactivated after a review, without changing stored keys."""
    current, active, _, _ = review_plan(root, attempts, reviews, repo)
    return selected_evidence_key(current) + sorted(
        "active:" + ref["plan"] for _, ref in active
    )


def review_selected_tests(
    root: Path,
    attempts: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
    repo: Path,
    baseline: str,
    candidate: IntegrationCandidate,
    seconds: float,
) -> dict[str, Any]:
    deadline = time.monotonic() + seconds
    _, plans, superseded, replacements = review_plan(root, attempts, reviews, repo)
    controls = _replacement_controls(replacements)
    runs: list[dict[str, Any]] = []
    historical: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for turn in attempts:
        for ref in turn.get("selected_requests", ()):
            if ref.get("kind") != "rejected_public_selection":
                continue
            original = _read_request(root, turn["attempt"], ref)
            rejected.append(
                {
                    "owner_attempt": turn["attempt"],
                    "request_id": ref["request_id"],
                    "receipt_sha256": ref["sha256"],
                    "reason": original["output"],
                    "kind": "rejected_public_selection",
                    "executed": False,
                    "selection_available": "selection" in original,
                    **{
                        k: original[k]
                        for k in (
                            "selection",
                            "selection_sha256",
                            "request_file_sha256",
                            "candidate",
                            "tree",
                        )
                        if k in original
                    },
                }
            )
    for attempt, ref in superseded:
        original = _read_request(root, attempt, ref)
        source = {"owner_attempt": attempt, "registered_request": ref}
        historical.append(
            {
                **source,
                "original_observation": {
                    k: v for k, v in original.items() if k != "runtime"
                },
            }
        )
    for attempt, ref in plans:
        original = _read_request(root, attempt, ref)
        source = {"owner_attempt": attempt, "registered_request": ref}
        left = deadline - time.monotonic()
        started = time.time()
        if left > 0 and "scope_error" not in ref:
            checked = _repeat(repo, baseline, candidate, original, deadline)
            origins = controls.get(ref["plan"])
            if (
                origins
                and original.get("test_sources")
                and checked["status"] == "passed"
            ):
                _check_replacement(
                    repo, candidate, original, checked, origins, deadline
                )
        else:
            checked = {
                "selection": original["selection"],
                "candidate": candidate.commit,
                "tree": candidate.tree,
                "status": "unverified",
                "exit_code": None,
                "checks": [],
                "output": ref.get(
                    "scope_error",
                    "Review test budget expired before this selection could run",
                ),
            }
        # Only the altered public inputs matter to a control. Do not repeat
        # unrelated observations in every subsequent prompt or receipt.
        controls_for_data = [
            checked.get("input_control", {}),
            *checked.get("reference_controls", ()),
        ]
        if not any(item.get("changed_data") for item in controls_for_data):
            checked.pop("data_reads", None)
            checked.pop("multiple_application_exports", None)
        # Keep host runtime paths out of the model-visible evidence.
        runs.append(
            {
                **source,
                "started_epoch": started,
                "finished_epoch": time.time(),
                "result": {k: v for k, v in checked.items() if k != "runtime"},
            }
        )
    statuses = {row["result"]["status"] for row in runs}
    return {
        "candidate": candidate.commit,
        "tree": candidate.tree,
        "status": "failed"
        if "failed" in statuses
        else "passed"
        if statuses == {"passed"}
        else "unverified",
        "runs": runs,
        "superseded": historical,
        "replacement_requests": replacements,
        "rejected_requests": rejected,
    }
