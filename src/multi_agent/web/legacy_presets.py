"""Reconstruct the v1 catalog for opt-in reproduction of recorded HTTP sessions."""

import re
from typing import Any

from .workspace import _MODEL_PATTERNS

_CLAUDE_EFFORTS = ("low", "medium", "high", "xhigh", "max")
MODELS: tuple[tuple[str, str, str, tuple[str, ...] | None], ...] = (
    ("Astra", "codex", "gpt-6.2-astra", None),
    ("Sol", "codex", "gpt-6.2-sol", None),
    ("Terra", "codex", "gpt-6.1-terra", None),
    ("Fable", "claude", "claude-fable-5-2", _CLAUDE_EFFORTS),
    ("Opus", "claude", "claude-opus-5-5", _CLAUDE_EFFORTS),
    ("Sonnet", "claude", "claude-sonnet-5-5", _CLAUDE_EFFORTS),
)
_MIDDLE = ("Sol", "Opus")
_LEAF = ("Terra", "Sonnet")
_TOP = ("Astra", "Fable")
_IMPLEMENTATION = _MIDDLE + _LEAF
_ROLES = (
    ("advisor", "需求顾问", _TOP),
    ("planner", "项目规划", _TOP),
    ("stage_lead", "阶段负责人", ("Sol",)),
    ("stage_splitter", "中层拆卡", _MIDDLE),
    ("top_level_splitter", "顶层拆卡", _TOP),
    ("leaf_executor", "末层子卡实施", _LEAF),
    ("middle_executor", "中层子卡实施", _MIDDLE),
    ("implementation", "实施", _IMPLEMENTATION),
    ("fallback", "实施备选", _IMPLEMENTATION),
    ("review", "独立审核", tuple(family for family, _, _, _ in MODELS)),
)


def _latest_models(provider: str, catalog: list[str]) -> dict[str, str]:
    newest: dict[str, tuple[tuple[int, ...], str]] = {}
    for model in catalog:
        match = _MODEL_PATTERNS[provider].fullmatch(model)
        if match is None:
            continue
        family = match["family"].capitalize()
        version = tuple(int(part) for part in re.split(r"[.-]", match["version"]))
        entry = (version, model)
        if family not in newest or entry > newest[family]:
            newest[family] = entry
    return {family: model for family, (_, model) in newest.items()}


def role_options(environments: dict[str, Any]) -> list[dict[str, Any]]:
    selected = {
        provider: _latest_models(provider, observation["models"])
        for provider, observation in environments.items()
        if observation is not None and observation["models"] is not None
    }
    candidates = {}
    effort_source: str | None
    for family, provider, preset_model, suggested_efforts in MODELS:
        if provider not in selected:
            if provider == "codex":
                continue
            model = preset_model
            source = "workbench_preset"
            efforts = suggested_efforts
            effort_source = source
        else:
            if family not in selected[provider]:
                continue
            model = selected[provider][family]
            source = "runtime_catalog"
            model_efforts = environments[provider]["model_efforts"]
            efforts = model_efforts.get(model) if model_efforts is not None else None
            effort_source = source if efforts is not None else None
        candidates[family] = {
            "family": family,
            "provider": provider,
            "model": model,
            "efforts": efforts,
            "source": source,
            "effort_source": effort_source,
        }

    return [
        {
            "id": role,
            "label": label,
            "families": families,
            "candidates": [
                candidates[family] for family in families if family in candidates
            ],
        }
        for role, label, families in _ROLES
    ]
