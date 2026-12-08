"""Build a read-only, refreshable comparison from the formal queue and official receipts."""

import argparse
import json
import sqlite3
import statistics
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from cohort import digest, read, save
from native_usage import KEYS, dispatch, transcripts, whole_task_logs
from score_identity import verified_score
from whole_task_delivery import MODE, publications

ARMS = ("W", "S", "O")
TERMINAL = {"sealed", "done", "missing_score"}
UNKNOWN = {None: "?", True: "已解", False: "未解"}


def optional(path):
    return read(path) if path.is_file() else {}


def checked(test, message):
    if not test:
        raise ValueError(message)


def native_proof(root, folder, job, case, instance, arm):
    evidence = optional(folder / "first-native-request.json")
    if not evidence:
        return False
    arena = read(root / "trusted/cases" / case / "arenas.json")
    checked(
        job["arm"] == arm
        and Path(job["state_dir"]).resolve() == (folder / "state").resolve()
        and job["repo"] == arena["arms"][arm]
        and job["baseline"] == arena["baseline"]
        and instance == arena["instance_id"]
        and digest(job["problem_statement"].encode()) == arena["problem_sha256"],
        "job belongs to a different registered case, arm, baseline or private state",
    )
    checked(
        evidence["dispatch_job_sha256"] == digest((folder / "job.json").read_bytes())
        and evidence["baseline"] == job["baseline"]
        and evidence["arm"] == job["arm"]
        and evidence["problem_sha256"] == digest(job["problem_statement"].encode()),
        "first native receipt disagrees with registered job",
    )
    native = Path(evidence["native"])
    checked(
        native in transcripts(Path(job["state_dir"])),
        "native source outside owned logs",
    )
    observed = dispatch(native)
    checked(
        observed
        and all(evidence[k] == v for k, v in observed.items() if k != "observed_utc"),
        "native dispatch cannot be reproduced from original wire",
    )
    return True


def grade_fields(root, row, folder, instance):
    errors = []
    attempts = []
    official = None
    export = optional(folder / "export.json")
    if export:
        data = (folder / "predictions.jsonl").read_bytes()
        (pred,) = [json.loads(line) for line in data.splitlines()]
        patch = pred["model_patch"].encode()
        checked(
            pred["instance_id"] == instance
            and pred.get("n_attempt", 1) == 1
            and pred.get("success") is bool(patch)
            and export["nonempty"] is bool(patch)
            and export["candidate"] == row["candidate"]
            and bool(row["candidate"]) == bool(patch)
            and export["sha256"] == digest(data)
            and export["patch_sha256"] == digest(patch),
            "export identity differs from queue candidate, case or prediction bytes",
        )
    for number in (1, 2):
        label = f"formal-{row['case_id']}-{row['arm']}-{number}"
        path = root / "trusted/grading" / label / "score.json"
        if not path.parent.exists():
            continue
        attempt = {
            "number": number,
            "score": str(path),
            "seconds": None,
            "verified": False,
        }
        attempts.append(attempt)
        if not path.is_file():
            continue
        try:
            checked(bool(export), "official score without sealed export")
            result = verified_score(root, row, folder / "predictions.jsonl", label)
            info = read(path)
            attempt.update(
                seconds=info.get("grader_seconds"), verified=result is not None
            )
            if result is not None:
                checked(official is None, "duplicate completed official attempts")
                checked(
                    not row["grade"] or Path(row["grade"]) == path,
                    "queue grade path differs",
                )
                checked(
                    row["resolved"] is None
                    or bool(row["resolved"]) is result["resolved"],
                    "queue verdict differs from official result",
                )
                official = {
                    **result,
                    "raw_report_sha256": info["report_sha256"],
                    "patch_sha256": info["patch_sha256"],
                }
        except (OSError, ValueError, KeyError, TypeError) as error:
            errors.append(f"{label}: {error}")
    return official, export, attempts, errors


def _public_requests(archive, kind, selected_kind="owner_selected_public_request"):
    if archive.is_symlink():
        return
    for path in sorted(archive.glob("[0-9]*.json")):
        if path.is_symlink():
            continue
        result = read(path)
        if result.get("kind") == "rejected_public_selection":
            continue  # Preserved as a rejected request, not an executed test.
        code = result["exit_code"]
        yield {
            "receipt": str(path),
            "pass": code == 0
            if code is not None and result.get("status") != "unverified"
            else None,
            "seconds": result["finished_epoch"] - result["started_epoch"],
            "kind": selected_kind
            if result.get("kind") == "selected_public_tests"
            else kind,
        }


def tests_and_rework(folder, delivery, arm, finished):
    tests = []
    repairs = 0
    if arm != "W":
        archive = folder / "state/direct/public-tests"
        tests.extend(_public_requests(archive, "public_request"))
        return tests if archive.is_dir() else None, 0 if finished else None
    owner_dir = folder / "state/workbench-run/whole-task"
    if owner_dir.is_dir():
        for logs, role in whole_task_logs(owner_dir.parent / "product"):
            if role == "whole_task_owner":
                tests.extend(
                    _public_requests(
                        logs.parent / "public-tests", "owner_public_request"
                    )
                )
                continue
            tests.extend(
                _public_requests(
                    logs.parent / "public-tests",
                    "reviewer_public_request",
                    "reviewer_selected_public_request",
                )
            )
            if (path := logs.parent / "selected-public-tests.json").is_file():
                selected = read(path)
                for run in selected["runs"]:
                    result = run["result"]
                    checked(
                        result["candidate"] == selected["candidate"]
                        and result["tree"] == selected["tree"],
                        "selected verification does not bind its delivery",
                    )
                    if run.get("reused_receipt"):
                        continue  # The original reviewer request counts this physical execution.
                    tests.append(
                        {
                            "kind": "whole_task_selected_public",
                            "receipt": str(path),
                            "plan": run["registered_request"]["plan"],
                            "pass": {
                                "passed": True,
                                "failed": False,
                                "unverified": None,
                            }[result["status"]],
                            "seconds": run["finished_epoch"] - run["started_epoch"],
                        }
                    )
        for path in sorted((owner_dir / "checks").glob("*/public.json")):
            result = read(path)
            checked(
                result.get("scope") == "whole_task"
                and result["candidate"] == path.parent.name,
                "public test does not bind its owner candidate",
            )
            tests.append(
                {
                    "receipt": str(path),
                    "pass": {"passed": True, "failed": False, "unverified": None}[
                        result["status"]
                    ],
                    "seconds": result["finished_epoch"] - result["started_epoch"],
                    "kind": "whole_task_public",
                }
            )
        revisions = set()
        for path in sorted(owner_dir.parent.glob("[0-9]*-owner-run.json")):
            if not path.stat().st_size:
                continue
            try:
                view = read(path)
            except json.JSONDecodeError:
                continue  # stdout may be incomplete when the driver is stopped
            if view.get("status") != "candidate_ready":
                continue
            attempt = view["attempts"][-1]
            prior, child = attempt["start_candidate"], attempt["candidate"]
            if (
                attempt["status"] != "delivered"
                or not child
                or child != view["candidate"]
                or child == prior
            ):
                continue
            review = optional(owner_dir / "checks" / prior / "review.json")
            if not review or review["candidate"] != prior:
                continue
            receipt = read(Path(attempt["receipt"]))
            feedback = receipt.get("reserved_feedback") or receipt.get(
                "inputs", {}
            ).get("public_feedback")
            if feedback and feedback["candidate"] == prior:
                answer = json.loads(feedback["text"])
                if (
                    answer["candidate"] == prior
                    and answer.get("independent_review")
                    and answer["independent_review"]
                    == {
                        key: review["product_review"][key]
                        for key in ("candidate", "summary", "findings", "outcome")
                    }
                ):
                    revisions.add((prior, child))
        return tests, len(revisions)
    if not delivery:
        return None, None
    for call in delivery.get("calls", []):
        if call["label"] not in {"test", "review"}:
            continue
        path = Path(call["stdout"])
        if not path.is_file() or not path.stat().st_size:
            if call["label"] == "test":
                tests.append(
                    {
                        "receipt": str(path),
                        "pass": None,
                        "seconds": None,
                        "kind": "integration_test",
                    }
                )
            continue
        result = read(path)
        if result.get("rework", {}).get("rework_id"):
            repairs += 1
        section = (
            result.get("test")
            if call["label"] == "test"
            else result.get("retest", {}).get("test")
        )
        if not section:
            continue
        # The parent review command includes several seats. Obtain retest duration
        # from the product command recorder, never from the total review wall time.
        wires = [
            Path(section["directory"]) / "logs" / f"command-{i}/wire.jsonl"
            for i, _ in enumerate(section["required_commands"], 1)
        ]
        durations = []
        for wire in wires:
            if wire.is_file():
                records = [json.loads(line) for line in wire.read_bytes().splitlines()]
                if records:
                    durations.append(records[-1]["t"])
        tests.append(
            {
                "receipt": str(path),
                "pass": section["status"] == "succeeded",
                "seconds": sum(durations) if len(durations) == len(wires) else None,
                "kind": "integration_test"
                if call["label"] == "test"
                else "integration_retest",
            }
        )
    return tests, repairs


def cell(root, row, instance):
    arm, case = row["arm"], row["case_id"]
    folder = root / "runs" / case / arm
    job = optional(folder / "job.json")
    terminal = optional(folder / "terminal.json")
    delivery = optional(folder / "delivery.json")
    finished = row["phase"] in TERMINAL and bool(terminal)
    errors = []
    try:
        native = bool(job) and native_proof(root, folder, job, case, instance, arm)
    except (OSError, ValueError, KeyError, TypeError) as error:
        native = False
        errors.append(f"dispatch: {error}")
    host = (folder / "dispatch-claim.json").is_file() or native
    candidate = row["candidate"]
    delivery_valid = True
    whole_task = terminal.get("whole_task")
    try:
        if candidate and arm == "W" and job.get("workflow_mode") == MODE:
            checked(
                finished
                and whole_task
                and whole_task["candidate"] == terminal["candidate"] == candidate
                and whole_task
                in publications(job, row["started"], row["deadline"], rejected=[]),
                "whole-task export lacks its timely owner publication",
            )
        elif candidate:
            checked(
                finished
                and terminal["candidate"] == delivery["candidate"] == candidate
                and delivery["status"] == "delivered"
                and delivery["arm"] == arm
                and delivery.get("delivered_epoch", delivery["finished_epoch"])
                <= row["deadline"],
                "candidate differs from delivery/terminal or exceeded deadline",
            )
        elif (
            finished
            and terminal.get("candidate")
            and row["cause"] == "invalid_delivery"
        ):
            invalid = read(folder / "invalid-delivery.json")
            checked(
                invalid["candidate"] == terminal["candidate"],
                "invalid delivery does not match terminal",
            )
        elif finished:
            checked(terminal.get("candidate") is None, "queue lost terminal candidate")
    except (OSError, ValueError, KeyError, TypeError) as error:
        delivery_valid = False
        errors.append(f"delivery: {error}")
    try:
        official, export, attempts, grade_errors = grade_fields(
            root, row, folder, instance
        )
        if export and whole_task and candidate:
            checked(
                export.get("whole_task") == whole_task,
                "export differs from the owner publication",
            )
        errors.extend(grade_errors)
    except (OSError, ValueError, KeyError, TypeError) as error:
        official, export, attempts = None, {}, []
        errors.append(f"grade: {error}")
    reason = row["cause"] or terminal.get("reason") or delivery.get("reason")
    if not native:
        group = (
            "pre_dispatch_failure"
            if host and finished
            else "dispatch_unconfirmed"
            if host
            else "not_dispatched"
        )
        value = None
    elif not finished:
        group, value = "in_progress", None
    elif not candidate and delivery_valid:
        group, value = "no_delivery", False
    elif candidate and delivery_valid and official is not None:
        group, value = (
            "official_resolved" if official["resolved"] else "official_unresolved",
            official["resolved"],
        )
    else:
        group, value = "unverified_score", None
    public, repairs = tests_and_rework(folder, delivery, arm, finished)
    usage = optional(folder / "usage.json")
    return {
        "case": case,
        "instance_id": instance,
        "arm": arm,
        "queue_index": row["idx"],
        "phase": row["phase"],
        "host_started": host,
        "native_dispatch_confirmed": native,
        "class": group,
        "protocol_resolved": value,
        "official": official,
        "candidate": candidate,
        "whole_task": whole_task if delivery_valid and candidate else None,
        "scoreable": bool(candidate and delivery_valid and export.get("nonempty")),
        "terminal": finished,
        "reason": reason,
        "integrity_errors": errors,
        "wall_seconds": terminal.get("delivery_wall_seconds") if finished else None,
        "timed_out": (
            bool(
                reason and ("deadline" in reason.lower() or "timeout" in reason.lower())
            )
            or bool(
                row["deadline"] is not None
                and row["ended"] is not None
                and row["ended"] >= row["deadline"]
            )
        )
        if finished
        else None,
        "public_tests": public,
        "formal_rework_attempts": repairs,
        "grader_attempts": attempts,
        "export": {
            k: export[k] for k in ("sha256", "patch_sha256", "nonempty") if k in export
        },
        "usage": usage or None,
        "evidence": {
            name: str(folder / name)
            for name in (
                "job.json",
                "dispatch-claim.json",
                "first-native-request.json",
                "delivery.json",
                "terminal.json",
                "usage.json",
                "export.json",
            )
            if (folder / name).is_file()
        },
    }


def observed_sum(values):
    values = list(values)
    known = [v for v in values if v is not None]
    return {
        "known_subtotal": sum(known),
        "missing": len(values) - len(known),
        "complete_total": sum(known) if len(known) == len(values) else None,
    }


def totals(rows):
    count, resolved = len(rows), sum(r["protocol_resolved"] is True for r in rows)
    unknown = sum(r["protocol_resolved"] is None for r in rows)
    completed = [r for r in rows if r["terminal"]]
    wall = observed_sum(r["wall_seconds"] for r in completed)
    known_wall = [r["wall_seconds"] for r in completed if r["wall_seconds"] is not None]
    providers = {}
    for p in ("codex", "claude"):
        units = [(r["usage"] or {}).get("totals", {}).get(p) for r in completed]
        data = {}
        for key in KEYS:
            vals = [(unit or {}).get(key, {}) for unit in units]
            data[key] = {
                "known_subtotal": sum(v.get("known_subtotal", 0) for v in vals),
                "complete_total": observed_sum(v.get("complete_total") for v in vals)[
                    "complete_total"
                ],
                "missing_arm_totals": sum(
                    v.get("complete_total") is None for v in vals
                ),
            }
        sessions = [
            s
            for r in completed
            for s in (r["usage"] or {}).get("sessions", [])
            if s["provider"] == p
        ]
        cost = observed_sum(s.get("client_estimate_usd") for s in sessions)
        missing_ledgers = sum(r["usage"] is None for r in completed)
        if missing_ledgers:
            cost["complete_total"] = None
        data.update(
            recorded_sessions=len(sessions),
            missing_arm_ledgers=missing_ledgers,
            client_estimated_usd=cost,
            actual_billed_usd=None,
            total_tokens_per_resolved=(
                data["total"]["complete_total"] / resolved
                if not unknown
                and resolved
                and data["total"]["complete_total"] is not None
                else None
            ),
        )
        providers[p] = data
    return {
        "registered": count,
        "terminal_arms": len(completed),
        "scoreable_deliveries": sum(r["scoreable"] for r in rows),
        "owner_public_verification": dict(
            Counter(r["whole_task"]["verification"] for r in rows if r["whole_task"])
        ),
        "owner_independent_review": dict(
            Counter(r["whole_task"]["review"] for r in rows if r["whole_task"])
        ),
        "native_confirmed": sum(r["native_dispatch_confirmed"] for r in rows),
        "resolved": resolved,
        "unresolved": count - resolved - unknown,
        "unknown": unknown,
        "resolved_fraction_bounds": [resolved / count, (resolved + unknown) / count],
        "host_opportunity_bounds": [
            resolved / count,
            (
                resolved
                + unknown
                - sum(r["class"] == "pre_dispatch_failure" for r in rows)
            )
            / count,
        ],
        "classes": dict(Counter(r["class"] for r in rows)),
        "providers": providers,
        "wall_seconds": wall,
        "observed_wall_median": statistics.median(known_wall) if known_wall else None,
        "seconds_per_resolved": wall["complete_total"] / resolved
        if not unknown and resolved and wall["complete_total"] is not None
        else None,
        "timeouts": sum(r["timed_out"] is True for r in rows),
        "repairs": observed_sum(r["formal_rework_attempts"] for r in completed),
        "public_tests_known": sum(len(r["public_tests"] or []) for r in completed),
        "missing_public_test_ledgers": sum(
            r["public_tests"] is None for r in completed
        ),
        "passed_public_tests": sum(
            t["pass"] is True for r in completed for t in r["public_tests"] or []
        ),
        "public_test_seconds": observed_sum(
            s
            for r in completed
            for s in (
                [None]
                if r["public_tests"] is None
                else [t["seconds"] for t in r["public_tests"]]
            )
        ),
        "grader_seconds": observed_sum(
            a["seconds"] for r in rows for a in r["grader_attempts"]
        ),
    }


def comparison(rows, other):
    pairs = {}
    for r in rows:
        pairs.setdefault(r["case"], {})[r["arm"]] = r
    known = Counter()
    low = high = 0
    options = {key: [0, 0] for key in ("W_win", "W_loss", "tie")}
    disagreements = []
    for case, sides in pairs.items():
        w, b = (sides[arm]["protocol_resolved"] for arm in ("W", other))
        delta = [
            int(x) - int(y)
            for x in ((False, True) if w is None else (w,))
            for y in ((False, True) if b is None else (b,))
        ]
        low += min(delta)
        high += max(delta)
        for n, key in ((1, "W_win"), (-1, "W_loss"), (0, "tie")):
            options[key][0] += int(set(delta) == {n})
            options[key][1] += int(n in delta)
            if w is not None and b is not None and delta == [n]:
                known[key] += 1
                if n:
                    disagreements.append(
                        {
                            "case": case,
                            "W": sides["W"]["evidence"],
                            other: sides[other]["evidence"],
                        }
                    )
    size = len(pairs)
    complete = sum(known.values())
    return {
        "known_pairs": complete,
        "missing_pairs": size - complete,
        "known_counts": {k: known[k] for k in options},
        "count_bounds": options,
        "net_resolved_bounds": [low, high],
        "resolution_rate_difference_bounds": [low / size, high / size],
        "disagreements": disagreements,
    }


def build(root):
    registration = read(root / "registration.json")
    checked(
        read(root / "registration-seal.json")["sha256"]
        == digest((root / "registration.json").read_bytes()),
        "registration seal mismatch",
    )
    expected = registration["protocol"]["case_order"]
    db_path = root / "queue.sqlite3"
    queued = {}
    if db_path.exists():
        with sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True) as db:
            db.row_factory = sqlite3.Row
            queued = {
                (r["case_id"], r["arm"]): dict(r)
                for r in db.execute("SELECT * FROM attempts")
            }
    rows = []
    preparation = {}
    for ix, item in enumerate(expected):
        case = item["case"]
        checked(sorted(item["order"]) == sorted(ARMS), "invalid registered arm order")
        prep = optional(root / "trusted/cases" / case / "prepared.json")
        preparation[case] = {
            "official_mask_and_init_seconds": prep.get("seconds"),
            "source": str(root / "trusted/cases" / case / "prepared.json")
            if prep
            else None,
        }
        for pos, arm in enumerate(item["order"]):
            idx = ix * 3 + pos
            row = queued.pop(
                (case, arm),
                dict.fromkeys(
                    (
                        "started",
                        "deadline",
                        "ended",
                        "candidate",
                        "cause",
                        "grade",
                        "resolved",
                    )
                )
                | {"idx": idx, "case_id": case, "arm": arm, "phase": "waiting"},
            )
            checked(row["idx"] == idx, "queue order differs from registration")
            rows.append(cell(root, row, item["instance_id"]))
    checked(
        not queued and len(rows) == registration["protocol"]["formal_arms"],
        "queue membership differs from registration",
    )
    summary = {arm: totals([r for r in rows if r["arm"] == arm]) for arm in ARMS}
    finalized = all(r["terminal"] and r["protocol_resolved"] is not None for r in rows)
    return {
        "registration_sha256": digest((root / "registration.json").read_bytes()),
        "generated_utc": datetime.now(UTC).isoformat(),
        "rows": rows,
        "summary": summary,
        "pairs": {"W-" + other: comparison(rows, other) for other in ("S", "O")},
        "preparation_by_case": preparation,
        "fully_determined": finalized,
        "ranking": (
            [
                {
                    "resolved": n,
                    "arms": [a for a in ARMS if summary[a]["resolved"] == n],
                }
                for n in sorted({s["resolved"] for s in summary.values()}, reverse=True)
            ]
            if finalized
            else None
        ),
    }


def markdown(doc):
    labels = {
        "pre_dispatch_failure": "派发前产品失败",
        "dispatch_unconfirmed": "派发待核实",
        "not_dispatched": "未派发",
        "in_progress": "执行中",
        "no_delivery": "已派发无交付",
        "unverified_score": "缺有效判分",
        "official_resolved": "官方已解",
        "official_unresolved": "官方未解",
    }

    def n(value):
        if value is None:
            return "—"
        if isinstance(value, float):
            return f"{value:,.2f}"
        return f"{value:,}"

    def seconds(metric):
        return (
            n(metric["complete_total"])
            if metric["complete_total"] is not None
            else f"≥ {n(metric['known_subtotal'])}"
        )

    lines = [
        "# 工作流基准比较",
        "",
        f"刷新时间 {doc['generated_utc']}。完整登记 {len(doc['rows'])} 个单元。",
        "未取得原生派发回执的单元效果未知。已派发并终止且无有效交付按协议计未解。官方原文判决独立展示。",
        "",
        "| 组 | 已解 / 登记 | 协议未解 | 未知 | 解决率上下界 | 已证派发 | 已终态 | 墙钟中位秒 | 超时 | 公开测试通过 / 已观测 | 正式返工 | 评分秒 |",
        "|---|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for arm in ARMS:
        v = doc["summary"][arm]
        lo, hi = v["resolved_fraction_bounds"]
        lines.append(
            f"| {arm} | {v['resolved']} / {v['registered']} | {v['unresolved']} | {v['unknown']} | "
            f"{lo:.1%}–{hi:.1%} | {v['native_confirmed']} | {v['terminal_arms']} | {n(v['observed_wall_median'])} | "
            f"{v['timeouts']} | {v['passed_public_tests']} / {v['public_tests_known']} | {seconds(v['repairs'])} | {seconds(v['grader_seconds'])} |"
        )
    lines += [
        "",
        "### 配对比较",
        "",
        "| 比较 | 有效 / 缺配对 | W 胜 / 负 / 平 | 净多解题数上下界 | 解决率差上下界 |",
        "|---|---|---|---|---|",
    ]
    for pair, v in doc["pairs"].items():
        counts = v["known_counts"]
        lo, hi = v["resolution_rate_difference_bounds"]
        lines.append(
            f"| {pair} | {v['known_pairs']} / {v['missing_pairs']} | {counts['W_win']} / {counts['W_loss']} / {counts['tie']} | "
            f"{v['net_resolved_bounds'][0]} 至 {v['net_resolved_bounds'][1]} | {lo:.1%} 至 {hi:.1%} |"
        )
    lines += [
        "",
        "完整批次排名按解决数并列分组。"
        if doc["fully_determined"]
        else "批次仍有未知结果，三组排名待定。",
    ]
    if doc["ranking"]:
        lines.append(
            "；".join(
                f"{'、'.join(g['arms'])}（{g['resolved']} 题）" for g in doc["ranking"]
            )
        )
    lines += [
        "",
        "### 已终态组别的原生用量",
        "",
        "含缓存输入及总量按提供方原始口径。缺项显示已知小计的下界；账单未提供。",
        "",
        "| 组 / 提供方 | 会话 | 含缓存输入 | 新输入 | 缓存读 | 缓存写 | 输出 | 总计 | 缺用量账本的组次 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for arm in ARMS:
        for provider, p in doc["summary"][arm]["providers"].items():
            fields = " | ".join(seconds(p[k]) for k in KEYS)
            lines.append(
                f"| {arm} / {provider} | {p['recorded_sessions']} | {fields} | {p['missing_arm_ledgers']} |"
            )
    lines += [
        "",
        "### 逐题组别",
        "",
        "| 题 | 组 | 原生派发 | 协议分类 | 官方判决 | 目标通过率 | 回归数 | 补丁已应用 | 墙钟秒 | 证据 |",
        "|---|---|---|---|---|---|---:|---|---:|---|",
    ]
    for r in doc["rows"]:
        off = r["official"] or {}
        evidence = r["evidence"]
        links = [
            f"[{label}](<{path}>)"
            for label, path in (
                ("派发", evidence.get("first-native-request.json")),
                ("终态", evidence.get("terminal.json")),
                ("补丁", evidence.get("export.json")),
                ("官方报告", off.get("raw_report")),
            )
            if path
        ]
        lines.append(
            f"| {r['case']} | {r['arm']} | {'有据' if r['native_dispatch_confirmed'] else '未证实'} | {labels[r['class']]} | "
            f"{UNKNOWN[off.get('resolved')]} | {n(off.get('pass_rate'))} | {n(off.get('regressions'))} | "
            f"{ {True: '是', False: '否', None: '—'}[off.get('applied')] } | {n(r['wall_seconds'])} | {' · '.join(links)} |"
        )
    owners = [r for r in doc["rows"] if r.get("whole_task")]
    if owners:
        lines += [
            "",
            "### 整题负责人交付",
            "",
            "| 题 | 候选 | 可评分 | 公开验证 | 独审签署 | 待验事项 |",
            "|---|---|---|---|---|---|",
        ]
        for r in owners:
            record = r["whole_task"]
            private = Path(r["evidence"]["job.json"]).parent / "state/workbench-run"

            def link(label, source, base=private):
                return f"[{label}](<{base / source['file']}>)" if source else label

            verification = {
                "passed": "通过",
                "failed": "失败",
                "pending": "待验",
                "unverified": "实测未证实",
            }[record["verification"]]
            review = {
                "signed": "已签",
                "rejected": "拒签",
                "pending": "待审",
                "unverified": "独审未证实",
            }[record["review"]]
            pending = (
                "、".join(record["pending"]).replace("|", "\\|").replace("\n", " ")
                or "—"
            )
            lines.append(
                f"| {r['case']} | {link(record['candidate'][:12], record['owner_receipt'])} | "
                f"{'是' if r['scoreable'] else '待核实'} | {link(verification, record['verification_receipt'])} | "
                f"{link(review, record['review_receipt'])} | {pending} |"
            )
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument(
        "--out", type=Path, help="Report directory; defaults to ROOT/report"
    )
    args = parser.parse_args()
    root = args.root.resolve(strict=True)
    out = args.out or root / "report"
    value = build(root)
    save(out / "comparison.json", value)
    # Atomically replace Markdown too, so readers never see only half the table.
    import tempfile

    with tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=out, delete=False
    ) as target:
        target.write(markdown(value))
    Path(target.name).replace(out / "comparison.md")


if __name__ == "__main__":
    main()
