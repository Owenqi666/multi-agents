"""Choose first implementation handoffs from bound planning and dispatch evidence."""

from dataclasses import asdict, dataclass

from .dispatch import DispatchDecision
from .model_identity import model_parts
from .model_policy import MODEL, PROVIDER
from .planning import (
    ProjectedPlanningProvenance,
    VerifiedPlanningProvenance,
)
from .project_roles import validate_handoff_tier

TASK_IMPLEMENTATION_VERSION = "implementation-managed-v1"
TASK_HANDOFF_VERSION = "implementation-handoff-v2"
TASK_REWORK_VERSION = "rework-managed-v1"
IMPLEMENTATION_TEMPLATES = (TASK_IMPLEMENTATION_VERSION, TASK_HANDOFF_VERSION)
TEMPLATE_CHOICES = ("auto", "v1", "v2", *IMPLEMENTATION_TEMPLATES)
_VERSIONS = {"v1": TASK_IMPLEMENTATION_VERSION, "v2": TASK_HANDOFF_VERSION}
# Projected leaves preserve the frozen splitter. Fable and Astra only split two-tier stages.
_SHORT_ROUTES = {
    (
        "ordinary",
        "claude",
        "claude-opus-5-5",
        "claude-code",
        "claude-sonnet-5-5",
    ): "auto_opus_sonnet",
    (
        "ordinary",
        "claude",
        "claude-fable-5-2",
        "codex",
        "gpt-6.2-sol",
    ): "auto_single_card_v2",
    (
        "ordinary",
        "claude",
        "claude-opus-5-5",
        "claude-code",
        "claude-opus-5-5",
    ): "auto_single_card_v2",
    (
        "ordinary",
        "claude",
        "claude-opus-5-5",
        "codex",
        "gpt-6.1-terra",
    ): "auto_single_card_v2",
    (
        "delegated",
        "codex",
        "gpt-6.2-astra",
        "claude-code",
        "claude-opus-5-5",
    ): "auto_single_card_v2",
    (
        "delegated",
        "claude",
        "claude-fable-5-2",
        "codex",
        "gpt-6.2-sol",
    ): "auto_single_card_v2",
}


def normalize_template(value: str | None) -> str:
    if value is None or value == "auto":
        return "auto"
    for alias, version in _VERSIONS.items():
        if value in (alias, version):
            return alias
    raise ValueError("unsupported task implementation template version")


@dataclass(frozen=True, slots=True)
class HandoffSource:
    source_kind: str
    planner_provider: str
    planner_model: str
    reported_planner_model: str | None

    def selection(self, request: str | None, reason: str) -> "TemplateSelection":
        return TemplateSelection(**asdict(self), request=request, reason=reason)


@dataclass(frozen=True, slots=True)
class TemplateSelection(HandoffSource):
    request: str | None
    reason: str


def handoff_source(
    provenance: VerifiedPlanningProvenance,
    *,
    direct: bool,
    reported_splitter: str | None = None,
) -> HandoffSource:
    draft = provenance.planning_input.draft_request
    if isinstance(provenance, ProjectedPlanningProvenance):
        return HandoffSource(
            "delegated", draft.provider, draft.model, reported_splitter
        )
    return HandoffSource(
        "project_direct" if direct else "ordinary",
        draft.provider,
        draft.model,
        provenance.draft.runtime.reported_model,
    )


def _conflicting_report(source: HandoffSource) -> bool:
    reported = source.reported_planner_model
    if not reported:
        return False
    request = model_parts(source.planner_model)
    actual = model_parts(reported)
    if request and actual:
        return any(
            a is not None and a != b for a, b in zip(actual, request, strict=True)
        )
    return False


def first_handoff(
    preference: str | None, source: HandoffSource, decision: DispatchDecision
) -> tuple[str, TemplateSelection]:
    validate_handoff_tier(
        source.planner_model,
        decision.choice,
        reported_planner_model=source.reported_planner_model,
    )
    request = normalize_template(preference)
    if request != "auto":
        return _VERSIONS[request], source.selection(request, "explicit")
    choice = decision.choice
    pair = (
        source.source_kind,
        source.planner_provider,
        source.planner_model,
        choice.provider,
        choice.model,
    )
    # The concise handoff keeps the original goal, decisions and reviewed card,
    # without asking a peer to parse the host's dispatch and workspace metadata.
    if (
        (source.planner_provider, source.planner_model) == (PROVIDER, MODEL)
        and (choice.provider, choice.model) == (PROVIDER, MODEL)
        and not _conflicting_report(source)
    ):
        return TASK_HANDOFF_VERSION, source.selection(request, "auto_astra_v2")
    reason = _SHORT_ROUTES.get(pair)
    if reason is not None and not _conflicting_report(source):
        return TASK_HANDOFF_VERSION, source.selection(request, reason)
    return TASK_IMPLEMENTATION_VERSION, source.selection(request, "auto_conservative")
