"""Select stage roles and recover delegated topology from the frozen splitter."""

import re

from .dispatch import (
    DispatchDecision,
    ImplementationChoice,
    NoImplementationAvailable,
    RuleConflict,
    resolve_dispatch,
)
from .model_identity import model_parts
from .model_policy import FLAGSHIP, legacy_profile
from .planning import DEFAULT_TASK_DRAFT, PlanningInput, PlanningRequest
from .tasks import FrozenProjectRules, TaskCard

_SOL = PlanningRequest("codex", "gpt-6.2-sol", "high")
_FABLE = PlanningRequest("claude", "claude-fable-5-2", "high")

# Accept family aliases, model IDs and provider/version decorations, while an
# arbitrary deployment name containing a role word supplies no positive identity.
_RECOGNIZED_PEER_OR_MIDDLE = re.compile(
    r"(?:(?:(?:[a-z]{2}(?:-[a-z0-9-]+)?|global)\.)?(?:anthropic|openai|codex)[./:])?"
    r"(?:(?:claude[-_. ](?:\d{1,2}[-_. ]){0,3})?(?:fable|opus)|"
    r"(?:gpt[-_. ](?:\d{1,2}[-_. ]){0,3})?(?:astra|sol))"
    r"(?:[-_. ]\d{1,2}){0,3}"
    r"(?:[-@_. ](?:20\d{6}|20\d{2}[-.]\d{2}[-.]\d{2}|latest|preview|v\d+(?::\d+)?))*"
    r"(?:\[\d+[km]\])?",
    re.IGNORECASE,
)


class ImplementationHandoffError(ValueError):
    """A new implementation request skips the middle model tier."""


def _known_family(model: str | None) -> str | None:
    parts = model_parts(model) if model else None
    return parts[1] if parts else None


def _top_level_model(requested: str, reported: str | None) -> str | None:
    for model in (requested, reported):
        if _known_family(model) in {"astra", "fable"}:
            return model
    return None


def is_top_level_planner(
    planner: PlanningRequest, reported_planner_model: str | None = None
) -> bool:
    return _top_level_model(planner.model, reported_planner_model) is not None


def validate_handoff_tier(
    planner_model: str,
    executor: ImplementationChoice,
    *,
    reported_planner_model: str | None = None,
) -> None:
    top = _top_level_model(planner_model, reported_planner_model)
    if top is None:
        return
    receiver = model_parts(executor.model)
    if receiver and receiver[1] in {"terra", "sonnet"}:
        raise ImplementationHandoffError(
            f"unsupported implementation handoff from {top} directly to {executor.model}; "
            "route the task through Sol or Opus"
        )
    provider = {"codex": "codex", "claude-code": "claude"}.get(executor.provider)
    if (
        receiver is None
        or receiver[0] != provider
        or not _RECOGNIZED_PEER_OR_MIDDLE.fullmatch(executor.model)
    ):
        raise ImplementationHandoffError(
            f"cannot verify the implementation tier of {executor.provider} {executor.model} for {top}; "
            "select a recognized middle-tier or same-tier model"
        )


def validate_implementation_handoff(
    planner: PlanningRequest,
    executor: ImplementationChoice,
    *,
    reported_planner_model: str | None = None,
) -> None:
    validate_handoff_tier(
        planner.model, executor, reported_planner_model=reported_planner_model
    )


def resolve_implementation_handoff(
    planner: PlanningRequest,
    card: TaskCard,
    frozen: FrozenProjectRules,
    *,
    task_type: str | None = None,
    requested: ImplementationChoice | None = None,
    fallbacks: tuple[ImplementationChoice, ...] = (),
    unavailable: frozenset[tuple[str, str]] = frozenset(),
    reported_planner_model: str | None = None,
) -> DispatchDecision:
    """Authorize a new launch while keeping historical dispatch reconstruction independent."""
    for choice in (requested, *fallbacks):
        if choice is not None:
            validate_handoff_tier(
                planner.model, choice, reported_planner_model=reported_planner_model
            )
    try:
        decision = resolve_dispatch(
            card,
            frozen,
            task_type=task_type,
            requested=requested,
            fallbacks=fallbacks,
            unavailable=unavailable,
        )
    except NoImplementationAvailable as failure:
        validate_handoff_tier(
            planner.model,
            failure.selection_history[0].choice,
            reported_planner_model=reported_planner_model,
        )
        raise
    validate_handoff_tier(
        planner.model,
        decision.selection_history[0].choice,
        reported_planner_model=reported_planner_model,
    )
    return decision


def _family(provider: str, model: str) -> str | None:
    if provider == "codex":
        match = re.fullmatch(r"gpt-[0-9]+(?:\.[0-9]+)*-(astra|sol|terra)", model)
    elif provider == "claude":
        match = re.fullmatch(r"claude-(fable|opus|sonnet)-[0-9]+(?:-[0-9]+)*", model)
    else:
        return None
    return match[1] if match else None


def split_topology(splitter: PlanningRequest) -> str:
    family = _family(splitter.provider, splitter.model)
    if family in {"sol", "opus"}:
        return "three-tier"
    if family in {"astra", "fable"}:
        return "two-tier"
    raise ValueError("the stage splitter must use Codex Sol/Astra or Claude Opus/Fable")


def independent_card_reviewer(
    splitter: PlanningRequest, reviewer: PlanningRequest
) -> None:
    # Astra roles are separate ephemeral sessions bound to the frozen card.
    if splitter == reviewer == DEFAULT_TASK_DRAFT:
        return
    if (splitter.provider, splitter.model) == (reviewer.provider, reviewer.model):
        raise ValueError("the independent card reviewer must use a distinct model")


def stage_roles(
    mode: str,
    *,
    topology: str | None = None,
    splitter: PlanningRequest | None = None,
    reviewer: PlanningRequest | None = None,
    sol: PlanningRequest | None = None,
) -> tuple[PlanningRequest, PlanningRequest]:
    if sol is not None and splitter is not None:
        raise ValueError("--sol and --splitter are mutually exclusive")
    if (
        not legacy_profile()
        and (splitter or sol or DEFAULT_TASK_DRAFT) == DEFAULT_TASK_DRAFT
    ):
        if mode not in ("direct", "delegate"):
            raise ValueError("stage mode must be direct or delegate")
        if mode == "direct" and (topology is not None or splitter is not None):
            raise ValueError("--topology and --splitter require delegate mode")
        if topology not in (None, "two-tier"):
            raise ValueError(
                "Astra delegation uses two-tier with an independent review session"
            )
        reviewer = reviewer or DEFAULT_TASK_DRAFT
        independent_card_reviewer(DEFAULT_TASK_DRAFT, reviewer)
        return DEFAULT_TASK_DRAFT, reviewer
    if sol is not None and _family(sol.provider, sol.model) != "sol":
        raise ValueError("--sol requires an explicit GPT Sol model")
    if mode == "direct":
        if topology is not None or splitter is not None:
            raise ValueError("--topology and --splitter require delegate mode")
        lead = sol or _SOL
    elif mode == "delegate":
        selected = topology or "three-tier"
        if selected not in {"three-tier", "two-tier"}:
            raise ValueError("topology must be three-tier or two-tier")
        lead = splitter or sol or (_FABLE if selected == "two-tier" else _SOL)
        if split_topology(lead) != selected:
            raise ValueError(
                "two-tier requires an Astra or Fable splitter; three-tier requires Sol or Opus"
            )
    else:
        raise ValueError("stage mode must be direct or delegate")
    reviewer = reviewer or (
        _SOL
        if lead.provider == "claude"
        else PlanningRequest("claude", "claude-opus-5-5", "high")
    )
    independent_card_reviewer(lead, reviewer)
    return lead, reviewer


def validate_leaf_executor(
    splitter: PlanningRequest, executor: ImplementationChoice
) -> None:
    if splitter == DEFAULT_TASK_DRAFT:
        if executor != ImplementationChoice(*FLAGSHIP):
            raise ValueError(
                "the Astra splitter requires a matching Astra Ultra leaf executor"
            )
        return
    topology = split_topology(splitter)
    provider = {"codex": "codex", "claude-code": "claude"}.get(executor.provider, "")
    family = _family(provider, executor.model)
    if topology == "two-tier" and family not in {"sol", "opus"}:
        raise ValueError(
            "two-tier delegated execution requires a Codex Sol or Claude Code Opus model"
        )
    if topology == "three-tier" and family not in {"terra", "sonnet"}:
        raise ValueError(
            "three-tier delegated execution requires a Codex Terra or Claude Code Sonnet model"
        )


def validate_projected_roles(
    splitter: PlanningRequest,
    leaf: PlanningInput,
    executor: ImplementationChoice,
    card: TaskCard,
) -> None:
    if leaf.draft_request != splitter:
        raise ValueError("the projected card must retain its frozen parent splitter")
    independent_card_reviewer(splitter, leaf.review_request)
    validate_leaf_executor(splitter, executor)
    try:
        resolve_dispatch(card, leaf.frozen_rules, requested=executor)
    except RuleConflict as error:
        paths = ", ".join(card.write_scope)
        raise RuleConflict(
            f".multi-agent/rules.yaml ({paths}), requested {executor.provider} {executor.model}: {error}"
        ) from error
