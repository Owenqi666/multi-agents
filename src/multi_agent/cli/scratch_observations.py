"""Host-controlled report probes for a reviewed scratch contract."""

import json
import re
from typing import Any

from multi_agent.core.planning import planning_json

PROBE_SCHEMA = {
    "type": "array",
    "items": {
        "type": "object",
        "additionalProperties": False,
        "required": ["kind", "subject", "preload"],
        "properties": {
            "kind": {
                "type": "string",
                "enum": ["import", "discover", "executable", "entry_points"],
            },
            "subject": {"type": "string"},
            "preload": {"type": "array", "items": {"type": "string"}},
        },
    },
}

_MODULE = re.compile(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*", re.ASCII)
_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+-]{0,127}", re.ASCII)


def checked_probes(values: object) -> list[dict[str, Any]]:
    if not isinstance(values, list) or not 1 <= len(values) <= 64:
        raise ValueError("the environment report requires 1 to 64 real probes")
    seen = set()
    for probe in values:
        if not isinstance(probe, dict) or set(probe) != {"kind", "subject", "preload"}:
            raise ValueError("invalid scratch probe")
        kind, subject, preload = probe["kind"], probe["subject"], probe["preload"]
        if kind not in ("import", "discover", "executable", "entry_points"):
            raise ValueError("unknown scratch observation")
        pattern = _MODULE if kind in ("import", "discover") else _NAME
        if (
            not isinstance(subject, str)
            or len(subject) > 256
            or not pattern.fullmatch(subject)
        ):
            raise ValueError("invalid scratch observation subject")
        if (
            not isinstance(preload, list)
            or len(preload) > 8
            or any(
                not isinstance(p, str) or len(p) > 256 or not _MODULE.fullmatch(p)
                for p in preload
            )
        ):
            raise ValueError("invalid scratch observation preload")
        key = (kind, subject, tuple(preload))
        if key in seen:
            raise ValueError("duplicate scratch observation")
        seen.add(key)
    return values


# The executor, rather than a model-provided program, owns these observations.
# Importing a target is untrusted and runs under the same no-write/no-network profile.
_PROBE = """
import contextlib, importlib, importlib.metadata, importlib.util, json, os, shutil, sys, traceback
kind, subject, preload, libraries = REQUEST
sys.path[:0] = [sys.argv[1], *libraries]
result = {"kind": kind, "subject": subject, "preload": preload}
try:
    with contextlib.redirect_stdout(sys.stderr):
        for module in preload:
            importlib.import_module(module)
        if kind == "import":
            observed = getattr(importlib.import_module(subject), "__file__", None)
        elif kind == "discover":
            spec = importlib.util.find_spec(subject)
            observed = None if spec is None else {"origin": spec.origin,
                "locations": list(spec.submodule_search_locations or [])}
        elif kind == "executable":
            observed = shutil.which(subject)
        else:
            observed = sorted([p.name, p.value] for p in importlib.metadata.entry_points(group=subject))
    result.update(outcome="observed", value=observed)
except Exception:
    result.update(outcome="error", traceback=traceback.format_exc())
print(json.dumps(result, ensure_ascii=True, allow_nan=False))
"""


def probe_command(probe: dict[str, Any], libraries: tuple[str, ...]) -> tuple[str, str]:
    request = (probe["kind"], probe["subject"], probe["preload"], libraries)
    return (
        probe["kind"] + " " + probe["subject"],
        _PROBE.replace("REQUEST", repr(request), 1),
    )


def environment_report(
    *,
    baseline: str,
    source: str,
    checks: list[dict[str, Any]],
    observations: list[dict[str, Any]],
    notes: str,
) -> bytes:
    rows = [
        "# Environment observations",
        "",
        f"Frozen baseline: {baseline}",
        f"Read-only source: {source}",
        "",
        "## Registered checks",
        "",
    ]
    for check in checks:
        if check["kind"] == "registered":
            rows.append(
                planning_json(
                    {
                        key: check[key]
                        for key in (
                            "name",
                            "argv",
                            "executable",
                            "exit_code",
                            "run_status",
                            "combined_sha256",
                        )
                    }
                )
            )
    rows.extend(
        [
            "",
            "## Observed probes",
            "",
            "```json",
            json.dumps(observations, indent=2, ensure_ascii=False),
            "```",
        ]
    )
    if notes.strip():
        rows.extend(
            ["", "## Implementation model notes (source analysis)", "", notes.strip()]
        )
    return ("\n".join(rows) + "\n").encode("utf-8")
