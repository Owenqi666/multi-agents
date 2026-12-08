"""The short implementation handoff preserves source, order, scope and evidence."""

import json
from dataclasses import replace
from pathlib import Path

import pytest
import test_task_prompt as legacy

from multi_agent.cli.task_handoff import parse_projected_handoff
from multi_agent.cli.task_prompt import (
    TASK_HANDOFF_VERSION,
    task_output_schema,
    task_prompt,
)
from multi_agent.core.planning import (
    ProjectedDependency,
    ProjectedDraft,
    ProjectedPlanningProvenance,
    UserDecision,
    planning_json,
    planning_value,
)
from multi_agent.core.tasks import NamedCommand, ProposedTest

bundle = legacy.bundle


def render(value, arguments):
    return task_prompt(value, **arguments, template_version=TASK_HANDOFF_VERSION)


def delegated(bundle, *, confirmed="Keep the shared wire format.\n"):
    value, arguments = bundle
    ordinary = arguments["provenance"]
    dependency = ProjectedDependency("T-0001", "up-plan", "up-task", 3, "b" * 40)
    projection = ProjectedDraft(
        "stage-run",
        "split-run",
        2,
        "0" * 64,
        1,
        "1" * 64,
        value.card.task_hash,
        arguments["decision"].choice,
        (dependency,),
    )
    stage = {
        "plan_id": "source-plan",
        "goal_id": "source-goal",
        "original_goal": "Keep the shared wire format.\n",
        "confirmed_goal": confirmed,
        "planning_baseline": "e" * 40,
        "execution_baseline": "f" * 40,
        "architecture": "Use the existing codec.",
        "shared_interfaces": ["Keep decode(data) for the older client."],
        "selected_stage": {
            "stage_id": "delivery",
            "title": "Server and client delivery",
            "goal": "Ship both ends of the format.",
            "deliverables": ["One leaf maintains each end."],
            "workflow": ["Check the combined client and server at integration."],
            "acceptance_criteria": ["Round-trip both leaves on the combined revision."],
        },
        "verified_prerequisites": [
            {
                "stage_id": "protocol",
                "candidate": "c" * 40,
                "review_round_id": "up-review",
            }
        ],
        "other_stages": [],
    }
    wrapper = {
        "selected_leaf": value.card.id,
        "parent_projection": planning_value(projection),
        "project_stage": json.dumps(stage),
        "upstream_integration": {
            "integration_id": "integration-id",
            "candidate": "d" * 40,
        },
    }
    requirements = "Use the stage as context for the selected leaf.\n" + planning_json(
        wrapper
    )
    projected = ProjectedPlanningProvenance(
        replace(ordinary.planning_input, requirements=requirements, dependencies=()),
        value.card,
        projection,
        ordinary.review,
        ordinary.review_artifact,
    )
    return replace(value, requirements=requirements), arguments | {
        "provenance": projected
    }


def test_projected_identity_controls_decoding_and_separates_stage_acceptance(bundle):
    value, arguments = delegated(bundle)
    text = render(value, arguments)
    assert text.count("Keep the shared wire format.\n") == 1
    assert "original_goal and confirmed_goal" in text
    card, stage = text.split("## Stage-wide responsibilities", 1)
    assert "Keep compatibility" in card
    assert "Round-trip both leaves on the combined revision." not in card
    assert "Round-trip both leaves on the combined revision." in stage
    assert "Keep decode(data) for the older client." in text
    for source in (
        "up-task",
        "up-plan",
        "up-review",
        "integration-id",
        "b" * 40,
        "c" * 40,
        "d" * 40,
    ):
        assert source in text
    assert "parent_projection.dependencies" in text
    assert "workspace-owner" not in text and "/never-open/source" not in text

    # An ordinary request may legitimately contain the identical wrapper.
    ordinary = bundle[1]["provenance"]
    ordinary = replace(
        ordinary,
        planning_input=replace(
            ordinary.planning_input, requirements=value.requirements
        ),
    )
    plain = render(value, arguments | {"provenance": ordinary})
    assert value.requirements in plain
    assert "## Stage-wide responsibilities" not in plain
    assert "## Upstream evidence recorded by the host" not in plain


def test_both_original_and_confirmed_goals_survive_even_one_character_difference(
    bundle,
):
    value, arguments = delegated(bundle, confirmed="Keep the shared wire format. \n")
    text = render(value, arguments)
    assert (
        "## Original user wording (original_goal)\n~~~\nKeep the shared wire format.\n"
        in text
    )
    assert (
        "confirmed_goal governs delivery)\n~~~\nKeep the shared wire format. \n" in text
    )


@pytest.mark.parametrize("field", ["selected_leaf", "parent_projection"])
def test_inconsistent_projected_wrapper_fails_closed(bundle, field):
    value, arguments = delegated(bundle)
    prefix, body = value.requirements.split("\n", 1)
    wrapper = json.loads(body)
    wrapper[field] = "wrong source"
    requirements = prefix + "\n" + planning_json(wrapper)
    projected = arguments["provenance"]
    altered = replace(
        projected,
        planning_input=replace(projected.planning_input, requirements=requirements),
    )
    with pytest.raises(
        ValueError, match="differs from its selected leaf or projection"
    ):
        render(
            replace(value, requirements=requirements),
            arguments | {"provenance": altered},
        )


def test_preparation_checks_exact_parent_text_and_selected_stage_type(bundle):
    value, arguments = delegated(bundle)
    provenance = arguments["provenance"]
    prefix, encoded = value.requirements.split("\n", 1)
    wrapper = json.loads(encoded)
    parent = wrapper["project_stage"]
    parse_projected_handoff(provenance, parent_stage=parent)
    with pytest.raises(ValueError, match="differs from its frozen split input"):
        parse_projected_handoff(provenance, parent_stage=parent + " ")
    malformed = json.dumps(json.loads(parent) | {"selected_stage": "wrong shape"})
    wrapper["project_stage"] = malformed
    altered = replace(
        provenance,
        planning_input=replace(
            provenance.planning_input,
            requirements=prefix + "\n" + planning_json(wrapper),
        ),
    )
    with pytest.raises(ValueError, match="selected stage must be a mapping"):
        parse_projected_handoff(altered, parent_stage=malformed)


def test_long_free_text_decision_exception_and_creation_scope_remain_literal(
    bundle, monkeypatch
):
    value, arguments = bundle
    card = replace(value.card, write_scope=("src/future.py",))
    requirements = (
        "  首次交付的例外\r\n~~~~\n## Code example\n"
        + ("keep 甲\n" * 2048)
        + "after approval only.  \n"
    )
    decision = UserDecision(
        "May the API change?",
        "Keep it, except when the user opts in.\nDo not opt in by default.",
        "user_declared",
        "Decision on the reviewed card",
    )
    ordinary = arguments["provenance"]
    planning = replace(
        ordinary.planning_input, decisions=(decision,), requirements=requirements
    )
    normal = replace(ordinary, card=card, planning_input=planning)
    arguments = arguments | {"provenance": normal}
    value = replace(value, card=card, requirements=requirements)

    def forbidden(*args, **kwargs):
        pytest.fail("handoff renderer attempted to inspect a source or context file")

    monkeypatch.setattr(Path, "open", forbidden)
    text = render(value, arguments)
    assert render(value, arguments).encode("utf-8") == text.encode("utf-8")
    assert (
        requirements in text and decision.resolution in text and decision.detail in text
    )
    assert f"~~~~~\n{requirements}\n~~~~~" in text
    assert "card.write_scope\n- src/future.py" in text
    assert "rules.protected_paths\n- .agents/**\n- .multi-agent/**" in text
    assert "workspace.root\n/owned/workspace" in text and card.task_hash in text
    assert "## Upstream evidence recorded by the host" not in text
    assert "These declarations do not establish independent integration." in text
    receipt = planning.dependencies[0]
    for recorded in (
        receipt.source,
        receipt.task_id,
        receipt.detail,
        receipt.baseline_commit,
    ):
        assert recorded in text
    assert "scope_blocked with a nonempty explanation" in text
    assert json.loads(text.splitlines()[-1]) == task_output_schema()


@pytest.mark.parametrize(
    "args", [("one\n- two",), ("one", "two"), ("", 'x "y"', "甲\r\n")]
)
def test_proposed_args_and_registered_argv_keep_exact_argument_boundaries(bundle, args):
    value, arguments = bundle
    proposed = ProposedTest("proposed", "runner", args, "Check the parsed inputs.")
    card = replace(value.card, proposed_tests=(proposed,))
    frozen = value.frozen_rules
    registered = NamedCommand("unit", "runner", args)
    frozen = replace(frozen, rules=replace(frozen.rules, commands=(registered,)))
    text = render(replace(value, card=card, frozen_rules=frozen), arguments)
    decoder = json.JSONDecoder()
    assert decoder.raw_decode(text.split("\nargs = ", 1)[1])[0] == list(args)
    assert decoder.raw_decode(text.split("\nunit = ", 1)[1])[0] == ["runner", *args]


def test_multiline_deliverables_remain_exact_and_have_individual_boundaries(bundle):
    value, arguments = bundle
    one = "Keep this code exactly:\r\n- two\n~~~\n"
    two = "Only after review.\n"
    card = replace(value.card, deliverables=(one, two))
    text = render(replace(value, card=card), arguments)
    assert (
        f"deliverables[0]\n~~~~\n{one}\n~~~~\ndeliverables[1]\n~~~\n{two}\n~~~" in text
    )


def test_continued_member_short_handoff_checks_current_clone_context_and_original_evidence(
    bundle,
):
    from multi_agent.cli.task_handoff import parse_projected_handoff

    value, arguments = delegated(bundle)
    projected = arguments["provenance"]
    instruction, _, raw = projected.planning_input.requirements.partition("\n")
    wrapper = json.loads(raw)
    current_stage = wrapper["project_stage"]
    evidence = {
        "source_review": "old-independent-round",
        "review_findings": [{"title": "Input with no flags lost its value"}],
        "observed_behavior": [
            {"name": "preserve flags", "passed": False, "actual": "value missing"}
        ],
    }
    wrapper["archived_member"] = evidence
    current = replace(
        projected,
        planning_input=replace(
            projected.planning_input,
            requirements=instruction + "\n" + planning_json(wrapper),
        ),
    )
    parse_projected_handoff(
        current, parent_stage=current_stage, archived_evidence=evidence
    )
    text = render(
        replace(value, requirements=current.planning_input.requirements),
        arguments | {"provenance": current},
    )
    for expected in (
        "old-independent-round",
        "Input with no flags lost its value",
        "preserve flags",
        "value missing",
    ):
        assert expected in text
    with pytest.raises(ValueError, match="archived member facts differ"):
        parse_projected_handoff(
            current,
            parent_stage=current_stage,
            archived_evidence=evidence | {"observed_behavior": []},
        )
    with pytest.raises(ValueError, match="stage context differs"):
        parse_projected_handoff(
            current, parent_stage="old split context", archived_evidence=evidence
        )


def test_projected_archived_review_receives_signed_repair_scope_and_rejection_inline(
    bundle,
):
    from multi_agent.cli.continued_member import repair_contract
    from multi_agent.cli.planning_prompt import (
        CONTINUED_REVIEW_VERSION,
        planning_prompt,
        planning_uses_feedback,
    )

    value, args = delegated(bundle)
    original = args["provenance"]
    instruction, _, raw = original.planning_input.requirements.partition("\n")
    wrapper = json.loads(raw)
    proof = {
        "reviewed_card": {"baseline_commit": "a" * 40},
        "baseline": "b" * 40,
        "source_card_sha256": "c" * 64,
        "source": {"round_id": "first-rejection"},
        "review_findings": [{"title": "Nonempty input lost its value"}],
        "behavior_evidence": {
            "checks": [
                {"name": "normal value", "passed": True},
                {"name": "preserve numeric input", "passed": False},
            ]
        },
        "behavior_sha256": "d" * 64,
    }
    wrapper["repair_contract"] = repair_contract(
        proof, {"reason": "Clarify which baseline supplied the retained lines"}
    )
    prepared = replace(
        original.planning_input,
        requirements=instruction + "\n" + planning_json(wrapper),
    )
    text = planning_prompt(
        "review",
        prepared,
        "snap",
        draft_attempt=None,
        card=value.card,
        template_version=CONTINUED_REVIEW_VERSION,
        projection=original.projection,
    )
    assert not planning_uses_feedback("review", CONTINUED_REVIEW_VERSION)
    for exact in (
        "a" * 40,
        "b" * 40,
        "first-rejection",
        "Nonempty input lost its value",
        "preserve numeric input",
        "Clarify which baseline supplied the retained lines",
        "Within the original write scope",
    ):
        assert exact in text
