"""Recognize provider model families and explicit versions in requests and reports."""

import re

# A provider may report a snapshot/regional alias, a family alone, or no model.
# A differing family or a differing explicit version contradicts the frozen request.
_CLAUDE_MODEL = re.compile(
    r"(?:^|[^a-z0-9])(opus|sonnet|haiku|fable)(?=$|[^a-z0-9])(?:[-_. ](\d{1,2})(?!\d)(?:[-_.](\d{1,2})(?!\d))?)?",
    re.IGNORECASE,
)
_CLAUDE_VERSION_FIRST = re.compile(
    r"(?:^|[^a-z0-9])claude[-_.](\d{1,2})(?:[-_.](\d{1,2}))?[-_.](opus|sonnet|haiku|fable)(?=$|[^a-z0-9])",
    re.IGNORECASE,
)
_CLAUDE_VERSION = re.compile(
    r"(?:^|[^a-z0-9])claude[-_. ](\d{1,2})(?!\d)(?:[._-](\d{1,2})(?!\d))?",
    re.IGNORECASE,
)


_GPT_VERSION = re.compile(
    r"(?:^|[^a-z0-9])gpt[-_. ](\d+)(?:[._-](\d{1,2})(?!\d))?", re.IGNORECASE
)
_GPT_FAMILY = re.compile(
    r"(?:^|[^a-z0-9])(astra|sol|terra|luna|mini|nano)(?=$|[^a-z0-9])", re.IGNORECASE
)


def model_parts(model: str) -> tuple[str, str | None, str | None, str | None] | None:
    legacy = _CLAUDE_VERSION_FIRST.search(model)
    if legacy:
        major, minor, family = legacy.groups()
        return "claude", family.lower(), major, minor
    current = _CLAUDE_MODEL.search(model)
    if current:
        family, major, minor = current.groups()
        return "claude", family.lower(), major, minor
    older_claude = _CLAUDE_VERSION.search(model)
    if older_claude:
        return "claude", None, older_claude[1], older_claude[2]
    version = _GPT_VERSION.search(model)
    name = _GPT_FAMILY.search(model)
    if version or name:
        return (
            "codex",
            name[1].lower() if name else None,
            version[1] if version else None,
            version[2] if version else None,
        )
    return None
