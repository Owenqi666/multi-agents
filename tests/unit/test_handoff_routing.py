"""Route historical inputs from their proven source, actual dispatch, and explicit preferences."""

from dataclasses import replace

import pytest
from test_historical_handoffs import _frozen

from multi_agent.core.dispatch import ImplementationChoice, resolve_dispatch
from multi_agent.core.handoff_routing import (
    TASK_HANDOFF_VERSION,
    TASK_IMPLEMENTATION_VERSION,
    HandoffSource,
    first_handoff,
    handoff_source,
    normalize_template,
)
from multi_agent.core.planning import PlanningRequest
from multi_agent.core.project_roles import (
    ImplementationHandoffError,
    resolve_implementation_handoff,
    validate_implementation_handoff,
)


@pytest.mark.parametrize(
    ("selector", "alias", "expected"),
    [
        (None, "auto", TASK_HANDOFF_VERSION),
        ("auto", "auto", TASK_HANDOFF_VERSION),
        ("v1", "v1", TASK_IMPLEMENTATION_VERSION),
        (TASK_IMPLEMENTATION_VERSION, "v1", TASK_IMPLEMENTATION_VERSION),
        ("v2", "v2", TASK_HANDOFF_VERSION),
        (TASK_HANDOFF_VERSION, "v2", TASK_HANDOFF_VERSION),
    ],
)
def test_selector_aliases(selector, alias, expected):
    _, args, _, _ = _frozen("T57", None, 1)
    source = handoff_source(args["provenance"], direct=False)
    version, evidence = first_handoff(selector, source, args["decision"])
    assert (
        evidence.request == normalize_template(selector) == alias
        and version == expected
    )
    assert evidence.reason == ("auto_opus_sonnet" if alias == "auto" else "explicit")


@pytest.mark.parametrize(
    ("reported", "version"),
    [
        (None, TASK_HANDOFF_VERSION),
        ("opus", TASK_HANDOFF_VERSION),
        ("anthropic.claude-opus-5-5-20261101-v1:0", TASK_HANDOFF_VERSION),
        ("claude-opus-5.5[1m]", TASK_HANDOFF_VERSION),
        ("anthropic.claude-5-5-opus-20261101-v1:0", TASK_HANDOFF_VERSION),
        ("claude-3-opus-20240229", TASK_IMPLEMENTATION_VERSION),
        ("anthropic.claude-2.1", TASK_IMPLEMENTATION_VERSION),
        ("anthropic.claude-3-opus-20240229-v1:0", TASK_IMPLEMENTATION_VERSION),
        ("claude-opus-4-6", TASK_IMPLEMENTATION_VERSION),
        ("claude-sonnet-5-5", TASK_IMPLEMENTATION_VERSION),
    ],
)
def test_frozen_ordinary_source_distinguishes_conflicting_model_reports(
    reported, version
):
    _, args, _, _ = _frozen("T57", None, 1)
    provenance = args["provenance"]
    provenance = replace(
        provenance,
        draft=replace(
            provenance.draft,
            runtime=replace(provenance.draft.runtime, reported_model=reported),
        ),
    )
    source = handoff_source(provenance, direct=False)
    assert first_handoff(None, source, args["decision"])[0] == version
    assert (
        source.planner_model == "claude-opus-5-5"
        and source.reported_planner_model == reported
    )


def test_final_dispatch_and_frozen_structure_decide_the_auto_route():
    value, args, _, _ = _frozen("T57", None, 1)
    _, projected, _, _ = _frozen("T67", "income", 1)
    opus = ImplementationChoice("claude-code", "claude-opus-5-5", "high")
    old_opus = replace(opus, model="claude-opus-4-8")
    sonnet = ImplementationChoice("claude-code", "claude-sonnet-5-5", "low")
    frozen = value.frozen_rules
    (rule,) = frozen.rules.implementation
    config = replace(
        rule.config, allowed_models=(opus.model, old_opus.model, sonnet.model)
    )
    frozen = replace(
        frozen,
        rules=replace(frozen.rules, implementation=(replace(rule, config=config),)),
    )
    ordinary = handoff_source(args["provenance"], direct=False)
    for requested, fallback, expected, reason in (
        (old_opus, sonnet, TASK_HANDOFF_VERSION, "auto_opus_sonnet"),
        (sonnet, opus, TASK_HANDOFF_VERSION, "auto_single_card_v2"),
        (opus, old_opus, TASK_IMPLEMENTATION_VERSION, "auto_conservative"),
    ):
        decision = resolve_dispatch(
            value.card,
            frozen,
            requested=requested,
            fallbacks=(fallback,),
            unavailable=frozenset({(requested.provider, requested.model)}),
        )
        assert decision.choice == fallback
        version, selection = first_handoff(None, ordinary, decision)
        assert (version, selection.reason) == (expected, reason)
    leaf = projected["provenance"]
    leaf = replace(
        leaf,
        planning_input=replace(
            leaf.planning_input,
            draft_request=args["provenance"].planning_input.draft_request,
        ),
    )
    delegated = handoff_source(leaf, direct=False, reported_splitter="claude-opus-5-5")
    for source in (handoff_source(args["provenance"], direct=True), delegated):
        version, selection = first_handoff(None, source, args["decision"])
        assert (
            version == TASK_IMPLEMENTATION_VERSION
            and selection.reason == "auto_conservative"
        )
        assert (
            selection.planner_model == "claude-opus-5-5"
            and selection.source_kind != "ordinary"
        )


@pytest.mark.parametrize(
    ("source_kind", "planner", "implementer", "reason"),
    [
        ("ordinary", "fable", "sol", "auto_single_card_v2"),
        ("ordinary", "fable", "opus", "auto_conservative"),
        ("ordinary", "fable", "terra", "unsupported"),
        ("ordinary", "fable", "sonnet", "unsupported"),
        ("ordinary", "opus", "sol", "auto_conservative"),
        ("ordinary", "opus", "opus", "auto_single_card_v2"),
        ("ordinary", "opus", "terra", "auto_single_card_v2"),
        ("ordinary", "opus", "sonnet", "auto_opus_sonnet"),
        ("ordinary", "sonnet", "sol", "auto_conservative"),
        ("ordinary", "sonnet", "opus", "auto_conservative"),
        ("ordinary", "sonnet", "terra", "auto_conservative"),
        ("ordinary", "sonnet", "sonnet", "auto_conservative"),
        ("delegated", "sol", "terra", "auto_conservative"),
        ("delegated", "sol", "sonnet", "auto_conservative"),
        ("delegated", "opus", "terra", "auto_conservative"),
        ("delegated", "opus", "sonnet", "auto_conservative"),
        ("delegated", "astra", "sol", "auto_conservative"),
        ("delegated", "astra", "opus", "auto_single_card_v2"),
        ("delegated", "fable", "sol", "auto_single_card_v2"),
        ("delegated", "fable", "opus", "auto_conservative"),
        ("project_direct", "sol", "sol", "auto_conservative"),
    ],
)
def test_registered_matrix_and_manual_overrides(
    source_kind, planner, implementer, reason
):
    models = {
        "fable": ("claude", "claude-fable-5-2"),
        "opus": ("claude", "claude-opus-5-5"),
        "sonnet": ("claude", "claude-sonnet-5-5"),
        "astra": ("codex", "gpt-6.2-astra"),
        "sol": ("codex", "gpt-6.2-sol"),
        "terra": ("codex", "gpt-6.1-terra"),
    }
    _, frozen, _, _ = _frozen("T57", None, 1)
    provider, model = models[implementer]
    actor = ImplementationChoice(
        "claude-code" if provider == "claude" else "codex", model, "low"
    )
    decision = replace(frozen["decision"], choice=actor)
    source = HandoffSource(source_kind, *models[planner], None)
    if reason == "unsupported":
        for preference in (
            None,
            "auto",
            "v1",
            "v2",
            TASK_HANDOFF_VERSION,
            TASK_IMPLEMENTATION_VERSION,
        ):
            with pytest.raises(ImplementationHandoffError, match="directly to"):
                first_handoff(preference, source, decision)
        return
    auto = (
        TASK_IMPLEMENTATION_VERSION
        if reason == "auto_conservative"
        else TASK_HANDOFF_VERSION
    )
    for preference, expected, basis in (
        (None, auto, reason),
        ("auto", auto, reason),
        ("v1", TASK_IMPLEMENTATION_VERSION, "explicit"),
        ("v2", TASK_HANDOFF_VERSION, "explicit"),
    ):
        version, evidence = first_handoff(preference, source, decision)
        assert (version, evidence.reason) == (expected, basis)


@pytest.mark.parametrize(
    "planner", [("codex", "gpt-6.2-astra"), ("claude", "claude-fable-5-2")]
)
@pytest.mark.parametrize(
    "implementer", [("codex", "gpt-6.1-terra"), ("claude-code", "claude-sonnet-5-5")]
)
def test_top_and_leaf_families_reject_direct_implementation(planner, implementer):
    with pytest.raises(ImplementationHandoffError):
        validate_implementation_handoff(
            PlanningRequest(*planner, "high"), ImplementationChoice(*implementer, "low")
        )


@pytest.mark.parametrize(
    ("requested", "reported", "receiver", "blocked"),
    [
        (
            "openai/gpt-6.2-astra-20261115",
            None,
            "anthropic.claude-3-5-sonnet-20241022-v1:0",
            True,
        ),
        ("claude-fable-5-2", None, "sonnet", True),
        ("gpt-6.2-sol", "anthropic.claude-fable-5-2-20261115", "terra", True),
        ("unknown", "astra", "sonnet", True),
        ("unknown", None, "sonnet", False),
        ("unknown", "gpt-6.2-sol", "sonnet", False),
        ("fable", None, "unknown", True),
        ("fable", None, "opus", False),
    ],
)
def test_known_tier_aliases_and_reported_planners(
    requested, reported, receiver, blocked
):
    planner = PlanningRequest("claude", requested, "high")
    actor = ImplementationChoice("claude-code", receiver, "low")
    if blocked:
        with pytest.raises(ImplementationHandoffError):
            validate_implementation_handoff(
                planner, actor, reported_planner_model=reported
            )
    else:
        validate_implementation_handoff(planner, actor, reported_planner_model=reported)


def test_default_and_explicit_fallbacks_are_checked_without_banning_allowed_model_lists():
    value, _, _, _ = _frozen("T57", None, 1)
    planner = PlanningRequest("claude", "fable", "high")
    lower = ImplementationChoice("claude-code", "claude-sonnet-5-5", "high")
    middle = ImplementationChoice("claude-code", "claude-opus-5-5", "high")
    ambiguous = replace(middle, model="default")
    frozen = value.frozen_rules
    (rule,) = frozen.rules.implementation
    widened = replace(
        rule,
        config=replace(
            rule.config,
            default_model=lower.model,
            allowed_models=(lower.model, middle.model),
        ),
    )
    frozen = replace(frozen, rules=replace(frozen.rules, implementation=(widened,)))
    assert (
        resolve_implementation_handoff(
            planner, value.card, frozen, requested=middle
        ).choice
        == middle
    )
    for primary, fallbacks, unavailable in (
        (None, (), frozenset()),
        (None, (middle,), frozenset({(lower.provider, lower.model)})),
        (lower, (middle,), frozenset({(lower.provider, lower.model)})),
        (middle, (lower,), frozenset()),
        (middle, (lower,), frozenset({(middle.provider, middle.model)})),
        (middle, (ambiguous,), frozenset()),
    ):
        with pytest.raises(ImplementationHandoffError):
            resolve_implementation_handoff(
                planner,
                value.card,
                frozen,
                requested=primary,
                fallbacks=fallbacks,
                unavailable=unavailable,
            )


@pytest.mark.parametrize(
    ("provider", "model", "allowed"),
    [
        ("claude-code", "default", False),
        ("codex", "private-sol-preview", False),
        ("claude-code", "gpt-6.2-sol", False),
        ("codex", "gpt-6.2", False),
        ("codex", "gpt-6.2-mini", False),
        ("codex", "gpt-6.2-sol-2026-11-29", True),
        ("claude-code", "us.anthropic.claude-opus-5-5-20261115-v1:0", True),
        ("claude-code", "anthropic.claude-5-5-opus-20261115-v1:0", True),
        ("claude-code", "opus", True),
        ("codex", "astra", True),
        ("claude-code", "fable", True),
    ],
)
def test_confirmed_top_requires_an_identifiable_middle_or_peer(
    provider, model, allowed
):
    actor = ImplementationChoice(provider, model, "high")
    middle = PlanningRequest("claude", "claude-opus-5-5", "high")
    validate_implementation_handoff(middle, actor)
    if allowed:
        validate_implementation_handoff(middle, actor, reported_planner_model="fable")
    else:
        with pytest.raises(
            ImplementationHandoffError, match="cannot verify the implementation tier"
        ):
            validate_implementation_handoff(
                middle, actor, reported_planner_model="fable"
            )


@pytest.mark.parametrize(
    ("report", "expected"),
    [
        (None, TASK_HANDOFF_VERSION),
        ("Astra", TASK_HANDOFF_VERSION),
        ("openai/gpt-6.2-astra-2026-11-15", TASK_HANDOFF_VERSION),
        ("openai.gpt-6-2-astra@20261115", TASK_HANDOFF_VERSION),
        ("gpt-6.2", TASK_HANDOFF_VERSION),
        ("unidentified-checkpoint", TASK_HANDOFF_VERSION),
        ("gpt-6.2-sol-2026-11-15", TASK_IMPLEMENTATION_VERSION),
        ("Terra", TASK_IMPLEMENTATION_VERSION),
        ("gpt-6.1-astra", TASK_IMPLEMENTATION_VERSION),
        ("openai/gpt-6.1", TASK_IMPLEMENTATION_VERSION),
        ("claude-fable-5-2", TASK_IMPLEMENTATION_VERSION),
        ("anthropic.claude-2.1", TASK_IMPLEMENTATION_VERSION),
    ],
)
def test_delegated_astra_routes_using_only_demonstrable_report_conflicts(
    report, expected
):
    _, args, _, _ = _frozen("T57", None, 1)
    source = HandoffSource("delegated", "codex", "gpt-6.2-astra", report)
    decision = replace(
        args["decision"],
        choice=ImplementationChoice("claude-code", "claude-opus-5-5", "medium"),
    )
    version, selection = first_handoff("auto", source, decision)
    assert version == expected and selection.reported_planner_model == report
