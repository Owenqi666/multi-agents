"""Project plans share the workbench database and retain their original goal."""

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from dataclasses import asdict, replace
from typing import Any, cast
from uuid import uuid4

from multi_agent.core.planning import (
    PlanningInput,
    PlanningPhase,
    PlanningRequest,
    ProjectedDraft,
    planning_json,
)
from multi_agent.core.project_plan import (
    ConfirmedGoal,
    ProjectPlan,
    StageRun,
    render_markdown,
)
from multi_agent.core.project_roles import (
    split_topology,
    stage_roles,
    validate_projected_roles,
)
from multi_agent.core.state import AttemptStatus, Disposition
from multi_agent.core.tasks import TaskCard
from multi_agent.core.transitions import (
    ProjectConsultationSeatStatus,
    project_consultation_seat_status,
    project_consultation_status,
    project_plan_status,
    require_project_consultation_seat,
)

from .integration_store import (
    matches_reviewed_inputs,
    read_integration_review_evidence,
    read_unresolved_behavior,
    require_current_integration_test,
)
from .task_review_store import TaskReviewStore

type _StageGuard = Callable[[], AbstractContextManager[None]]


class ProjectStore(TaskReviewStore):
    def start_consultation(
        self,
        consultation_id: str,
        repository: str,
        git_common_dir: str,
        baseline_commit: str,
        original_goal: str,
        project_id: str | None,
        source_snapshot_id: str,
        advisors: tuple[PlanningRequest, ...],
        started_at: str,
        *,
        owner: tuple[int, int] | None = None,
    ) -> None:
        if len(advisors) not in (1, 2):
            raise ValueError("a consultation requires one or two advisors")
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            if (
                project_id is not None
                and self.project_repository(project_id) != git_common_dir
            ):
                raise ValueError("the project belongs to a different Git repository")
            self._connection.execute(
                """INSERT INTO project_consultations
                   (consultation_id, repository, git_common_dir, baseline_commit,
                    original_goal, project_id, source_snapshot_id, started_at,
                    owner_device, owner_inode) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    consultation_id,
                    repository,
                    git_common_dir,
                    baseline_commit,
                    original_goal,
                    project_id,
                    source_snapshot_id,
                    started_at,
                    *(owner if owner is not None else (None, None)),
                ),
            )
            self._connection.executemany(
                """INSERT INTO project_consultation_seats
                   (consultation_id, number, request) VALUES (?, ?, ?)""",
                (
                    (consultation_id, number, planning_json(request))
                    for number, request in enumerate(advisors, 1)
                ),
            )

    def _consultation_row(self, consultation_id: str) -> sqlite3.Row:
        row = self._connection.execute(
            "SELECT * FROM project_consultations WHERE consultation_id = ?",
            (consultation_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown consultation {consultation_id}")
        return cast(sqlite3.Row, row)

    def _consultation_seats(self, consultation_id: str) -> tuple[sqlite3.Row, ...]:
        return tuple(
            self._connection.execute(
                "SELECT * FROM project_consultation_seats WHERE consultation_id = ? ORDER BY number",
                (consultation_id,),
            )
        )

    @staticmethod
    def _consultation_seat_statuses(
        seats: tuple[sqlite3.Row, ...], *, interrupted: bool = False
    ) -> tuple[ProjectConsultationSeatStatus, ...]:
        return tuple(
            project_consultation_seat_status(
                started=seat["started_at"] is not None,
                finished=seat["finished_at"] is not None,
                advice=seat["advice"] is not None,
                error=seat["error"] is not None,
                interrupted=interrupted,
            )
            for seat in seats
        )

    def reserve_consultation_seat(
        self,
        consultation_id: str,
        number: int,
        prompt_template_version: str,
        started_at: str,
    ) -> None:
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            consultation = self._consultation_row(consultation_id)
            seats = self._consultation_seats(consultation_id)
            require_project_consultation_seat(
                self._consultation_seat_statuses(seats),
                number,
                settling=False,
                interrupted=consultation["interrupted_at"] is not None,
            )
            self._connection.execute(
                """UPDATE project_consultation_seats SET prompt_template_version = ?,
                   started_at = ? WHERE consultation_id = ? AND number = ?""",
                (prompt_template_version, started_at, consultation_id, number),
            )

    def finish_consultation_seat(
        self,
        consultation_id: str,
        number: int,
        finished_at: str,
        *,
        advice: dict[str, Any] | None,
        error: dict[str, Any] | None,
        evidence: dict[str, Any],
    ) -> Disposition:
        if (advice is None) == (error is None):
            raise ValueError("consultation settlement requires advice or an error")
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            consultation = self._consultation_row(consultation_id)
            seats = self._consultation_seats(consultation_id)
            disposition = require_project_consultation_seat(
                self._consultation_seat_statuses(seats),
                number,
                settling=True,
                interrupted=consultation["interrupted_at"] is not None,
            )
            values = (
                finished_at,
                planning_json(advice) if advice is not None else None,
                planning_json(error) if error is not None else None,
                planning_json(evidence),
                consultation_id,
                number,
            )
            if disposition == Disposition.HISTORY_ONLY:
                self._connection.execute(
                    """INSERT INTO project_consultation_late_results
                       (finished_at, advice, error, evidence, consultation_id, number)
                       VALUES (?, ?, ?, ?, ?, ?)""",
                    values,
                )
            else:
                self._connection.execute(
                    """UPDATE project_consultation_seats SET finished_at = ?, advice = ?,
                       error = ?, evidence = ? WHERE consultation_id = ? AND number = ?""",
                    values,
                )
            return disposition

    def consultation_owner(self, consultation_id: str) -> tuple[int, int] | None:
        row = dict(self._consultation_row(consultation_id))
        device, inode = row.get("owner_device"), row.get("owner_inode")
        return (device, inode) if device is not None and inode is not None else None

    def reconcile_consultation(
        self, consultation_id: str, owner: tuple[int, int], interrupted_at: str
    ) -> Disposition:
        """Record controller loss while the caller holds the registered owner file."""
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            row = self._consultation_row(consultation_id)
            seats = self._consultation_seats(consultation_id)
            if (
                project_consultation_status(
                    self._consultation_seat_statuses(seats),
                    interrupted=row["interrupted_at"] is not None,
                )
                != AttemptStatus.RUNNING
            ):
                return Disposition.HISTORY_ONLY
            if (row["owner_device"], row["owner_inode"]) != owner:
                raise ValueError("consultation owner identity changed")
            self._connection.execute(
                "UPDATE project_consultations SET interrupted_at = ? WHERE consultation_id = ?",
                (interrupted_at, consultation_id),
            )
            return Disposition.APPLIED

    def _consultation_late_results(self, consultation_id: str) -> list[dict[str, Any]]:
        return [
            {
                **dict(row),
                **{
                    key: json.loads(row[key]) if row[key] is not None else None
                    for key in ("advice", "error", "evidence")
                },
            }
            for row in self._connection.execute(
                """SELECT number, finished_at, advice, error, evidence
                   FROM project_consultation_late_results WHERE consultation_id = ?
                   ORDER BY sequence""",
                (consultation_id,),
            )
        ]

    def show_consultation(self, consultation_id: str) -> dict[str, Any]:
        with self._connection:
            self._connection.execute("BEGIN")
            consultation = dict(self._consultation_row(consultation_id))
            consultation.pop("owner_device", None)
            consultation.pop("owner_inode", None)
            interrupted_at = consultation.pop("interrupted_at", None)
            interrupted = interrupted_at is not None
            seats = self._consultation_seats(consultation_id)
            statuses = self._consultation_seat_statuses(seats, interrupted=interrupted)
            status = project_consultation_status(statuses, interrupted=interrupted)
            result = {
                "kind": "goal_consultation",
                **consultation,
                "status": status,
                "finished_at": interrupted_at
                or next(
                    (
                        item["finished_at"]
                        for item in reversed(seats)
                        if item["finished_at"]
                    ),
                    None,
                )
                if status != AttemptStatus.RUNNING
                else None,
                "draft": json.loads(seats[-1]["advice"])
                if status == AttemptStatus.SUCCEEDED
                else None,
                "seats": [
                    {
                        **dict(seat),
                        "source_snapshot_id": consultation["source_snapshot_id"],
                        "status": seat_status,
                        **{
                            key: json.loads(seat[key])
                            if seat[key] is not None
                            else None
                            for key in ("request", "advice", "error", "evidence")
                        },
                    }
                    for seat, seat_status in zip(seats, statuses, strict=True)
                ],
            }
            if interrupted:
                result["interrupted_at"] = interrupted_at
                for seat in result["seats"]:
                    if (
                        seat["status"] == AttemptStatus.FAILED
                        and seat["finished_at"] is None
                    ):
                        seat["error"] = {
                            "detail": "The consultation controller was lost before the runtime result was recorded.",
                            "failure_category": None,
                            "retry_after": None,
                            "raw_type": "project.consultation.interrupted",
                        }
                if late_results := self._consultation_late_results(consultation_id):
                    result["late_results"] = late_results
            return result

    def _adopt_consultation(
        self, goal: ConfirmedGoal, consultation_id: str, adoption: str | None
    ) -> str:
        row = self._consultation_row(consultation_id)
        owner = row["project_id"]
        if owner is None:
            prior = self._connection.execute(
                """SELECT g.project_id FROM project_goal_consultations AS c
                   JOIN project_goals AS g USING (goal_id)
                   WHERE c.consultation_id = ? LIMIT 1""",
                (consultation_id,),
            ).fetchone()
            owner = prior["project_id"] if prior is not None else None
        if owner is not None and owner != goal.project_id:
            raise ValueError("consultation belongs to a different project")
        if (
            row["repository"],
            row["git_common_dir"],
            row["baseline_commit"],
            row["original_goal"],
        ) != (
            goal.repository,
            goal.git_common_dir,
            goal.baseline_commit,
            goal.original_goal,
        ):
            raise ValueError(
                "consultation differs from the goal repository, baseline or original text"
            )
        seats = self._consultation_seats(consultation_id)
        if (
            project_consultation_status(
                self._consultation_seat_statuses(seats),
                interrupted=row["interrupted_at"] is not None,
            )
            != AttemptStatus.SUCCEEDED
        ):
            raise ValueError("confirmation requires a successful consultation")
        draft = json.loads(seats[-1]["advice"])["draft_goal"]
        decision = "accepted" if goal.confirmed_goal == draft else "edited"
        if adoption is not None and adoption != decision:
            raise ValueError(
                f"the confirmed text requires the {decision} adoption decision"
            )
        return decision

    def confirm_goal(
        self,
        goal: ConfirmedGoal,
        *,
        new_project: bool,
        consultation_id: str | None = None,
        adoption: str | None = None,
    ) -> None:
        if consultation_id is None and adoption is not None:
            raise ValueError("an adoption decision requires a consultation")
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            if new_project:
                self._connection.execute(
                    "INSERT INTO projects VALUES (?, ?)",
                    (goal.project_id, goal.git_common_dir),
                )
            elif self.project_repository(goal.project_id) != goal.git_common_dir:
                raise ValueError("the project belongs to a different Git repository")
            decision = (
                self._adopt_consultation(goal, consultation_id, adoption)
                if consultation_id is not None
                else None
            )
            self._connection.execute(
                "INSERT INTO project_goals VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    goal.goal_id,
                    goal.project_id,
                    goal.repository,
                    goal.baseline_commit,
                    goal.original_goal,
                    goal.confirmed_goal,
                    goal.confirmed_at,
                ),
            )
            if consultation_id is not None:
                self._connection.execute(
                    "INSERT INTO project_goal_consultations VALUES (?, ?, ?)",
                    (goal.goal_id, consultation_id, decision),
                )

    def project_repository(self, project_id: str) -> str:
        row = self._connection.execute(
            "SELECT git_common_dir FROM projects WHERE project_id = ?", (project_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown project {project_id}")
        return str(row["git_common_dir"])

    def load_goal(self, goal_id: str) -> ConfirmedGoal:
        row = self._connection.execute(
            """SELECT g.*, p.git_common_dir FROM project_goals AS g
               JOIN projects AS p USING (project_id) WHERE g.goal_id = ?""",
            (goal_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown confirmed goal {goal_id}")
        return ConfirmedGoal(**dict(row))

    def _has_project_consultations(self) -> bool:
        version: int = self._connection.execute("PRAGMA user_version").fetchone()[0]
        return version >= 12

    def _goal_view(self, goal_id: str) -> dict[str, Any]:
        result = asdict(self.load_goal(goal_id))
        if not self._has_project_consultations():
            return result
        consultation = self._connection.execute(
            """SELECT consultation_id, adoption, source_snapshot_id
               FROM project_goal_consultations JOIN project_consultations USING (consultation_id)
               WHERE goal_id = ?""",
            (goal_id,),
        ).fetchone()
        if consultation is not None:
            result["consultation"] = dict(consultation)
        return result

    def show_goal(self, goal_id: str) -> dict[str, Any]:
        return {"kind": "confirmed_goal", **self._goal_view(goal_id)}

    def start_plan(
        self,
        plan_id: str,
        goal_id: str,
        request: PlanningRequest,
        source_snapshot_id: str,
        prompt_template_version: str,
        started_at: str,
    ) -> None:
        self._connection.execute(
            """INSERT INTO project_plans
               (plan_id, goal_id, planner_request, source_snapshot_id,
                prompt_template_version, started_at) VALUES (?, ?, ?, ?, ?, ?)""",
            (
                plan_id,
                goal_id,
                planning_json(request),
                source_snapshot_id,
                prompt_template_version,
                started_at,
            ),
        )

    def finish_plan(
        self,
        plan_id: str,
        finished_at: str,
        *,
        document: ProjectPlan | None,
        error: dict[str, Any] | None,
        evidence: dict[str, Any],
    ) -> None:
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            row = self._connection.execute(
                "SELECT finished_at FROM project_plans WHERE plan_id = ?", (plan_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"unknown project plan {plan_id}")
            project_plan_status(
                finished=row["finished_at"] is not None,
                document=document is not None,
                error=error is not None,
                settling=True,
            )
            self._connection.execute(
                """UPDATE project_plans SET finished_at = ?, evidence = ?,
                   document = ?, error = ? WHERE plan_id = ?""",
                (
                    finished_at,
                    planning_json(evidence),
                    planning_json(document) if document is not None else None,
                    planning_json(error) if error is not None else None,
                    plan_id,
                ),
            )

    def _plan_revision_source(self) -> tuple[str, str]:
        if self._has_project_consultations():
            return (
                "r.source_plan_id",
                "LEFT JOIN project_plan_revisions AS r USING (plan_id)",
            )
        return "NULL AS source_plan_id", ""

    def _plan_row(self, plan_id: str) -> sqlite3.Row:
        source, revisions = self._plan_revision_source()
        row = self._connection.execute(
            f"""SELECT p.*, {source} FROM project_plans AS p
                {revisions} WHERE p.plan_id = ?""",
            (plan_id,),
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown project plan {plan_id}")
        return cast(sqlite3.Row, row)

    def revise_plan(
        self, new_id: str, source_id: str, document: ProjectPlan, created_at: str
    ) -> None:
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            source = self._plan_row(source_id)
            if source["document"] is None:
                raise ValueError("plan revision requires a successful source plan")
            self._connection.execute(
                """INSERT INTO project_plans
                   (plan_id, goal_id, planner_request, source_snapshot_id,
                    prompt_template_version, started_at, finished_at, evidence, document)
                   VALUES (?, ?, 'null', ?, '', ?, ?, 'null', ?)""",
                (
                    new_id,
                    source["goal_id"],
                    source["source_snapshot_id"],
                    created_at,
                    created_at,
                    planning_json(document),
                ),
            )
            self._connection.execute(
                "INSERT INTO project_plan_revisions VALUES (?, ?)", (new_id, source_id)
            )

    def continued_stage_ids(self, plan_id: str) -> set[str]:
        """Find possible cross-goal claims, leaving actual eligibility to the resolver."""
        if not self._has_project_consultations():
            return set()
        rows = self._connection.execute(
            """WITH RECURSIVE lineage(plan_id) AS (
                 SELECT ? UNION
                 SELECT r.source_plan_id FROM project_plan_revisions r
                 JOIN lineage USING(plan_id)
               )
               SELECT s.stage_id FROM lineage
               JOIN project_plans p USING(plan_id)
               JOIN project_stage_runs s USING(plan_id)
               WHERE p.goal_id <> (SELECT goal_id FROM project_plans WHERE plan_id = ?)""",
            (plan_id, plan_id),
        )
        return {row[0] for row in rows}

    def matches_continued_acceptance(
        self, repository: str, stage: StageRun, acceptance: dict[str, Any]
    ) -> bool:
        """Compare the carry with the independent records in this DB snapshot."""
        identifier = acceptance.get("integration_id")
        if not isinstance(identifier, str) or stage.mode != "delegate":
            return False
        row = self._connection.execute(
            """SELECT a.payload, a.acceptance_id, a.review_round_id,
                      l.test_attempt, r.snapshot_id, i.target_ref, i.target_baseline,
                      i.candidate_ref, i.candidate_commit, i.candidate_tree, i.members_payload
               FROM integration_acceptances a
               JOIN integrations i ON i.integration_id = a.integration_id
               JOIN integration_review_links l
                 ON l.integration_id = i.integration_id AND l.round_id = a.review_round_id
               JOIN round_inputs r ON r.round_id = l.round_id
               WHERE i.integration_id = ? AND i.repository = ?""",
            (identifier, repository),
        ).fetchone()
        if row is None or planning_json(json.loads(row["payload"])) != planning_json(
            acceptance
        ):
            return False
        members = json.loads(row["members_payload"])
        expected = sorted(self.leaf_runs(stage.stage_run_id).values())
        test = require_current_integration_test(
            self,
            identifier,
            acceptance["test_attempt"],
            acceptance["test_evidence_hash"],
        )
        checkpoint, snapshot = read_integration_review_evidence(
            self, row["review_round_id"]
        )
        return (
            bool(expected)
            and sorted(item["planning_run_id"] for item in members) == expected
            and type(acceptance["test_attempt"]) is int
            and acceptance["review_checkpoint_hash"] == checkpoint
            and matches_reviewed_inputs(
                snapshot, members, acceptance["test_evidence_hash"]
            )
            and read_unresolved_behavior(self, identifier, row["review_round_id"])
            is None
            and acceptance["candidate"] == asdict(test.request.candidate)
            and all(
                acceptance[key] == row[key]
                for key in (
                    "acceptance_id",
                    "review_round_id",
                    "test_attempt",
                    "snapshot_id",
                    "target_ref",
                    "target_baseline",
                )
            )
            and acceptance["candidate"]
            == {
                "ref": row["candidate_ref"],
                "commit": row["candidate_commit"],
                "tree": row["candidate_tree"],
            }
        )

    def continue_plan(
        self, source_id: str, repository: str, common: str, created_at: str
    ) -> str:
        """Link the exact archived goal and plan to another repository in one transaction."""
        db = self._connection
        with db:
            db.execute("BEGIN IMMEDIATE")
            source = self._plan_row(source_id)
            if source["document"] is None:
                raise ValueError("continuation requires a successful source plan")
            previous = self.load_goal(source["goal_id"])
            if common == previous.git_common_dir:
                raise ValueError("continuation requires an independent Git repository")
            existing = db.execute(
                """SELECT p.plan_id FROM project_plan_revisions r
                   JOIN project_plans p USING (plan_id)
                   JOIN project_goals g USING (goal_id)
                   JOIN projects j USING (project_id)
                   WHERE r.source_plan_id = ? AND j.git_common_dir = ? AND g.repository = ?""",
                (source_id, common, repository),
            ).fetchone()
            if existing:
                return str(existing["plan_id"])
            project_id = f"project-{uuid4().hex}"
            goal_id = f"goal-{uuid4().hex}"
            plan_id = f"plan-{uuid4().hex}"
            db.execute("INSERT INTO projects VALUES (?, ?)", (project_id, common))
            db.execute(
                """INSERT INTO project_goals VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    goal_id,
                    project_id,
                    repository,
                    previous.baseline_commit,
                    previous.original_goal,
                    previous.confirmed_goal,
                    created_at,
                ),
            )
            evidence = {
                "origin": "continuation",
                "source_plan_id": source_id,
                "source_goal_id": previous.goal_id,
            }
            db.execute(
                """INSERT INTO project_plans (plan_id, goal_id, planner_request,
                   source_snapshot_id, prompt_template_version, started_at, finished_at,
                   evidence, document) VALUES (?, ?, 'null', ?, '', ?, ?, ?, ?)""",
                (
                    plan_id,
                    goal_id,
                    source["source_snapshot_id"],
                    created_at,
                    created_at,
                    planning_json(evidence),
                    source["document"],
                ),
            )
            db.execute(
                "INSERT INTO project_plan_revisions VALUES (?, ?)", (plan_id, source_id)
            )
            return plan_id

    def show_plan(self, plan_id: str) -> dict[str, Any]:
        row = self._plan_row(plan_id)
        document: ProjectPlan | None = (
            json.loads(row["document"]) if row["document"] is not None else None
        )
        result = {
            "kind": "project_plan",
            "plan_id": plan_id,
            "goal": self._goal_view(row["goal_id"]),
            "status": project_plan_status(
                finished=row["finished_at"] is not None,
                document=document is not None,
                error=row["error"] is not None,
            ),
            "planner_request": json.loads(row["planner_request"]),
            "source_snapshot_id": row["source_snapshot_id"],
            "prompt_template_version": row["prompt_template_version"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "evidence": json.loads(row["evidence"]) if row["evidence"] else None,
            "error": json.loads(row["error"]) if row["error"] else None,
            "document": document,
            "markdown": render_markdown(document) if document is not None else None,
        }
        if row["source_plan_id"] is not None:
            result.update(
                origin=(result["evidence"] or {}).get("origin", "pm"),
                source_plan_id=row["source_plan_id"],
                prompt_template_version=None,
            )
        return result

    def show_project(self, project_id: str) -> dict[str, Any]:
        with self._connection:
            self._connection.execute("BEGIN")
            git_common_dir = self.project_repository(project_id)
            goals = [
                self._goal_view(row["goal_id"])
                for row in self._connection.execute(
                    """SELECT goal_id FROM project_goals WHERE project_id = ?
                       ORDER BY confirmed_at, goal_id""",
                    (project_id,),
                )
            ]
            source, revisions = self._plan_revision_source()
            plans = self._connection.execute(
                f"""SELECT p.plan_id, g.goal_id, p.started_at, p.finished_at, p.evidence, {source},
                           p.document IS NOT NULL AS has_document, p.error IS NOT NULL AS has_error
                    FROM project_goals AS g JOIN project_plans AS p USING (goal_id)
                    {revisions}
                    WHERE g.project_id = ? ORDER BY p.started_at, p.plan_id""",
                (project_id,),
            )
            return {
                "kind": "project",
                "project_id": project_id,
                "git_common_dir": git_common_dir,
                "goals": goals,
                "plans": [
                    {
                        "plan_id": row["plan_id"],
                        "goal_id": row["goal_id"],
                        "started_at": row["started_at"],
                        "finished_at": row["finished_at"],
                        "status": project_plan_status(
                            finished=row["finished_at"] is not None,
                            document=bool(row["has_document"]),
                            error=bool(row["has_error"]),
                        ),
                        **(
                            {
                                "origin": (
                                    json.loads(row["evidence"] or "null") or {}
                                ).get("origin", "pm"),
                                "source_plan_id": row["source_plan_id"],
                            }
                            if row["source_plan_id"] is not None
                            else {}
                        ),
                    }
                    for row in plans
                ],
            }

    def _stage_revision(self) -> tuple[int, int]:
        # data_version covers other connections. total_changes covers this one.
        db = self._connection
        return db.execute("PRAGMA data_version").fetchone()[0], db.total_changes

    @contextmanager
    def _stage_write(self, guard: _StageGuard | None) -> Iterator[None]:
        # Evidence inspection and Git lock acquisition precede the SQLite write
        # lock. A concurrent commit (even an unrelated one) warrants a fresh
        # inspection, never a retry of the actual inserts.
        for _ in range(2):
            revision = self._stage_revision() if guard else None
            with guard() if guard else nullcontext(), self._connection:
                self._connection.execute("BEGIN IMMEDIATE")
                if revision is None or revision == self._stage_revision():
                    yield
                    return
        raise ValueError("stage prerequisites changed during reservation; retry start")

    def reserve_stage(
        self,
        stage: StageRun,
        planning: PlanningInput,
        *,
        continued_member: dict[str, Any] | None = None,
        _guard: _StageGuard | None = None,
    ) -> None:
        if stage.dependencies and _guard is None:
            raise ValueError(
                "stage prerequisites require verification before reservation"
            )
        grant = stage.stage_run_id if stage.scratch_identity is not None else None
        if planning.scratch_workspace_id != grant or (
            grant and stage.mode != "delegate"
        ):
            raise ValueError("scratch grant must belong to the delegated stage")
        if stage.mode == "delegate":
            stage_roles(
                "delegate",
                topology=split_topology(planning.draft_request),
                splitter=planning.draft_request,
                reviewer=planning.review_request,
            )
        with self._stage_write(_guard):
            document = self._plan_row(stage.plan_id)["document"]
            if document is not None:
                required = next(
                    (
                        item["depends_on"]
                        for item in json.loads(document)["stages"]
                        if item["stage_id"] == stage.stage_id
                    ),
                    None,
                )
                if required != [dep["stage_id"] for dep in stage.dependencies]:
                    raise ValueError("stage prerequisites differ from the saved plan")
            self._insert_planning(stage.planning_run_id, planning, stage.created_at)
            if stage.mode == "delegate":
                self._connection.execute(
                    "INSERT INTO project_planning_sources VALUES (?, 'split', NULL)",
                    (stage.planning_run_id,),
                )
            self._connection.execute(
                """INSERT INTO project_stage_runs (
                       stage_run_id, plan_id, stage_id, planning_run_id, mode,
                       execution_baseline, dependencies, created_at, implementation_template, scratch_identity
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    stage.stage_run_id,
                    stage.plan_id,
                    stage.stage_id,
                    stage.planning_run_id,
                    stage.mode,
                    stage.execution_baseline,
                    planning_json(stage.dependencies),
                    stage.created_at,
                    stage.implementation_template,
                    planning_json(stage.scratch_identity) if grant else None,
                ),
            )

            if continued_member is not None:
                self._connection.execute(
                    "INSERT INTO continued_member_contracts VALUES (?, ?)",
                    (stage.stage_run_id, planning_json(continued_member)),
                )

    def load_stage(self, stage_run_id: str) -> StageRun:
        row = self._connection.execute(
            "SELECT * FROM project_stage_runs WHERE stage_run_id = ?", (stage_run_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown project stage run {stage_run_id}")
        values = dict(row)
        values["dependencies"] = tuple(json.loads(values["dependencies"]))
        if values.get("scratch_identity") is not None:
            values["scratch_identity"] = tuple(json.loads(values["scratch_identity"]))
        return StageRun(**values)

    def find_stage(self, plan_id: str, stage_id: str) -> StageRun | None:
        row = self._connection.execute(
            "SELECT stage_run_id FROM project_stage_runs WHERE plan_id = ? AND stage_id = ?",
            (plan_id, stage_id),
        ).fetchone()
        return None if row is None else self.load_stage(row["stage_run_id"])

    def stage_for_planning(self, planning_run_id: str) -> StageRun | None:
        row = self._connection.execute(
            "SELECT stage_run_id FROM project_stage_runs WHERE planning_run_id = ?",
            (planning_run_id,),
        ).fetchone()
        return None if row is None else self.load_stage(row["stage_run_id"])

    def list_stages(self, plan_id: str) -> list[StageRun]:
        self.show_plan(plan_id)
        return [
            self.load_stage(row["stage_run_id"])
            for row in self._connection.execute(
                "SELECT stage_run_id FROM project_stage_runs WHERE plan_id = ? ORDER BY created_at, stage_run_id",
                (plan_id,),
            )
        ]

    def block_stage_dispatch(self, stage_run_id: str, reason: str) -> None:
        self._connection.execute(
            "UPDATE project_stage_runs SET dispatch_error = ? WHERE stage_run_id = ? AND dispatch_error IS NULL",
            (reason, stage_run_id),
        )

    def reserve_leaf_revision(
        self,
        stage: StageRun,
        card_id: str,
        rejected_id: str,
        split_id: str,
        value: PlanningInput,
        created_at: str,
    ) -> str:
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            existing = self.leaf_revision(stage.stage_run_id, card_id)
            if existing is not None:
                if existing["rejected_planning_run_id"] != rejected_id:
                    raise ValueError(
                        "the leaf already used its single upstream revision"
                    )
                return existing["split_run_id"]
            rejected = self._read_planning(rejected_id)
            continued = self.continued_member(stage.stage_run_id)
            original_split = (
                continued["split_run_id"] if continued else stage.planning_run_id
            )
            if (
                self.leaf_runs(stage.stage_run_id).get(card_id) != rejected_id
                or rejected.phase != PlanningPhase.REVISION_REQUIRED
                or rejected.bound_task_run_id is not None
                or rejected.card is None
                or rejected.review_artifact is None
                or rejected.review_artifact.task_hash != rejected.card.task_hash
                or rejected.review_artifact.decision != "needs_revision"
                or rejected.projection is None
                or rejected.projection.split_run_id != original_split
                or value.frozen_rules != rejected.planning_input.frozen_rules
                or value.scratch_workspace_id
                != rejected.planning_input.scratch_workspace_id
            ):
                raise ValueError(
                    "an upstream revision requires the current rejected, unbound leaf"
                )
            self.require_latest_projection(rejected_id, rejected)
            self._insert_planning(split_id, value, created_at)
            self._connection.execute(
                "INSERT INTO project_planning_sources VALUES (?, 'split', NULL)",
                (split_id,),
            )
            self._connection.execute(
                """INSERT INTO project_leaf_revisions
                   (stage_run_id, card_id, rejected_planning_run_id, split_run_id)
                   VALUES (?, ?, ?, ?)""",
                (stage.stage_run_id, card_id, rejected_id, split_id),
            )
            return split_id

    def reject_leaf_revision(self, split_id: str, reason: str) -> None:
        self._connection.execute(
            """UPDATE project_leaf_revisions SET blocked_reason = ?
               WHERE split_run_id = ? AND blocked_reason IS NULL""",
            (reason, split_id),
        )

    def reserve_leaf(
        self,
        planning_run_id: str,
        position: ProjectedDraft,
        card: TaskCard,
        value: PlanningInput,
        created_at: str,
        *,
        replaces_run_id: str | None = None,
    ) -> None:
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            head = self._connection.execute(
                """SELECT revision, planning_run_id FROM project_stage_leaves
                   WHERE stage_run_id = ? AND card_id = ? ORDER BY revision DESC LIMIT 1""",
                (position.stage_run_id, card.id),
            ).fetchone()
            if (
                head["planning_run_id"] if head is not None else None
            ) != replaces_run_id:
                raise ValueError("the current delegated leaf changed")
            if replaces_run_id is not None:
                old = self._read_planning(replaces_run_id)
                if old.bound_task_run_id is not None or any(
                    not item.stopped for item in old.review_attempts
                ):
                    raise ValueError("only a stopped, unbound leaf can be frozen again")
                if (
                    old.projection is None
                    or old.projection.executor != position.executor
                    or old.planning_input.review_request != value.review_request
                ):
                    raise ValueError(
                        "refreezing requires the original leaf executor and card reviewer"
                    )
            split = self._read_planning(position.split_run_id)
            attempt = split.current("draft")
            original_source = self.load_stage(position.stage_run_id).planning_run_id
            workspace = split.planning_input.scratch_workspace_id
            if (
                workspace != value.scratch_workspace_id
                or (workspace is not None and workspace != position.stage_run_id)
                or (workspace is not None) != (card.write_scope_root == "stage_scratch")
                or (workspace is not None and position.dependencies)
                or (workspace is None and position.scratch_dependencies)
                or position.dependency_ids != frozenset(card.depends_on)
            ):
                raise ValueError(
                    "projected write scope differs from the frozen parent workspace"
                )
            revision = self.leaf_revision(position.stage_run_id, card.id)
            if (
                revision is not None
                and replaces_run_id == revision["rejected_planning_run_id"]
            ):
                rejected = self._read_planning(revision["rejected_planning_run_id"])
                assert rejected.projection is not None and rejected.card is not None
                if position.split_run_id == revision["split_run_id"]:
                    if (
                        "blocked_reason" in revision
                        or rejected.phase != PlanningPhase.REVISION_REQUIRED
                        or card == rejected.card
                        or card.write_scope != rejected.card.write_scope
                        or card.depends_on != rejected.card.depends_on
                        or card.baseline_commit != rejected.card.baseline_commit
                        or position.dependencies != rejected.projection.dependencies
                        or position.scratch_dependencies
                        != rejected.projection.scratch_dependencies
                    ):
                        raise ValueError(
                            "revised leaf differs from its authorized scope or source"
                        )
                elif (position.dependencies, position.scratch_dependencies) == (
                    rejected.projection.dependencies,
                    rejected.projection.scratch_dependencies,
                ):
                    raise ValueError(
                        "leaf revision must use the registered replacement split"
                    )
            continued = self.continued_member(position.stage_run_id)
            if continued is not None:
                from multi_agent.core.tasks import reviewed_amendment

                prior = self._read_planning(continued["source_planning"])
                amended = bool(
                    revision
                    and replaces_run_id == revision["rejected_planning_run_id"]
                    and position.split_run_id == revision["split_run_id"]
                    and prior.card
                    and reviewed_amendment(
                        replace(prior.card, baseline_commit=continued["baseline"]), card
                    )
                )
                if (
                    not prior.card
                    or not prior.projection
                    or prior.card.task_hash != continued["source_card_sha256"]
                    or (
                        not amended
                        and replace(prior.card, baseline_commit=continued["baseline"])
                        != card
                    )
                    or position.executor != prior.projection.executor
                    or position.dependencies != prior.projection.dependencies
                    or (
                        not amended
                        and position.split_run_id != prior.projection.split_run_id
                    )
                    or value.review_request != prior.planning_input.review_request
                ):
                    raise ValueError(
                        "continued projection differs from its original reviewed contract"
                    )
            if (
                not continued
                and position.split_run_id != original_source
                and (
                    revision is None
                    or position.split_run_id != revision["split_run_id"]
                )
            ):
                raise ValueError("the delegated split or projected card changed")
            if (
                not split.split
                or split.phase != PlanningPhase.READY
                or attempt is None
                or attempt.number != position.split_attempt
                or not attempt.usable
                or card.task_hash != position.card_hash
            ):
                raise ValueError("the delegated split or projected card changed")
            validate_projected_roles(
                split.planning_input.draft_request, value, position.executor, card
            )
            self.require_current_projection_dependencies(position)
            self._insert_planning(planning_run_id, value, created_at)
            self._connection.execute(
                "INSERT INTO project_planning_sources VALUES (?, 'projected', ?)",
                (planning_run_id, planning_json(position)),
            )
            self._connection.execute(
                "UPDATE planning_runs SET card_payload = ?, phase = ? WHERE run_id = ?",
                (planning_json(card), PlanningPhase.AWAITING_REVIEW, planning_run_id),
            )
            self._connection.execute(
                "INSERT INTO project_stage_leaves VALUES (?, ?, ?, ?)",
                (
                    position.stage_run_id,
                    card.id,
                    head["revision"] + 1 if head else 1,
                    planning_run_id,
                ),
            )

    def leaf_runs(self, stage_run_id: str) -> dict[str, str]:
        return {
            row["card_id"]: row["planning_run_id"]
            for row in self._connection.execute(
                "SELECT card_id, planning_run_id FROM project_stage_leaves WHERE stage_run_id = ? ORDER BY revision",
                (stage_run_id,),
            )
        }

    def leaf_history(self, stage_run_id: str, card_id: str) -> tuple[str, ...]:
        return tuple(
            row["planning_run_id"]
            for row in self._connection.execute(
                """SELECT planning_run_id FROM project_stage_leaves
               WHERE stage_run_id = ? AND card_id = ? ORDER BY revision""",
                (stage_run_id, card_id),
            )
        )
