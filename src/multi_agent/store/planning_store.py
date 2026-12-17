"""Transactional planning histories and one-time task provenance bindings."""

import json
import sqlite3
from typing import Any, cast

from multi_agent.core import Disposition, transitions
from multi_agent.core.planning import (
    PlanningInput,
    PlanningPhase,
    PlanningState,
    ProjectedDraft,
    VerifiedPlanningProvenance,
    planning_hash,
    planning_json,
)
from multi_agent.core.planning_events import (
    PlanningAttemptStarted,
    PlanningEnvelope,
    PlanningExecutionPrepared,
    PlanningTaskBound,
)
from multi_agent.core.project_roles import validate_projected_roles
from multi_agent.core.review_input import ReviewDeclarations
from multi_agent.core.snapshot import FrozenSnapshot
from multi_agent.core.task_state import TaskInput
from multi_agent.core.tasks import TaskCard

from .planning_codec import (
    decode_planning_attempt,
    decode_planning_envelope,
    decode_planning_input,
    decode_planning_provenance,
    decode_planning_review,
    decode_projected_draft,
    encode_planning_attempt,
    encode_planning_envelope,
    encode_planning_input,
    encode_planning_provenance,
    encode_planning_review,
)
from .review_annotations import FindingAnchor, append_activity
from .task_store import TaskStore


class PlanningStore(TaskStore):
    """One caller-owned connection; all state updates share their history transaction."""

    def direct_stage_preference(self, planning_run_id: str) -> tuple[bool, str | None]:
        """Read the saved direct-stage preference without migrating archived stores."""
        version = self._connection.execute("PRAGMA user_version").fetchone()[0]
        if version < 10:
            return False, None
        column = "implementation_template" if version >= 15 else "NULL"
        row = self._connection.execute(
            f"SELECT {column} FROM project_stage_runs WHERE mode = 'direct' AND planning_run_id = ?",
            (planning_run_id,),
        ).fetchone()
        if row is None:
            return False, None
        return True, row[0]

    def is_linked_correction(self, run_id: str) -> bool:
        if self._connection.execute("PRAGMA user_version").fetchone()[0] < 14:
            return False
        row = self._connection.execute(
            """SELECT 1 FROM review_finding_activity
               WHERE kind = 'linked_plan' AND planning_run_id = ? LIMIT 1""",
            (run_id,),
        ).fetchone()
        return row is not None

    def linked_correction(self, anchor: FindingAnchor, input_hash: str) -> str | None:
        """Look up the first recorded plan for this finding and frozen planning input."""
        if self._connection.execute("PRAGMA user_version").fetchone()[0] < 14:
            return None
        row = self._connection.execute(
            """SELECT a.planning_run_id
               FROM review_finding_activity AS a JOIN planning_runs AS p
                 ON p.run_id = a.planning_run_id
               WHERE a.kind = 'linked_plan' AND a.round_id = ? AND a.snapshot_id = ?
                 AND a.seat = ? AND a.attempt = ? AND a.finding_id = ? AND p.input_hash = ?
               ORDER BY a.id LIMIT 1""",
            (
                anchor.round_id,
                anchor.snapshot_id,
                anchor.seat,
                anchor.attempt,
                anchor.finding_id,
                input_hash,
            ),
        ).fetchone()
        if row is None:
            return None
        self._check_finding(anchor)
        return str(row["planning_run_id"])

    def create_planning(
        self,
        run_id: str,
        planning_input: PlanningInput,
        created_at: str,
        *,
        review_anchor: FindingAnchor | None = None,
    ) -> str | None:
        """Create the requested plan, returning the prior ID if the same correction already exists."""
        if planning_input.scratch_workspace_id is not None:
            raise ValueError("scratch planning requires a host-reserved project stage")
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            if review_anchor is not None:
                prior = self.linked_correction(review_anchor, planning_input.input_hash)
                if prior is not None:
                    return prior
                self._check_finding(review_anchor)
                snapshot = self.load_snapshot(review_anchor.snapshot_id)
                if not isinstance(snapshot, dict):
                    raise ValueError("invalid review snapshot")
                source = snapshot.get("source", snapshot)
                if not isinstance(source, dict):
                    raise ValueError("invalid review source")
                rules = planning_input.frozen_rules
                if (
                    source.get("repository") or source.get("bound_repository")
                ) != rules.repository:
                    raise ValueError(
                        "correction plan must belong to the reviewed repository"
                    )
                if (
                    source.get("candidate") is not None
                    and source["candidate"] != rules.baseline_commit
                ):
                    raise ValueError(
                        "correction plan baseline must be the reviewed candidate"
                    )
            self._insert_planning(run_id, planning_input, created_at)
            if review_anchor is not None:
                append_activity(
                    self._connection,
                    review_anchor,
                    "linked_plan",
                    {},
                    planning_run_id=run_id,
                    created_at=created_at,
                )
        return None

    def _insert_planning(
        self, run_id: str, planning_input: PlanningInput, created_at: str
    ) -> None:
        self._connection.execute(
            """INSERT INTO planning_runs (
                   run_id, input_hash, input_payload, created_at, phase
               ) VALUES (?, ?, ?, ?, ?)""",
            (
                run_id,
                planning_input.input_hash,
                encode_planning_input(planning_input),
                created_at,
                PlanningPhase.PENDING,
            ),
        )

    def apply_planning(self, run_id: str, envelope: PlanningEnvelope) -> Disposition:
        if isinstance(envelope.event, PlanningTaskBound):
            raise TypeError("task binding requires create_planned_task")
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            state = self._read_planning(run_id)
            updated, disposition = transitions.apply_planning(state, envelope)
            if updated != state:
                self._write_planning(run_id, updated)
            self._append_planning_history(run_id, envelope, disposition)
        return disposition

    def reserve_planning_attempt(
        self,
        run_id: str,
        started: PlanningEnvelope,
        prepared: PlanningEnvelope,
        *,
        expected_history_length: int | None = None,
        expected_history_hash: str | None = None,
    ) -> None:
        """Persist a current launch and its frozen inputs in one reservation."""
        if not isinstance(started.event, PlanningAttemptStarted) or not isinstance(
            prepared.event, PlanningExecutionPrepared
        ):
            raise TypeError("reservation requires Started and Prepared envelopes")
        if (started.stage, started.attempt) != (prepared.stage, prepared.attempt):
            raise ValueError("reservation envelopes must identify the same attempt")
        if (expected_history_length is None) != (expected_history_hash is None):
            raise ValueError("reservation requires both history prefix values")
        if (
            started.event.prompt_template_version
            in (
                "planning-draft-v2",
                "planning-review-v2",
                "planning-draft-v3",
                "planning-review-v3",
                "planning-draft-v7",
                "planning-draft-scratch-v1",
            )
            and expected_history_length is None
        ):
            raise ValueError("feedback-aware reservation requires a history prefix")
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            state = self._read_planning(run_id)
            if state.projection is not None:
                self.require_latest_projection(run_id, state)
            if expected_history_length is not None:
                history = self._read_planning_history(run_id)
                if (
                    len(history) != expected_history_length
                    or planning_hash(history) != expected_history_hash
                ):
                    raise ValueError("planning history changed before reservation")
            source_id = prepared.event.source_snapshot_id
            snapshot = FrozenSnapshot.from_dict(
                cast(dict[str, Any], self.load_snapshot(source_id))
            )
            rules = state.planning_input.frozen_rules
            if (
                snapshot.snapshot_id != source_id
                or snapshot.repository != rules.repository
                or snapshot.baseline != rules.baseline_commit
                or snapshot.candidate != rules.baseline_commit
                or snapshot.requirements != state.planning_input.requirements
                or snapshot.tests
                or snapshot.required_tests
                or snapshot.diff
            ):
                raise ValueError(
                    "planning source snapshot does not match frozen inputs"
                )
            updated, start_disposition = transitions.apply_planning(state, started)
            if start_disposition != Disposition.APPLIED:
                raise ValueError("reservation must start a current planning attempt")
            reserved, prepare_disposition = transitions.apply_planning(
                updated, prepared
            )
            current = reserved.current(started.stage)
            if (
                prepare_disposition != Disposition.APPLIED
                or reserved.stage != started.stage
                or current is None
                or current.number != started.attempt
            ):
                raise ValueError(
                    "reservation must prepare the current planning attempt"
                )
            self._write_planning(run_id, reserved)
            self._append_planning_history(run_id, started, start_disposition)
            self._append_planning_history(run_id, prepared, prepare_disposition)

    def load_planning(self, run_id: str) -> PlanningState:
        with self._connection:
            self._connection.execute("BEGIN")
            return self._read_planning(run_id)

    def load_planning_input(self, run_id: str) -> PlanningInput:
        with self._connection:
            self._connection.execute("BEGIN")
            return decode_planning_input(self._planning_row(run_id)["input_payload"])

    def load_planning_history(
        self, run_id: str
    ) -> tuple[tuple[PlanningEnvelope, Disposition], ...]:
        with self._connection:
            self._connection.execute("BEGIN")
            self._planning_row(run_id)
            return self._read_planning_history(run_id)

    def _read_planning_history(
        self, run_id: str
    ) -> tuple[tuple[PlanningEnvelope, Disposition], ...]:
        rows = self._connection.execute(
            "SELECT envelope, disposition FROM planning_history WHERE run_id = ? ORDER BY sequence",
            (run_id,),
        ).fetchall()
        return tuple(
            (
                decode_planning_envelope(row["envelope"]),
                Disposition(row["disposition"]),
            )
            for row in rows
        )

    def list_recoverable_planning(self) -> tuple[str, ...]:
        """List unbound runs, including failed/cancelled work; never grant a retry."""
        with self._connection:
            self._connection.execute("BEGIN")
            rows = self._connection.execute(
                "SELECT run_id FROM planning_runs WHERE phase != ? ORDER BY rowid",
                (PlanningPhase.BOUND,),
            ).fetchall()
            return tuple(row["run_id"] for row in rows)

    def create_planned_task(
        self,
        task_run_id: str,
        planning_run_id: str,
        created_at: str,
        *,
        expected_plan_hash: str | None = None,
    ) -> None:
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            state = self._read_planning(planning_run_id)
            if state.planning_input.scratch_workspace_id is not None:
                raise ValueError(
                    "scratch leaves cannot be bound to Git implementation tasks"
                )
            if state.projection is not None:
                self.require_latest_projection(planning_run_id, state)
            provenance = state.provenance()
            if (
                expected_plan_hash is not None
                and provenance.plan_hash != expected_plan_hash
            ):
                raise ValueError("planning provenance changed before task binding")
            envelope = PlanningEnvelope(
                "review",
                provenance.review.number,
                PlanningTaskBound(task_run_id),
                created_at,
            )
            updated, disposition = transitions.apply_planning(state, envelope)
            if (
                disposition != Disposition.APPLIED
                or updated.bound_task_run_id != task_run_id
            ):
                raise ValueError(
                    "planning evidence is not available for a new task binding"
                )
            self._insert_task(
                task_run_id,
                TaskInput(
                    provenance.card,
                    provenance.planning_input.frozen_rules,
                    provenance.planning_input.requirements,
                    created_at,
                ),
            )
            self._connection.execute(
                """INSERT INTO task_planning_provenance (
                       task_run_id, planning_run_id, plan_hash, payload
                   ) VALUES (?, ?, ?, ?)""",
                (
                    task_run_id,
                    planning_run_id,
                    provenance.plan_hash,
                    encode_planning_provenance(provenance),
                ),
            )
            self._write_planning(planning_run_id, updated)
            self._append_planning_history(planning_run_id, envelope, disposition)

    def load_task_provenance(self, task_run_id: str) -> VerifiedPlanningProvenance:
        with self._connection:
            self._connection.execute("BEGIN")
            row = self._connection.execute(
                "SELECT payload FROM task_planning_provenance WHERE task_run_id = ?",
                (task_run_id,),
            ).fetchone()
            if row is None:
                raise KeyError(task_run_id)
            return decode_planning_provenance(row["payload"])

    def review_declarations(
        self, tasks: tuple[tuple[str, str | None, TaskInput], ...]
    ) -> tuple[ReviewDeclarations, ...] | None:
        """Derive the declarations without modifying a task or a prior snapshot."""
        with self._connection:
            self._connection.execute("BEGIN")
            return self._read_review_declarations(tasks)

    def _read_review_declarations(
        self, tasks: tuple[tuple[str, str | None, TaskInput], ...]
    ) -> tuple[ReviewDeclarations, ...] | None:
        result = []
        for task_run_id, expected_plan, task in tasks:
            row = self._connection.execute(
                """SELECT p.planning_run_id, p.plan_hash, p.payload, r.input_hash
                   FROM task_runs t
                   LEFT JOIN task_planning_provenance p ON p.task_run_id = t.run_id
                   LEFT JOIN planning_runs r ON r.run_id = p.planning_run_id
                   WHERE t.run_id = ?""",
                (task_run_id,),
            ).fetchone()
            if row is None:
                raise ValueError("review task does not exist")
            plan_id = row["planning_run_id"]
            if plan_id is None:
                # A legacy task created directly has no declaration source.
                # A planned task with missing provenance must never downgrade.
                if (
                    expected_plan is not None
                    or self._connection.execute(
                        "SELECT 1 FROM planning_runs WHERE bound_task_run_id = ?",
                        (task_run_id,),
                    ).fetchone()
                    is not None
                ):
                    raise ValueError(
                        "review requires the task's bound planning provenance"
                    )
                continue
            state = self._read_planning(plan_id)
            saved = decode_planning_provenance(row["payload"])
            original = saved.planning_input
            if (
                (expected_plan is not None and expected_plan != plan_id)
                or state.bound_task_run_id != task_run_id
                or state.phase != PlanningPhase.BOUND
                or not state.evidence_ready
                or state.provenance().plan_hash != row["plan_hash"]
                or saved.plan_hash != row["plan_hash"]
                or original.input_hash != row["input_hash"]
                or saved.card.task_hash != task.card.task_hash
                or planning_json(original.frozen_rules)
                != planning_json(task.frozen_rules)
                or original.requirements != task.requirements
            ):
                raise ValueError(
                    "review declarations differ from the bound task or plan"
                )
            if original.dependencies or original.decisions:
                result.append(
                    ReviewDeclarations(
                        task_run_id=task_run_id,
                        planning_run_id=plan_id,
                        plan_hash=row["plan_hash"],
                        dependencies=original.dependencies,
                        decisions=original.decisions,
                    )
                )
        return tuple(result) or None

    def delegated_stage_baseline(self, stage_run_id: str) -> str:
        row = self._connection.execute(
            "SELECT execution_baseline FROM project_stage_runs WHERE stage_run_id = ? AND mode = 'delegate'",
            (stage_run_id,),
        ).fetchone()
        if row is None:
            raise ValueError("unknown delegated stage")
        return str(row[0])

    def leaf_revision(self, stage_run_id: str, card_id: str) -> dict[str, str] | None:
        if self._connection.execute("PRAGMA user_version").fetchone()[0] < 16:
            return None
        row = self._connection.execute(
            """SELECT rejected_planning_run_id, split_run_id, blocked_reason FROM project_leaf_revisions
               WHERE stage_run_id = ? AND card_id = ?""",
            (stage_run_id, card_id),
        ).fetchone()
        return (
            {key: v for key, v in dict(row).items() if v is not None}
            if row is not None
            else None
        )

    def leaf_revision_origin(
        self, stage_run_id: str, card_id: str, rejected_id: str
    ) -> tuple[str, str, str]:
        """Find the original split and the first replacement, before any refreeze."""
        row = self._connection.execute(
            """SELECT s.planning_run_id, s.execution_baseline, replacement.planning_run_id
               FROM project_stage_runs AS s
               JOIN project_stage_leaves AS old USING(stage_run_id)
               JOIN project_stage_leaves AS replacement
                 ON replacement.stage_run_id = s.stage_run_id
                AND replacement.card_id = old.card_id
                AND replacement.revision = old.revision + 1
               WHERE s.stage_run_id = ? AND s.mode = 'delegate'
                 AND old.card_id = ? AND old.planning_run_id = ?""",
            (stage_run_id, card_id, rejected_id),
        ).fetchone()
        if row is None:
            raise ValueError("revision lacks the registered rejection and replacement")
        return row[0], row[1], row[2]

    def continued_stage_handoff(self, stage_run_id: str) -> PlanningInput:
        row = self._connection.execute(
            """SELECT p.input_payload FROM project_stage_runs s
               JOIN planning_runs p ON p.run_id=s.planning_run_id
               JOIN continued_member_contracts c ON c.stage_run_id=s.stage_run_id
               WHERE s.stage_run_id=?""",
            (stage_run_id,),
        ).fetchone()
        if row is None:
            raise ValueError("no continued stage for this leaf")
        return decode_planning_input(row[0])

    def is_continued_split_revision(self, run_id: str) -> bool:
        if self._connection.execute("PRAGMA user_version").fetchone()[0] < 23:
            return False
        return (
            self._connection.execute(
                """SELECT 1 FROM project_leaf_revisions r JOIN continued_member_contracts c
               USING(stage_run_id) WHERE r.split_run_id = ?""",
                (run_id,),
            ).fetchone()
            is not None
        )

    def continued_member(self, stage_run_id: str) -> dict[str, Any] | None:
        if self._connection.execute("PRAGMA user_version").fetchone()[0] < 23:
            return None
        row = self._connection.execute(
            "SELECT proof FROM continued_member_contracts WHERE stage_run_id = ?",
            (stage_run_id,),
        ).fetchone()
        return json.loads(row[0]) if row else None

    def projection_matches_stage(
        self, planning_run_id: str, card_id: str, projection: ProjectedDraft
    ) -> bool:
        row = self._connection.execute(
            """SELECT s.planning_run_id FROM project_stage_leaves AS l
               JOIN project_stage_runs AS s USING (stage_run_id)
               WHERE l.planning_run_id = ? AND l.stage_run_id = ? AND l.card_id = ?
                 AND s.mode = 'delegate'
                 AND l.revision = (
                     SELECT MAX(prior.revision) FROM project_stage_leaves AS prior
                     WHERE prior.stage_run_id = l.stage_run_id AND prior.card_id = l.card_id
                 )""",
            (planning_run_id, projection.stage_run_id, card_id),
        ).fetchone()
        if row is None:
            return False
        if row["planning_run_id"] == projection.split_run_id:
            return True
        continued = self.continued_member(projection.stage_run_id)
        if continued:
            if continued["card_id"] != card_id:
                return False
            if continued["split_run_id"] == projection.split_run_id:
                return True
        revision = self.leaf_revision(projection.stage_run_id, card_id)
        return (
            revision is not None and revision["split_run_id"] == projection.split_run_id
        )

    def require_latest_projection(
        self, planning_run_id: str, state: PlanningState
    ) -> None:
        card, projection = state.card, state.projection
        assert card is not None and projection is not None
        if not self.projection_matches_stage(planning_run_id, card.id, projection):
            raise ValueError(
                "the projected card is not the current leaf of its parent stage"
            )
        parent = decode_planning_input(
            self._planning_row(projection.split_run_id)["input_payload"]
        )
        if parent.scratch_workspace_id != state.planning_input.scratch_workspace_id or (
            (card.write_scope_root == "stage_scratch")
            != (parent.scratch_workspace_id is not None)
        ):
            raise ValueError(
                "projected scratch capability differs from its frozen split"
            )
        validate_projected_roles(
            parent.draft_request, state.planning_input, projection.executor, card
        )
        self.require_current_projection_dependencies(projection)

    def require_scratch_source(self, run_id: str, state: PlanningState) -> None:
        workspace = state.planning_input.scratch_workspace_id
        if workspace is None:
            return
        owner = self._connection.execute(
            "SELECT planning_run_id FROM project_stage_runs WHERE stage_run_id = ? AND mode = 'delegate'",
            (workspace,),
        ).fetchone()
        if owner is not None:
            if state.split and (
                run_id == owner["planning_run_id"]
                or self._connection.execute(
                    "SELECT 1 FROM project_leaf_revisions WHERE stage_run_id = ? AND split_run_id = ?",
                    (workspace, run_id),
                ).fetchone()
            ):
                return
            if state.projection and state.projection.stage_run_id == workspace:
                self.require_latest_projection(run_id, state)
                return
        raise ValueError(
            "planning run has no delegated claim to this scratch workspace"
        )

    def require_current_projection_dependencies(
        self, projection: ProjectedDraft
    ) -> None:
        checked: set[str] = set()

        def check(source: ProjectedDraft) -> None:
            for artifact in source.scratch_dependencies or ():
                upstream = self._read_planning(artifact.planning_run_id)
                if (
                    upstream.projection is None
                    or upstream.projection.stage_run_id != source.stage_run_id
                    or upstream.planning_input.scratch_workspace_id
                    != source.stage_run_id
                    or upstream.phase != PlanningPhase.READY
                    or upstream.card is None
                    or upstream.card.id != artifact.card_id
                    or not self.projection_matches_stage(
                        artifact.planning_run_id, artifact.card_id, upstream.projection
                    )
                ):
                    raise ValueError(
                        f"scratch prerequisite {artifact.card_id} changed after review"
                    )
            continued = (
                self.continued_member(source.stage_run_id)
                if source.dependencies
                else None
            )
            dependency_stage = (
                continued["source_stage"] if continued else source.stage_run_id
            )
            for expected in source.dependencies:
                upstream = self._read_planning(expected.planning_run_id)
                task = self._read_task(expected.task_run_id)
                candidate = task.current_candidate
                if (
                    upstream.projection is None
                    or upstream.projection.stage_run_id != dependency_stage
                    or not self.projection_matches_stage(
                        expected.planning_run_id, expected.card_id, upstream.projection
                    )
                    or upstream.bound_task_run_id != expected.task_run_id
                    or upstream.card is None
                    or upstream.card.id != expected.card_id
                    or not task.candidate_ready
                    or candidate is None
                    or task.current_attempt is None
                    or task.current_attempt.number != expected.implementation_attempt
                    or candidate.delivery.candidate != expected.candidate
                ):
                    raise ValueError(
                        f"delegated prerequisite {expected.card_id} changed after review"
                    )
                if expected.planning_run_id not in checked:
                    checked.add(expected.planning_run_id)
                    check(upstream.projection)

        check(projection)

    def _planning_row(self, run_id: str) -> sqlite3.Row:
        row = self._connection.execute(
            "SELECT * FROM planning_runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        if row is None:
            raise KeyError(run_id)
        return cast(sqlite3.Row, row)

    def _read_planning(self, run_id: str) -> PlanningState:
        row = self._planning_row(run_id)
        attempts = self._connection.execute(
            "SELECT stage, payload FROM planning_attempts WHERE run_id = ? ORDER BY number",
            (run_id,),
        ).fetchall()
        source = None
        if self._connection.execute("PRAGMA user_version").fetchone()[0] >= 11:
            source = self._connection.execute(
                "SELECT kind, projection FROM project_planning_sources WHERE planning_run_id = ?",
                (run_id,),
            ).fetchone()
        projected = source["projection"] if source is not None else None
        return PlanningState(
            planning_input=decode_planning_input(row["input_payload"]),
            phase=PlanningPhase(row["phase"]),
            stage=row["stage"],
            draft_attempts=tuple(
                decode_planning_attempt(item["payload"])
                for item in attempts
                if item["stage"] == "draft"
            ),
            review_attempts=tuple(
                decode_planning_attempt(item["payload"])
                for item in attempts
                if item["stage"] == "review"
            ),
            card=TaskCard.from_dict(json.loads(row["card_payload"]))
            if row["card_payload"] is not None
            else None,
            review_artifact=decode_planning_review(row["review_artifact_payload"])
            if row["review_artifact_payload"] is not None
            else None,
            validation_error=row["validation_error"],
            bound_task_run_id=row["bound_task_run_id"],
            split=source is not None and source["kind"] == "split",
            projection=decode_projected_draft(projected)
            if projected is not None
            else None,
        )

    def _write_planning(self, run_id: str, state: PlanningState) -> None:
        for stage in ("draft", "review"):
            for attempt in state.attempts(stage):
                self._connection.execute(
                    """INSERT INTO planning_attempts (run_id, stage, number, payload)
                       VALUES (?, ?, ?, ?) ON CONFLICT (run_id, stage, number)
                       DO UPDATE SET payload = excluded.payload""",
                    (run_id, stage, attempt.number, encode_planning_attempt(attempt)),
                )
        self._connection.execute(
            """UPDATE planning_runs SET phase = ?, stage = ?, card_payload = ?,
                   review_artifact_payload = ?, validation_error = ?, bound_task_run_id = ?
               WHERE run_id = ?""",
            (
                state.phase,
                state.stage,
                planning_json(state.card) if state.card is not None else None,
                encode_planning_review(state.review_artifact)
                if state.review_artifact is not None
                else None,
                state.validation_error,
                state.bound_task_run_id,
                run_id,
            ),
        )

    def _append_planning_history(
        self, run_id: str, envelope: PlanningEnvelope, disposition: Disposition
    ) -> None:
        self._connection.execute(
            """INSERT INTO planning_history (run_id, sequence, envelope, disposition)
               SELECT ?, COALESCE(MAX(sequence), 0) + 1, ?, ?
               FROM planning_history WHERE run_id = ?""",
            (run_id, encode_planning_envelope(envelope), disposition, run_id),
        )
