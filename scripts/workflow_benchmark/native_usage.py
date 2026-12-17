"""Native dispatch receipts and provider-specific cumulative usage."""

import hashlib
import json
import math
import re
from pathlib import Path

from cohort import MODEL_PROTOCOL, digest, read, save, utc

NATIVE = re.compile(r"(codex|claude)-[\da-f]{32}\.jsonl")
METER_ERRORS = (
    OSError,
    ValueError,
    TypeError,
    LookupError,
    AttributeError,
    OverflowError,
    RecursionError,
)
KEYS = (
    "input_including_cache",
    "fresh_input",
    "cache_read",
    "cache_write",
    "output",
    "total",
)


def owned_path(path, root):
    """Only traverse physical descendants of the arm's private directory."""
    if not path.is_relative_to(root) or ".." in path.parts:
        return False
    while path != root:
        if path.is_symlink():
            return False
        path = path.parent
    return not root.is_symlink()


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
    if product.is_symlink() or owners.is_symlink():
        return
    for goal in owners.glob("goal-*"):
        if (
            goal.is_symlink()
            or not goal.is_dir()
            or not re.fullmatch(r"goal-[0-9a-f]{32}", goal.name)
        ):
            continue
        for attempt in goal.iterdir():
            slot = re.fullmatch(r"(run|review)-[0-9]+", attempt.name)
            if (
                slot
                and not attempt.is_symlink()
                and attempt.is_dir()
                and not (attempt / "logs").is_symlink()
            ):
                role = "whole_task_owner" if slot[1] == "run" else "whole_task_review"
                yield attempt / "logs", role


def transcripts(state, arm=None):
    product = state / "workbench-run/product"
    direct = state / "direct/logs"
    if arm != "W" and owned_path(direct, state):
        yield from _recorders(direct)
    if arm in ("S", "O") or not owned_path(product, state):
        return
    # Product-owned recorder directories only. A repository (or a candidate)
    # can itself contain logs and filenames resembling native transcripts.
    dirs = [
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
        if owned_path(directory, product):
            yield from _recorders(directory)


def _recorders(directory):
    for path in directory.rglob("*.jsonl"):
        if NATIVE.fullmatch(path.name) and not path.is_symlink() and path.is_file():
            yield path


def events(path, fingerprint=None):
    with path.open("rb") as stream:
        for line in stream:
            if fingerprint is not None:
                fingerprint.update(line)
            if not line.endswith(b"\n"):
                break
            record = json.loads(line)
            yield record, record.get("message") or {}


class _CodexTurn:
    """Bind a single native turn to its client's two start requests."""

    def __init__(self):
        self.thread_request = self.turn_request = None
        self.thread = self.target = self.turn = None
        self.fresh = False
        self.valid = True
        self.sent = set()
        self.started = {}
        self.notifications = []

    def _request(self, key, method, params):
        if key is not None:
            if key in self.sent:
                self.valid = False
                return
            self.sent.add(key)
        if method == "thread/start":
            self.valid = (
                key is not None and not self.thread_request and not self.turn_request
            )
            self.thread_request = key
        elif method == "turn/start":
            self.target = params.get("threadId") if isinstance(params, dict) else None
            self.valid = (
                key is not None
                and not self.turn_request
                and isinstance(self.target, str)
                and bool(self.target)
                and (
                    not self.thread_request
                    or (self.thread_request[0] == key[0] and self.target == self.thread)
                )
            )
            self.turn_request = key

    def _response(self, key, row, msg):
        if key is None or key not in (self.thread_request, self.turn_request):
            return
        field = "thread" if key == self.thread_request else "turn"
        result = msg.get("result")
        started = result.get(field) if isinstance(result, dict) else None
        value = started.get("id") if isinstance(started, dict) else None
        if "error" in msg or not isinstance(value, str) or not value:
            self.valid = False
        elif field == "thread":
            self.valid = self.thread is None
            self.thread = value
            self.fresh = (
                started.get("forkedFromId") is None and started.get("turns", []) == []
            )
        elif self.turn is not None:
            self.valid = False
        else:
            self.turn = value
            return self.started.get(value, row)

    def observe(self, row, msg):
        """Return the first provable receipt, preserving an early start notice."""
        if not self.valid:
            return
        proc = row.get("proc")
        if proc is not None and not isinstance(proc, str):
            return
        identifier = msg.get("id")
        key = (proc, identifier) if type(identifier) in (int, str) else None
        method = msg.get("method")
        params = msg.get("params")
        if row["kind"] == "send" and method:
            self._request(key, method, params)
            return
        if row["kind"] != "recv" or row.get("stream", "stdout") != "stdout":
            return
        if "method" not in msg:
            return self._response(key, row, msg)

        if (
            not self.turn_request
            or self.turn_request[0] != proc
            or not msg.keys().isdisjoint({"id", "result", "error"})
            or not isinstance(params, dict)
            or params.get("threadId") != self.target
        ):
            return
        if method in ("turn/started", "turn/completed"):
            turn = params.get("turn")
            turn_id = turn.get("id") if isinstance(turn, dict) else None
            if method == "turn/started":
                if not self.thread_request and "turn" not in params:
                    # Earlier ledgers can prove receipt on the requested thread,
                    # but cannot establish that its cumulative cost is ours.
                    return row
                if isinstance(turn_id, str):
                    self.started.setdefault(turn_id, row)
                return
            if not isinstance(turn, dict) or (
                "status" in turn
                and turn["status"] not in ("completed", "failed", "interrupted")
            ):
                return
            params = {}  # Do not retain completed turn items for the meter.
        elif method in (
            "model/rerouted",
            "turn/modelRerouted",
            "thread/tokenUsage/updated",
        ):
            turn_id = params.get("turnId")
        else:
            return
        self.notifications.append((turn_id, row["seq"], method, params))

    def measurements(self):
        if self.valid and self.turn:
            for turn, seq, method, params in self.notifications:
                # Even a proven turn in an inherited thread reports the
                # entire thread's running total, not a per-turn cost.
                if turn != self.turn or (
                    method == "thread/tokenUsage/updated" and not self.fresh
                ):
                    continue
                yield seq, method, params


def _count(value):
    return type(value) is int and value >= 0


def _codex_totals(usage, previous):
    total = usage.get("total") if isinstance(usage, dict) else None
    keys = ("inputTokens", "outputTokens", "totalTokens", "cachedInputTokens")
    if not isinstance(total, dict) or not all(_count(total.get(k)) for k in keys):
        return None
    writes = total.get("cacheWriteInputTokens")
    cached = total["cachedInputTokens"]
    # Even without a write count we know the sum of fresh and cache-write inputs.
    other = total["inputTokens"] - cached
    if (
        (writes is not None and not _count(writes))
        or total["inputTokens"] + total["outputTokens"] != total["totalTokens"]
        or other < (writes or 0)
        or other
        < previous.get("input_including_cache", 0) - previous.get("cache_read", 0)
    ):
        return None
    return {
        "input_including_cache": total["inputTokens"],
        "fresh_input": other - writes if writes is not None else None,
        "cache_read": cached,
        "cache_write": writes,
        "output": total["outputTokens"],
        "total": total["totalTokens"],
    }


def _claude_answer(msg):
    if msg.get("type") == "assistant":
        return bool(msg.get("message", {}).get("content"))
    return (
        msg.get("type") == "result"
        and msg.get("session_id")
        and msg.get("is_error") is not True
        and isinstance(msg.get("usage"), dict)
        and _count(msg["usage"].get("output_tokens"))
        and msg["usage"]["output_tokens"] > 0
    )


def dispatch(path):
    request = {}
    codex = _CodexTurn() if path.name.startswith("codex-") else None
    has_prompt = False
    for row, msg in events(path):
        kind = row["kind"]
        if kind == "requested":
            request = {key: row.get(key) for key in ("model", "effort", "permission")}
        if codex:
            receipt = codex.observe(row, msg)
            if not receipt:
                continue
            event = receipt["message"].get("method") or "turn/start response"
            session = codex.target
        else:
            if kind == "spawn" and "--model" in row["argv"]:
                has_prompt = True
            if kind != "recv" or not has_prompt or not _claude_answer(msg):
                continue
            receipt = row
            event = msg.get("type")
            session = msg.get("session_id")
        return {
            "native": str(path),
            "seq": receipt["seq"],
            "event": event,
            "request": request,
            "session_id": session,
            "observed_utc": utc(),
            "native_t": receipt.get("t") if valid_time(receipt.get("t")) else None,
        }
    return None


def first_event(folder, job):
    proof = folder / "first-native-request.json"
    if proof.exists():
        return
    state = Path(job["state_dir"])
    for path in sorted(
        transcripts(state, job["arm"]), key=lambda f: f.stat().st_mtime_ns
    ):
        try:
            info = dispatch(path)
        except METER_ERRORS:
            # A broken recording cannot attest dispatch or erase a later receipt.
            continue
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
    if path.is_symlink() or not path.is_file():
        return None
    provider = path.name.split("-", 1)[0]
    codex = _CodexTurn() if provider == "codex" else None
    request = {}
    session = None
    terminal = False
    submitted = False
    cumulative = {}
    estimate = None
    model = None
    wire_effort = None
    wire_model = None
    reroutes = []
    usage_seq = None
    usage_error = None
    last_counts = {}
    first_t = last_t = None
    clock_error = False
    fingerprint = hashlib.sha256()
    for row, msg in events(path, fingerprint):
        if "t" in row:
            t = row["t"]
            if not valid_time(t) or (last_t is not None and t < last_t):
                clock_error = True
            else:
                last_t = t
                if first_t is None:
                    first_t = t
        if row["kind"] == "requested":
            request = {k: row.get(k) for k in ("model", "effort", "permission")}
        if codex:
            codex.observe(row, msg)
            if row["kind"] == "send" and msg.get("method") == "turn/start":
                submitted = True
                params = msg.get("params")
                if isinstance(params, dict):
                    wire_effort = params.get("effort")
                    wire_model = params.get("model")
            continue
        if row["kind"] == "spawn" and "--model" in row["argv"]:
            submitted = True
            argv = row["argv"]
            wire_model = argv[argv.index("--model") + 1]
            wire_effort = (
                argv[argv.index("--effort") + 1] if "--effort" in argv else None
            )
        if row["kind"] != "recv":
            continue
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
            if isinstance(usage, dict) and all(_count(usage.get(k)) for k in fields):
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
            else:
                usage_error = "Missing or invalid terminal token counts"
            estimate = msg.get("total_cost_usd")
            if not (
                _count(estimate)
                or (
                    type(estimate) is float
                    and math.isfinite(estimate)
                    and estimate >= 0
                )
            ):
                estimate = None
            model = list(msg.get("modelUsage", {}))
    if not submitted and not request:
        return None
    if codex:
        if codex.valid:
            session = codex.thread or (codex.target if codex.turn else None)
        for seq, method, params in codex.measurements():
            if method == "turn/completed":
                terminal = True
                continue
            if method in {"model/rerouted", "turn/modelRerouted"}:
                reroutes.append(
                    {
                        "seq": seq,
                        "from": params.get("fromModel"),
                        "to": params.get("toModel"),
                    }
                )
                continue
            # Keep delivery and terminal identity even when cost is unknown.
            # A decrease invalidates the sequence, including any later totals.
            counts = _codex_totals(params.get("tokenUsage"), last_counts)
            if (
                usage_error
                or counts is None
                or any(
                    value is not None and value < last_counts.get(field, 0)
                    for field, value in counts.items()
                )
            ):
                usage_error = "Invalid cumulative token counts"
                continue
            # Missing optional counts are unknown for this update, but don't
            # erase a previously observed lower bound for a later update.
            last_counts.update((k, v) for k, v in counts.items() if v is not None)
            cumulative = counts
            usage_seq = seq
    return {
        "native": str(path),
        "sha256": fingerprint.hexdigest(),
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
        "recorded_seconds": last_t - first_t
        if first_t is not None and not clock_error
        else None,
        **({"clock_error": "Invalid recorder time"} if clock_error else {}),
        "complete_counts": cumulative
        if terminal and cumulative and not usage_error
        else None,
        **({"usage_error": usage_error} if usage_error else {}),
        "last_reported": cumulative or None,
        "client_estimate_usd": estimate,
    }


def valid_time(value):
    return type(value) in (int, float) and value >= 0 and math.isfinite(value)


def session_key(entry):
    return entry["provider"], entry["session_id"] or entry["sha256"]


def unique_sessions(entries):
    sessions = {}
    for entry in entries:
        key = session_key(entry)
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


def usage_totals(sessions, arm=None, *, model_protocol=None, missing=()):
    # An unstarted provider has unknown usage unless the registration excludes it.
    excluded = (
        {"claude"}
        if model_protocol == MODEL_PROTOCOL
        else {"S": {"claude"}, "O": {"codex"}}.get(arm, set())
    )
    totals = {}
    for provider in ("codex", "claude"):
        rows = [r for r in sessions if r["provider"] == provider]
        totals[provider] = {}
        for field in KEYS:
            counts = [(r["complete_counts"] or {}).get(field) for r in rows]
            counts.extend(None for s in missing if s["provider"] == provider)
            known = sum(n for n in counts if n is not None)
            totals[provider][field] = {
                "known_subtotal": known,
                "complete_total": known
                if None not in counts and (rows or provider in excluded)
                else None,
                "missing_sessions": counts.count(None),
            }
    return totals


def readings(state, arm):
    return [
        entry for path in transcripts(state, arm) if (entry := meter(path)) is not None
    ]


def _with_session_coverage(ledger, state, arm, model_protocol):
    """The earlier workbench ledger can reveal a lost recording, never supply its counts."""
    sessions = ledger["sessions"]
    result = dict(ledger)
    gaps = {}
    if arm == "W":
        # Keep gaps already observed at sealing even if the earlier ledger is
        # later unavailable. Older or interrupted runs may have no seat ledger.
        gaps.update((session_key(s), s) for s in ledger.get("missing_recordings", ()))
        path = state / "workbench-run/usage.json"
        if owned_path(path, state) and path.is_file():
            known = {session_key(s): s["sha256"] for s in sessions}
            for s in unique_sessions(read(path)["sessions"]):
                key = session_key(s)
                if s.get("model_request_sent") and known.get(key) != s["sha256"]:
                    gaps[key] = {
                        field: s.get(field)
                        for field in (
                            "provider",
                            "session_id",
                            "sha256",
                            "acceptance_phase",
                        )
                    }

    missing = list(gaps.values())
    result["totals"] = usage_totals(
        sessions, arm, model_protocol=model_protocol, missing=missing
    )
    if missing:
        result["missing_recordings"] = missing
        for phase, group in result.get("acceptance", {}).get("phases", {}).items():
            lost = [s for s in missing if s.get("acceptance_phase") == phase]
            if lost:
                rows = [s for s in sessions if s["sha256"] in group["sessions"]]
                group["tokens"] = usage_totals(rows, missing=lost)
                group["recorded_seconds"] = None
    return result


def reconcile_usage(folder, arm, job, errors):
    """Replay only owned native slots. The arm ledger cannot nominate log files."""

    def checked(test, message):
        if not test:
            raise ValueError(message)

    path = folder / "usage.json"
    checked(not path.is_symlink() and path.is_file(), "missing arm ledger")
    ledger = read(path)
    checked(not ledger.get("read_errors"), "arm ledger has recording errors")
    saved = ledger["sessions"]
    checked(isinstance(saved, list), "invalid session list")
    current = {entry["native"]: entry for entry in readings(folder / "state", arm)}
    expected = unique_sessions(current.values())
    checked(
        len(saved) == len(expected)
        and {session_key(s) for s in saved} == {session_key(s) for s in expected},
        "missing, extra or duplicate native session",
    )
    for entry in saved:
        original = current[entry["native"]]
        # Ignore role annotations added by the workbench. Compare JSON types too:
        # Python equality alone would accept true in place of a count of one.
        checked(
            json.dumps({k: entry[k] for k in original}, sort_keys=True)
            == json.dumps(original, sort_keys=True, allow_nan=False),
            "session differs from native recording",
        )
        for key in ("usage_error", "clock_error"):
            if original.get(key):
                errors.append(f"usage: {original[key]}")
    result = _with_session_coverage(
        ledger, folder / "state", arm, job.get("model_protocol")
    )
    for missing in result.get("missing_recordings", ()):
        errors.append(f"usage: missing workbench recording for {session_key(missing)}")
    totals = result["totals"]
    if json.dumps(ledger.get("totals"), sort_keys=True) != json.dumps(
        totals, sort_keys=True
    ):
        errors.append("usage: stored totals differ from verified sessions")
    checked(ledger.get("actual_billed_usd") is None, "unverified billed amount")
    json.dumps(ledger, allow_nan=False)
    return result


def summarize(state, arm=None, *, model_protocol=None, attribute_phases=True):
    result = {}
    try:
        entries = readings(state, arm)
        if arm == "W" and attribute_phases:
            from workbench_usage import attribute_acceptance

            result["acceptance"] = attribute_acceptance(
                state / "workbench-run/product", entries
            )
        result.update(sessions=unique_sessions(entries), actual_billed_usd=None)
        return _with_session_coverage(result, state, arm, model_protocol)
    except METER_ERRORS as error:
        # An unreadable meter must not prevent a valid delivery from sealing.
        return {
            "read_errors": [str(error)],
            "sessions": [],
            "totals": usage_totals([], arm, model_protocol=model_protocol),
            "actual_billed_usd": None,
        }
