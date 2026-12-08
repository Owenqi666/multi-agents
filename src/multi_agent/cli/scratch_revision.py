"""One directed revision of a sealed document delivery in an independent workspace."""

import asyncio
import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tempfile
from contextlib import closing
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from multi_agent.adapters.project_planner import _run_project_turn
from multi_agent.adapters.runtime_decode import strict_json_loads
from multi_agent.core.planning import (
    PlanningRequest,
    PlanningState,
    planning_hash,
    planning_json,
)
from multi_agent.core.planning_execution import prepared_for
from multi_agent.store.project_store import ProjectStore

from .planning_context import _capture_executable, _tree_digest
from .planning_evidence import inspect_bound_planning
from .scratch_contract import load_scratch_contract, scratch_provider_policy
from .scratch_execution import read_scratch_delivery
from .scratch_files import (
    check_scope,
    directory_fd,
    inspect_files,
    publish_file,
    read_artifact,
)

_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["edits"],
    "properties": {
        "edits": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["path", "old", "new"],
                "properties": {k: {"type": "string"} for k in ("path", "old", "new")},
            },
        }
    },
}

_LOCAL_SCHEMA = {
    **_SCHEMA,
    "properties": {
        "edits": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["path", "start_line", "end_line", "new"],
                "properties": {
                    "path": {"type": "string"},
                    "start_line": {"type": "integer"},
                    "end_line": {"type": "integer"},
                    "new": {"type": "string"},
                },
            },
        }
    },
}


def _span(start: Any, end: Any, size: int) -> bool:
    return type(start) is int and type(end) is int and 1 <= start <= end <= size


def _local_scope(path: Path, previous: dict[str, str]) -> dict[str, list[list[int]]]:
    raw = read_artifact(path.absolute().parent, path.name)
    value = strict_json_loads(raw.decode())
    if not isinstance(value, dict) or not value or set(value) - previous.keys():
        raise ValueError("revision scope must select previously delivered text files")
    for name, ranges in value.items():
        size = len(previous[name].splitlines(keepends=True))
        if not isinstance(ranges, list) or not ranges:
            raise ValueError("each selected file requires inclusive parent line ranges")
        last = 0
        covered = 0
        for pair in ranges:
            if (
                not isinstance(pair, list)
                or len(pair) != 2
                or not _span(pair[0], pair[1], size)
                or pair[0] <= last
            ):
                raise ValueError(
                    "local revision ranges must select disjoint, ordered parent lines"
                )
            first, last = pair
            covered += last - first + 1
        if covered == size:
            raise ValueError("local revision scope cannot authorize the whole document")
    return value


def _local_edits(
    value: object, previous: dict[str, str], scope: dict[str, list[list[int]]]
) -> dict[str, str]:
    if (
        not isinstance(value, dict)
        or set(value) != {"edits"}
        or not isinstance(value["edits"], list)
        or not 1 <= len(value["edits"]) <= 512
    ):
        raise ValueError("return one or more local line edits")
    lines = {name: text.splitlines(keepends=True) for name, text in previous.items()}
    replacements: dict[str, list[tuple[int, int, str]]] = {}
    for edit in value["edits"]:
        if not isinstance(edit, dict) or set(edit) != {
            "path",
            "start_line",
            "end_line",
            "new",
        }:
            raise ValueError(
                "local edits require a path, parent line range and replacement"
            )
        name, start, end, new = (
            edit[k] for k in ("path", "start_line", "end_line", "new")
        )
        if (
            not isinstance(name, str)
            or name not in scope
            or not isinstance(new, str)
            or not _span(start, end, len(lines[name]))
            or not any(a <= start and end <= b for a, b in scope[name])
        ):
            raise ValueError("local edit falls outside approved parent lines")
        old = "".join(lines[name][start - 1 : end])
        # Keep the following unedited line on its own, even when the model returns
        # the replacement without a final newline. Empty new text deletes the range.
        if new and not new.endswith(("\r", "\n")):
            if old.endswith("\r\n"):
                new += "\r\n"
            elif old.endswith(("\n", "\r")):
                new += old[-1]
        if old == new:
            raise ValueError("a local edit must change its selected text")
        replacements.setdefault(name, []).append((start, end, new))
    result = dict(previous)
    for name, edits in replacements.items():
        parts = []
        cursor = 0
        for start, end, new in sorted(edits):
            if start - 1 < cursor:
                raise ValueError("local revision edits overlap")
            parts.extend(lines[name][cursor : start - 1])
            parts.append(new)
            cursor = end
        result[name] = "".join([*parts, *lines[name][cursor:]])
    if (
        result == previous
        or sum(len(text.encode()) for text in result.values()) > 8 * 1024 * 1024
    ):
        raise ValueError(
            "revision produced no change or exceeded the delivery size limit"
        )
    return result


def _excerpt(previous: dict[str, str], scope: dict[str, list[list[int]]]) -> bytes:
    excerpt = []
    for name, ranges in scope.items():
        lines = previous[name].splitlines()
        for start, end in ranges:
            excerpt.append(f"## {name} · lines {start}–{end} (inclusive)")
            excerpt.extend(
                f"{line}: {lines[line - 1]}" for line in range(start, end + 1)
            )
    return ("\n".join(excerpt) + "\n").encode()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _edits(value: object, original: dict[str, str]) -> dict[str, str]:
    if (
        not isinstance(value, dict)
        or set(value) != {"edits"}
        or not isinstance(value["edits"], list)
        or not 1 <= len(value["edits"]) <= 512
    ):
        raise ValueError("return one or more directed edits")
    edits: dict[str, list[tuple[int, int, str]]] = {k: [] for k in original}
    full_replacements: dict[str, str] = {}
    for change in value["edits"]:
        if (
            not isinstance(change, dict)
            or set(change) != {"path", "old", "new"}
            or not all(isinstance(s, str) for s in change.values())
        ):
            raise ValueError("invalid revision edit")
        name, old, new = change["path"], change["old"], change["new"]
        if name not in original or name in full_replacements:
            raise ValueError(
                "unknown revision filename or conflicting whole-file replacement"
            )
        if not old:
            if edits[name] or new == original[name]:
                raise ValueError(
                    "a whole-file replacement must be the only edit for that file and change its contents"
                )
            full_replacements[name] = new
            continue
        if old == new:
            raise ValueError("an anchored revision must change its matched text")
        start = original[name].find(old)
        if start < 0 or original[name].find(old, start + 1) >= 0:
            raise ValueError(
                f"revision anchor must occur exactly once in original {name}"
            )
        edits[name].append((start, start + len(old), new))
    result = {}
    for name, source in original.items():
        if name in full_replacements:
            result[name] = full_replacements[name]
            continue
        parts: list[str] = []
        cursor = 0
        for start, end, new in sorted(edits[name]):
            if start < cursor:
                raise ValueError("revision edits overlap")
            parts.extend((source[cursor:start], new))
            cursor = end
        result[name] = "".join([*parts, source[cursor:]])
    if (
        not any(result[name] != original[name] for name in original)
        or sum(len(s.encode()) for s in result.values()) > 8 * 1024 * 1024
    ):
        raise ValueError(
            "revision produced no change or exceeded the delivery size limit"
        )
    return result


def _source(
    store: ProjectStore, stage: str, card_id: str
) -> tuple[PlanningState, dict[str, Any], list[dict[str, Any]]]:
    leaf = store.leaf_runs(stage).get(card_id)
    if leaf is None:
        raise ValueError("directed revision requires a verified completed scratch leaf")
    state = store.load_planning(leaf)
    original = read_scratch_delivery(store, leaf)
    if (
        not original
        or not original["verified"]
        or not state.projection
        or not state.card
    ):
        raise ValueError("directed revision requires a verified completed scratch leaf")
    inspect_bound_planning(store, leaf, state)
    contract = load_scratch_contract(store, leaf)
    if (
        (
            contract
            and any(
                contract.get(k)
                for k in ("scanner", "command_log", "environment_report")
            )
        )
        or state.card.test_refs
        or not all(p.lower().endswith((".md", ".txt")) for p in state.card.write_scope)
    ):
        raise ValueError(
            "directed text revision requires an authored document delivery without runtime-generated outputs"
        )
    attachments = []
    for dep in state.projection.scratch_dependencies or ():
        receipt = read_scratch_delivery(store, dep.planning_run_id)
        if (
            not receipt
            or not receipt["verified"]
            or receipt["card_id"] != dep.card_id
            or receipt["artifacts_hash"] != dep.artifacts_hash
        ):
            raise ValueError(
                "directed revision requires the exact frozen upstream delivery"
            )
        for f in receipt["artifacts"]:
            attachments.append(
                {
                    **f,
                    "source_path": f["path"],
                    "path": f"scratch-inputs/{dep.card_id}/{f['path']}",
                    "source_card": dep.card_id,
                    "source_planning_run_id": dep.planning_run_id,
                    "source_manifest_sha256": receipt["manifest_sha256"],
                }
            )
    check_scope((*state.card.write_scope, *(a["path"] for a in attachments)))
    return state, original, attachments


def _entry(db: sqlite3.Connection, key: str) -> dict[str, Any] | None:
    row = db.execute("SELECT value FROM records WHERE key=?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def _record(db: sqlite3.Connection, key: str, value: dict[str, Any]) -> None:
    with db:
        db.execute("INSERT INTO records VALUES (?,?)", (key, planning_json(value)))


def _encode(value: object) -> bytes:
    return (planning_json(value) + "\n").encode()


def _open_root(root: Path, *, create: bool) -> None:
    if root != root.absolute() or root.parent != root.parent.resolve(strict=True):
        raise ValueError("revision directory requires a canonical, existing parent")
    if create:
        root.mkdir(mode=0o700, exist_ok=True)
    info = root.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or info.st_uid != os.getuid()
        or info.st_mode & 0o077
    ):
        raise ValueError("revision directory must be a private owned directory")


def _connect(root: Path, *, readonly: bool = False) -> sqlite3.Connection:
    path = root / "claim.sqlite3"
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_nlink != 1
        ):
            raise ValueError("revision claim identity is invalid")
    elif readonly or any(root.iterdir()):
        raise ValueError("revision directory has no owned claim")
    return sqlite3.connect(
        path.as_uri() + ("?mode=ro" if readonly else "?mode=rwc"), uri=True
    )


def _prepare_inputs(
    root: Path,
    reviewed: Path,
    original: dict[str, Any],
    feedback: bytes,
    attachments: list[dict[str, Any]],
    excerpts: bytes | None,
) -> dict[str, Any]:
    target = root / "inputs"
    work = Path(tempfile.mkdtemp(prefix=".preparing-", dir=root))
    try:
        shutil.copytree(reviewed, work, symlinks=True, dirs_exist_ok=True)
        if _tree_digest(work, portable=True) != _tree_digest(reviewed, portable=True):
            raise ValueError("revision input differs from frozen reviewed context")
        work.chmod(0o700)
        (work / "previous").mkdir(mode=0o700)
        for f in original["artifacts"]:
            data = read_artifact(Path(original["root"]), f["path"])
            if hashlib.sha256(data).hexdigest() != f["sha256"]:
                raise ValueError(
                    "original delivery changed during revision preparation"
                )
            publish_file(work / "previous", f["path"], data)
        for dirpath, _, _ in os.walk(work / "previous", topdown=False):
            Path(dirpath).chmod(0o500)
        publish_file(work, "revision-feedback.md", feedback)
        if excerpts is not None:
            publish_file(work, "revision-excerpts.md", excerpts)
        for item in attachments:
            data = read_artifact(work, item["path"])
            if (len(data), hashlib.sha256(data).hexdigest()) != (
                item["bytes"],
                item["sha256"],
            ):
                raise ValueError(
                    "frozen context does not contain the verified prerequisite bytes"
                )
        work.chmod(0o500)
        digest = _tree_digest(work, portable=True)
        if target.exists():
            if _tree_digest(target, portable=True) != digest:
                raise ValueError("existing revision input changed")
        else:
            work.rename(target)
        return {"path": str(target), "sha256": digest}
    finally:
        if work.exists():
            for directory, _, _ in os.walk(work):
                Path(directory).chmod(0o700)
            shutil.rmtree(work)


def _materialize(
    root: Path, data: dict[str, bytes], scope: tuple[str, ...]
) -> list[dict[str, Any]]:
    # Idempotent after an interrupted publication. O_EXCL and exact byte checks
    # prevent recovery from overwriting or accepting arbitrary files.
    root.mkdir(mode=0o700, exist_ok=True)
    with directory_fd(root):
        pass
    for name, content in data.items():
        try:
            publish_file(root, name, content)
        except FileExistsError:
            if read_artifact(root, name, readonly=True) != content:
                raise ValueError(
                    "revision publication conflicts with the sealed result"
                ) from None
    return inspect_files(root, scope, readonly=True)


def _status(root: Path, manifest: dict[str, Any]) -> dict[str, Any]:
    return {
        **manifest,
        "manifest": str(root / "revision.json"),
        "root": str(root / "files"),
        "context": str(root / "inputs"),
    }


def inspect_delivery_revision(
    store: ProjectStore,
    stage_run_id: str,
    card_id: str,
    revision_directory: Path,
    *,
    _seen: frozenset[Path] = frozenset(),
) -> dict[str, Any]:
    root = revision_directory.absolute()
    if root in _seen:
        raise ValueError("circular scratch revision ancestry")
    _open_root(root, create=False)
    with closing(_connect(root, readonly=True)) as db:
        manifest = _entry(db, "terminal")
        if manifest is None:
            raise ValueError("revision has no sealed terminal")
        if read_artifact(root, "revision.json", readonly=True) != _encode(manifest):
            raise ValueError("revision manifest differs from its durable seal")
    state, original, attachments = _source(store, stage_run_id, card_id)
    assert state.card is not None
    if (
        _tree_digest(root / "inputs", portable=True) != manifest["context_sha256"]
        or hashlib.sha256(
            read_artifact(root, "attempts/1/request.json", readonly=True)
        ).hexdigest()
        != manifest["dispatched"]["request_sha256"]
    ):
        raise ValueError("revision request or frozen inputs changed")
    if (
        manifest["stage_run_id"] != stage_run_id
        or manifest["card_id"] != card_id
        or manifest["original_manifest_sha256"] != original["manifest_sha256"]
        or attachments != manifest["attached_inputs"]
    ):
        raise ValueError(
            "revision does not match this verified original and prerequisites"
        )
    previous = original
    parent_binding = manifest.get("parent_revision")
    if parent_binding is not None:
        parent = inspect_delivery_revision(
            store,
            stage_run_id,
            card_id,
            Path(parent_binding["directory"]),
            _seen=_seen | {root},
        )
        if not parent["verified"] or _parent_binding(parent) != parent_binding:
            raise ValueError("parent revision no longer matches its frozen receipt")
        previous = parent
    if manifest["status"] == "completed":
        actual = inspect_files(
            root / "files",
            (*state.card.write_scope, *(a["path"] for a in attachments)),
            readonly=True,
        )
        expected = [
            *manifest["artifacts"],
            *({k: a[k] for k in ("path", "bytes", "sha256")} for a in attachments),
        ]
        if actual != sorted(expected, key=lambda a: a["path"]):
            raise ValueError("revision deliverables or attachments changed")
        if "local_edit_scope" in manifest:
            previous_text = {
                f["path"]: read_artifact(Path(previous["root"]), f["path"]).decode()
                for f in previous["artifacts"]
            }
            replay = _local_edits(
                {"edits": manifest["local_edits"]},
                previous_text,
                manifest["local_edit_scope"],
            )
            if any(
                read_artifact(root / "files", name, readonly=True) != text.encode()
                for name, text in replay.items()
            ):
                raise ValueError(
                    "published revision differs from its recorded edits on the parent"
                )
    return _status(root, manifest)


def _parent_binding(parent: dict[str, Any]) -> dict[str, Any]:
    path = Path(parent["manifest"])
    return {
        "directory": str(path.parent),
        "manifest_sha256": hashlib.sha256(
            read_artifact(path.parent, path.name, readonly=True)
        ).hexdigest(),
        "artifacts": parent["artifacts"],
    }


def _native_counts(runtime: dict[str, Any], provider: str) -> dict[str, Any]:
    result: dict[str, Any] = {
        "adapter_turns": 1,
        "reported_request_ids": None,
        "structured_output_calls": None,
    }
    if provider != "claude":
        return result
    requests, structured = set(), set()
    for item in runtime.get("logs", []):
        path = Path(item["path"])
        if not item.get("sealed"):
            continue
        digest = hashlib.sha256()
        with path.open("rb") as stream:
            for line in stream:
                digest.update(line)
                row = json.loads(line)
                msg = row.get("message")
                if (
                    row.get("kind") != "recv"
                    or not isinstance(msg, dict)
                    or msg.get("type") != "assistant"
                ):
                    continue
                if msg.get("request_id"):
                    requests.add(msg["request_id"])
                for block in (msg.get("message") or {}).get("content", []):
                    if (
                        isinstance(block, dict)
                        and block.get("type") == "tool_use"
                        and block.get("name") == "StructuredOutput"
                        and block.get("id")
                    ):
                        structured.add(block["id"])
        if digest.hexdigest() != item["sha256"]:
            raise ValueError("revision runtime log changed")
    result["reported_request_ids"] = sorted(requests) or None
    result["structured_output_calls"] = len(structured) if structured else None
    return result


def revise_delivery(
    store: ProjectStore,
    stage_run_id: str,
    card_id: str,
    feedback_path: Path,
    revision_directory: Path,
    provider_bin: Path | None = None,
    parent_revision: Path | None = None,
    revision_scope: Path | None = None,
) -> dict[str, Any]:
    state, original, attachments = _source(store, stage_run_id, card_id)
    assert state.card is not None and state.projection is not None
    prepared = prepared_for(state.provenance().review)
    assert prepared is not None
    leaf = original["planning_run_id"]
    root = revision_directory.absolute()
    previous = original
    if parent_revision is not None:
        parent_root = parent_revision.absolute()
        if root.is_relative_to(parent_root) or parent_root.is_relative_to(root):
            raise ValueError("parent and new revision require separate directories")
        previous = inspect_delivery_revision(store, stage_run_id, card_id, parent_root)
        if not previous["verified"]:
            raise ValueError("parent revision must contain a verified delivery")
    scope = None
    excerpts = None
    if revision_scope is not None:
        previous_text = {
            f["path"]: read_artifact(Path(previous["root"]), f["path"]).decode()
            for f in previous["artifacts"]
        }
        scope = _local_scope(revision_scope, previous_text)
        excerpts = _excerpt(previous_text, scope)
    schema = _LOCAL_SCHEMA if scope is not None else _SCHEMA
    source_db = next(
        Path(r["file"])
        for r in store._connection.execute("PRAGMA database_list")
        if r["name"] == "main"
    )
    if root.is_relative_to(source_db.parent) or root.is_relative_to(
        Path(state.planning_input.frozen_rules.repository)
    ):
        raise ValueError(
            "use a revision directory outside the original database and repository"
        )
    feedback_path = feedback_path.absolute()
    feedback = read_artifact(feedback_path.parent, feedback_path.name)
    if not feedback.decode("utf-8").strip() or len(feedback) > 1024 * 1024:
        raise ValueError("revision feedback must be nonempty UTF-8 text up to one MiB")
    policy = scratch_provider_policy(store, stage_run_id, prepared.policy)
    expected = original["executor"]
    provider = expected["provider"]
    original_program = policy.for_provider(provider)
    if (expected.get("executable_sha256"), expected.get("executable")) != (
        original_program.executable_sha256,
        original_program.executable,
    ):
        raise ValueError(
            "original implementation provider differs from the frozen review policy"
        )
    program = _capture_executable(
        provider,
        provider_bin or Path(original_program.executable),
        original_program.max_attempts,
    )
    request = PlanningRequest(provider, expected["model"], expected["effort"])
    claim = {
        "stage_run_id": stage_run_id,
        "card_id": card_id,
        "planning_run_id": leaf,
        "original_manifest_sha256": original["manifest_sha256"],
        "original_manifest": original["manifest"],
        "original_artifacts": original["artifacts"],
        "scope": list(state.card.write_scope),
        "card_hash": state.card.task_hash,
        "baseline": state.card.baseline_commit,
        "source_snapshot_id": prepared.source_snapshot_id,
        "original_review_digest": prepared.attempt_context.digest,
        "source_database": str(source_db),
        "attached_inputs": attachments,
        "feedback_sha256": hashlib.sha256(feedback).hexdigest(),
        "original_executor": expected,
        "executor": {
            **asdict(request),
            "executable": program.executable,
            "executable_sha256": program.executable_sha256,
            "executable_identity": list(program.executable_identity),
        },
        "timeout": policy.timeout,
        "grace": policy.grace,
        "schema_sha256": planning_hash(schema),
    }
    if parent_revision is not None:
        claim["parent_revision"] = _parent_binding(previous)
    if scope is not None:
        claim["local_edit_scope"] = scope
    _open_root(root, create=True)
    with directory_fd(root) as owned:
        fcntl.flock(owned, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with closing(_connect(root)) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS records(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            if _entry(db, "claim") is None:
                _record(db, "claim", claim)
            elif _entry(db, "claim") != claim:
                raise ValueError(
                    "revision directory is reserved for different frozen inputs"
                )
            terminal = _entry(db, "terminal")
            if terminal is not None:
                _seal(root, terminal)
                return inspect_delivery_revision(store, stage_run_id, card_id, root)
            context = _entry(db, "context")
            if context is None:
                if (
                    _tree_digest(Path(prepared.attempt_context.path))
                    != prepared.attempt_context.digest
                ):
                    raise ValueError("original reviewed context changed")
                context = _prepare_inputs(
                    root,
                    Path(prepared.attempt_context.path),
                    previous,
                    feedback,
                    attachments,
                    excerpts,
                )
                _record(db, "context", context)
            ctx = root / "inputs"
            if (
                context["path"] != str(ctx)
                or _tree_digest(ctx, portable=True) != context["sha256"]
            ):
                raise ValueError("revision input changed")
            original_text = {
                n: read_artifact(ctx, "previous/" + n).decode("utf-8")
                for n in state.card.write_scope
            }
            prompt = (
                "Implement the reviewed external-artifact card's directed revision. Read revision-feedback.md, "
                "task-card.json, and both the prior authored files in previous/ and the verified files in scratch-inputs/. "
                "Apply the operator's feedback against the immutable source/baseline/. Return only edits on the approved "
                "authored documents. Each edit has path, old (an exact unique nonempty substring of the ORIGINAL file), "
                "and new (replacement, possibly empty). To rewrite a whole document, use one edit for its path with "
                'old="" and the complete replacement in new; do not include other edits for that file. '
                "Anchored edits must not overlap. Include the exact existing Markdown "
                "delimiters, whitespace and punctuation in anchors. An unchanged document is copied automatically. "
                "Use these precise relative paths when linking the supplied inputs in the final report; the host "
                "will publish the original files there. Never rewrite a host-supplied input.\n"
                "Approved documents: "
                + planning_json(state.card.write_scope)
                + "\nVerified inputs: "
                + planning_json([a["path"] for a in attachments])
                + "\nFrozen feedback SHA-256: "
                + claim["feedback_sha256"]
                + "\n"
            )
            if scope is not None:
                prompt = (
                    "Implement the reviewed external-artifact card's local revision against the verified parent documents. "
                    "Read revision-feedback.md and revision-excerpts.md (numbered editable parent lines). "
                    "Use only the specific frozen source, tests or previous passages needed for these corrections. "
                    "Return edits with path, start_line, end_line, new. Both line numbers refer to the unchanged "
                    "parent and are inclusive. Keep each edit within one displayed range. In new return complete "
                    "replacement lines without line-number prefixes; empty text deletes the range. "
                    "A nonempty replacement inherits the original line ending if it has none. To insert "
                    "at a blank line and keep a blank separator, end the replacement with two newlines. "
                    "The host preserves untouched bytes, applies all edits together and publishes the same "
                    "verified attachments. Submit only the edits required by the feedback.\n"
                    f"Reviewed card: {state.card.task_hash}\nFrozen feedback SHA-256: {claim['feedback_sha256']}\n"
                )
            attempt = root / "attempts/1"
            logs = attempt / "logs"
            logs.mkdir(mode=0o700, parents=True, exist_ok=True)
            request_evidence = {
                "request": asdict(request),
                "cwd": str(ctx),
                "context_sha256": context["sha256"],
                "executable": asdict(program),
                "prompt": prompt,
                "output_schema": schema,
            }
            dispatched = _entry(db, "dispatched")
            outcome = _entry(db, "outcome")
            if outcome is None and dispatched is not None:
                return _status(
                    root,
                    {
                        **claim,
                        "status": "dispatch_unresolved",
                        "verified": False,
                        "dispatched": dispatched,
                        "artifacts": [],
                    },
                )
            if outcome is None:
                request_path = attempt / "request.json"
                req_bytes = _encode(request_evidence)
                if not request_path.exists():
                    publish_file(attempt, request_path.name, req_bytes)
                elif (
                    read_artifact(attempt, request_path.name, readonly=True)
                    != req_bytes
                ):
                    raise ValueError("revision dispatch evidence changed")
                dispatched = {
                    "utc": _now(),
                    "request_sha256": hashlib.sha256(req_bytes).hexdigest(),
                }
                _record(db, "dispatched", dispatched)

                def parse_edits(value: object) -> dict[str, Any]:
                    if scope is None:
                        return _edits(value, original_text)
                    files = _local_edits(value, original_text, scope)
                    assert isinstance(value, dict)
                    return {"files": files, "edits": value["edits"]}

                document, error, runtime = asyncio.run(
                    _run_project_turn(
                        request,
                        executable=program.executable,
                        timeout=policy.timeout,
                        grace=policy.grace,
                        cwd=ctx,
                        log_dir=logs,
                        prompt=prompt,
                        output_schema=schema,
                        parse_output=parse_edits,
                        role="scratch implementation",
                    )
                )
                outcome = {
                    "rewritten": document,
                    "error": error,
                    "runtime": runtime,
                    "finished_utc": _now(),
                }
                if scope is not None and document is not None:
                    outcome.update(
                        rewritten=document["files"], local_edits=document["edits"]
                    )
                _record(db, "outcome", outcome)
            if _tree_digest(ctx, portable=True) != context["sha256"]:
                raise ValueError("revision context changed during implementation")
            status = "failed"
            authored = []
            if outcome["rewritten"] is not None and outcome["error"] is None:
                data = {k: s.encode("utf-8") for k, s in outcome["rewritten"].items()}
                if set(data) != set(state.card.write_scope):
                    raise ValueError(
                        "stored directed revision changed its authored scope"
                    )
                for a in attachments:
                    content = read_artifact(ctx, a["path"])
                    if (len(content), hashlib.sha256(content).hexdigest()) != (
                        a["bytes"],
                        a["sha256"],
                    ):
                        raise ValueError(
                            "revision attachment bytes differ from verified prerequisite"
                        )
                    data[a["path"]] = content
                outputs = _materialize(root / "files", data, tuple(data))
                authored = [f for f in outputs if f["path"] in original_text]
                status = "completed"
            terminal = {
                **claim,
                "status": status,
                "verified": status == "completed",
                "artifacts": authored,
                "context_sha256": context["sha256"],
                "dispatched": dispatched,
                "finished_utc": outcome["finished_utc"],
                "error": outcome["error"],
                "runtime": outcome["runtime"],
                "native": _native_counts(outcome["runtime"], provider),
            }
            if "local_edits" in outcome:
                terminal["local_edits"] = outcome["local_edits"]
            _record(db, "terminal", terminal)
            _seal(root, terminal)
            return inspect_delivery_revision(store, stage_run_id, card_id, root)


def _seal(root: Path, terminal: dict[str, Any]) -> None:
    encoded = _encode(terminal)
    try:
        publish_file(root, "revision.json", encoded)
    except FileExistsError:
        if read_artifact(root, "revision.json", readonly=True) != encoded:
            raise ValueError(
                "revision manifest differs from the durable terminal"
            ) from None
