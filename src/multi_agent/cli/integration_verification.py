"""Run and qualify verification for one fixed integration candidate."""

import argparse
import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any
from uuid import uuid4

from multi_agent.adapters.codex_isolation import default_codex
from multi_agent.core.behavior_history import amends_behavior, review_verdict
from multi_agent.core.events import freeze_json
from multi_agent.core.integration import IntegrationCandidate, IntegrationRecord
from multi_agent.core.integration_testing import IntegrationTestResult
from multi_agent.core.integration_verification import (
    IntegrationAcceptance,
    IntegrationReviewLink,
    IntegrationTestAttempt,
    IntegrationTestRequest,
)
from multi_agent.core.model_policy import FLAGSHIP, model_timeout
from multi_agent.core.review_input import (
    ExecutedCommand,
    IntegrationReviewInput,
    behavior_verdict,
    integration_review_basis,
)
from multi_agent.core.state import Disposition, SeatConfig
from multi_agent.core.task_execution import task_execution_json, task_execution_value
from multi_agent.core.task_test_execution import TaskTestPolicy
from multi_agent.core.tasks import FrozenProjectRules
from multi_agent.store.integration_store import (
    IntegrationStore,
    UnresolvedBehaviorError,
    UnresolvedConfirmationError,
    integration_review_directory,
)

from . import acceptance_evidence as coverage
from . import runner
from .behavior_evidence import MAX_BEHAVIOR_BYTES, read_behavior_evidence
from .integration_cli import _view, create_integration, inspect_integration_candidate
from .integration_git import read_ref, verify_integration_refs
from .integration_review import (
    check_integration_confirmation_link,
    inspect_integration_review,
    prepare_integration_review,
)
from .integration_tests import (
    execute_integration_tests,
    inspect_integration_test_result,
)
from .task_cli import _interruptible, _program
from .task_context import (
    _Database,
    _database,
    _identity,
    _new_root,
    _store_database,
    check_task_launch_owners,
)
from .task_inputs import freeze_project_rules
from .task_test_context import capture_task_test_policy, check_task_test_launch_owners
from .workspaces import ExecutorLease, executor_lock, existing_executor_lease

_EVIDENCE_ERRORS = (OSError, ValueError, TypeError, KeyError)


def add_verification_parsers(operations: Any) -> None:
    for name in (
        "test",
        "register-acceptance",
        "review",
        "retry-review",
        "confirm",
        "rework",
        "accept",
        "rebase",
    ):
        parser = operations.add_parser(name)
        parser.add_argument("integration_id")
        parser.add_argument("--database", type=Path, required=True)
        parser.add_argument("--repository", type=Path, required=True)
        if name in ("test", "review"):
            parser.add_argument("--directory", type=Path, required=True)
            parser.add_argument("--codex-bin", default=default_codex())
            parser.add_argument(
                "--timeout",
                type=float,
                default=model_timeout(180) if name == "review" else 180,
            )
            parser.add_argument("--grace", type=float, default=2)
        if name == "test":
            parser.add_argument(
                "--output-bytes-limit", type=int, default=8 * 1024 * 1024
            )
            parser.add_argument("--tool-directory", action="append", default=[])
            parser.add_argument("--runtime-read-path", action="append", default=[])
        if name == "register-acceptance":
            parser.add_argument("--plan", type=Path, required=True)
        if name == "review":
            parser.add_argument("--require-acceptance-evidence", action="store_true")
            parser.add_argument("--behavior-evidence", type=Path)
            amendments = parser.add_mutually_exclusive_group()
            amendments.add_argument(
                "--supersede-behavior-evidence", metavar="PRIOR_ROUND"
            )
            amendments.add_argument(
                "--supplement-acceptance",
                metavar="PRIOR_ROUND",
                help="keep verified prior observations and submit only new measurements of the same candidate",
            )
            parser.add_argument(
                "--seat",
                nargs=3,
                action="append",
                metavar=("PROVIDER", "MODEL", "EFFORT"),
            )
            parser.add_argument("--claude-bin", default="claude")
            parser.add_argument("--test-attempt", type=int)
            parser.add_argument("--no-auto-rework", action="store_true")
        if name in ("retry-review", "confirm", "rework", "accept"):
            parser.add_argument("--review", required=True, metavar="ROUND_ID")
        if name == "rework":
            parser.add_argument(
                "--continue-current",
                action="store_true",
                help="continue the same member after its child was independently rejected",
            )
            parser.add_argument(
                "--defer-verification",
                action="store_true",
                help="run registered tests now and leave independent review to the caller",
            )
            parser.add_argument("--behavior-evidence", type=Path)
        if name == "retry-review":
            parser.add_argument("--seat", action="append", metavar="SEAT_KEY")
            parser.add_argument("--recover", action="store_true")
            parser.add_argument("--expected-attempt", type=int, action="append")
            parser.add_argument(
                "--historical-confirmation",
                action="store_true",
                help="finish missing seats on the last confirmation after a retest, plan change or target move; requires --seat and --expected-attempt, never starts rework",
            )


def _check_target(record: IntegrationRecord) -> None:
    if read_ref(Path(record.repository), record.target_ref) != record.target_baseline:
        raise ValueError(
            f"target branch changed since {record.target_baseline}; "
            f"use integration rebase {record.integration_id} with --database and --repository"
        )


@contextmanager
def _source(
    args: argparse.Namespace,
) -> Iterator[tuple[IntegrationStore, ExecutorLease, IntegrationRecord, _Database]]:
    database = _database(args.database)
    with (
        executor_lock(args.repository) as lease,
        IntegrationStore(database.path) as store,
    ):
        record = store.load_integration(args.integration_id)
        if record.repository != str(lease.repository):
            raise ValueError("integration belongs to a different Git common directory")
        # Historical confirmation can only append an opinion to its own
        # frozen round. It cannot qualify a review or start a repair.
        if not (
            args.integration_operation == "retry-review"
            and args.historical_confirmation
        ):
            _check_target(record)
        if args.integration_operation != "rework":
            store.require_current_integration_revision(record.integration_id)
        database.check()
        yield store, lease, record, database


def _test_view(attempt: IntegrationTestAttempt) -> dict[str, Any]:
    result = attempt.result
    commands = attempt.request.rules.rules.commands
    attempted = (
        {item.sequence for item in result.commands if item.request_attempted}
        if result
        else set()
    )
    unconfirmed = (
        tuple(
            item.command
            for item in result.commands
            if item.request_attempted
            and (not item.request_settled or item.reported_exit_code is None)
        )
        if result
        else ()
    )
    return {
        "attempt": attempt.number,
        "status": result.status if result else "running",
        "candidate": task_execution_value(attempt.request.candidate),
        "rules_baseline": attempt.request.rules.baseline_commit,
        "rules_blob": attempt.request.rules.blob_oid,
        "rules_hash": attempt.request.rules.rules_hash,
        "required_commands": task_execution_value(commands),
        "unexecuted_commands": task_execution_value(
            tuple(
                command
                for sequence, command in enumerate(commands, 1)
                if sequence not in attempted
            )
        ),
        "unconfirmed_commands": task_execution_value(unconfirmed),
        "directory": attempt.request.directory,
        "result": task_execution_value(result),
        "evidence_hash": attempt.evidence_hash if result else None,
    }


def _inspect_test(
    record: IntegrationRecord,
    attempt: IntegrationTestAttempt,
    lease: ExecutorLease,
    database: _Database,
) -> tuple[ExecutedCommand, ...]:
    if attempt.result is None or attempt.result.status != "succeeded":
        raise ValueError("integration requires the current complete passing test suite")
    request = attempt.request
    candidate = inspect_integration_candidate(record)
    if (
        candidate != request.candidate
        or freeze_project_rules(lease.source, record.target_baseline) != request.rules
    ):
        raise ValueError(
            "integration test request differs from the frozen candidate or rules"
        )
    database.check()
    return inspect_integration_test_result(
        attempt.result,
        integration_id=record.integration_id,
        attempt=attempt.number,
        lease=lease,
        database=database.path,
        root=Path(request.directory),
        candidate=request.candidate,
        rules=request.rules,
        policy=request.policy,
    )


def _review_input(
    record: IntegrationRecord,
    attempt: IntegrationTestAttempt,
    lease: ExecutorLease,
    database: _Database,
    *,
    store: IntegrationStore | None = None,
) -> IntegrationReviewInput:
    commands = _inspect_test(record, attempt, lease, database)
    source = prepare_integration_review(
        record, attempt.number, attempt.evidence_hash, commands, store=store
    )
    return _with_linked_behavior(store, record, source) if store is not None else source


def _with_linked_behavior(
    store: IntegrationStore, record: IntegrationRecord, fresh: IntegrationReviewInput
) -> IntegrationReviewInput:
    # The extra packet is sealed inside the snapshot. Rebuild the Git, member
    # and test portions from live evidence and compare the complete snapshot ID.
    identifier = record.integration_id
    links = store.integration_reviews(identifier)
    registration = store.acceptance_plan(identifier)
    saved = runner.snapshot_for(store, links[-1].snapshot_id) if links else None
    if saved is not None:
        if not isinstance(saved, IntegrationReviewInput):
            raise TypeError("linked snapshot is not an integration review")
        if saved.source.candidate != fresh.source.candidate:
            raise ValueError("behavior evidence belongs to another candidate")
    # A later registration on an ancestor must not rewrite an accepted snapshot.
    if registration is None and (
        store.load_integration_acceptance(identifier) is not None
        or not store.acceptance_required(identifier)
    ):
        if saved is None or saved.behavior_evidence is None:
            return fresh
        return replace(fresh, version=2, behavior_evidence=saved.behavior_evidence)

    plan = registration["plan"] if registration else _empty_plan(record, store)
    values: list[dict[str, Any]] = []
    packet = None
    if saved is not None:
        gate = task_execution_value(saved.acceptance_evidence)
        previous = task_execution_value(saved.behavior_evidence)
        if (
            gate is not None
            and task_execution_json(gate["plan"]) == task_execution_json(plan)
            and coverage.current_command_witnesses(previous, fresh)
        ):
            values = gate["observations"]
            packet = saved.behavior_evidence
        elif review_verdict(previous, gate) is not True:
            # A retest or a new registration invalidates positive credit.
            # Neither can erase a failed or unmeasured behavioral receipt.
            packet = saved.behavior_evidence
    return replace(
        fresh,
        version=3,
        behavior_evidence=packet,
        acceptance_evidence=freeze_json(
            coverage.ledger(plan, coverage.criteria(record.members), values)
        ),
    )


def _empty_plan(record: IntegrationRecord, store: IntegrationStore) -> dict[str, Any]:
    return {
        "version": 1,
        "integration_id": record.integration_id,
        "candidate": inspect_integration_candidate(record).commit,
        "scenarios": [],
        "rows": [],
        "required_probes": store.inherited_acceptance_probes(record.integration_id),
    }


def _register_acceptance(
    args: argparse.Namespace,
    store: IntegrationStore,
    lease: ExecutorLease,
    record: IntegrationRecord,
    database: _Database,
) -> tuple[dict[str, Any], int]:
    from multi_agent.core.task_execution import task_execution_hash

    with args.plan.open("rb") as stream:
        data = stream.read(MAX_BEHAVIOR_BYTES + 1)
    if len(data) > MAX_BEHAVIOR_BYTES:
        raise ValueError("acceptance plan exceeds byte limit")
    plan = coverage.check_plan(
        json.loads(data),
        record.integration_id,
        inspect_integration_candidate(record).commit,
        coverage.criteria(record.members),
    )
    previous = store.acceptance_plan(record.integration_id)
    store.register_acceptance_plan(record.integration_id, plan, previous)
    return {
        "operation": "register-acceptance",
        "integration_id": record.integration_id,
        "plan_sha256": task_execution_hash(plan),
        "acceptance_criteria": coverage.criteria(record.members),
    }, 0


def _current_test(
    store: IntegrationStore, record: IntegrationRecord, expected: int | None = None
) -> IntegrationTestAttempt:
    attempt = store.current_integration_test(record.integration_id)
    if attempt is None or expected is not None and expected != attempt.number:
        raise ValueError("integration has no matching current test attempt")
    return attempt


def _current_review(
    store: IntegrationStore, record: IntegrationRecord, round_id: str
) -> IntegrationReviewLink:
    links = store.integration_reviews(record.integration_id)
    if not links or links[-1].round_id != round_id:
        raise ValueError("integration requires its current review round")
    return links[-1]


def _reopen_review_source(
    store: IntegrationStore,
    record: IntegrationRecord,
    link: IntegrationReviewLink,
    lease: ExecutorLease,
    database: _Database,
) -> IntegrationReviewInput:
    """Rebuild a pinned review without acquiring the caller's executor lock again."""
    database.check()
    identifier = record.integration_id
    if store.has_integration_rework():
        store.require_current_integration_revision(identifier)
    if (
        store.load_integration(identifier) != record
        or _current_review(store, record, link.round_id) != link
    ):
        raise ValueError("integration or current review changed during execution")
    attempt = _current_test(store, record, link.test_attempt)
    current = _review_input(record, attempt, lease, database, store=store)
    if current.snapshot_id != link.snapshot_id:
        raise ValueError(
            "review does not refer to the current integration test evidence"
        )
    return current


def stage_review_satisfied(evidence: dict[str, Any]) -> bool:
    """Require the same substantive proof as acceptance, including after acceptance."""
    suite = evidence["test"]
    reviews = evidence["reviews"]
    if (
        evidence["superseded_by"] is not None
        or not suite
        or suite.get("status") != "succeeded"
        or evidence["test_evidence_verification"] != "verified"
        or not reviews
    ):
        return False
    review = reviews[-1]
    if (
        review.get("test_attempt") != suite["attempt"]
        or review["verification"] != "verified"
    ):
        return False
    tests = review["assessment"].get("tests")
    if tests is not None and (
        tests.get("executed_by_workbench") is not True
        or tests.get("status") != "passed"
        or tests.get("test_attempt") != suite["attempt"]
        or tests.get("test_evidence_hash") != suite["evidence_hash"]
    ):
        return False
    # A completed acceptance can still substantiate its pinned upstream candidate
    # after the target advances. The current test and review must match that receipt.
    receipt = evidence.get("acceptance")
    if receipt is None and (
        review.get("source_current") is False or review.get("current_eligible") is False
    ):
        return False
    if receipt is not None and (
        receipt["candidate"],
        receipt["test_attempt"],
        receipt["test_evidence_hash"],
        receipt["review_round_id"],
        receipt["snapshot_id"],
    ) != (
        suite["candidate"],
        suite["attempt"],
        suite["evidence_hash"],
        review["round_id"],
        review["snapshot_id"],
    ):
        return False
    return (
        coverage.refusal(
            review.get("acceptance_evidence"),
            behavior_passed=behavior_verdict(review.get("behavior_evidence")),
            review_status=review["assessment"]["status"],
        )
        is None
    )


def _review_view(
    store: IntegrationStore,
    record: IntegrationRecord,
    link: IntegrationReviewLink,
    source: IntegrationReviewInput | None,
    *,
    target_current: bool,
    accepted: bool,
    history: bool = False,
    include_frozen: bool = False,
) -> dict[str, Any]:
    view = runner.view_round(store, link.round_id, history=history)
    exact_source = source is not None and link.snapshot_id == source.snapshot_id
    verified = False
    errors = []
    gate = (
        task_execution_value(source.acceptance_evidence) if source is not None else None
    )
    packet = (
        task_execution_value(source.behavior_evidence) if source is not None else None
    )
    if exact_source:
        assert source is not None
        try:
            if not coverage.current_command_witnesses(packet, source):
                raise ValueError(
                    "behavior observations differ from the current test commands"
                )
            verified_view = inspect_integration_review(
                store, link.round_id, source, require_ready=False
            )
            gate = verified_view.get("acceptance_evidence", gate)
            if accepted:
                # The receipt is immutable. A new use as a prerequisite still
                # has to account for outstanding decisions on the same work.
                store.require_confirmation_decisions(record)
            else:
                store.require_current_review_authority(record, link)
            # An old acceptance is a historical act. It cannot certify a call
            # that the recorded phases now show failed, even on its own round.
            if verified_view["assessment"]["status"] == "ready" and (
                accepted or review_verdict(packet, gate) is True
            ):
                store.require_resolved_behavior(record.integration_id, link.round_id)
            verified = True
        except _EVIDENCE_ERRORS as error:
            if isinstance(error, UnresolvedConfirmationError):
                view["unresolved_confirmation_round_id"] = error.confirmation_id
            if isinstance(error, UnresolvedBehaviorError):
                view["unresolved_behavior_round_id"] = error.round_id
                if error.inherited_from is not None:
                    view["unresolved_behavior_integration_id"] = error.inherited_from
            errors.append(str(error))
    elif (
        not accepted
        and gate is not None
        and store.acceptance_plan(record.integration_id) is None
    ):
        # The current input now has a mandatory plan, so the old review
        # cannot reach the exact-source check that normally explains it.
        required = gate["plan"].get("required_probes")
        errors.append(
            "This integration now requires an acceptance plan. Use "
            "integration register-acceptance and review the resulting measurements."
            + (f" Required probes: {', '.join(required)}" if required else "")
        )
    if not exact_source and (source is not None or include_frozen):
        # A retest or registration can retire an approval without changing
        # what the reviewers actually saw. Never attach the new ledger here.
        gate = packet = None
        try:
            saved = runner.snapshot_for(store, link.snapshot_id)
            if (
                not isinstance(saved, IntegrationReviewInput)
                or saved.integration_id != record.integration_id
                or saved.test_attempt != link.test_attempt
                or not isinstance(record.result, IntegrationCandidate)
                or saved.source.candidate != record.result.commit
            ):
                raise ValueError(
                    "linked snapshot does not describe this integration review"
                )
            packet = task_execution_value(saved.behavior_evidence)
            gate = task_execution_value(saved.acceptance_evidence)
        except _EVIDENCE_ERRORS as error:
            errors.append(str(error))
    source_current = exact_source and target_current
    return view | {
        "test_attempt": link.test_attempt,
        "source_current": source_current,
        "verification": "verified" if verified else "unverified",
        "source_errors": errors,
        **({"behavior_evidence": packet} if packet is not None else {}),
        **({"acceptance_evidence": gate} if gate is not None else {}),
        "current_eligible": source_current
        and source is not None
        and coverage.refusal(
            gate,
            behavior_passed=source.behavior_passed,
            review_status=(view["assessment"] or {}).get("status", ""),
        )
        is None
        and verified
        and not accepted
        and view["assessment"]["status"] == "ready",
    }


def _test(
    args: argparse.Namespace,
    store: IntegrationStore,
    lease: ExecutorLease,
    record: IntegrationRecord,
    database: _Database,
) -> tuple[dict[str, Any], int]:
    rules = freeze_project_rules(lease.source, record.target_baseline)
    if not rules.rules.commands:
        raise ValueError("target baseline registers no test commands")
    root = _new_root(args.directory, database, lease)
    policy = capture_task_test_policy(
        args.codex_bin,
        timeout=args.timeout,
        grace=args.grace,
        output_bytes_limit=args.output_bytes_limit,
        tool_directories=tuple(args.tool_directory),
        runtime_read_paths=tuple(args.runtime_read_path),
    )
    return run_integration_test_cycle(
        store, lease, record, database, root, rules, policy
    )


def run_integration_test_cycle(
    store: IntegrationStore,
    lease: ExecutorLease,
    record: IntegrationRecord,
    database: _Database,
    root: Path,
    rules: FrozenProjectRules,
    policy: TaskTestPolicy,
) -> tuple[dict[str, Any], int]:
    _check_target(record)
    candidate = inspect_integration_candidate(record)
    check_task_launch_owners(store, lease)
    check_task_test_launch_owners(store, lease)
    attempt = store.reserve_integration_test(
        record, IntegrationTestRequest(candidate, rules, policy, str(root))
    )

    async def execute(stop: asyncio.Event) -> IntegrationTestResult:
        return await execute_integration_tests(
            integration_id=record.integration_id,
            attempt=attempt.number,
            lease=lease,
            database=database.path,
            root=root,
            candidate=candidate,
            rules=rules,
            policy=policy,
            stop=stop,
        )

    result, interrupted = asyncio.run(_interruptible(execute))
    database.check()
    disposition = store.finish_integration_test(
        record.integration_id, attempt.number, result
    )
    if disposition != Disposition.APPLIED:
        raise ValueError(
            "integration test completion did not apply to the current attempt"
        )
    current = _current_test(store, record, attempt.number)
    code = (
        130
        if interrupted or result.status == "cancelled"
        else 0
        if result.status == "succeeded"
        else 1
    )
    return {
        "operation": "test",
        "integration_id": record.integration_id,
        "test": _test_view(current),
    }, code


def _dispatch_review(
    store: IntegrationStore,
    record: IntegrationRecord,
    link: IntegrationReviewLink,
    directory: Path,
    operation: str,
    lease: ExecutorLease,
    database: _Database,
    seats: tuple[str, ...] | None = None,
    confirmation_id: str | None = None,
    *,
    historical: bool = False,
) -> tuple[dict[str, Any], int]:
    async def execute(stop: asyncio.Event) -> None:
        await runner.execute_round(
            store,
            confirmation_id or link.round_id,
            directory,
            stop=stop,
            seat_keys=seats,
        )

    _, interrupted = asyncio.run(_interruptible(execute))
    source = None
    errors = []
    if historical:
        errors.append(
            "Historical confirmation only. Check outstanding findings and review the current evidence."
        )
    else:
        try:
            reopened = _reopen_review_source(store, record, link, lease, database)
            _check_target(record)
            source = reopened
        except _EVIDENCE_ERRORS as error:
            errors.append(str(error))
    view = _review_view(
        store,
        record,
        link,
        source,
        target_current=source is not None,
        accepted=source is not None
        and store.load_integration_acceptance(record.integration_id) is not None,
    )
    view["source_errors"].extend(errors)
    result = {
        "operation": operation,
        "integration_id": record.integration_id,
        "test_attempt": link.test_attempt,
        "review": view,
    }
    if confirmation_id is not None:
        result["confirmation"] = runner.view_round(store, confirmation_id)
    return result, 130 if interrupted else 0 if view["current_eligible"] else 1


def _restore_unresolved_behavior(
    store: IntegrationStore,
    record: IntegrationRecord,
    source: IntegrationReviewInput,
    *,
    supplied: bool,
) -> IntegrationReviewInput | None:
    # Earlier versions could omit a failed packet when the registration
    # changed. Only a new review can restore it, never a read of the old round.
    if behavior_verdict(source.behavior_evidence) is not True:
        return None
    links = store.integration_reviews(record.integration_id)
    if not links:
        return None
    pending = store.unresolved_behavior(record.integration_id, links[-1].round_id)
    # Another commit's observations must never be copied into this review.
    if (
        pending is None
        or pending.inherited_from is not None
        or task_execution_json(pending.packet)
        == task_execution_json(source.behavior_evidence)
    ):
        return None
    if supplied:
        raise ValueError(
            f"unresolved behavior from integration review {pending.round_id}. "
            "Start a review without new observations to restore that evidence first."
        )
    if pending.repeat_snapshot_id == source.snapshot_id:
        # The previous execution stopped before the amendment was qualified.
        # Review its exact input again, still without automatic rework.
        return source
    gate = task_execution_value(source.acceptance_evidence)
    if gate is not None:
        gate = coverage.ledger(gate["plan"], coverage.criteria(record.members), [])
    return replace(
        source,
        version=3 if gate is not None else 2,
        behavior_evidence=freeze_json(pending.packet),
        acceptance_evidence=freeze_json(gate),
    )


def _review(
    args: argparse.Namespace,
    store: IntegrationStore,
    lease: ExecutorLease,
    record: IntegrationRecord,
    database: _Database,
) -> tuple[dict[str, Any], int]:
    from .integration_autorework import (
        check_confirmation_decisions,
        maybe_rework_integration,
    )

    if store.load_integration_acceptance(record.integration_id) is not None:
        raise ValueError("integration already has an immutable acceptance receipt")
    check_confirmation_decisions(store, record)
    registration = store.acceptance_plan(record.integration_id)
    if registration is not None:
        store.require_inherited_probes(record.integration_id, registration["plan"])
    elif getattr(args, "require_acceptance_evidence", False):
        store.register_acceptance_plan(
            record.integration_id, _empty_plan(record, store), None
        )
    attempt = _current_test(store, record, args.test_attempt)
    source = _review_input(record, attempt, lease, database, store=store)
    packet_path = getattr(args, "behavior_evidence", None)
    supersede = getattr(args, "supersede_behavior_evidence", None)
    supplement_of = getattr(args, "supplement_acceptance", None)
    if supersede is not None and packet_path is None:
        raise ValueError("a behavioral amendment requires replacement observations")
    restored = _restore_unresolved_behavior(
        store,
        record,
        source,
        supplied=packet_path is not None or supplement_of is not None,
    )
    if restored is not None:
        source = restored
    if packet_path is not None:
        runner.ensure_external(packet_path, source)
        packet = read_behavior_evidence(packet_path, source.source.candidate or "")
        if not coverage.current_command_witnesses(packet, source):
            raise ValueError(
                "behavior observations differ from the current test commands"
            )
        if supersede is not None:
            prior = _current_review(store, record, supersede)
            # Inspect the original registration. Only the new observations can
            # earn credit on the current plan. The test and all other inputs stay fixed.
            saved = runner.snapshot_for(store, prior.snapshot_id)
            if not isinstance(
                saved, IntegrationReviewInput
            ) or integration_review_basis(saved.to_dict()) != integration_review_basis(
                source.to_dict()
            ):
                raise ValueError(
                    "review does not refer to the current integration test evidence"
                )
            verified = inspect_integration_review(
                store, supersede, saved, require_ready=False
            )
            amendment = packet.get("amendment", {})
            if (
                saved.behavior_evidence is None
                or task_execution_json(saved.behavior_evidence)
                == task_execution_json(packet)
                or not verified["assessment"]
                or not amends_behavior(amendment, prior.round_id, prior.snapshot_id)
            ):
                raise ValueError(
                    "replacement observations must identify the prior review and cite the governing contract"
                )
        elif (
            packet.get("amendment") is not None
            or packet.get("prior_criterion_review") is not None
            or (
                supplement_of is None
                and source.behavior_evidence is not None
                and task_execution_json(source.behavior_evidence)
                != task_execution_json(packet)
            )
        ):
            raise ValueError("candidate already has different frozen behavior evidence")
        if source.acceptance_evidence is not None:
            registration = store.acceptance_plan(record.integration_id)
            plan = registration["plan"] if registration else _empty_plan(record, store)
            values = coverage.observed(
                plan,
                registration or {"probes": {}},
                packet,
                Path(record.repository),
                source.commands,
                source.test_evidence_hash,
            )
            gate = coverage.ledger(plan, coverage.criteria(record.members), values)
            source = replace(
                source,
                version=3,
                behavior_evidence=freeze_json(packet),
                acceptance_evidence=freeze_json(gate),
            )
        else:
            if "acceptance_coverage" in packet:
                raise ValueError(
                    "register the acceptance plan before submitting behavior observations"
                )
            source = replace(source, version=2, behavior_evidence=freeze_json(packet))
    if supplement_of:
        from .acceptance_supplement import supplement

        link = _current_review(store, record, supplement_of)
        saved = runner.snapshot_for(store, link.snapshot_id)
        if (
            not isinstance(saved, IntegrationReviewInput)
            or saved.acceptance_evidence is None
            or source.acceptance_evidence is None
        ):
            raise ValueError(
                "supplement requires prior registered evidence and independent review"
            )

        old = saved.to_dict()
        new = source.to_dict()
        if integration_review_basis(old) != integration_review_basis(new):
            raise ValueError(
                "supplement requires the same integration, members, candidate and registered test evidence"
            )
        if not coverage.current_command_witnesses(
            task_execution_value(saved.behavior_evidence), source
        ):
            raise ValueError("supplement requires current command observations")
        verified = inspect_integration_review(
            store, supplement_of, saved, require_ready=False
        )
        active_plan = new["acceptance_evidence"]["plan"]
        packet, values = supplement(
            old["acceptance_evidence"],
            old.get("behavior_evidence"),
            verified["acceptance_evidence"],
            active_plan,
            new.get("behavior_evidence") if packet_path is not None else None,
            new["acceptance_evidence"]["observations"]
            if packet_path is not None
            else [],
            round_id=supplement_of,
            snapshot_id=link.snapshot_id,
        )
        source = replace(
            source,
            behavior_evidence=freeze_json(packet),
            acceptance_evidence=freeze_json(
                coverage.ledger(active_plan, coverage.criteria(record.members), values)
            ),
        )
    seats = tuple(
        SeatConfig(f"seat-{index}", *values)
        for index, values in enumerate(args.seat or [FLAGSHIP], 1)
    )
    runner.validate_review_settings(seats, timeout=args.timeout, grace=args.grace)
    executables = {
        provider: _program(getattr(args, f"{provider}_bin"), provider)
        for provider in {seat.provider for seat in seats}
    }
    directory = _new_root(args.directory, database, lease)
    link, result, code = run_integration_review_cycle(
        store,
        record,
        attempt,
        source,
        directory,
        lease=lease,
        database=database,
        seats=seats,
        timeout=args.timeout,
        grace=args.grace,
        executables=executables,
        auto_rework=restored is None and not args.no_auto_rework,
    )
    return maybe_rework_integration(store, lease, record, database, link, result, code)


def run_integration_review_cycle(
    store: IntegrationStore,
    record: IntegrationRecord,
    attempt: IntegrationTestAttempt,
    source: IntegrationReviewInput,
    directory: Path,
    *,
    lease: ExecutorLease,
    database: _Database,
    seats: tuple[SeatConfig, ...],
    timeout: float,
    grace: float,
    executables: dict[str, str],
    auto_rework: bool,
) -> tuple[IntegrationReviewLink, dict[str, Any], int]:
    _check_target(record)
    directory.mkdir(mode=0o700)
    with runner.execution_lock(directory):
        store.save_snapshot(source.snapshot_id, freeze_json(source.to_dict()))
        round_id = runner.new_review(
            store,
            source.snapshot_id,
            seats,
            timeout=timeout,
            grace=grace,
            executables=executables,
        )
        link = IntegrationReviewLink(
            round_id,
            attempt.number,
            source.snapshot_id,
            str(directory),
            _identity(directory.lstat()),
            auto_rework,
        )
        store.link_integration_review(
            record.integration_id, link, attempt.evidence_hash
        )
        result, code = _dispatch_review(
            store, record, link, directory, "review", lease, database
        )
    return link, result, code


def _historical_confirmation_input(
    store: IntegrationStore,
    record: IntegrationRecord,
    link: IntegrationReviewLink,
    lease: ExecutorLease,
    database: _Database,
) -> IntegrationReviewInput:
    """Reopen the exact test underlying an outstanding historical confirmation."""
    if store.load_integration_acceptance(record.integration_id) is not None:
        raise ValueError("integration already has an immutable acceptance receipt")
    current = _current_test(store, record)
    original = next(
        (
            a
            for a, _ in store.integration_test_history(record.integration_id)
            if a.number == link.test_attempt
        ),
        None,
    )
    if original is None or original.number > current.number:
        raise ValueError("missing original integration test")
    saved = runner.snapshot_for(store, link.snapshot_id)
    rebuilt = _review_input(record, original, lease, database, store=store)
    if not isinstance(saved, IntegrationReviewInput) or integration_review_basis(
        saved.to_dict()
    ) != integration_review_basis(rebuilt.to_dict()):
        raise ValueError("historical confirmation differs from the tested integration")

    # Registration can advance independently of the test. Use the sealed packet
    # and ledger only for the original opinion, never to credit the current plan.
    prior_plan = (task_execution_value(saved.acceptance_evidence) or {}).get("plan")
    active_plan = (task_execution_value(rebuilt.acceptance_evidence) or {}).get("plan")
    if (
        current.number == original.number
        and task_execution_json(prior_plan) == task_execution_json(active_plan)
        and read_ref(Path(record.repository), record.target_ref)
        == record.target_baseline
    ):
        raise ValueError("use ordinary retry-review for a current confirmation")
    # A review can retain an earlier, now stale command observation. It is
    # part of the question the seat must answer. Only a current review may
    # credit observations, and it checks its own command witnesses separately.
    return saved


def _retry_review(
    args: argparse.Namespace,
    store: IntegrationStore,
    lease: ExecutorLease,
    record: IntegrationRecord,
    database: _Database,
) -> tuple[dict[str, Any], int]:
    from .integration_autorework import maybe_rework_integration

    links = store.integration_reviews(record.integration_id)
    if not links:
        raise ValueError("integration has no review rounds")
    link = links[-1]
    historical = args.historical_confirmation
    directory = integration_review_directory(link)
    with runner.execution_lock(directory):
        if historical:
            if (
                args.review == link.round_id
                or not args.seat
                or not args.expected_attempt
            ):
                raise ValueError(
                    "historical retry requires a confirmation ID, --seat and --expected-attempt"
                )
            source = _historical_confirmation_input(
                store, record, link, lease, database
            )
        else:
            attempt = _current_test(store, record, link.test_attempt)
            source = _review_input(record, attempt, lease, database, store=store)
            if (
                runner.snapshot_for(store, link.snapshot_id).snapshot_id
                != source.snapshot_id
            ):
                raise ValueError(
                    "review retry differs from the original frozen snapshot"
                )
        confirmation_id = None
        if args.review != link.round_id:
            check_integration_confirmation_link(
                store, link.round_id, source, args.review
            )
            confirmation_id = args.review
            if historical:
                store.require_task_review_executions(
                    link.round_id, allow_incomplete=True
                )
        seats = runner.prepare_retry(
            store,
            args.review,
            tuple(args.seat) if args.seat else None,
            recover=getattr(args, "recover", False),
            expected_attempts=getattr(args, "expected_attempt", None),
        )
        result, code = _dispatch_review(
            store,
            record,
            link,
            directory,
            "retry-review",
            lease,
            database,
            seats,
            confirmation_id,
            historical=historical,
        )
    if historical:
        result["historical_confirmation"] = True
        return result, code
    return maybe_rework_integration(store, lease, record, database, link, result, code)


def _confirm(
    args: argparse.Namespace,
    store: IntegrationStore,
    lease: ExecutorLease,
    record: IntegrationRecord,
    database: _Database,
) -> tuple[dict[str, Any], int]:
    from .integration_autorework import maybe_rework_integration

    link = _current_review(store, record, args.review)
    if store.load_integration_acceptance(record.integration_id) is not None:
        raise ValueError("integration already has an immutable acceptance receipt")
    attempt = _current_test(store, record, link.test_attempt)
    source = _review_input(record, attempt, lease, database, store=store)
    directory = integration_review_directory(link)
    with runner.execution_lock(directory):
        inspect_integration_review(store, link.round_id, source, require_ready=False)
        child = runner.new_confirmation(store, link.round_id)
        result, code = _dispatch_review(
            store,
            record,
            link,
            directory,
            "confirm",
            lease,
            database,
            confirmation_id=child,
        )
    return maybe_rework_integration(store, lease, record, database, link, result, code)


def _accept(
    args: argparse.Namespace,
    store: IntegrationStore,
    lease: ExecutorLease,
    record: IntegrationRecord,
    database: _Database,
) -> tuple[dict[str, Any], int]:
    link = _current_review(store, record, args.review)
    attempt = _current_test(store, record, link.test_attempt)
    candidate = inspect_integration_candidate(record)
    directory = store.require_current_review_authority(record, link)
    with runner.execution_lock(directory):
        try:
            with verify_integration_refs(
                lease.repository,
                record.target_ref,
                record.target_baseline,
                candidate.ref,
                candidate.commit,
            ):
                source = _review_input(record, attempt, lease, database, store=store)
                checkpoint = store.integration_review_checkpoint(link.round_id)
                inspect_integration_review(store, link.round_id, source)
                database.check()
                receipt = IntegrationAcceptance(
                    uuid4().hex,
                    record.integration_id,
                    record.target_ref,
                    record.target_baseline,
                    candidate,
                    attempt.number,
                    attempt.evidence_hash,
                    link.round_id,
                    source.snapshot_id,
                    checkpoint,
                    runner.now(),
                )
                store.accept_integration(record, receipt)
        except ValueError:
            _check_target(record)
            raise
    return {"operation": "accept", "acceptance": task_execution_value(receipt)}, 0


def _blocking_findings(
    record: IntegrationRecord, review: dict[str, Any]
) -> list[dict[str, Any]]:
    findings = []
    for group in (review["assessment"] or {}).get("groups", ()):
        if not group["blocking"]:
            continue
        for item in group["members"]:
            finding = item["finding"]
            if finding["severity"] not in ("P0", "P1"):
                continue
            eligible = [
                member
                for member in record.members
                if finding["path"] in member.delivery.changed_paths
            ]
            findings.append(
                {
                    "finding": finding,
                    "candidate": task_execution_value(record.result),
                    "round_id": review["round_id"],
                    "owner": task_execution_value(eligible[0])
                    if len(eligible) == 1 and finding["reference_status"] == "verified"
                    else None,
                }
            )
    return findings


def prepare_integration_rework_source(
    store: IntegrationStore,
    record: IntegrationRecord,
    lease: ExecutorLease,
    database: _Database,
) -> dict[str, Any]:
    """Prepare the verified source for a later bounded implementation attempt."""
    _check_target(record)
    links = store.integration_reviews(record.integration_id)
    if not links:
        raise ValueError("integration has no review for rework")
    link = links[-1]
    attempt = _current_test(store, record, link.test_attempt)
    source = _review_input(record, attempt, lease, database, store=store)
    checkpoint = store.integration_review_checkpoint(link.round_id)
    review = inspect_integration_review(
        store, link.round_id, source, require_ready=False
    )
    if review["assessment"]["status"] != "needs_rework":
        raise ValueError("integration review has no verified rework finding")
    return {
        "integration": task_execution_value(record),
        "test_attempt": attempt.number,
        "test_evidence_hash": attempt.evidence_hash,
        "review_round_id": link.round_id,
        "review_snapshot_id": source.snapshot_id,
        "review_checkpoint_hash": checkpoint,
        "blocking_findings": _blocking_findings(record, review),
    }


def _explain_unverified_review(
    store: IntegrationStore,
    identifier: str,
    review: dict[str, Any],
    acceptance: IntegrationAcceptance | None,
) -> None:
    # A missing test log or an incomplete execution can prevent the regular
    # review inspection from reaching the history check. Neither resolves it.
    if review["verification"] == "verified" or "unresolved_behavior_round_id" in review:
        return
    if acceptance is not None:
        if acceptance.review_round_id != review["round_id"]:
            return
    elif not (
        review["source_current"]
        and (review["assessment"] or {}).get("status")
        in ("ready", "needs_rework", "user_decision")
        and (review.get("behavior_evidence") or {}).get("amendment")
    ):
        return
    try:
        pending = store.unresolved_behavior(identifier, review["round_id"])
    except _EVIDENCE_ERRORS as error:
        review["source_errors"].append(str(error))
        return
    if pending is None:
        return
    if acceptance is None:
        if pending.repeat_snapshot_id != review["snapshot_id"]:
            return
        review["repeat_amendment"] = True
    review["unresolved_behavior_round_id"] = pending.round_id
    if pending.inherited_from is not None:
        review["unresolved_behavior_integration_id"] = pending.inherited_from
    review["source_errors"].append(
        str(UnresolvedBehaviorError(pending.round_id, pending.inherited_from))
    )


def verification_view(
    store: IntegrationStore,
    record: IntegrationRecord,
    *,
    target_current: bool,
    history: bool = False,
) -> dict[str, Any]:
    identifier = record.integration_id
    attempt = store.current_integration_test(identifier)
    links = store.integration_reviews(identifier)
    acceptance = store.load_integration_acceptance(identifier)
    rework = (
        store.integration_rework(identifier) if store.has_integration_rework() else None
    )
    superseded = store.superseding_integration(identifier) if rework else None
    source = None
    verified = False
    errors = []
    if attempt and attempt.result and attempt.result.status == "succeeded":
        repository = Path(record.repository)
        try:
            with existing_executor_lease(repository, source=repository) as lease:
                commands = _inspect_test(record, attempt, lease, _store_database(store))
                verified = True
                if links and links[-1].test_attempt == attempt.number:
                    source = _with_linked_behavior(
                        store,
                        record,
                        prepare_integration_review(
                            record,
                            attempt.number,
                            attempt.evidence_hash,
                            commands,
                            store=store,
                        ),
                    )
        except _EVIDENCE_ERRORS as error:
            errors.append(str(error))
    reviews = [
        _review_view(
            store,
            record,
            link,
            source if link == links[-1] else None,
            target_current=target_current and superseded is None,
            accepted=acceptance is not None,
            history=history,
            include_frozen=history or link == links[-1],
        )
        for link in links
    ]
    if reviews:
        _explain_unverified_review(store, identifier, reviews[-1], acceptance)
    current_review = reviews[-1] if reviews and source is not None else None
    gate = current_review.get("acceptance_evidence") if current_review else None
    if source is not None and links[-1].snapshot_id != source.snapshot_id:
        gate = task_execution_value(source.acceptance_evidence)
        current_review = None
    criteria = coverage.criteria(record.members)
    if source is None and isinstance(record.result, IntegrationCandidate):
        # No current review input. Show what is registered without assigning
        # observations from a different test attempt.
        try:
            registration = store.acceptance_plan(identifier)
            if registration is not None:
                plan = coverage.check_plan(
                    registration["plan"], identifier, record.result.commit, criteria
                )
                gate = coverage.ledger(plan, criteria, [])
        except _EVIDENCE_ERRORS as error:
            errors.append(str(error))
    value = {
        "acceptance_criteria": criteria,
        **({"acceptance_evidence": gate} if gate is not None else {}),
        "rebased_from": store.integration_parent(identifier),
        "test": _test_view(attempt) if attempt else None,
        "test_evidence_verification": "verified" if verified else "unverified",
        "test_source_errors": errors,
        "reviews": reviews,
        "current_eligible": current_review is not None
        and current_review["current_eligible"],
        "blocking_findings": _blocking_findings(record, current_review)
        if current_review
        else [],
        "acceptance": task_execution_value(acceptance),
        "rework": rework,
        "rework_parent_id": store.integration_rework_parent(identifier)
        if rework
        else None,
        "superseded_by": superseded,
    }
    # A missing test log can prevent review inspection from reaching the
    # confirmation check. It cannot resolve a dispute on an accepted delivery.
    unverified_receipt = acceptance is not None and (
        current_review is None or current_review["verification"] != "verified"
    )
    if current_review is not None and (
        pending := current_review.get("unresolved_confirmation_round_id")
    ):
        value["unresolved_confirmation_round_id"] = pending
    elif unverified_receipt or (
        current_review is None and verified and target_current and superseded is None
    ):
        # A retest or rebuild can still need an earlier confirmation.
        try:
            store.require_confirmation_decisions(record)
        except UnresolvedConfirmationError as error:
            value["unresolved_confirmation_round_id"] = error.confirmation_id
    if history:
        value["test_history"] = [
            _test_view(prior) | {"late_results": task_execution_value(late)}
            for prior, late in store.integration_test_history(identifier)
        ]
    return value


def run_operation(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    from .integration_autorework import manual_rework

    operation = args.integration_operation
    if operation == "rebase":
        database_path = _database(args.database).path
        with IntegrationStore.open_readonly(database_path) as store:
            source = store.load_integration(args.integration_id)
        record = create_integration(
            database_path,
            args.repository,
            source.target_ref,
            [member.task_run_id for member in source.members],
            rebased_from=source.integration_id,
        )
        result = _view(record, operation) | {"rebased_from": source.integration_id}
        return result, 0 if result["verification"] == "verified" else 1
    with _source(args) as (store, lease, record, database):
        return {
            "register-acceptance": _register_acceptance,
            "test": _test,
            "review": _review,
            "retry-review": _retry_review,
            "confirm": _confirm,
            "rework": manual_rework,
            "accept": _accept,
        }[operation](args, store, lease, record, database)
