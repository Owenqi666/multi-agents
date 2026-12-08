"""Validate review output at the runtime/CLI boundary.

The schema is application-owned, shared by both runtime output mechanisms. The
additional cross-field checks (unique IDs and ordered ranges) run locally before
a successful report reaches the state machine.
"""

from collections.abc import Mapping
from typing import Any

_TEXT = {"type": "string", "pattern": r"\S"}
_FINDING_PROPERTIES: dict[str, Any] = {
    "id": _TEXT,
    "severity": {"type": "string", "enum": ["P0", "P1", "P2", "P3"]},
    "category": _TEXT,
    "side": {"type": "string", "enum": ["baseline", "candidate"]},
    "path": _TEXT,
    "line_start": {"type": "integer", "minimum": 1},
    "line_end": {"type": "integer", "minimum": 1},
    "quote": {"type": "string"},
    "title": _TEXT,
    "impact": _TEXT,
    "rationale": _TEXT,
}
REPORT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary": _TEXT,
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": _FINDING_PROPERTIES,
                "required": list(_FINDING_PROPERTIES),
                "additionalProperties": False,
            },
        },
    },
    "required": ["summary", "findings"],
    "additionalProperties": False,
}

_STRINGS = {"type": "array", "items": _TEXT}
_COVERAGE_PROPERTIES = {
    "task_run_id": _TEXT,
    "task_hash": {"type": "string", "pattern": "^[a-f0-9]{64}$"},
    "ordinal": {"type": "integer", "minimum": 1},
    "coverage": {"type": "string", "enum": ["complete", "partial", "unverified"]},
    "covered": {"type": "string"},
    "scenarios": _STRINGS,
    "missing": _STRINGS,
}
ACCEPTANCE_REPORT_SCHEMA = {
    **REPORT_SCHEMA,
    "properties": {
        **REPORT_SCHEMA["properties"],
        "criterion_assessments": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": _COVERAGE_PROPERTIES,
                "required": list(_COVERAGE_PROPERTIES),
                "additionalProperties": False,
            },
        },
    },
    "required": [*REPORT_SCHEMA["required"], "criterion_assessments"],
}


class InvalidReport(ValueError):
    """The structured runtime response violates the review-output contract."""


def _object(value: object, keys: set[str], name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or set(value) != keys:
        raise InvalidReport(f"{name} must contain exactly {sorted(keys)}")
    return value


def _text(value: object, name: str, *, nonempty: bool = True) -> str:
    if not isinstance(value, str) or (nonempty and not value.strip()):
        raise InvalidReport(
            f"{name} must be {'a nonempty' if nonempty else 'a'} string"
        )
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as error:
        raise InvalidReport(f"{name} must be valid UTF-8") from error
    return value


def validate_report(value: object, *, acceptance: bool = False) -> dict[str, Any]:
    """Return a fresh JSON-native report, accepting frozen JSON containers too."""
    schema = ACCEPTANCE_REPORT_SCHEMA if acceptance else REPORT_SCHEMA
    report = _object(value, set(schema["required"]), "report")
    summary = _text(report["summary"], "summary")
    findings = report["findings"]
    if not isinstance(findings, (list, tuple)):
        raise InvalidReport("findings must be an array")
    result: list[dict[str, Any]] = []
    identifiers: set[str] = set()
    for index, item_value in enumerate(findings):
        finding = _object(item_value, set(_FINDING_PROPERTIES), f"finding {index}")
        normalized: dict[str, Any] = {}
        for name in _FINDING_PROPERTIES:
            item = finding[name]
            if name in ("line_start", "line_end"):
                if type(item) is not int or item < 1:
                    raise InvalidReport(f"{name} must be an integer at least 1")
                normalized[name] = item
            else:
                normalized[name] = _text(item, name, nonempty=name != "quote")
        if normalized["severity"] not in ("P0", "P1", "P2", "P3"):
            raise InvalidReport("severity must be P0, P1, P2, or P3")
        if normalized["side"] not in ("baseline", "candidate"):
            raise InvalidReport("side must be baseline or candidate")
        if normalized["line_end"] < normalized["line_start"]:
            raise InvalidReport("line_end must not precede line_start")
        if normalized["id"] in identifiers:
            raise InvalidReport("finding IDs must be unique within a report")
        identifiers.add(normalized["id"])
        result.append(normalized)
    validated: dict[str, Any] = {"summary": summary, "findings": result}
    if acceptance:
        entries = report["criterion_assessments"]
        if not isinstance(entries, (list, tuple)):
            raise InvalidReport("criterion_assessments must be an array")
        assessments = []
        seen = set()
        for raw in entries:
            entry = dict(
                _object(raw, set(_COVERAGE_PROPERTIES), "criterion assessment")
            )
            for name in ("task_run_id", "task_hash", "coverage", "covered"):
                _text(entry[name], name, nonempty=name != "covered")
            ordinal = entry["ordinal"]
            identity = entry["task_run_id"], ordinal
            if type(ordinal) is not int or ordinal < 1 or identity in seen:
                raise InvalidReport("invalid or duplicated criterion ordinal")
            seen.add(identity)
            if len(entry["task_hash"]) != 64 or any(
                c not in "0123456789abcdef" for c in entry["task_hash"]
            ):
                raise InvalidReport("invalid criterion task hash")
            if entry["coverage"] not in ("complete", "partial", "unverified"):
                raise InvalidReport("invalid criterion coverage")
            for name in ("scenarios", "missing"):
                if not isinstance(entry[name], (list, tuple)):
                    raise InvalidReport(f"{name} must be an array")
                entry[name] = [_text(x, name) for x in entry[name]]
                if len(set(entry[name])) != len(entry[name]):
                    raise InvalidReport(f"duplicated {name} entry")
            assessments.append(entry)
        validated["criterion_assessments"] = assessments
    return validated
