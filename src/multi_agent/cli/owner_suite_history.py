"""Reconcile whole-task checks produced before durable dispatch reservations."""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

from multi_agent.core.planning import planning_hash
from multi_agent.core.project_plan import ConfirmedGoal

from .owner_records import Record, read_receipt, read_record

_DELIVERY = (
    "integration_id",
    "test_attempt",
    "candidate",
    "repository",
    "rules_baseline",
    "rules_hash",
    "database",
)


class _Preparation(NamedTuple):
    owner: str
    delivery: str
    sha256: str


def _delivery(context: Record) -> str:
    return planning_hash([context[k] for k in _DELIVERY])


def _generation(path: Path) -> tuple[int, ...]:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@lru_cache(maxsize=2048)
def _header(path: Path, generation: tuple[int, ...]) -> _Preparation:
    # Cache only identities of the other suites. Never cache the current
    # verification or use file times to establish execution order.
    record, digest = read_record(path)
    if _generation(path) != generation:
        raise ValueError("public check preparation changed during inspection")
    owner = planning_hash(
        [
            record[k]
            for k in ("integration_id", "database", "repository", "rules_baseline")
        ]
    )
    return _Preparation(owner, _delivery(record), digest)


def _absent(path: Path) -> bool:
    # A failed read does not establish that a legacy file was never written.
    try:
        path.lstat()
    except FileNotFoundError:
        return True
    return False


def _commands(folder: Path) -> list[Path]:
    # Glob can suppress an I/O error and report an empty history.
    try:
        return sorted(
            path
            for path in (folder / "logs").iterdir()
            if path.name.startswith("command-")
        )
    except FileNotFoundError:
        if _absent(folder / "logs"):
            return []
        raise


def _preparation(folder: Path, owner_id: str) -> _Preparation | None:
    path = folder / "context" / "integration-test.json"
    try:
        return _header(path, _generation(path))
    except (OSError, ValueError, TypeError, KeyError) as error:
        # An empty directory can predate dispatch. A command can rule out
        # another owner, but cannot establish a result without its preparation.
        for directory in _commands(folder):
            command, _ = read_record(directory / "execution.json")
            owner = command.get("integration_id")
            if not isinstance(owner, str) or not owner or owner == owner_id:
                raise ValueError(
                    f"Cannot verify public check preparation in {folder.name}"
                ) from error
        return None


def _names(data: Path, exclude: Path | None = None) -> list[str]:
    return sorted(
        item.name
        for item in data.iterdir()
        if item != exclude and re.fullmatch(r"owner-tests-[0-9a-f]{32}", item.name)
    )


def suite_folder(root: Path, rows: list[Record]) -> Path:
    folder = Path(rows[0]["manifest"]).parents[2]
    if folder.parent != root.parents[1] or not re.fullmatch(
        r"owner-tests-[0-9a-f]{32}", folder.name
    ):
        raise ValueError("public test manifest is outside the owner test directory")
    return folder


def _legacy_attempt(
    root: Path,
    goal: ConfirmedGoal,
    view: Record,
    matches: dict[int, Record],
    check: Record,
) -> int | None:
    """Attribute diagnostics only. A passed check still needs full verification."""
    rows = check.get("commands")
    if check["status"] == "unverified" and (
        not rows or not all(row.get("manifest") for row in rows)
    ):
        return None
    folder = suite_folder(root, check["commands"])
    context, digest = read_record(folder / "context" / "integration-test.json")
    number = context["test_attempt"]
    if type(number) is not int or number not in matches:
        raise ValueError("public checks lack a matching delivery")
    receipt, _ = read_receipt(root, view, matches[number], review=False)
    delivery = receipt["delivery"]
    if (
        context["integration_id"] != view["owner_id"]
        or context["repository"] != goal.git_common_dir
        or context["rules_baseline"] != view["baseline"]
        or context["database"] != str(folder.parent / "reviews.sqlite3")
        or context["candidate"]
        != {
            "commit": check["candidate"],
            "tree": delivery["tree"],
            "ref": delivery["ref"],
        }
    ):
        raise ValueError("public check preparation belongs to another delivery")
    for seq, row in enumerate(check["commands"], 1):
        path = folder / "logs" / f"command-{seq}" / "execution.json"
        command, sha = read_record(path)
        if (
            row["manifest"] != str(path)
            or row["sha256"] != sha
            or command["preparation_sha256"] != digest
        ):
            raise ValueError("public checks do not match their original measurements")
    return number


def check_for_delivery(
    root: Path, goal: ConfirmedGoal, view: Record, attempts: list[Record], check: Record
) -> Record:
    """A check indexed by commit can predate the most recent delivery of it."""
    sha = view["candidate"]
    if check["candidate"] != sha or check["status"] not in (
        "passed",
        "failed",
        "unverified",
    ):
        raise ValueError("public checks belong to another delivery")
    matches = {
        a["attempt"]: a
        for a in attempts
        if a["status"] == "delivered" and a["candidate"] == sha
    }
    if "delivery_attempt" in check or "delivery_receipt_sha256" in check:
        number = check["delivery_attempt"]
        if (
            type(number) is not int
            or number not in matches
            or check["delivery_receipt_sha256"] != matches[number]["receipt_sha256"]
        ):
            raise ValueError("public checks belong to another delivery")
    elif len(matches) > 1:
        number = _legacy_attempt(root, goal, view, matches, check)
    else:
        return check
    if number == attempts[-1]["attempt"]:
        return check
    # A reviewer can assess the new delivery once without inheriting any
    # earlier commands. Keep the index visible so rechecks archive its bytes.
    return {
        "candidate": sha,
        "status": "unverified",
        "reason": "No public checks confirmed for this delivery. Run the checks again.",
        **({"check_id": check["check_id"]} if check.get("check_id") else {}),
    }


def legacy_suite_stop(root: Path, goal: ConfirmedGoal, view: Record) -> str | None:
    """An older writer may never have published a check or a handoff marker."""
    if not view["attempts"]:
        return None
    try:
        return _check_stops(root.parents[1], goal, view)
    except (OSError, ValueError, TypeError, KeyError):
        return "Cannot verify public test stops. Restore access to the suite records and retry."


def _check_stops(data: Path, goal: ConfirmedGoal, view: Record) -> str | None:
    owner = planning_hash(
        [
            view["owner_id"],
            str(data / "reviews.sqlite3"),
            goal.git_common_dir,
            view["baseline"],
        ]
    )
    for name in _names(data):
        folder = data / name
        header = _preparation(folder, view["owner_id"])
        if not header or header.owner != owner:
            continue
        for directory in _commands(folder):
            path = directory / "execution.json"
            try:
                command, _ = read_record(path)
            except FileNotFoundError:
                if _absent(path):
                    continue
                raise
            if (
                command.get("preparation_sha256") == header.sha256
                and command.get("integration_id") == view["owner_id"]
                and "process_stopped" in command
                and command["process_stopped"] is not True
            ):
                return f"Public test stop is unconfirmed in {name}. Reconcile the runner before retrying."
    return None


def _related(folder: Path, names: list[str], context: Record) -> set[Path]:
    """Match the full delivery, including the private ref. A preview has no such ref."""
    found = set()
    delivery = _delivery(context)
    # The stop check scans forward. Traverse back across the same cache
    # instead of evicting every entry when the history just exceeds it.
    for name in reversed(names):
        other = folder.parent / name
        header = _preparation(other, context["integration_id"])
        if header is not None and header.delivery == delivery and _commands(other):
            found.add(other)
    return found


def _fingerprint(suites: set[Path]) -> str:
    return planning_hash(sorted(p.name for p in suites))


def suite_history(folder: Path) -> dict[str, str]:
    """Capture observations while the execution lease still excludes other writers."""
    context, _ = read_record(folder / "context" / "integration-test.json")
    names = _names(folder.parent, folder)
    return {
        "inventory": planning_hash(names),
        "delivery": _fingerprint(_related(folder, names, context)),
    }


def verify_suite_history(
    root: Path, view: Record, folder: Path, context: Record, check: Record
) -> None:
    names = _names(folder.parent, folder)
    history = check.get("suite_history")
    # A pre-existing directory can gain a command after the last snapshot.
    # Keep the inventory for older readers, but always check delivery membership.
    if history is not None and not re.fullmatch("[0-9a-f]{64}", history["inventory"]):
        raise ValueError("invalid public check inventory")
    others = _related(folder, names, context)
    if history is not None and history["delivery"] == _fingerprint(others):
        return
    if history is None:
        # Review order is not execution order. A failed suite can settle
        # after this one but publish first. Only equivalent successes agree.
        for review in view["reviews"]:
            if not others:
                return
            if not review.get("receipt_sha256"):
                continue
            receipt, _ = read_receipt(root, view, review, review=True)
            reviewed = receipt["inputs"].get("public_verification") or {}
            if reviewed.get("status") != "passed":
                continue
            for row in reviewed.get("commands", ()):
                if path := row.get("manifest"):
                    others.discard(Path(path).parents[2])
        if not others:
            return
    raise ValueError(
        "another public check cannot be ordered against this result. "
        "Confirm the runner has stopped, then repeat the checks and review"
    )
