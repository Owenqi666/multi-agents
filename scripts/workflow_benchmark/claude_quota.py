"""Read confirmed Claude quota windows from this batch's native recorder logs."""

import json
from dataclasses import dataclass
from pathlib import Path

from native_usage import transcripts


@dataclass
class _Cursor:
    identity: tuple
    offset: int = 0
    evidence: dict | None = None


_cursors = {}


def _rejection(row):
    if (row.get("kind"), row.get("proc"), row.get("stream")) != (
        "recv",
        "claude",
        "stdout",
    ):
        return None
    msg = row.get("message")
    if not isinstance(msg, dict):
        return None
    if msg.get("type") == "rate_limit_event":
        info = msg.get("rate_limit_info")
        if not isinstance(info, dict) or info.get("status") != "rejected":
            return None
    elif msg.get("api_error_status") == 429 and (
        (msg.get("type") == "assistant" and msg.get("is_api_error_message") is True)
        or (msg.get("type") == "result" and msg.get("terminal_reason") == "api_error")
    ):
        params = msg.get("api_error_params")
        info = msg.get("rate_limit_info")
        if info is None and isinstance(params, dict):
            info = params.get("rate_limit_info")
        if not isinstance(info, dict) or info.get("status") not in (None, "rejected"):
            return None
    else:
        return None
    reset = info.get("resetsAt")
    if isinstance(reset, str) and reset.isascii() and reset.isdigit():
        reset = int(reset)
    if isinstance(reset, float) and reset.is_integer():
        reset = int(reset)
    if type(reset) is int and reset > 0 and type(row.get("seq")) is int:
        return reset
    return None


def _read(path):
    stat = path.stat()
    identity = (stat.st_dev, stat.st_ino)
    cursor = _cursors.get(path)
    if cursor is None or cursor.identity != identity or stat.st_size < cursor.offset:
        cursor = _cursors[path] = _Cursor(identity)
    if stat.st_size == cursor.offset:
        return cursor.evidence
    with path.open("rb") as stream:
        stream.seek(cursor.offset)
        for line in stream:
            if not line.endswith(b"\n"):
                break
            cursor.offset += len(line)
            if b'"rate_limit_event"' not in line and b'"api_error_status"' not in line:
                continue
            row = json.loads(line)
            reset = _rejection(row)
            if reset and (
                cursor.evidence is None or reset > cursor.evidence["reset_epoch"]
            ):
                cursor.evidence = {
                    "reset_epoch": reset,
                    "source": str(path),
                    "seq": row["seq"],
                }
    return cursor.evidence


def active_limit(root, now):
    """Return native rejection evidence for the latest still-active reset, or None."""
    latest = None
    for state in (Path(root).resolve() / "runs").glob("*/[WO]/state"):
        for path in transcripts(state):
            if not path.name.startswith("claude-"):
                continue
            try:
                evidence = _read(path)
            except FileNotFoundError:
                continue
            if (
                evidence
                and evidence["reset_epoch"] > now
                and (latest is None or evidence["reset_epoch"] > latest["reset_epoch"])
            ):
                latest = evidence
    return dict(latest) if latest else None
