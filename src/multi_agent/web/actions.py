"""Translate typed HTTP action arguments to the existing product CLI."""

import json
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from multi_agent.adapters.project_planner import parse_project_plan
from multi_agent.cli.planning_evidence import frozen_implementation_planner
from multi_agent.cli.planning_inputs import _EFFORTS
from multi_agent.cli.project_stage import StageClaimConflict, resolve_stage_claim
from multi_agent.cli.snapshot import _string
from multi_agent.cli.task_cli import _selected_dispatch, _unavailable
from multi_agent.core.dispatch import (
    ImplementationChoice,
    NoImplementationAvailable,
    ProtectedScopeError,
    RuleConflict,
)
from multi_agent.core.handoff_routing import TEMPLATE_CHOICES, normalize_template
from multi_agent.core.model_policy import legacy_profile, require_flagship
from multi_agent.core.planning import PlanningPhase, PlanningRequest
from multi_agent.core.project_roles import (
    ImplementationHandoffError,
    is_top_level_planner,
    resolve_implementation_handoff,
    validate_implementation_handoff,
    validate_leaf_executor,
)
from multi_agent.core.task_execution import TaskDispatchPolicy, prepared_for_task
from multi_agent.store.project_store import ProjectStore
from multi_agent.store.review_annotations import FindingAnchor

from .resources import read_resource, require_owned, stage_for_planning
from .workspace import _MODEL_PATTERNS, Workspace

_IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,255}")
_STAGE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")
_CARD_ID = re.compile(r"T-[0-9]{4}")
_ADVISORY = frozenset(("astra", "fable"))
_LEAF = frozenset(("terra", "sonnet"))
_MIDDLE = frozenset(("sol", "opus"))
_IMPLEMENTATION = _LEAF | _MIDDLE
_REVIEW = _ADVISORY | _IMPLEMENTATION
_DRAFT = frozenset(("fable", "opus", "sonnet"))
_PLAN_REVIEW = frozenset(("astra", "sol", "terra"))


class UnknownAction(ValueError):
    """An action is outside the product registry."""


class ActionConflict(ValueError):
    """An action cannot begin in the resource's current state."""


def _fields(
    value: object, required: tuple[str, ...], optional: tuple[str, ...] = ()
) -> dict[str, object]:
    if not isinstance(value, dict) or any(not isinstance(key, str) for key in value):
        raise ValueError("expected an object of named arguments")
    if missing := set(required) - value.keys():
        raise ValueError(f"missing arguments: {', '.join(sorted(missing))}")
    if value.keys() - set(required + optional):
        raise ValueError("the action received unexpected arguments")
    return value


def _token(value: object, name: str) -> str:
    value = _string(value, name, nonempty=True)
    if value.startswith("-") or any(character.isspace() for character in value):
        raise ValueError(f"{name} must be a single non-option term")
    return value


def _identifier(
    value: object, name: str, pattern: re.Pattern[str] = _IDENTIFIER
) -> str:
    if not isinstance(value, str) or pattern.fullmatch(value) is None:
        raise ValueError(f"{name} is not a valid identifier")
    return value


def _array(value: object, name: str, minimum: int = 1) -> list[object]:
    if not isinstance(value, list) or len(value) < minimum:
        raise ValueError(f"{name} must be an array of at least {minimum} items")
    return value


def _role(
    value: object,
    families: frozenset[str],
    *,
    implementation: bool = False,
    implicit_codex: bool = False,
) -> tuple[str, str, str]:
    names = ("model", "effort") if implicit_codex else ("provider", "model", "effort")
    fields = _fields(value, names)
    provider = "codex" if implicit_codex else _token(fields["provider"], "provider")
    model = _token(fields["model"], "model")
    effort = _token(fields["effort"], "effort")
    if not legacy_profile():
        require_flagship(provider, model, effort)
        return provider, model, effort
    providers = ("codex", "claude-code") if implementation else ("codex", "claude")
    if provider not in providers:
        raise ValueError("provider is unavailable for this role")
    runtime = "codex" if provider == "codex" else "claude"
    match = _MODEL_PATTERNS[runtime].fullmatch(model)
    if match is None or match["family"] not in families:
        raise ValueError("model family is unavailable for this role")
    if effort not in _EFFORTS[runtime]:
        raise ValueError("effort is unavailable for this provider")
    return provider, model, effort


def _flag(name: str) -> str:
    return "--" + name.replace("_", "-")


@dataclass(slots=True)
class _Command:
    workspace: Workspace
    executables: dict[str, str]
    input_directory: Path
    test_options: list[str]
    args: dict[str, object]
    argv: list[str]
    inputs: dict[str, str] = field(default_factory=dict)

    def storage(
        self, *, repository: bool = False, runtime_directory: bool = False
    ) -> None:
        data = self.workspace.data_dir
        self.argv.extend(("--database", str(data / "reviews.sqlite3")))
        if repository:
            self.argv.extend(("--repository", str(self.workspace.repository)))
        if runtime_directory:
            run = data / f"web-run-{self.input_directory.parent.name}"
            self.argv.extend(("--directory", str(run)))

    def bins(self, *, codex_only: bool = False) -> None:
        self.argv.extend(("--codex-bin", self.executables["codex"]))
        if not codex_only and legacy_profile():
            self.argv.extend(("--claude-bin", self.executables["claude"]))

    def owned(self, name: str, kind: str) -> str:
        identifier = _identifier(self.args[name], name)
        require_owned(self.workspace, kind, identifier)
        return identifier

    def members(self, name: str, kind: str, *, minimum: int = 1) -> list[str]:
        values = _array(self.args[name], name, minimum)
        identifiers = [_identifier(value, name) for value in values]
        if len(set(identifiers)) != len(identifiers):
            raise ValueError(f"{name} must contain distinct IDs")
        for identifier in identifiers:
            require_owned(self.workspace, kind, identifier)
        self.argv.extend(identifiers)
        return identifiers

    def token(self, name: str, choices: tuple[str, ...] = ()) -> None:
        if name in self.args:
            value = _token(self.args[name], name)
            if choices and value not in choices:
                raise ValueError(f"invalid {name}")
            self.argv.extend((_flag(name), value))

    def revision(self, name: str) -> str | None:
        if name in self.args:
            revision = _string(self.args[name], name, nonempty=True)
            if revision.startswith("-") or "\r" in revision or "\n" in revision:
                raise ValueError(f"invalid {name} commit revision")
            self.argv.extend((_flag(name), revision))
            return revision
        return None

    def attempt(self, name: str) -> None:
        if name in self.args:
            value = self.args[name]
            if type(value) is not int or not 0 < value < 2**63:
                raise ValueError(f"{name} must be a positive integer")
            self.argv.extend((_flag(name), str(value)))

    def boolean(self, name: str, *, when: bool = True, flag: str | None = None) -> bool:
        if name not in self.args:
            return False
        value = self.args[name]
        if type(value) is not bool:
            raise ValueError(f"{name} must be a boolean")
        if value == when:
            self.argv.append(flag or _flag(name))
        return value

    def input_file(self, name: str, extension: str, contents: str) -> None:
        filename = name + extension
        self.inputs[filename] = contents
        self.argv.extend((_flag(name), str(self.input_directory / filename)))

    def text_file(self, name: str) -> None:
        self.input_file(name, ".txt", _string(self.args[name], name, nonempty=True))

    def seats(self, *, advisors: bool = False) -> None:
        name = "advisors" if advisors else "seats"
        values = _array(self.args[name], name)
        if len(values) > 2:
            raise ValueError(f"{name} must contain one or two roles")
        choices = [_role(value, _ADVISORY if advisors else _REVIEW) for value in values]
        coordinate = 0 if advisors else 1
        if legacy_profile() and len({choice[coordinate] for choice in choices}) != len(
            choices
        ):
            raise ValueError(f"{name} must contain distinct roles")
        for choice in choices:
            self.argv.extend(("--advisor" if advisors else "--seat", *choice))

    def retry_seats(self) -> None:
        self.boolean("recover")
        if "seat_keys" in self.args:
            keys = [
                _identifier(key, "seat_keys")
                for key in _array(self.args["seat_keys"], "seat_keys")
            ]
            if len(set(keys)) != len(keys):
                raise ValueError("seat_keys must contain distinct keys")
            for key in keys:
                self.argv.extend(("--seat", key))
        if "expected_attempts" in self.args:
            expected = self.args["expected_attempts"]
            if (
                not isinstance(expected, dict)
                or "seat_keys" not in self.args
                or set(expected) != set(keys)
            ):
                raise ValueError("expected_attempts must match the selected seats")
            for key in keys:
                number = expected[key]
                if type(number) is not int or number < 0:
                    raise ValueError("expected attempts must be nonnegative integers")
                self.argv.extend(("--expected-attempt", str(number)))


def _project_goal(command: _Command, action: str) -> None:
    command.argv.extend(("--repo", str(command.workspace.repository)))
    command.revision("baseline")
    command.text_file("original_goal")
    if "project_id" in command.args:
        command.argv.extend(("--project-id", command.owned("project_id", "project")))
    if action == "project.consult":
        command.argv.extend(
            ("--consultation-id", f"consultation-{command.input_directory.parent.name}")
        )
        command.seats(advisors=True)
        command.bins()
        return

    command.text_file("confirmed_goal")
    if "consultation_id" in command.args:
        command.argv.extend(
            ("--consultation", command.owned("consultation_id", "consultation"))
        )
    elif "adoption" in command.args:
        raise ValueError("adoption requires consultation_id")
    command.token("adoption", ("accepted", "edited"))


def _consultation_recovery(command: _Command, _action: str) -> None:
    command.argv.append(command.owned("consultation_id", "consultation"))


def _project_plan(command: _Command, action: str) -> None:
    if action == "project.plan":
        command.argv.append(command.owned("goal_id", "goal"))
        command.argv.extend(("--planner", *_role(command.args["planner"], _ADVISORY)))
        command.bins()
    else:
        command.argv.append(command.owned("plan_id", "project-plan"))
        document = parse_project_plan(command.args["document"])
        command.input_file(
            "document",
            ".json",
            json.dumps(document, ensure_ascii=False, allow_nan=False),
        )


def _project_owner(command: _Command, action: str) -> None:
    command.argv.append(command.owned("goal_id", "goal"))
    if "seat" in command.args:
        command.argv.extend(("--seat", *_role(command.args["seat"], _REVIEW)))
    if "implementation" in command.args:
        selected = _role(
            command.args["implementation"], _IMPLEMENTATION, implementation=True
        )
        command.argv.extend(("--implementation", *selected))
    if action == "project.owner.work":
        if "advisor" in command.args:
            command.argv.extend(
                ("--advisor", *_role(command.args["advisor"], _ADVISORY))
            )
        command.attempt("timeout")
        command.argv.extend(command.test_options)
    if "candidate" in command.args:
        command.revision("candidate")
    if "feedback" in command.args:
        command.text_file("feedback")
    command.bins()


def _check_leaf_handoff(
    workspace: Workspace,
    stage_id: str,
    card_id: str,
    executor: ImplementationChoice | None,
    *,
    refreeze: bool,
) -> None:
    with ProjectStore.open_readonly(workspace.database) as store:
        stage = store.load_stage(stage_id)
        if stage.mode != "delegate":
            raise ValueError("leaf operations require a delegated stage")
        leaf_id = store.leaf_runs(stage_id).get(card_id)
        leaf = store.load_planning(leaf_id) if leaf_id else None
        splitter, reported = frozen_implementation_planner(
            store,
            leaf if leaf is not None else store.load_planning(stage.planning_run_id),
        )
        if executor is not None:
            validate_leaf_executor(splitter, executor)
        elif leaf is not None and leaf.projection is not None:
            executor = leaf.projection.executor
        if executor is None or (
            leaf is not None and leaf.phase == PlanningPhase.BOUND and not refreeze
        ):
            return
        try:
            validate_implementation_handoff(
                splitter, executor, reported_planner_model=reported
            )
        except ImplementationHandoffError as error:
            raise ActionConflict(str(error)) from error


def _stage(command: _Command, action: str) -> None:
    if action == "project.stage.start":
        plan_id = command.owned("plan_id", "project-plan")
        stage_id = _identifier(command.args["stage_id"], "stage_id", _STAGE_ID)
        command.argv.extend((plan_id, stage_id))
        command.token("mode", ("direct", "delegate"))
        command.token("topology", ("three-tier", "two-tier"))
        stage_scratch = command.boolean("stage_scratch")
        baseline = command.revision("baseline")
        command.token("implementation_template", TEMPLATE_CHOICES)
        sol = splitter = reviewer = None
        if "sol" in command.args:
            role = _role(command.args["sol"], frozenset(("sol",)), implicit_codex=True)
            sol = PlanningRequest(*role)
            command.argv.extend(("--sol", sol.model, sol.effort))
        if "splitter" in command.args:
            role = _role(command.args["splitter"], _MIDDLE | _ADVISORY)
            splitter = PlanningRequest(*role)
            command.argv.extend(("--splitter", *role))
        if "card_review" in command.args:
            role = _role(command.args["card_review"], _REVIEW)
            reviewer = PlanningRequest(*role)
            command.argv.extend(("--card-review", *role))
        mode = str(command.args.get("mode", "direct"))
        topology = str(command.args["topology"]) if "topology" in command.args else None
        with ProjectStore.open_readonly(command.workspace.database) as store:
            try:
                resolve_stage_claim(
                    store,
                    plan_id,
                    stage_id,
                    mode,
                    topology=topology,
                    sol=sol,
                    splitter=splitter,
                    reviewer=reviewer,
                    stage_scratch=stage_scratch,
                    baseline=baseline,
                    implementation_template=(
                        str(command.args["implementation_template"])
                        if "implementation_template" in command.args
                        else None
                    ),
                )
            except StageClaimConflict as error:
                raise ActionConflict(str(error)) from error
        command.bins()
        return

    stage_id = command.owned("stage_run_id", "stage")
    command.argv.append(stage_id)
    if action == "project.stage.resume":
        if command.boolean("prepare"):
            command.bins()
    elif action == "project.stage.leaf":
        card_id = _identifier(command.args["card_id"], "card_id", _CARD_ID)
        command.argv.append(card_id)
        executor = None
        if "implementation" in command.args:
            role = _role(
                command.args["implementation"], _IMPLEMENTATION, implementation=True
            )
            executor = ImplementationChoice(*role)
            command.argv.extend(("--implementation", *role))
        if "card_review" in command.args:
            command.argv.extend(
                ("--card-review", *_role(command.args["card_review"], _REVIEW))
            )
        command.revision("baseline")
        review_only = command.boolean("review_only")
        if review_only and "implementation_template" in command.args:
            raise ValueError("an implementation template applies when launching a leaf")
        command.token("implementation_template", TEMPLATE_CHOICES)
        refreeze = command.boolean("refreeze")
        command.boolean("revise")
        _check_leaf_handoff(
            command.workspace, stage_id, card_id, executor, refreeze=refreeze
        )
    else:
        command.token("target")
        stage = read_resource(command.workspace, "stage", stage_id, {})["data"]
        if stage["mode"] != "delegate" or not stage["can_integrate"]:
            raise ActionConflict(
                "the stage needs a verified candidate for every delegated leaf"
            )


def _planning_declarations(value: object) -> str:
    declarations = _fields(value, ("dependencies", "decisions"))
    entries = {
        "dependencies": ("task_id", "baseline_commit", "source", "detail"),
        "decisions": ("question", "resolution", "source", "detail"),
    }
    for name, fields in entries.items():
        for item in _array(declarations[name], name, minimum=0):
            declaration = _fields(item, fields)
            for key in fields:
                _string(declaration[key], key, nonempty=True)
    return json.dumps(declarations, ensure_ascii=False, allow_nan=False)


def _planning(command: _Command, action: str) -> None:
    if action == "plan.retry":
        identifier = _identifier(command.args["planning_run_id"], "planning_run_id")
        plan = read_resource(
            command.workspace, "plan", identifier, {"implementation": ["1"]}
        )["data"]
        if not plan["retry_configurable"]:
            if (
                plan.get("standalone")
                and plan["next_action"]["kind"] == "budget_exhausted"
            ):
                raise ActionConflict(plan["next_action"]["detail"])
            raise ActionConflict(
                "the standalone plan cannot be retried in its current state"
            )
        # An unstarted linked plan has no frozen runtime settings yet.
        pending = plan.get("phase") == "pending"
        command.storage(repository=pending, runtime_directory=pending)
        if pending:
            command.bins()
        command.argv.extend(("--retry", identifier))
        return

    command.storage(repository=True, runtime_directory=True)
    command.revision("baseline")
    command.text_file("requirements")
    if "review_anchor" in command.args:
        _review_anchor(command)
    for name, provider, families in (
        ("draft", "claude" if legacy_profile() else "codex", _DRAFT),
        ("plan_review", "codex", _PLAN_REVIEW),
    ):
        if name in command.args:
            role = _fields(command.args[name], ("model", "effort"))
            _, model, effort = _role({"provider": provider, **role}, families)
            command.argv.extend((_flag(name), model, effort))
    if "declarations" in command.args:
        command.input_file(
            "declarations",
            ".json",
            _planning_declarations(command.args["declarations"]),
        )
    command.bins()


def _review_anchor(command: _Command) -> None:
    value = command.args["review_anchor"]
    anchor = FindingAnchor.from_dict(value)
    require_owned(command.workspace, "review", anchor.round_id)
    command.input_file("review_anchor", ".json", json.dumps(value, ensure_ascii=False))


def _followup(command: _Command, _action: str) -> None:
    _review_anchor(command)
    command.text_file("question")
    command.bins()


def _check_implementation_handoffs(
    workspace: Workspace,
    ids: list[str],
    dispatch: TaskDispatchPolicy,
    *,
    retry: bool = False,
) -> None:
    with ProjectStore.open_readonly(workspace.database) as store:
        for identifier in ids:
            planning = store.load_planning(identifier)
            if planning.card is None:
                continue
            planner, reported = frozen_implementation_planner(store, planning)
            if not is_top_level_planner(planner, reported):
                continue
            selected = _selected_dispatch(planning, dispatch)
            if selected == TaskDispatchPolicy():
                stage = stage_for_planning(store, identifier)
                if stage is not None and stage.mode == "direct":
                    selected = TaskDispatchPolicy(
                        requested=ImplementationChoice(
                            planner.provider, planner.model, planner.effort
                        )
                    )
            unavailable: frozenset[tuple[str, str]] = frozenset()
            if retry:
                if not planning.bound_task_run_id:
                    continue
                state = store.load_task(planning.bound_task_run_id)
                prepared = (
                    prepared_for_task(state.current_attempt)
                    if state.current_attempt
                    else None
                )
                if not prepared:
                    continue
                selected = prepared.dispatch_policy
                unavailable = _unavailable(state)
            try:
                resolve_implementation_handoff(
                    planner,
                    planning.card,
                    planning.planning_input.frozen_rules,
                    reported_planner_model=reported,
                    requested=selected.requested,
                    fallbacks=selected.fallbacks,
                    task_type=selected.task_type,
                    unavailable=unavailable,
                )
            except ImplementationHandoffError as error:
                raise ActionConflict(str(error)) from error
            except (NoImplementationAvailable, RuleConflict, ProtectedScopeError):
                # Existing rule and availability failures are reported by the CLI job.
                continue


def _task_run(command: _Command, action: str) -> None:
    if action == "task.run_batch":
        ids = command.members("planning_run_ids", "plan", minimum=2)
        if "implementation_templates" in command.args:
            overrides = _fields(
                command.args["implementation_templates"], (), tuple(ids)
            )
            for plan_id, value in overrides.items():
                template = normalize_template(_token(value, "implementation template"))
                command.argv.extend(("--leaf-template", plan_id, template))
    else:
        ids = [command.owned("planning_run_id", "plan")]
        command.argv.extend(ids)
    command.storage(repository=True, runtime_directory=True)
    if action == "task.retry":
        _check_implementation_handoffs(
            command.workspace, ids, TaskDispatchPolicy(), retry=True
        )
        command.argv.append("--retry")
        return

    command.token("implementation_template", TEMPLATE_CHOICES)
    requested = None
    fallbacks = []
    if "implementation" in command.args:
        primary = _role(
            command.args["implementation"], _IMPLEMENTATION, implementation=True
        )
        requested = ImplementationChoice(*primary)
        command.argv.extend(("--implementation", *primary))
    if "fallbacks" in command.args:
        for item in _array(command.args["fallbacks"], "fallbacks", minimum=0):
            if not legacy_profile():
                raise ValueError(
                    "the fixed Astra workflow does not accept model fallbacks"
                )
            fallback = _role(item, _IMPLEMENTATION, implementation=True)
            fallbacks.append(ImplementationChoice(*fallback))
            command.argv.extend(("--fallback", *fallback))
    command.token("task_type")
    dispatch = TaskDispatchPolicy(
        str(command.args["task_type"]) if "task_type" in command.args else None,
        requested,
        tuple(fallbacks),
    )
    _check_implementation_handoffs(command.workspace, ids, dispatch)
    command.bins()


def _review_freeze(command: _Command, _action: str) -> None:
    if "diff" in command.args:
        if command.args.keys() & {"baseline", "candidate", "tests"}:
            raise ValueError("a pasted diff cannot include revisions or supplied tests")
        command.text_file("diff")
        command.argv.extend(("--diff-repository", str(command.workspace.repository)))
    else:
        if not {"baseline", "candidate"} <= command.args.keys():
            raise ValueError("freezing a commit pair requires baseline and candidate")
        command.argv.extend(("--repo", str(command.workspace.repository)))
        command.revision("baseline")
        command.revision("candidate")
        if "tests" in command.args:
            tests = _fields(command.args["tests"], ("required_commands", "results"))
            for key, value in tests.items():
                _array(value, key, minimum=0)
            command.input_file(
                "tests", ".json", json.dumps(tests, ensure_ascii=False, allow_nan=False)
            )
    command.text_file("requirements")
    for item in _array(command.args["acceptance"], "acceptance"):
        criterion = _string(item, "acceptance", nonempty=True)
        command.argv.append(f"--acceptance={criterion}")


def _independent_review(command: _Command, action: str) -> None:
    if action == "review.run":
        command.argv.append(command.owned("snapshot_id", "snapshot"))
        command.seats()
        command.bins()
        return
    command.argv.append(command.owned("round_id", "review"))
    if action == "review.retry":
        command.retry_seats()


def _task_evidence(command: _Command, action: str) -> None:
    if action in ("task.test", "task.review"):
        command.argv.append(command.owned("task_run_id", "task"))
        command.storage(repository=True, runtime_directory=True)
        command.attempt("implementation_attempt")
        if action == "task.test":
            for name in _array(command.args["commands"], "commands"):
                command.argv.extend(("--command", _token(name, "commands")))
            source = _string(
                command.args["declaration_source"], "declaration_source", nonempty=True
            )
            command.argv.append(f"--declaration-source={source}")
            command.bins(codex_only=True)
            command.argv.extend(command.test_options)
        else:
            command.attempt("test_attempt")
            command.seats()
            command.boolean("auto_rework", when=False, flag="--no-auto-rework")
            command.bins()
        return

    command.argv.append(command.owned("round_id", "task-review"))
    command.storage(runtime_directory=action == "task.rework")
    if action == "task.retry_review":
        command.retry_seats()


def _integration(command: _Command, action: str) -> None:
    if action == "integration.create":
        command.members("task_run_ids", "task")
        command.storage(repository=True)
        command.token("target")
        return

    command.argv.append(command.owned("integration_id", "integration"))
    command.storage(
        repository=True,
        runtime_directory=action in ("integration.test", "integration.review"),
    )
    if action == "integration.test":
        command.bins(codex_only=True)
        command.argv.extend(command.test_options)
    elif action == "integration.review":
        command.seats()
        command.attempt("test_attempt")
        command.boolean("auto_rework", when=False, flag="--no-auto-rework")
        command.bins()
    elif action != "integration.rebase":
        command.argv.extend(("--review", command.owned("round_id", "review")))
        if action == "integration.retry_review":
            command.retry_seats()


type _Handler = Callable[[_Command, str], None]
type _Spec = tuple[str, _Handler, tuple[str, ...], tuple[str, ...]]
_STRATEGY = ("implementation", "fallbacks", "task_type", "implementation_template")
_ACTIONS: dict[str, _Spec] = {
    "project.consult": (
        "project consult",
        _project_goal,
        ("baseline", "original_goal", "advisors"),
        ("project_id",),
    ),
    "project.consult.reconcile": (
        "project reconcile-consultation",
        _consultation_recovery,
        ("consultation_id",),
        (),
    ),
    "project.confirm": (
        "project confirm",
        _project_goal,
        ("baseline", "original_goal", "confirmed_goal"),
        ("project_id", "consultation_id", "adoption"),
    ),
    "project.plan": ("project plan", _project_plan, ("goal_id", "planner"), ()),
    "project.revise": ("project revise", _project_plan, ("plan_id", "document"), ()),
    "project.owner.run": (
        "project owner run",
        _project_owner,
        ("goal_id",),
        ("implementation", "candidate", "feedback"),
    ),
    "project.owner.work": (
        "project owner work",
        _project_owner,
        ("goal_id",),
        ("seat", "implementation", "advisor", "candidate", "feedback", "timeout"),
    ),
    "project.owner.review": (
        "project owner review",
        _project_owner,
        ("goal_id", "candidate"),
        (
            "seat",
            "feedback",
        ),
    ),
    "project.stage.start": (
        "project stage start",
        _stage,
        ("plan_id", "stage_id"),
        (
            "mode",
            "topology",
            "stage_scratch",
            "baseline",
            "sol",
            "splitter",
            "card_review",
            "implementation_template",
        ),
    ),
    "project.stage.resume": (
        "project stage resume",
        _stage,
        ("stage_run_id",),
        ("prepare",),
    ),
    "project.stage.leaf": (
        "project stage leaf",
        _stage,
        ("stage_run_id", "card_id"),
        (
            "implementation",
            "card_review",
            "baseline",
            "review_only",
            "refreeze",
            "revise",
            "implementation_template",
        ),
    ),
    "project.stage.integrate": (
        "project stage integrate",
        _stage,
        ("stage_run_id",),
        ("target",),
    ),
    "plan.create": (
        "task plan",
        _planning,
        ("baseline", "requirements"),
        ("draft", "plan_review", "declarations", "review_anchor"),
    ),
    "plan.retry": ("task plan", _planning, ("planning_run_id",), ()),
    "task.run": ("task run", _task_run, ("planning_run_id",), _STRATEGY),
    "task.retry": ("task run", _task_run, ("planning_run_id",), ()),
    "task.run_batch": (
        "task run-batch",
        _task_run,
        ("planning_run_ids",),
        (*_STRATEGY, "implementation_templates"),
    ),
    "task.test": (
        "task-test run",
        _task_evidence,
        ("task_run_id", "implementation_attempt", "commands", "declaration_source"),
        (),
    ),
    "task.review": (
        "task-review run",
        _task_evidence,
        ("task_run_id", "implementation_attempt", "test_attempt", "seats"),
        ("auto_rework",),
    ),
    "task.retry_review": (
        "task-review retry",
        _task_evidence,
        ("round_id",),
        ("seat_keys", "recover", "expected_attempts"),
    ),
    "task.confirm": ("task-review confirm", _task_evidence, ("round_id",), ()),
    "task.rework": ("task rework", _task_evidence, ("round_id",), ()),
    "review.freeze": (
        "freeze",
        _review_freeze,
        ("requirements", "acceptance"),
        ("baseline", "candidate", "diff", "tests"),
    ),
    "review.run": ("run", _independent_review, ("snapshot_id", "seats"), ()),
    "review.followup": (
        "finding-followup",
        _followup,
        ("review_anchor", "question"),
        (),
    ),
    "review.retry": (
        "retry",
        _independent_review,
        ("round_id",),
        ("seat_keys", "recover", "expected_attempts"),
    ),
    "review.confirm": ("confirm", _independent_review, ("round_id",), ()),
    "integration.create": (
        "integration create",
        _integration,
        ("task_run_ids", "target"),
        (),
    ),
    "integration.test": ("integration test", _integration, ("integration_id",), ()),
    "integration.review": (
        "integration review",
        _integration,
        ("integration_id", "seats"),
        ("auto_rework", "test_attempt"),
    ),
    "integration.retry_review": (
        "integration retry-review",
        _integration,
        ("integration_id", "round_id"),
        ("seat_keys", "recover", "expected_attempts"),
    ),
    "integration.confirm": (
        "integration confirm",
        _integration,
        ("integration_id", "round_id"),
        (),
    ),
    "integration.rework": (
        "integration rework",
        _integration,
        ("integration_id", "round_id"),
        (),
    ),
    "integration.rebase": ("integration rebase", _integration, ("integration_id",), ()),
    "integration.accept": (
        "integration accept",
        _integration,
        ("integration_id", "round_id"),
        (),
    ),
}


def prepare_action(
    action: str,
    args: object,
    *,
    workspace: Workspace,
    executables: dict[str, str],
    directory: Path,
    tool_directories: tuple[str, ...],
    runtime_read_paths: tuple[str, ...],
) -> list[str]:
    """Validate the request and prepare any private CLI input files."""
    if action not in _ACTIONS:
        raise UnknownAction("the requested action is unavailable")
    subcommand, handler, required, optional = _ACTIONS[action]
    test_options: list[str] = []
    for flag, paths in (
        ("--tool-directory", tool_directories),
        ("--runtime-read-path", runtime_read_paths),
    ):
        for path in paths:
            test_options.extend((flag, path))
    command = _Command(
        workspace,
        executables,
        directory,
        test_options,
        _fields(args, required, optional),
        [
            sys.executable,
            "-P",
            "-m",
            "multi_agent",
            "--data-dir",
            str(workspace.data_dir),
            "--structured-errors",
            *subcommand.split(),
        ],
    )
    handler(command, action)
    for filename, contents in command.inputs.items():
        descriptor = os.open(
            directory / filename,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
        )
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="") as output:
            output.write(contents)
    return command.argv
