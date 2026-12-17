"""One model contract for the local workbench, including non-interactive jobs."""

import os
from typing import Final

FLAGSHIP: Final = ("codex", "gpt-6.3-astra", "ultra")
PROVIDER, MODEL, EFFORT = FLAGSHIP
MODEL_TIMEOUT: Final[float] = 1200.0


def legacy_profile() -> bool:
    """Explicit compatibility for reproducing the v1 multi-provider experiments."""
    return os.environ.get("MULTI_AGENT_PROFILE") == "legacy-v1"


def model_timeout(previous: int) -> float:
    """Preserve recorded v1 durations in deterministic replay and older cohorts."""
    return previous if legacy_profile() else MODEL_TIMEOUT


def planning_providers() -> tuple[str, ...]:
    return ("claude", "codex") if legacy_profile() else (PROVIDER,)


def require_flagship(provider: str, model: str, effort: str) -> None:
    if (provider, model, effort) != FLAGSHIP and not legacy_profile():
        raise ValueError(
            f"This workflow requires {PROVIDER} {MODEL} {EFFORT}. "
            "Start a fresh run with compatible .multi-agent/rules.yaml. "
            "Frozen requests cannot be changed or downgraded."
        )
