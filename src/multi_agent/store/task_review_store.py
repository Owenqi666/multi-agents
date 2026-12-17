"""Bind an executed review to current task and test facts in one transaction."""

from collections.abc import Mapping
from typing import Any, NamedTuple, cast

from multi_agent.core.confirmation import submitted_confirmations_agree
from multi_agent.core.dispatch import resolve_dispatch
from multi_agent.core.events import JSONValue, freeze_json, thaw_json
from multi_agent.core.reports import require_executed_seats
from multi_agent.core.review_input import ExecutedCommand, ExecutedReviewInput
from multi_agent.core.state import Disposition, RoundState, RoundStatus, round_status
from multi_agent.core.task_events import (
    TaskEnvelope,
    TaskExecutionPrepared,
    TaskReworkStarted,
)
from multi_agent.core.task_execution import (
    reserve_task_execution,
    task_execution_hash,
    task_execution_value,
)
from multi_agent.core.task_rework import TaskReworkSource
from multi_agent.core.task_state import TaskInput, TaskState
from multi_agent.core.task_test_events import (
    TaskTestCommandExited,
    TaskTestCommandReported,
)
from multi_agent.core.task_test_execution import prepared_for_test
from multi_agent.core.task_test_state import TaskTestAttempt, TaskTestCommandState

from .codec import decode_result, encode_result
from .database import _canonical
from .task_codec import decode_task_input
from .task_test_store import TaskTestHistory, TaskTestStore


def _same(left: object, right: object) -> bool:
    return task_execution_hash(left) == task_execution_hash(right)


def _review_reports(
    state: RoundState, snapshot: JSONValue
) -> dict[str, dict[str, Any]]:
    from multi_agent.adapters.report_validation import validate_report

    if not isinstance(snapshot, Mapping):
        raise TypeError("expected a frozen review")
    return {
        seat.config.key: validate_report(
            seat.attempts[-1].result, acceptance="acceptance_evidence" in snapshot
        )
        for seat in state.seats
    }


def _command_binding(
    value: ExecutedReviewInput,
    selected: TaskTestAttempt,
    history: TaskTestHistory,
    sequence: int,
    command: TaskTestCommandState,
    frozen: ExecutedCommand,
) -> None:
    suite = value.executed_suite
    prepared = suite.prepared
    source = prepared.checkout.input
    manifest = cast(Mapping[str, Any], frozen.manifest)
    result = cast(Mapping[str, Any], manifest["actual_result"])
    reconciliation = command.reconciliation
    if (
        command.sequence != sequence
        or command.exit_code is None
        or command.problems
        or reconciliation is None
        or reconciliation.sequence != sequence
        or reconciliation.process_stopped is not True
        or reconciliation.evidence_qualified is not True
        or not reconciliation.receipt_path
        or not reconciliation.receipt_sha256
    ):
        raise ValueError("review requires every declared command's complete evidence")
    expected = {
        "task_run_id": source.task_run_id,
        "implementation_attempt": source.implementation_attempt,
        "test_attempt": suite.test_attempt,
        "sequence": sequence,
        "input_hash": source.input_hash,
        "prepared_hash": task_execution_hash(prepared),
        "path": reconciliation.receipt_path,
        "sha256": reconciliation.receipt_sha256,
        "process_stopped": True,
        "qualified": True,
        "validation_error": None,
        "stop_scope": prepared.policy.required_stop_scope,
        "output_scope": prepared.policy.output_scope,
    }
    if not _same({name: manifest[name] for name in expected}, expected):
        raise ValueError("review command manifest differs from current reconciliation")
    prefix_length = manifest["history_length"]
    if not 0 <= prefix_length <= len(history) or manifest[
        "history_hash"
    ] != task_execution_hash(history[:prefix_length]):
        raise ValueError("review command manifest has another original history")
    reported = tuple(
        event
        for event in selected.events
        if isinstance(event, TaskTestCommandReported) and event.sequence == sequence
    )
    exited = tuple(
        event
        for event in selected.events
        if isinstance(event, TaskTestCommandExited) and event.sequence == sequence
    )
    if (
        len(reported) != 1
        or len(exited) != 1
        or not _same(
            (
                result["sequence"],
                result["reported_exit_code"],
                result["response"],
                result["exit_code"],
            ),
            (
                sequence,
                reported[0].reported_exit_code,
                reported[0].response,
                exited[0].exit_code,
            ),
        )
        or not _same(command.exit_code, exited[0].exit_code)
    ):
        raise ValueError("review manifest differs from actual command reports or exit")


class TaskReviewExecutionError(ValueError):
    """A successful report cannot be reused or retried without its execution."""


class TaskConfirmationBlock(NamedTuple):
    review_round_id: str
    execution_incomplete: bool = False


class TaskReviewStore(TaskTestStore):
    """Reuse immutable round tables; source inspection remains a CLI boundary."""

    def task_review_attempts_current(self, value: ExecutedReviewInput) -> bool:
        """Filter job actions on one read snapshot. The CLI still inspects the source.

        An earlier round on the same test may still have a retryable seat.
        """
        suite = value.executed_suite
        source = suite.prepared.checkout.input
        with self._connection:
            self._connection.execute("BEGIN")
            try:
                task = self._read_task(source.task_run_id)
                stage = self._required_stage(
                    source.task_run_id, source.implementation_attempt
                )
            except KeyError:
                return False
            attempt = task.current_attempt
            test = self._read_test(stage).current_attempt
            return (
                attempt is not None
                and attempt.number == source.implementation_attempt
                and task.candidate_ready
                and _same(task.current_candidate, source.candidate)
                and test is not None
                and test.number == suite.test_attempt
                and _same(test.input, source)
            )

    def task_review_candidates(self, task_run_id: str) -> tuple[str, ...]:
        """Skip unrelated seats and snapshots before reopening the selected rounds.

        Use the same snapshot as load_round. Leave missing bindings on the
        normal read path so an invalid review cannot silently disappear.
        """
        rows = self._connection.execute(
            """SELECT i.round_id
               FROM round_inputs i
               LEFT JOIN rounds r USING(round_id)
               LEFT JOIN snapshots s ON s.snapshot_id = r.snapshot_id
               WHERE s.snapshot_id IS NULL OR (
                   json_extract(s.payload, '$.kind') = 'executed_task_review'
                   AND coalesce(
                       json_extract(s.payload, '$.executed_suite.prepared.checkout.input.task_run_id'),
                       :task
                   ) = :task
               )
               ORDER BY i.rowid""",
            {"task": task_run_id},
        )
        return tuple(row["round_id"] for row in rows)

    def planning_run_for_task(self, task_run_id: str) -> str:
        planning_run_id = self.find_planning_run_for_task(task_run_id)
        if planning_run_id is None:
            raise KeyError(task_run_id)
        return planning_run_id

    def find_planning_run_for_task(self, task_run_id: str) -> str | None:
        """Return a verified binding when this task has recorded planning provenance."""
        with self._connection:
            self._connection.execute("BEGIN")
            row = self._connection.execute(
                "SELECT planning_run_id FROM task_planning_provenance WHERE task_run_id = ?",
                (task_run_id,),
            ).fetchone()
            if row is None:
                return None
            planning_run_id = str(row["planning_run_id"])
            if self._read_planning(planning_run_id).bound_task_run_id != task_run_id:
                raise ValueError("task and planning binding differ")
            return planning_run_id

    def require_task_review_executions(
        self, review_round_id: str, *, allow_incomplete: bool = False
    ) -> None:
        """Check the parent and its confirmation on a single read snapshot."""
        with self._connection:
            self._connection.execute("BEGIN")
            self._require_task_review_executions(
                review_round_id, allow_incomplete=allow_incomplete
            )

    def _require_task_review_executions(
        self, review_round_id: str, *, allow_incomplete: bool = False
    ) -> None:
        child = self.confirmation_for(review_round_id)
        for kind, identifier in (("review", review_round_id), ("confirmation", child)):
            if identifier is None:
                continue
            try:
                require_executed_seats(
                    self._read_round(identifier),
                    self._read_history(identifier),
                    self.load_execution(identifier),
                    kind=kind,
                    # A confirmation must always retain a complete parent.
                    successful_only=allow_incomplete
                    and identifier == (child or review_round_id),
                )
            except ValueError as error:
                raise TaskReviewExecutionError(
                    f"Task {kind} {identifier} lacks qualified execution evidence. "
                    "Check for outstanding disputes before starting a fresh task-review run on the current test attempt."
                ) from error

    def unresolved_task_confirmation(
        self,
        task_run_id: str,
        implementation_attempt: int,
        candidate: str,
        *,
        review_round_id: str | None = None,
    ) -> str | None:
        """Return the original blocking review ID for rework and existing callers."""
        block = self.task_confirmation_block(
            task_run_id,
            implementation_attempt,
            candidate,
            review_round_id=review_round_id,
        )
        return block.review_round_id if block else None

    def task_confirmation_block(
        self,
        task_run_id: str,
        implementation_attempt: int,
        candidate: str,
        *,
        review_round_id: str | None,
        include_pending: bool = True,
    ) -> TaskConfirmationBlock | None:
        """Find the original review even after a retest or a later clean opinion.

        A cross-confirmation concerns the delivered code. Each review still
        owns its own reports, test evidence and eligibility checks. Read on
        the caller's connection so the rework reservation can recheck in place.
        """
        # An opinion predating an unfinished confirmation cannot answer it.
        # Order by the immutable requests, never the arrival of a seat result.
        # A new independent review can replace a failed attempt with no
        # objection. Submitted disputes survive both new reviews and retests.
        rows = self._connection.execute(
            """SELECT r.round_id, c.round_id,
                      c.rowid > coalesce(selected.rowid, 0)
                      AND t.current_test_attempt = json_extract(s.payload, '$.executed_suite.test_attempt')
               FROM round_inputs c JOIN round_inputs r ON r.round_id = c.parent_round_id
               JOIN snapshots s ON s.snapshot_id = r.snapshot_id
               LEFT JOIN round_inputs selected ON selected.round_id = ?
               LEFT JOIN task_test_stages t ON t.task_run_id = ? AND t.implementation_attempt = ?
               WHERE json_extract(s.payload, '$.kind') = 'executed_task_review'
                 AND json_extract(s.payload, '$.executed_suite.prepared.checkout.input.task_run_id') = ?
                 AND json_extract(s.payload, '$.executed_suite.prepared.checkout.input.implementation_attempt') = ?
                 AND json_extract(s.payload, '$.source.candidate') = ?
               ORDER BY c.rowid""",
            (
                review_round_id,
                task_run_id,
                implementation_attempt,
                task_run_id,
                implementation_attempt,
                candidate,
            ),
        )
        pending = None
        for parent_id, child_id, requested_later in rows:
            review = self._read_round(parent_id)
            child = self._read_round(child_id)
            if round_status(review) != RoundStatus.READY_FOR_ASSESSMENT:
                return TaskConfirmationBlock(str(parent_id))
            if not submitted_confirmations_agree(
                review,
                child,
                _review_reports(review, self.load_snapshot(review.snapshot_id)),
            ):
                return TaskConfirmationBlock(str(parent_id))
            if not requested_later or not include_pending:
                continue
            # Seat results can precede their receipts. Only the successful
            # seats need evidence while a retry of the others is possible.
            try:
                self._require_task_review_executions(parent_id, allow_incomplete=True)
            except TaskReviewExecutionError:
                pending = TaskConfirmationBlock(
                    str(parent_id), execution_incomplete=True
                )
            else:
                if round_status(child) != RoundStatus.READY_FOR_ASSESSMENT:
                    pending = TaskConfirmationBlock(str(parent_id))
        return pending

    def _read_rework_round(self, round_id: str) -> dict[str, Any]:
        state = self._read_round(round_id)
        row = self._connection.execute(
            "SELECT snapshot_id, parent_round_id, metadata FROM round_inputs WHERE round_id = ?",
            (round_id,),
        ).fetchone()
        if row is None:
            raise KeyError(round_id)
        return {
            "round_id": round_id,
            "state": task_execution_value(state),
            "input_snapshot_id": row["snapshot_id"],
            "parent_round_id": row["parent_round_id"],
            "metadata": thaw_json(decode_result(row["metadata"])),
            "execution": thaw_json(self.load_execution(round_id)),
            "history": task_execution_value(self._read_history(round_id)),
        }

    def _read_task_rework_checkpoint(self, review_round_id: str) -> dict[str, Any]:
        review = self._read_rework_round(review_round_id)
        confirmation_id = self.confirmation_for(review_round_id)
        return {
            "version": 1,
            "review": review,
            "confirmation": self._read_rework_round(confirmation_id)
            if confirmation_id is not None
            else None,
        }

    def load_task_rework_checkpoint(self, review_round_id: str) -> JSONValue:
        """Capture every review and confirmation fact on one database snapshot."""
        with self._connection:
            self._connection.execute("BEGIN")
            return freeze_json(self._read_task_rework_checkpoint(review_round_id))

    def _rework_review_binding(
        self, source: TaskReworkSource, original: TaskInput
    ) -> dict[str, Any]:
        checkpoint = self._read_task_rework_checkpoint(source.review_round_id)
        if task_execution_hash(checkpoint) != source.review_checkpoint_hash:
            raise ValueError("review or confirmation changed before task rework")
        self._require_task_review_executions(source.review_round_id)
        if self.unresolved_task_confirmation(
            source.task_run_id,
            source.implementation_attempt,
            source.candidate_commit,
            review_round_id=source.review_round_id,
        ):
            raise ValueError(
                "task confirmation still requires resolution before rework"
            )
        review, confirmation = checkpoint["review"], checkpoint["confirmation"]
        if (
            review["state"]["snapshot_id"] != source.review_snapshot_id
            or review["input_snapshot_id"] != source.review_snapshot_id
            or review["parent_round_id"] is not None
            or review["metadata"]["kind"] != "review"
            or confirmation is not None
            and (
                confirmation["parent_round_id"] != source.review_round_id
                or confirmation["state"]["snapshot_id"] != source.review_snapshot_id
                or confirmation["input_snapshot_id"] != source.review_snapshot_id
                or confirmation["metadata"]["kind"] != "confirmation"
            )
        ):
            raise ValueError("task rework review associations differ")
        payload = cast(
            dict[str, Any], thaw_json(self.load_snapshot(source.review_snapshot_id))
        )
        if (
            task_execution_hash(payload) != source.review_snapshot_id
            or payload["version"] != 2
            or payload["kind"] != "executed_task_review"
        ):
            raise ValueError("task rework requires its immutable executed review input")
        suite = cast(dict[str, Any], payload["executed_suite"])
        declared = suite["prepared"]["checkout"]["input"]
        if (
            not _same(suite["task_input"], original)
            or not _same(
                payload.get("user_declarations"),
                self._read_review_declarations(((source.task_run_id, None, original),)),
            )
            or declared["task_run_id"] != source.task_run_id
            or declared["implementation_attempt"] != source.implementation_attempt
            or declared["task_input_hash"] != source.task_input_hash
            or declared["candidate"]["delivery"]["candidate"] != source.candidate_commit
            or task_execution_hash(declared["candidate"]) != source.candidate_hash
            or suite["test_attempt"] != source.test_attempt
            or payload["source"]["candidate"] != source.candidate_commit
            or payload["source"]["baseline"] != original.card.baseline_commit
            or payload["source"]["repository"] != original.frozen_rules.repository
        ):
            raise ValueError("task rework review belongs to another task or candidate")
        return suite

    def _rework_test_binding(
        self,
        source: TaskReworkSource,
        suite: dict[str, Any],
        implementation: TaskState,
    ) -> None:
        state = self._read_test(
            self._required_stage(source.task_run_id, source.implementation_attempt)
        )
        history = self._read_test_history(
            source.task_run_id, source.implementation_attempt
        )
        self._reservation_cas(
            state,
            history,
            source.test_attempt,
            source.test_history_length,
            source.test_history_hash,
        )
        selected = state.current_attempt
        if (
            selected is None
            or not _same(selected.input, suite["prepared"]["checkout"]["input"])
            or not _same(prepared_for_test(selected), suite["prepared"])
            or not selected.finished
            or selected.cancel_requested
            or selected.problems
        ):
            raise ValueError(
                "task rework test source differs from its reviewed attempt"
            )
        prefix_length = suite["test_history_length"]
        if (
            not 0 <= prefix_length <= len(history)
            or task_execution_hash(history[:prefix_length])
            != suite["test_history_hash"]
            or any(
                disposition != Disposition.HISTORY_ONLY
                for _, disposition in history[prefix_length:]
            )
        ):
            raise ValueError(
                "task rework test history differs from its reviewed prefix"
            )
        self._reservation_source(
            source.task_run_id,
            source.implementation_attempt,
            selected.input,
            implementation,
        )

    def reserve_task_rework_execution(
        self, run_id: str, started: TaskEnvelope, prepared: TaskEnvelope
    ) -> None:
        """Consume the sole rework and reserve its owned pair atomically."""
        if not isinstance(started.event, TaskReworkStarted) or not isinstance(
            prepared.event, TaskExecutionPrepared
        ):
            raise TypeError("rework reservation requires ReworkStarted and Prepared")
        source = started.event.source
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            implementation = self._read_task(run_id)
            original = decode_task_input(self._task_row(run_id)["input_payload"])
            history = self._read_task_history(run_id)
            current = implementation.current_attempt
            candidate = implementation.current_candidate
            if (
                source.task_run_id != run_id
                or current is None
                or current.number != source.implementation_attempt
                or not implementation.candidate_ready
                or candidate is None
                or source.candidate_commit != candidate.delivery.candidate
                or source.candidate_hash != task_execution_hash(candidate)
                or source.task_input_hash != task_execution_hash(original)
                or source.task_history_length != len(history)
                or source.task_history_hash != task_execution_hash(history)
            ):
                raise ValueError("task source changed before rework reservation")
            suite = self._rework_review_binding(source, original)
            self._rework_test_binding(source, suite, implementation)
            if prepared.event.workspace.repository != original.frozen_rules.repository:
                raise ValueError(
                    "rework workspace repository differs from frozen rules"
                )
            policy = prepared.event.dispatch_policy
            decision = resolve_dispatch(
                original.card,
                original.frozen_rules,
                task_type=policy.task_type,
                requested=policy.requested,
                fallbacks=policy.fallbacks,
                unavailable=frozenset(current.request.decision.unavailable_models),
            )
            if not _same(decision, started.event.decision):
                raise ValueError("rework dispatch differs from its frozen task inputs")
            reserved = reserve_task_execution(implementation, started, prepared)
            self._write_task(run_id, reserved)
            self._append_task_history(run_id, started, Disposition.APPLIED)
            self._append_task_history(run_id, prepared, Disposition.APPLIED)

    def create_task_review(
        self,
        round_id: str,
        state: RoundState,
        value: ExecutedReviewInput,
        metadata: JSONValue,
    ) -> None:
        suite = value.executed_suite
        source = suite.prepared.checkout.input
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            implementation = self._implementation(
                source.task_run_id, source.implementation_attempt
            )
            self._reservation_source(
                source.task_run_id,
                source.implementation_attempt,
                source,
                implementation,
            )
            original = decode_task_input(
                self._task_row(source.task_run_id)["input_payload"]
            )
            if value.user_declarations != self._read_review_declarations(
                ((source.task_run_id, None, original),)
            ):
                raise ValueError("review declarations differ from the bound task")
            if not _same(suite.task_input, original):
                raise ValueError("review task input differs from its immutable source")
            expected_source = (
                original.frozen_rules.repository,
                original.card.baseline_commit,
                source.candidate.delivery.candidate,
                original.requirements,
                original.card.acceptance_criteria,
                (),
                (),
            )
            if not _same(
                (
                    value.source.repository,
                    value.source.baseline,
                    value.source.candidate,
                    value.source.requirements,
                    value.source.acceptance,
                    value.source.tests,
                    value.source.required_tests,
                ),
                expected_source,
            ):
                raise ValueError("review source differs from the frozen task candidate")
            test_state = self._read_test(
                self._required_stage(source.task_run_id, source.implementation_attempt)
            )
            history = self._read_test_history(
                source.task_run_id, source.implementation_attempt
            )
            self._reservation_cas(
                test_state,
                history,
                suite.test_attempt,
                suite.test_history_length,
                suite.test_history_hash,
            )
            selected = test_state.current_attempt
            if (
                selected is None
                or not _same(selected.input, source)
                or not _same(prepared_for_test(selected), suite.prepared)
                or not selected.finished
                or selected.cancel_requested
                or selected.problems
                or not selected.commands
                or len(selected.commands) != len(source.commands)
                or len(suite.commands) != len(source.commands)
                or not _same(
                    selected.reconciliation, selected.commands[-1].reconciliation
                )
            ):
                raise ValueError("review requires the current complete test attempt")
            for sequence, (command, frozen) in enumerate(
                zip(selected.commands, suite.commands, strict=True), 1
            ):
                _command_binding(value, selected, history, sequence, command, frozen)
            if (
                state.snapshot_id != value.snapshot_id
                or state.prompt_template_version != "executed-review-v2"
                or any(seat.attempts for seat in state.seats)
            ):
                raise ValueError("executed review must start a fresh bound round")
            encoded = _canonical(value.to_dict())
            existing = self._connection.execute(
                "SELECT payload FROM snapshots WHERE snapshot_id = ?",
                (state.snapshot_id,),
            ).fetchone()
            if existing is None:
                self._connection.execute(
                    "INSERT INTO snapshots VALUES (?, ?)", (state.snapshot_id, encoded)
                )
            elif existing["payload"] != encoded:
                raise ValueError("snapshot identity already has different content")
            self._insert_round(round_id, state)
            self._connection.execute(
                "INSERT INTO round_inputs VALUES (?, ?, ?, ?)",
                (round_id, state.snapshot_id, encode_result(metadata), None),
            )
