"""Enroll acceptance criteria before running public probes and bind their observed results."""

from __future__ import annotations

import json
import os
import re
import stat
from collections import Counter
from pathlib import Path, PurePosixPath
from typing import Any

from multi_agent.core import acceptance_assessment
from multi_agent.core.acceptance_witnesses import pytest_witness, scenario_key
from multi_agent.core.events import thaw_json
from multi_agent.core.integration import IntegrationMember
from multi_agent.core.review_input import ExecutedCommand, IntegrationReviewInput
from multi_agent.core.task_execution import task_execution_hash, task_execution_json

from .behavior_evidence import MAX_BEHAVIOR_BYTES, unverified_check, verdict_exit_code
from .workspaces import _git

permits_extension = acceptance_assessment.permits_extension


def criteria(members: tuple[IntegrationMember, ...]) -> list[dict[str, Any]]:
    return [
        {
            "task_run_id": m.task_run_id,
            "task_hash": m.task_input.card.task_hash,
            "ordinal": i,
            "text": text,
        }
        for m in members
        for i, text in enumerate(m.task_input.card.acceptance_criteria, 1)
    ]


def _text(x: Any) -> bool:
    return isinstance(x, str) and bool(x.strip())


def _hash(x: Any) -> bool:
    return isinstance(x, str) and bool(re.fullmatch("[a-f0-9]{64}", x))


def _unique(
    rows: Any, keys: set[str], field: str, optional: frozenset[str] = frozenset()
) -> dict[str, dict[str, Any]]:
    if not isinstance(rows, list):
        raise TypeError("expected acceptance entries as an array")
    out = {}
    for row in rows:
        if (
            not isinstance(row, dict)
            or set(row) - optional != keys
            or not _text(row[field])
            or row[field] in out
        ):
            raise ValueError("invalid or duplicate acceptance entry")
        out[row[field]] = row
    return out


def check_plan(
    plan: Any, iid: str, candidate: str, source: list[dict[str, Any]]
) -> dict[str, Any]:
    if (
        not isinstance(plan, dict)
        or set(plan) - {"required_probes"}
        != {"version", "integration_id", "candidate", "scenarios", "rows"}
        or type(plan["version"]) is not int
        or plan["version"] != 1
        or plan["integration_id"] != iid
        or plan["candidate"] != candidate
        or not isinstance(plan["rows"], list)
    ):
        raise ValueError("acceptance plan must bind this integration and candidate")
    tests = _unique(
        plan["scenarios"],
        {"id", "probe_sha256", "expected"},
        "id",
        frozenset({"check_name"}),
    )
    required = plan.get("required_probes", [])
    if (
        not isinstance(required, list)
        or any(not _hash(p) for p in required)
        or len(set(required)) != len(required)
    ):
        raise ValueError("expected distinct registered prerequisite probe hashes")
    if not all(_hash(t["probe_sha256"]) for t in tests.values()):
        raise ValueError("each scenario requires its frozen executable probe SHA256")
    keys = [scenario_key(s) for s in tests.values()]
    if not all(_text(name) for _, name in keys) or len(set(keys)) != len(keys):
        raise ValueError("each scenario needs a distinct check name within its probe")
    known = {(c["task_run_id"], c["ordinal"]): c for c in source}
    seen = set()
    used = set()
    for row in plan["rows"]:
        if (
            not isinstance(row, dict)
            or set(row)
            != {
                "task_run_id",
                "task_hash",
                "ordinal",
                "text",
                "coverage",
                "obligations",
            }
            or not isinstance(row["task_run_id"], str)
            or type(row["ordinal"]) is not int
        ):
            raise ValueError("invalid acceptance criterion identity")
        key = row["task_run_id"], row["ordinal"]
        if key in seen or known.get(key) != {
            k: row[k] for k in ("task_run_id", "task_hash", "ordinal", "text")
        }:
            raise ValueError(
                "acceptance criterion differs from its frozen member, card hash, ordinal or text"
            )
        seen.add(key)
        if row["coverage"] not in ("partial", "complete", "joint"):
            raise ValueError("acceptance coverage must be complete, partial or joint")
        obligations = _unique(
            row["obligations"],
            {"id", "text", "scenarios"},
            "id",
            frozenset({"kind", "command"}),
        )
        if row["coverage"] == "complete" and not obligations:
            raise ValueError(
                "complete coverage needs at least one registered obligation"
            )
        for o in obligations.values():
            if ("kind" in o or "command" in o) and (
                o.get("kind") != "registered_command" or not _text(o.get("command"))
            ):
                raise ValueError(
                    "command obligations require their frozen command name"
                )
            ids = o["scenarios"]
            if (
                not _text(o["text"])
                or not isinstance(ids, list)
                or not ids
                or not all(_text(i) and i in tests for i in ids)
                or len(set(ids)) != len(ids)
            ):
                raise ValueError(
                    "obligation needs distinct registered scenarios and a description"
                )
            used.update(ids)
        if (
            row["coverage"] == "joint"
            and len(
                {
                    tests[s]["probe_sha256"]
                    for o in obligations.values()
                    for s in o["scenarios"]
                }
            )
            < 2
        ):
            raise ValueError(
                "joint coverage requires complementary scenarios from distinct registered probes"
            )
    if used != set(tests):
        raise ValueError("unassigned acceptance scenarios")
    if len(task_execution_json(plan).encode()) > MAX_BEHAVIOR_BYTES:
        raise ValueError("acceptance plan exceeds byte limit")
    return plan


def read_raw(
    path: Path, repository: Path, not_before_ns: int
) -> tuple[dict[str, Any], str]:
    import hashlib

    if not path.is_absolute() or path.resolve().is_relative_to(repository.resolve()):
        raise ValueError(
            "behavior observations must come from a host file outside the candidate repository"
        )
    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as f:
        info = os.fstat(f.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_mtime_ns < not_before_ns:
            raise ValueError(
                "behavior observation must be a regular result created after registration"
            )
        data = f.read(MAX_BEHAVIOR_BYTES + 1)
    if len(data) > MAX_BEHAVIOR_BYTES:
        raise ValueError("behavior result exceeds byte limit")
    raw = json.loads(data)
    if not isinstance(raw, dict):
        raise TypeError("expected a behavior result object")
    return raw, hashlib.sha256(data).hexdigest()


def _command_witness(
    row: dict[str, Any],
    candidate: str,
    commands: tuple[ExecutedCommand, ...],
    test_evidence_hash: str | None,
) -> bool | None:
    """Validate command claims from sealed bytes, independently of temporary host files."""
    import hashlib

    obs = row.get("observation")
    if not isinstance(obs, dict):
        return None
    if "registered_command" in obs or obs.get("mode") == "verified_registered_receipt":
        from .task_context import _json_bytes

        if not (
            obs.get("mode") == "verified_registered_receipt"
            and _text(obs.get("registered_command"))
            and _hash(test_evidence_hash)
            and obs.get("test_evidence_hash") == test_evidence_hash
            and _hash(obs.get("stdout_sha256"))
            and type(obs.get("exit_code")) is int
            and type(row.get("actual")) is int
            and row["actual"] == obs["exit_code"]
            and type(row.get("expected")) is int
            and row["expected"] == 0
        ):
            return False
        for command in commands:
            manifest = thaw_json(command.manifest)
            if not isinstance(manifest, dict):
                continue
            declared = manifest.get("command")
            if not isinstance(declared, dict):
                continue
            args = declared.get("args")
            actual = manifest.get("actual_result")
            if not isinstance(args, list) or not isinstance(actual, dict):
                continue
            if (
                declared.get("name") == obs["registered_command"]
                and obs.get("argv") == [declared["executable"], *args]
                and command.stdout.sha256 == obs.get("workbench_stdout_sha256")
                and command.stdout.sha256 == obs["stdout_sha256"]
                and type(actual.get("exit_code")) is int
                and actual["exit_code"] == obs["exit_code"]
                and manifest.get("candidate") == candidate
                and manifest.get("qualified") is True
                and hashlib.sha256(_json_bytes(manifest)).hexdigest()
                == obs.get("manifest_sha256")
            ):
                break
        else:
            return False
        if "command_stdout_sha256" not in obs:
            return True
        if obs["command_stdout_sha256"] != obs["stdout_sha256"]:
            return False
    if "command_stdout_sha256" in obs:
        # A registered workbench command can emit a structured black-box observation.
        # Require the already sealed stdout itself to contain this check, including its verdict.
        fields = ("name", "id", "expected", "actual", "passed")
        want = {k: row[k] for k in fields if k in row}
        for command in commands:
            if command.stdout.sha256 != obs["command_stdout_sha256"]:
                continue
            for line in command.stdout.content.splitlines():
                if line.startswith(b"PUBLIC_BEHAVIOR="):
                    try:
                        actual = json.loads(line.removeprefix(b"PUBLIC_BEHAVIOR="))
                    except (ValueError, UnicodeError):
                        continue
                    if isinstance(actual, dict) and task_execution_json(
                        actual
                    ) == task_execution_json(want):
                        return True
        return False
    return None


def current_command_witnesses(
    packet: dict[str, Any] | None, source: IntegrationReviewInput
) -> bool:
    if not packet:
        return True
    return all(
        _command_witness(
            row,
            source.source.candidate or "",
            source.commands,
            source.test_evidence_hash,
        )
        is not False
        for row in packet["checks"]
        if isinstance(row, dict) and row.get("kind") != "unverified"
    )


def _runtime_witness(
    row: dict[str, Any],
    repo: Path,
    candidate: str,
    commands: tuple[ExecutedCommand, ...],
    test_evidence_hash: str | None = None,
) -> bool:
    """A declaration or syntax-only result is insufficient to substantiate a runtime row."""
    import hashlib

    obs = row.get("observation")
    if not isinstance(obs, dict):
        return False
    command_match = _command_witness(row, candidate, commands, test_evidence_hash)
    if command_match is not None:
        return command_match
    public = obs.get("public_test")
    name = (
        public.partition("::")[0]
        if isinstance(public, str)
        else obs.get("candidate_file")
    )
    if (
        not isinstance(name, str)
        or not name.strip()
        or name.startswith("/")
        or any(part in ("", ".", "..", ".git") for part in name.split("/"))
        or "\x00" in name
        or str(PurePosixPath(name)) != name
    ):
        return False
    line = _git(repo, "--literal-pathspecs", "ls-tree", "-z", candidate, "--", name)
    meta, _, listed = line.rstrip(b"\x00").partition(b"\t")
    if listed != name.encode() or not meta.startswith(
        (b"100644 blob ", b"100755 blob ")
    ):
        return False
    if public is None:
        return (
            _text(obs.get("action"))
            and _text(obs.get("function"))
            and type(obs.get("observations")) is int
            and obs["observations"] > 0
        )
    if not _text(public) or not _hash(obs.get("file_sha256")):
        return False
    oid = meta.split()[2].decode()
    if (
        hashlib.sha256(_git(repo, "cat-file", "blob", oid)).hexdigest()
        != obs["file_sha256"]
    ):
        return False
    return pytest_witness(row)


def refusal(
    gate: dict[str, Any] | None, *, behavior_passed: bool | None, review_status: str
) -> str | None:
    if gate is not None and not gate["passed"]:
        reasons = [
            f"{r['task_run_id']} #{r['ordinal']} {r['status']}: {r['text']} ({', '.join(r['failed'] + r['missing'])})"
            for r in gate["rows"]
            if r["status"] != "passed"
        ]
        reasons += [
            f"required probe {p['probe_sha256']} {p['status']}"
            for p in gate.get("required_probes", [])
            if p["status"] != "passed"
        ]
        return (
            "frozen acceptance criteria lack passing behavioral evidence: "
            + "; ".join(reasons)
        )
    if gate is not None and not gate.get("independently_reviewed"):
        return "frozen acceptance criteria lack independent per-criterion coverage judgments"
    if behavior_passed is None:
        return "frozen behavioral test has unverified observations"
    if not behavior_passed:
        return "candidate failed the frozen behavioral test"
    if review_status != "ready":
        return "integration requires passing tests and a ready review"
    return None


def _check_component_rows(
    packet: dict[str, Any],
    component: dict[str, Any],
    checks: list[Any],
) -> None:
    """Bind the process output to the rows actually used for remeasurement."""
    from multi_agent.core.review_input import behavior_components

    probe = component["probe_sha256"]
    expected = Counter(map(task_execution_json, checks))
    # The submission reader checks slice bounds, order and disjointness.
    owned = component.get("checks")
    span = component.get("repair_check_slice")
    if span is not None:
        owned = packet["checks"][slice(*span)]
    elif "checks" not in component and len(packet.get("component_evidence", ())) == 1:
        owned = packet["checks"]
    if (
        not isinstance(owned, list)
        or Counter(map(task_execution_json, owned)) != expected
    ):
        raise ValueError(f"component checks must match the raw result of probe {probe}")

    if "component_evidence" in component:
        # A nested diagnostic with no measurements can still block the
        # review. No nested receipt can transfer the rows to another run.
        leaves = tuple(
            behavior_components({**component, "checks": owned}, for_repair=True)
        )
        assigned: Counter[str] = Counter()
        for leaf in leaves:
            if not leaf.get("checks") and leaf.get("passed") is not True:
                continue
            if any(
                leaf.get(k) != component[k] for k in ("probe_sha256", "result_sha256")
            ):
                raise ValueError(
                    f"nested component changes execution for probe {probe}"
                )
            rows = leaf.get("checks", owned if len(leaves) == 1 else ())
            assigned.update(map(task_execution_json, rows))
        if assigned and assigned != expected:
            raise ValueError(f"incomplete nested component checks for probe {probe}")


def observed(
    plan: dict[str, Any],
    registration: dict[str, Any],
    packet: dict[str, Any] | None,
    repository: Path,
    commands: tuple[ExecutedCommand, ...] = (),
    test_evidence_hash: str | None = None,
) -> list[dict[str, Any]]:
    """Read host results once, before review. Snapshots replay without the temporary files."""
    if not packet or "acceptance_coverage" not in packet:
        return []
    coverage = packet["acceptance_coverage"]
    if (
        not isinstance(coverage, dict)
        or set(coverage) != {"version", "integration_id", "plan_sha256", "executions"}
        or type(coverage["version"]) is not int
        or coverage["version"] != 1
        or coverage["integration_id"] != plan["integration_id"]
        or coverage["plan_sha256"] != task_execution_hash(plan)
        or not isinstance(coverage["executions"], list)
    ):
        raise ValueError(
            "behavior observations do not match the registered acceptance plan"
        )
    parts = packet.get("component_evidence", [packet])
    if not isinstance(parts, list) or any(not isinstance(p, dict) for p in parts):
        raise ValueError("invalid candidate behavior components")
    runs: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for p in parts:
        runs.setdefault(
            (p.get("probe_sha256", ""), p.get("result_sha256", "")), []
        ).append(p)
    included = Counter(task_execution_json(c) for c in packet["checks"])
    values = []
    seen = set()
    for f in coverage["executions"]:
        if (
            not isinstance(f, dict)
            or set(f) != {"probe_sha256", "sha256", "path"}
            or not _hash(f["sha256"])
            or not _hash(f["probe_sha256"])
            or not isinstance(f["path"], str)
        ):
            raise ValueError("invalid acceptance execution receipt")
        probe = f["probe_sha256"]
        matches = runs.get((probe, f["sha256"]))
        if probe in seen or probe not in registration["probes"] or not matches:
            raise ValueError(
                "unregistered, duplicated or mismatched executable behavior result"
            )
        if len(matches) != 1:
            raise ValueError(f"ambiguous behavior components for probe {probe}")
        component = matches[0]
        seen.add(probe)
        raw, h = read_raw(Path(f["path"]), repository, registration["probes"][probe])
        if (
            h != f["sha256"]
            or raw.get("candidate") != plan["candidate"]
            or component.get("candidate") != plan["candidate"]
            or "passed" not in raw
            or "passed" not in component
            or raw["passed"] is not component.get("passed")
            or not isinstance(raw.get("checks"), list)
            or type(component.get("exit_code")) is not int
            or component["exit_code"] != verdict_exit_code(raw["passed"])
            or (
                raw["passed"] is None
                and (
                    not raw["checks"]
                    or not all(unverified_check(c) for c in raw["checks"])
                )
            )
        ):
            raise ValueError(
                "raw behavior execution differs from the host's candidate-bound verdict"
            )
        _check_component_rows(packet, component, raw["checks"])
        if probe in plan.get("required_probes", []):
            measured = []
            unverified = []
            for c in raw["checks"]:
                if (
                    isinstance(c, dict)
                    and c.get("kind") != "unverified"
                    and type(c.get("passed")) is bool
                ):
                    measured.append(c["passed"])
                elif unverified_check(c):
                    unverified.append({"name": c["name"], "reason": c["reason"]})
                else:
                    raise ValueError("invalid required-probe outcome")
            if raw["passed"] is not (all(measured) if measured else None):
                raise ValueError(
                    "required probe verdict differs from its actual check results"
                )
            values.append(
                {
                    "kind": "required_probe",
                    "probe_sha256": probe,
                    "result_sha256": h,
                    "passed": raw["passed"],
                    "passed_checks": measured.count(True),
                    "failed_checks": measured.count(False),
                    "unverified": unverified,
                }
            )
        ids = set()
        for c in raw["checks"]:
            key = task_execution_json(c)
            if included[key] <= 0:
                raise ValueError("raw observation is absent from the review evidence")
            included[key] -= 1
            if not isinstance(c, dict) or c.get("kind", raw.get("kind")) != "behavior":
                continue
            name = c.get("name", c.get("id"))
            if (
                not _text(name)
                or "expected" not in c
                or "actual" not in c
                or type(c.get("passed")) is not bool
            ):
                continue
            if not _runtime_witness(
                c, repository, plan["candidate"], commands, test_evidence_hash
            ):
                continue
            if name in ids:
                raise ValueError("ambiguous duplicated behavior observation")
            ids.add(name)
            values.append(
                {
                    "id": name,
                    "observation": c["observation"],
                    "probe_sha256": probe,
                    "result_sha256": h,
                    "expected": c["expected"],
                    "actual": c["actual"],
                    "passed": c["passed"],
                }
            )
    return values


def ledger(
    plan: dict[str, Any], source: list[dict[str, Any]], values: list[dict[str, Any]]
) -> dict[str, Any]:
    tests = {s["id"]: s for s in plan["scenarios"]}
    registered = {(r["task_run_id"], r["ordinal"]): r for r in plan["rows"]}
    seen = {(v["probe_sha256"], v["id"]): v for v in values if "id" in v}
    runs = {v["probe_sha256"]: v for v in values if v.get("kind") == "required_probe"}
    required = [
        {
            "probe_sha256": p,
            "result_sha256": runs[p]["result_sha256"] if p in runs else None,
            "status": "unverified"
            if p not in runs
            else "failed"
            if runs[p]["passed"] is False
            else "unverified"
            if runs[p]["passed"] is None or runs[p]["unverified"]
            else "passed",
            **(
                {
                    k: runs[p][k]
                    for k in ("passed_checks", "failed_checks", "unverified")
                }
                if p in runs
                else {}
            ),
        }
        for p in plan.get("required_probes", [])
    ]
    rows = []
    for criterion in source:
        row = registered.get((criterion["task_run_id"], criterion["ordinal"]))
        missing = []
        failed = []
        obligations = []
        if not row or row["coverage"] == "partial":
            missing.append("criterion lacks a complete registered obligation set")
        for o in row["obligations"] if row else []:
            results = []
            for name in o["scenarios"]:
                test = tests[name]
                v = seen.get(scenario_key(test))
                if v and (
                    v.get("observation", {}).get("registered_command")
                    != o.get("command")
                ):
                    v = None
                if not v or task_execution_json(v["expected"]) != task_execution_json(
                    test["expected"]
                ):
                    status = "unverified"
                    missing.append(name)
                elif not v["passed"] or task_execution_json(
                    v["actual"]
                ) != task_execution_json(test["expected"]):
                    status = "failed"
                    failed.append(name)
                else:
                    status = "passed"
                results.append(
                    {
                        "id": name,
                        "status": status,
                        "probe_sha256": test["probe_sha256"],
                        "result_sha256": v["result_sha256"] if v else None,
                    }
                )
            obligations.append({"id": o["id"], "text": o["text"], "scenarios": results})
        rows.append(
            {
                **criterion,
                "status": "failed" if failed else "unverified" if missing else "passed",
                "missing": missing,
                "failed": failed,
                "obligations": obligations,
                **(
                    {"review_required": "joint"}
                    if row and row["coverage"] == "joint"
                    else {}
                ),
            }
        )
    return {
        "plan": plan,
        "plan_sha256": task_execution_hash(plan),
        "observations": values,
        "rows": rows,
        "required_probes": required,
        "passed": bool(rows)
        and all(r["status"] == "passed" for r in [*rows, *required]),
    }


def check_frozen_gate(
    gate: dict[str, Any],
    source: list[dict[str, Any]],
    packet: dict[str, Any] | None,
    iid: str,
    candidate: str,
) -> None:
    """Reconstruct saved results from the frozen registration and its same-input packet."""
    plan = check_plan(gate.get("plan"), iid, candidate, source)
    values = gate.get("observations")
    if not isinstance(values, list):
        raise TypeError("invalid frozen acceptance observations")
    if values:
        if packet is None or not isinstance(packet.get("acceptance_coverage"), dict):
            raise ValueError("observations require a frozen candidate execution packet")
        scope = packet["acceptance_coverage"]
        if scope.get("integration_id") != iid or scope.get(
            "plan_sha256"
        ) != task_execution_hash(plan):
            raise ValueError(
                "frozen observations refer to another criterion registration"
            )
        executions = {(e["probe_sha256"], e["sha256"]) for e in scope["executions"]}
        parts = packet.get("component_evidence", [packet])
        verdicts = {
            (p["probe_sha256"], p.get("result_sha256")): p
            for p in parts
            if p.get("candidate") == candidate
        }
        seen = set()
        raw = set()
        for c in packet["checks"]:
            if (
                isinstance(c, dict)
                and "observation" in c
                and "actual" in c
                and "expected" in c
                and type(c.get("passed")) is bool
            ):
                raw.add(
                    task_execution_json(
                        {
                            "id": c.get("name", c.get("id")),
                            **{
                                k: c[k]
                                for k in ("expected", "actual", "passed", "observation")
                            },
                        }
                    )
                )
        for v in values:
            pair = v["probe_sha256"], v["result_sha256"]
            identity = pair, v.get("id")
            if (
                pair not in executions
                or pair not in verdicts
                or identity in seen
                or not all(_hash(k) for k in pair)
            ):
                raise ValueError(
                    "frozen observation has an invalid or duplicated execution identity"
                )
            seen.add(identity)
            if v.get("kind") == "required_probe":
                if (
                    pair[0] not in plan.get("required_probes", [])
                    or v["passed"] is not verdicts[pair]["passed"]
                ):
                    raise ValueError(
                        "required probe differs from the frozen process verdict"
                    )
            elif (
                task_execution_json(
                    {
                        k: x
                        for k, x in v.items()
                        if k not in ("probe_sha256", "result_sha256")
                    }
                )
                not in raw
            ):
                raise ValueError(
                    "frozen criterion observation is absent from its behavior packet"
                )
    if task_execution_json(gate) != task_execution_json(ledger(plan, source, values)):
        raise ValueError(
            "frozen criterion ledger differs from its registered observations"
        )
