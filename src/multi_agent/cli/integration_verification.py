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

from multi_agent.core.events import freeze_json
from multi_agent.core.integration import IntegrationRecord
from multi_agent.core.integration_testing import IntegrationTestResult
from multi_agent.core.integration_verification import (
    IntegrationAcceptance,
    IntegrationReviewLink,
    IntegrationTestAttempt,
    IntegrationTestRequest,
)
from multi_agent.core.review_input import ExecutedCommand, IntegrationReviewInput
from multi_agent.core.state import Disposition, SeatConfig
from multi_agent.core.task_execution import task_execution_value
from multi_agent.core.task_test_execution import TaskTestPolicy
from multi_agent.core.tasks import FrozenProjectRules
from multi_agent.store.integration_store import IntegrationStore

from . import acceptance_evidence as coverage
from . import runner
from .behavior_evidence import MAX_BEHAVIOR_BYTES, read_behavior_evidence
from .behavior_evidence import cited_contract as _cited_contract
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
    _directory,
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
            parser.add_argument("--codex-bin", default="codex")
            parser.add_argument("--timeout", type=float, default=180)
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
                required=True,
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
        record, attempt.number, attempt.evidence_hash, commands
    )
    return _with_linked_behavior(store, record, source) if store is not None else source


def _with_linked_behavior(
    store: IntegrationStore, record: IntegrationRecord, fresh: IntegrationReviewInput
) -> IntegrationReviewInput:
    # The extra packet is sealed inside the snapshot. Rebuild the Git, member
    # and test portions from live evidence and compare the complete snapshot ID.
    links = store.integration_reviews(record.integration_id)
    registration = store.acceptance_plan(record.integration_id)
    gated = registration is not None or store.acceptance_required(record.integration_id)
    if gated:
        plan = registration["plan"] if registration else _empty_plan(record, store)
        values: list[dict[str, Any]] = []
        if links:
            saved = runner.snapshot_for(store, links[-1].snapshot_id)
            if not isinstance(saved, IntegrationReviewInput):
                raise TypeError("linked snapshot is not an integration review")
            gate = saved.to_dict().get("acceptance_evidence")
            if gate and gate["plan"] == plan:
                values = gate["observations"]
                if saved.source.candidate != fresh.source.candidate:
                    raise ValueError("acceptance evidence belongs to another candidate")
                return replace(
                    fresh,
                    version=3,
                    behavior_evidence=saved.behavior_evidence,
                    acceptance_evidence=freeze_json(
                        coverage.ledger(plan, coverage.criteria(record.members), values)
                    ),
                )
        return replace(
            fresh,
            version=3,
            acceptance_evidence=freeze_json(
                coverage.ledger(plan, coverage.criteria(record.members), values)
            ),
        )
    if not links:
        return fresh
    saved = runner.snapshot_for(store, links[-1].snapshot_id)
    if not isinstance(saved, IntegrationReviewInput):
        raise TypeError("linked snapshot is not an integration review")
    if saved.behavior_evidence is None:
        return fresh
    if saved.source.candidate != fresh.source.candidate:
        raise ValueError("behavior evidence belongs to another candidate")
    return replace(fresh, version=2, behavior_evidence=saved.behavior_evidence)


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
    if previous and not coverage.permits_extension(previous["plan"], plan):
        raise ValueError(
            "cannot replace a registered executable, expectation or obligation"
        )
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


def _review_directory(link: IntegrationReviewLink) -> Path:
    path = Path(link.directory)
    _directory(path, identity=link.directory_identity, mode=0o700)
    return path


def _current_review(
    store: IntegrationStore, record: IntegrationRecord, round_id: str
) -> IntegrationReviewLink:
    links = store.integration_reviews(record.integration_id)
    if not links or links[-1].round_id != round_id:
        raise ValueError("integration requires its current review round")
    return links[-1]


def _review_view(
    store: IntegrationStore,
    link: IntegrationReviewLink,
    source: IntegrationReviewInput | None,
    *,
    target_current: bool,
    accepted: bool,
    history: bool = False,
) -> dict[str, Any]:
    view = runner.view_round(store, link.round_id, history=history)
    exact_source = source is not None and link.snapshot_id == source.snapshot_id
    verified = False
    errors = []
    gate = source.to_dict().get("acceptance_evidence") if source is not None else None
    if exact_source:
        assert source is not None
        try:
            verified_view = inspect_integration_review(
                store, link.round_id, source, require_ready=False
            )
            gate = verified_view.get("acceptance_evidence", gate)
            verified = True
        except _EVIDENCE_ERRORS as error:
            errors.append(str(error))
    source_current = exact_source and target_current
    return view | {
        "test_attempt": link.test_attempt,
        "source_current": source_current,
        "verification": "verified" if verified else "unverified",
        "source_errors": errors,
        **(
            {"behavior_evidence": source.to_dict()["behavior_evidence"]}
            if source is not None and source.behavior_evidence is not None
            else {}
        ),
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
    source: IntegrationReviewInput,
    seats: tuple[str, ...] | None = None,
    confirmation_id: str | None = None,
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
    target_current = (
        read_ref(Path(record.repository), record.target_ref) == record.target_baseline
    )
    view = _review_view(
        store, link, source, target_current=target_current, accepted=False
    )
    result = {
        "operation": operation,
        "integration_id": record.integration_id,
        "test_attempt": link.test_attempt,
        "review": view,
    }
    if confirmation_id is not None:
        result["confirmation"] = runner.view_round(store, confirmation_id)
    return result, 130 if interrupted else 0 if view["current_eligible"] else 1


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
    if getattr(
        args, "require_acceptance_evidence", False
    ) and not store.acceptance_plan(record.integration_id):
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
    if packet_path is not None:
        runner.ensure_external(packet_path, source)
        packet = read_behavior_evidence(packet_path, source.source.candidate or "")
        if supersede is not None:
            prior = _current_review(store, record, supersede)
            verified = inspect_integration_review(
                store, supersede, source, require_ready=False
            )
            amendment = packet.get("amendment", {})
            if (
                source.behavior_evidence is None
                or source.to_dict()["behavior_evidence"] == packet
                or not verified["assessment"]
                or not isinstance(amendment, dict)
                or amendment.get("prior_round") != prior.round_id
                or amendment.get("prior_snapshot") != source.snapshot_id
                or not isinstance(amendment.get("reason"), str)
                or not amendment["reason"].strip()
                or not isinstance(amendment.get("sources"), list)
                or not amendment["sources"]
                or not all(
                    _cited_contract(citation) for citation in amendment["sources"]
                )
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
                and source.to_dict()["behavior_evidence"] != packet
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

        def original(s: IntegrationReviewInput) -> str:
            return replace(
                s, version=1, acceptance_evidence=None, behavior_evidence=None
            ).snapshot_id

        if original(saved) != original(source):
            raise ValueError(
                "supplement requires the same integration, members, candidate and registered test evidence"
            )
        verified = inspect_integration_review(
            store, supplement_of, saved, require_ready=False
        )
        old = saved.to_dict()
        new = source.to_dict()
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
        for index, values in enumerate(args.seat, 1)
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
        seats=seats,
        timeout=args.timeout,
        grace=args.grace,
        executables=executables,
        auto_rework=not args.no_auto_rework,
    )
    return maybe_rework_integration(store, lease, record, database, link, result, code)


def run_integration_review_cycle(
    store: IntegrationStore,
    record: IntegrationRecord,
    attempt: IntegrationTestAttempt,
    source: IntegrationReviewInput,
    directory: Path,
    *,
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
            store, record, link, directory, "review", source
        )
    return link, result, code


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
    attempt = _current_test(store, record, link.test_attempt)
    source = _review_input(record, attempt, lease, database, store=store)
    directory = _review_directory(link)
    with runner.execution_lock(directory):
        if runner.snapshot_for(store, link.snapshot_id) != source:
            raise ValueError("review retry differs from the original frozen snapshot")
        confirmation_id = None
        if args.review != link.round_id:
            check_integration_confirmation_link(
                store, link.round_id, source, args.review
            )
            confirmation_id = args.review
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
            source,
            seats,
            confirmation_id,
        )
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
    directory = _review_directory(link)
    with runner.execution_lock(directory):
        inspect_integration_review(store, link.round_id, source, require_ready=False)
        child = runner.new_confirmation(store, link.round_id)
        result, code = _dispatch_review(
            store,
            record,
            link,
            directory,
            "confirm",
            source,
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
    from .integration_autorework import check_confirmation_decisions

    check_confirmation_decisions(store, record)
    link = _current_review(store, record, args.review)
    attempt = _current_test(store, record, link.test_attempt)
    candidate = inspect_integration_candidate(record)
    directory = _review_directory(link)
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
    superseded = (
        rework["child_id"]
        if rework
        and rework["child_id"]
        and rework["child_id"] not in store.integration_ancestry(identifier)
        else None
    )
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
                            record, attempt.number, attempt.evidence_hash, commands
                        ),
                    )
        except _EVIDENCE_ERRORS as error:
            errors.append(str(error))
    reviews = [
        _review_view(
            store,
            link,
            source if link == links[-1] else None,
            target_current=target_current and superseded is None,
            accepted=acceptance is not None,
            history=history,
        )
        for link in links
    ]
    current_review = reviews[-1] if reviews and source is not None else None
    value = {
        "acceptance_criteria": coverage.criteria(record.members),
        **(
            {"acceptance_evidence": current_review["acceptance_evidence"]}
            if current_review and "acceptance_evidence" in current_review
            else {}
        ),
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
        "superseded_by": superseded,
    }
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
