"""Make public, addressable repair evidence available inside the owner's existing checkout."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from multi_agent.adapters.public_test_bridge import RESPONSE
from multi_agent.core.planning import planning_json

from .owner_selected_review import _read_request
from .owner_selected_tests import _test_blob
from .snapshot import _path

REPAIR_INSTRUCTIONS = (
    "Work on the outstanding findings in last_independent_review. repair_evidence identifies "
    "the frozen review and any confirmed counterexamples. Open its index.file in the current "
    "checkout. Each records entry maps an evidence ID to its local JSON file and SHA-256. "
    "Read the cited details for the original fixture, source, expected result and actual "
    "observation, and read any additional public feedback before editing. A historical "
    "measurement by itself is not a new assignment."
)


def _fields(value: dict[str, Any], *keys: str) -> dict[str, Any]:
    return {key: value[key] for key in keys if key in value}


def _public_result(result: dict[str, Any]) -> dict[str, Any]:
    public = _fields(
        result,
        "candidate",
        "source_candidate",
        "baseline",
        "tree",
        "status",
        "kind",
        "exit_code",
        "boundary",
        "selection",
        "checks",
        "test_sources",
        "finding",
        "finding_review_id",
        "dispatch_condition",
    )
    if not result.get("checks"):
        public.update(_fields(result, "output", "reason"))
    return public


# A pytest parameter or traceback can include the disposable checkout in which
# the registered command actually ran. Preserve its public path suffix.
_STAGING_ROOT = re.compile(
    r"""(?<![\w./:-])/(?:[^/\n'"<>]*/)*owner-selected-[\w-]+(?=/|$)"""
)


def _public_paths(value: Any) -> Any:
    if isinstance(value, str):
        return _STAGING_ROOT.sub("<public-checkout>", value)
    if isinstance(value, list):
        return [_public_paths(item) for item in value]
    if isinstance(value, dict):
        return {key: _public_paths(item) for key, item in value.items()}
    return value


def _cited_requests(assessment: dict[str, Any], red: dict[str, Any]) -> set[str]:
    refs = [
        ref
        for row in assessment.get("rows", [])
        for ref in row.get("measurement_refs", [])
    ]
    for row in assessment.get("rows", []):
        for pair in row.get("required_contrasts", []):
            refs.extend((pair["control"], pair["contrast"]))
    for ref, item in red.get("items", {}).items():
        refs.extend((ref, item.get("replacement", ""), item.get("corroboration", "")))
    keys = set()
    for ref in refs:
        parts = ref.split("/", 3)
        if len(parts) == 4 and parts[0] in ("owner", "reviewer"):
            keys.add("/".join(parts[:3]))
    return keys


def _historical_requests(
    history: dict[str, Any],
    root: Path,
    wanted: set[str],
) -> Iterator[tuple[str, dict[str, Any], dict[str, Any]]]:
    # A citation can identify an older measured tree. Resolve it against the
    # signed source round, never a model-supplied filename.
    for role, kind, entries in (
        ("owner", "run", history["attempts"]),
        ("reviewer", "review", history["reviews"]),
    ):
        for entry in entries:
            slot = f"{kind}-{entry['attempt']}"
            prefix = f"{role}/{entry['attempt'] if role == 'owner' else slot}/"
            if not entry.get("receipt_sha256") or not any(
                key.startswith(prefix) for key in wanted
            ):
                continue
            folder = root / slot
            raw = (folder / "receipt.json").read_bytes()
            if hashlib.sha256(raw).hexdigest() != entry["receipt_sha256"]:
                raise ValueError(
                    "historical repair source differs from its sealed receipt"
                )
            attested = json.loads(raw).get("transition", {}).get("entry", {})
            registrations = (
                attested.get("selected_requests", [])
                if role == "owner"
                else attested.get("reviewer_public_tests", {}).get("requests", [])
            )
            for ref in registrations:
                key = prefix + ref["request_id"]
                if key in wanted:
                    result = _read_request(folder, ref)
                    if result["request_id"] != ref["request_id"]:
                        raise ValueError(
                            "historical repair source has a different request ID"
                        )
                    yield key, ref, result


def _public_suite(suite: dict[str, Any]) -> dict[str, Any]:
    public = _fields(
        suite, "candidate", "status", "reason", "command", "exit_code", "output"
    )
    if "result" in suite:
        public["result"] = _fields(suite["result"], "exit_code", "output")
    if "commands" in suite:
        public["commands"] = [
            _fields(
                c, "name", "argv", "exit_code", "stdout", "stderr", "status", "reason"
            )
            for c in suite["commands"]
        ]
    return public


def _public_feedback(value: dict[str, Any]) -> Any:
    """A workbench feedback envelope has a public suite and an already bound review."""
    try:
        data = json.loads(value["text"])
    except json.JSONDecodeError:
        return value["text"]
    if isinstance(data, dict) and isinstance(data.get("public_test"), dict):
        data["public_test"] = _public_suite(data["public_test"])
        for key in ("review", "independent_review"):
            if isinstance(data.get(key), dict):
                data[key] = _fields(
                    data[key], "candidate", "outcome", "summary", "findings"
                )
    return data


@contextmanager
def owner_repair_packet(
    task: dict[str, Any],
    prior: dict[str, Any] | None,
    owner_id: str,
    folder: Path,
    workspace: Path,
    history: dict[str, Any],
) -> Iterator[None]:
    """Mount only public projections. Original signed observations stay in the host archive."""
    if not prior:
        yield
        return
    archive = folder / "repair-evidence"
    archive.mkdir()
    records: dict[str, Any] = {}
    with ExitStack() as cleanup:

        def expose_bytes(raw: bytes, kind: str, suffix: str) -> dict[str, str]:
            digest = hashlib.sha256(raw).hexdigest()
            filename = f"{RESPONSE}{kind}-{digest}.{suffix}"
            host = archive / filename
            if not host.exists():
                host.write_bytes(raw)
                copy = workspace / filename
                with copy.open("xb") as f:
                    cleanup.callback(copy.unlink, missing_ok=True)
                    f.write(raw)
                copy.chmod(0o444)
            return {"file": filename, "sha256": digest}

        def expose(value: Any) -> dict[str, str]:
            return expose_bytes(
                (planning_json(value) + "\n").encode(), "evidence", "json"
            )

        source_files: dict[tuple[str, str, str], dict[str, str]] = {}

        def register(key: str, value: Any) -> None:
            if isinstance(value, dict) and "test_sources" in value:
                sources = {}
                for filename, original in value["test_sources"].items():
                    name = _path(filename)
                    source = _fields(original, "source_commit", "file_sha256")
                    commit, digest = (
                        source.get("source_commit"),
                        source.get("file_sha256"),
                    )
                    if not isinstance(commit, str) or not isinstance(digest, str):
                        sources[name] = {**source, "source_unavailable": True}
                        continue
                    pin = (commit, name, digest)
                    if pin not in source_files:
                        raw = _test_blob(workspace, commit, name)
                        if raw is not None:
                            if hashlib.sha256(raw).hexdigest() != digest:
                                raise ValueError(
                                    "repair test source differs from its measured bytes"
                                )
                            source_files[pin] = expose_bytes(raw, "source", "txt")
                    if pin in source_files:
                        source["review_file"] = source_files[pin]["file"]
                    else:
                        source["source_unavailable"] = True
                    sources[name] = source
                value = {**value, "test_sources": sources}
            records[key] = expose(_public_paths(value))

        selected = task.pop("previous_selected_test_results", None) or {}
        for run in selected.get("runs", []):
            origin = (
                f"reviewer/{run['review_id']}"
                if "review_id" in run
                else f"owner/{run['owner_attempt']}"
            )
            registration = run["registered_request"]
            key = f"{origin}/{registration['request_id']}"
            register(
                key,
                {
                    **_public_result(run["result"]),
                    **_fields(
                        registration,
                        "plan",
                        "finding",
                        "finding_review_id",
                        "dispatch_condition",
                    ),
                    **_fields(run, "boundary"),
                },
            )
        live = task.pop("independent_public_observations", [])
        for observation in live:
            registration = observation["registered_request"]
            key = f"reviewer/{prior['review_id']}/{registration['request_id']}"
            register(
                key,
                {
                    **_public_result(observation),
                    **_fields(
                        registration,
                        "plan",
                        "finding",
                        "finding_review_id",
                        "dispatch_condition",
                        "observed_status",
                    ),
                },
            )

        for key in (
            "public_feedback",
            "prior_public_feedback",
            "public_verification",
            "previous_owner_summary",
        ):
            value = task.pop(key, None)
            if value:
                if key in ("public_feedback", "prior_public_feedback"):
                    value = _public_feedback(value)
                elif key == "public_verification":
                    value = _public_suite(value)
                register(key, value)

        assessment = task.pop("previous_finding_assessment", None) or {}
        red = prior.get("red_assessment") or {}
        missing = _cited_requests(assessment, red).difference(records)
        for key, registration, result in _historical_requests(
            history, folder.parent, missing
        ):
            register(
                key,
                {
                    **_public_result(result),
                    **_fields(
                        registration,
                        "plan",
                        "finding",
                        "finding_review_id",
                        "dispatch_condition",
                        "observed_status",
                    ),
                    "historical_receipt": registration["sha256"],
                },
            )
        remaining = [
            _fields(
                row,
                "finding",
                "text",
                "status",
                "issues",
                "conditions",
                "required_contrasts",
            )
            for row in assessment.get("rows", [])
            if row["status"] != "verified" and row["text"] in prior["findings"]
        ]
        confirmed = {
            key: _fields(
                item,
                "finding",
                "operation",
                "expected",
                "actual",
                "contract",
                "corroboration",
                "boundary",
            )
            for key, item in (prior.get("red_assessment") or {})
            .get("items", {})
            .items()
            if item["kind"] == "product"
        }
        if assessment:
            register("finding_assessment", assessment)
        if prior.get("red_assessment"):
            register("red_assessment", prior["red_assessment"])
        # The assigned owner receives these files, never the host receipt directory or a filesystem grant.
        index = expose(
            {
                "candidate": task["candidate"],
                "review_id": prior["review_id"],
                "records": records,
                "unavailable_request_ids": sorted(missing.difference(records)),
            }
        )
        task["repair_evidence"] = {
            "owner_id": owner_id,
            "candidate": task["candidate"],
            "review_candidate": prior["candidate"],
            "review_id": prior["review_id"],
            "review_sha256": prior["receipt_sha256"],
            "index": index,
            "open_conditions": remaining,
            "confirmed_counterexamples": confirmed,
            "public_feedback_ids": [
                k
                for k in (
                    "public_feedback",
                    "prior_public_feedback",
                    "public_verification",
                )
                if k in records
            ],
        }
        yield
