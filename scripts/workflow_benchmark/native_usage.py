"""Native dispatch receipts and provider-specific cumulative usage."""

import json
import re
from pathlib import Path

from cohort import digest, save, utc

NATIVE = re.compile(r"(codex|claude)-[\da-f]{32}\.jsonl")
KEYS = (
    "input_including_cache",
    "fresh_input",
    "cache_read",
    "cache_write",
    "output",
    "total",
)


def targeted_selections(product):
    """Host-owned original and optional revision directories for a targeted probe."""
    for author in sorted(product.glob("behavior-author-*")):
        if author.is_symlink() or not re.fullmatch(
            r"behavior-author-[0-9a-f]{32}", author.name
        ):
            continue
        for directory, phase in (
            (author, "targeted_selection"),
            (author / "projection-revision", "targeted_projection_revision"),
        ):
            attempt = directory / "repair-attempt.json"
            if (
                not directory.is_symlink()
                and not attempt.is_symlink()
                and attempt.is_file()
            ):
                yield directory, phase


def whole_task_logs(product):
    owners = product / "project-owners"
    if owners.is_symlink():
        return
    for goal in owners.glob("goal-*"):
        if goal.is_symlink() or not re.fullmatch(r"goal-[0-9a-f]{32}", goal.name):
            continue
        for attempt in goal.iterdir():
            slot = re.fullmatch(r"(run|review)-[0-9]+", attempt.name)
            if (
                slot
                and not attempt.is_symlink()
                and not (attempt / "logs").is_symlink()
            ):
                role = "whole_task_owner" if slot[1] == "run" else "whole_task_review"
                yield attempt / "logs", role


def transcripts(state):
    product = state / "workbench-run/product"
    # Product-owned recorder directories only. A repository (or a candidate)
    # can itself contain logs and filenames resembling native transcripts.
    dirs = [
        state / "direct/logs",
        product / "logs/consultations",
        product / "logs/projects",
    ]
    dirs.extend(directory for directory, _ in whole_task_logs(product))
    for pattern in (
        "leaf-review-*",
        "leaf-revision-*",
        "leaf-work-*",
        "stage-*-planning-*",
        "review-stage-*",
        "behavior-author-*",
    ):
        dirs.extend(p / "logs" for p in product.glob(pattern) if not p.is_symlink())
    dirs.extend(
        directory / "logs"
        for directory, phase in targeted_selections(product)
        if phase == "targeted_projection_revision"
    )
    # Read scratch sessions from the same host-owned slots as the seat ledger.
    # Its leaves can also contain model-authored files under sibling directories.
    for stage in product.glob("stage-*-scratch"):
        if not stage.is_symlink() and re.fullmatch(
            r"stage-[0-9a-f]{32}-scratch", stage.name
        ):
            dirs.extend(
                leaf / "logs"
                for leaf in stage.glob("leaf-*")
                if not leaf.is_symlink()
                and re.fullmatch(r"leaf-[0-9a-f]{32}", leaf.name)
            )
    dirs.extend(
        review / "logs"
        for review in product.glob("scratch-review-stage-*")
        if not review.is_symlink()
        and re.fullmatch(r"scratch-review-stage-[0-9a-f]{32}", review.name)
    )
    for directory in dirs:
        if directory.is_dir() and not directory.is_symlink():
            for path in directory.rglob("*.jsonl"):
                if NATIVE.fullmatch(path.name) and not path.is_symlink():
                    yield path


def events(path):
    with path.open("rb") as stream:
        for line in stream:
            if not line.endswith(b"\n"):
                break
            record = json.loads(line)
            yield record, record.get("message") or {}


def dispatch(path):
    request = {}
    turn = None
    thread_id = None
    has_prompt = False
    for row, msg in events(path):
        kind = row["kind"]
        if kind == "requested":
            request = {key: row.get(key) for key in ("model", "effort", "permission")}
        if kind == "spawn" and "--model" in row["argv"]:
            has_prompt = True
        if kind == "send" and msg.get("method") == "turn/start":
            turn = msg["id"]
            thread_id = msg["params"].get("threadId")
            has_prompt = True
        if kind != "recv" or not has_prompt:
            continue
        received = msg.get("method") == "turn/started" or (
            turn is not None
            and msg.get("id") == turn
            and msg.get("result", {}).get("turn")
        )
        assistant = msg.get("type") == "assistant" and msg.get("message", {}).get(
            "content"
        )
        terminal_answer = (
            msg.get("type") == "result"
            and msg.get("session_id")
            and msg.get("is_error") is not True
            and isinstance(msg.get("usage", {}).get("output_tokens"), int)
            and msg["usage"]["output_tokens"] > 0
        )
        if received or assistant or terminal_answer:
            return {
                "native": str(path),
                "seq": row["seq"],
                "event": msg.get("method") or msg.get("type") or "turn/start response",
                "request": request,
                "session_id": msg.get("session_id")
                or msg.get("params", {}).get("threadId")
                or thread_id,
                "observed_utc": utc(),
                "native_t": row.get("t"),
            }
    return None


def first_event(folder, job):
    proof = folder / "first-native-request.json"
    if proof.exists():
        return
    state = Path(job["state_dir"])
    for path in sorted(transcripts(state), key=lambda f: f.stat().st_mtime_ns):
        info = dispatch(path)
        if info:
            save(
                proof,
                {
                    **info,
                    "arm": job["arm"],
                    "baseline": job["baseline"],
                    "problem_sha256": digest(job["problem_statement"].encode()),
                    "dispatch_job_sha256": digest((folder / "job.json").read_bytes()),
                },
            )
            return


def meter(path):
    provider = path.name.split("-", 1)[0]
    request = {}
    session = None
    terminal = False
    submitted = False
    codex_requests = 0
    latest_rpc = latest_turn = None
    latest_usage = False
    cumulative = {}
    estimate = None
    model = None
    wire_effort = None
    wire_model = None
    reroutes = []
    usage_seq = None
    last_total = -1
    first_t = last_t = None
    for row, msg in events(path):
        if isinstance(row.get("t"), (int, float)):
            last_t = row["t"]
            if first_t is None:
                first_t = last_t
        if row["kind"] == "requested":
            request = {k: row.get(k) for k in ("model", "effort", "permission")}
        if row["kind"] == "spawn" and "--model" in row["argv"]:
            submitted = True
            argv = row["argv"]
            wire_model = argv[argv.index("--model") + 1]
            wire_effort = (
                argv[argv.index("--effort") + 1] if "--effort" in argv else None
            )
        if row["kind"] == "send" and msg.get("method") == "turn/start":
            codex_requests += 1
            latest_rpc = msg.get("id")
            latest_turn = None
            latest_usage = terminal = False
            submitted = True
            wire_effort = msg["params"].get("effort")
            wire_model = msg["params"].get("model")
        if row["kind"] != "recv":
            continue
        if latest_rpc is not None and msg.get("id") == latest_rpc:
            latest_turn = (msg.get("result", {}).get("turn") or {}).get("id")
        params = msg.get("params", {})
        if msg.get("method") in {"model/rerouted", "turn/modelRerouted"}:
            reroutes.append(
                {
                    "seq": row["seq"],
                    "from": params.get("fromModel"),
                    "to": params.get("toModel"),
                }
            )
        if msg.get("method") == "thread/started":
            session = params["thread"]["id"]
        if (
            msg.get("method") == "thread/tokenUsage/updated"
            and params.get("threadId") == session
        ):
            u = params["tokenUsage"]["total"]
            if (
                u["totalTokens"] < last_total
                or u["inputTokens"] + u["outputTokens"] != u["totalTokens"]
            ):
                raise ValueError("Invalid cumulative usage in " + str(path))
            last_total = u["totalTokens"]
            cached = u["cachedInputTokens"]
            writes = u.get("cacheWriteInputTokens")
            cumulative = {
                "input_including_cache": u["inputTokens"],
                "fresh_input": (
                    u["inputTokens"] - cached - writes if writes is not None else None
                ),
                "cache_read": cached,
                "cache_write": writes,
                "output": u["outputTokens"],
                "total": last_total,
            }
            usage_seq = row["seq"]
            if codex_requests <= 1 or (
                latest_turn and params.get("turnId") == latest_turn
            ):
                latest_usage = True
        if (
            msg.get("method") == "turn/completed"
            and params.get("threadId") == session
            and (
                codex_requests <= 1
                or (latest_turn and (params.get("turn") or {}).get("id") == latest_turn)
            )
        ):
            terminal = True
        if msg.get("type") == "system" and msg.get("subtype") == "init":
            session = msg["session_id"]
        if msg.get("type") == "result" and session and msg.get("session_id") == session:
            terminal = True
            usage = msg.get("usage", {})
            fields = [
                "input_tokens",
                "cache_creation_input_tokens",
                "cache_read_input_tokens",
                "output_tokens",
            ]
            if all(isinstance(usage.get(k), int) for k in fields):
                fresh, writes, cached, out = (usage[k] for k in fields)
                cumulative = {
                    "input_including_cache": fresh + writes + cached,
                    "fresh_input": fresh,
                    "cache_read": cached,
                    "cache_write": writes,
                    "output": out,
                    "total": fresh + writes + cached + out,
                }
                usage_seq = row["seq"]
            estimate = msg.get("total_cost_usd")
            model = list(msg.get("modelUsage", {}))
    if not submitted and not request:
        return None
    return {
        "native": str(path),
        "sha256": digest(path.read_bytes()),
        "provider": provider,
        "model_request_sent": submitted,
        "session_id": session,
        "sent_model": wire_model,
        "reroutes": reroutes,
        "sent_effort": wire_effort,
        "actual_effort": None,
        "requested": request,
        "reported_models": model,
        "terminal": terminal,
        "usage_seq": usage_seq,
        "recorded_seconds": last_t - first_t if first_t is not None else None,
        "complete_counts": cumulative
        if terminal and cumulative and (codex_requests <= 1 or latest_usage)
        else None,
        "last_reported": cumulative or None,
        "client_estimate_usd": estimate,
    }


def unique_sessions(entries):
    sessions = {}
    for entry in entries:
        key = entry["provider"], entry["session_id"] or entry["sha256"]
        previous = sessions.get(key)
        if previous is None:
            sessions[key] = entry
        elif previous["sha256"] != entry["sha256"]:
            raise ValueError(f"Conflicting recordings for {key}")
        elif previous.get("acceptance_phase", "").startswith(
            "supplement_"
        ) and not entry.get("acceptance_phase", "").startswith("supplement_"):
            # A byte-for-byte carry belongs to the earlier session that was actually dispatched.
            sessions[key] = entry
    return list(sessions.values())


def usage_totals(sessions, arm=None):
    totals = {}
    for provider in ("codex", "claude"):
        rows = [r for r in sessions if r["provider"] == provider]
        totals[provider] = {}
        for field in KEYS:
            counts = [(r["complete_counts"] or {}).get(field) for r in rows]
            known = sum(n for n in counts if n is not None)
            totals[provider][field] = {
                "known_subtotal": known,
                "complete_total": known
                if None not in counts
                and (sessions or (arm, provider) in {("S", "claude"), ("O", "codex")})
                else None,
                "missing_sessions": counts.count(None),
            }
    return totals


def summarize(state, arm=None):
    entries = [
        entry for path in transcripts(state) if (entry := meter(path)) is not None
    ]
    result = {}
    if arm == "W":
        from workbench_usage import attribute_acceptance

        result["acceptance"] = attribute_acceptance(
            state / "workbench-run/product", entries
        )
    sessions = unique_sessions(entries)
    return {
        **result,
        "sessions": sessions,
        "totals": usage_totals(sessions, arm),
        "actual_billed_usd": None,
    }
