"""Persist one terminal integration and reopen its original frozen sources."""

import json
import sqlite3
import stat
from collections.abc import Callable, Iterator
from dataclasses import replace
from itertools import chain, groupby
from pathlib import Path
from typing import Any, Literal, cast

from multi_agent.core import Disposition, transitions
from multi_agent.core.acceptance_assessment import permits_extension
from multi_agent.core.behavior_history import (
    BehaviorReview,
    pending_reviews,
    remeasured,
    unresolved_behavior,
)
from multi_agent.core.confirmation import confirmation_resolved
from multi_agent.core.events import JSONPayload, thaw_json
from multi_agent.core.integration import (
    IntegrationCandidate,
    IntegrationConflict,
    IntegrationMember,
    IntegrationRecord,
    IntegrationResult,
)
from multi_agent.core.integration_rework import (
    IntegrationRepairDelta,
    IntegrationReworkRequest,
)
from multi_agent.core.integration_testing import (
    IntegrationTestResult,
    decode_integration_test_result,
)
from multi_agent.core.integration_verification import (
    IntegrationAcceptance,
    IntegrationReviewLink,
    IntegrationTestAttempt,
    IntegrationTestRequest,
)
from multi_agent.core.planning import DependencyReceipt
from multi_agent.core.reports import BLOCKING_SEVERITIES, require_executed_seats
from multi_agent.core.review_input import behavior_verdict
from multi_agent.core.state import RoundState
from multi_agent.core.task_execution import (
    task_execution_hash,
    task_execution_json,
    task_execution_value,
    task_payload_hash,
)
from multi_agent.core.task_test_execution import TaskTestPolicy
from multi_agent.core.tasks import FrozenProjectRules
from multi_agent.core.workspaces import WorkspaceDelivery

from .stage_behavior import confirmation_roots, rebase_sources, repeated_stages
from .task_codec import _rules, decode_task_input
from .task_review_store import TaskReviewStore, _review_reports
from .task_test_store import TaskTestStore

_VERIFICATION_SCHEMA = 7
_REWORK_SCHEMA = 8


def integration_review_directory(link: IntegrationReviewLink) -> Path:
    """Only the original private directory can authorize a pending review."""
    path = Path(link.directory)
    try:
        resolved = path.resolve(strict=True)
        info = path.lstat()
    except (OSError, RuntimeError) as error:
        raise ValueError(
            f"integration review directory is unavailable: {path}"
        ) from error
    if (
        resolved != path
        or not stat.S_ISDIR(info.st_mode)
        or stat.S_IMODE(info.st_mode) != 0o700
        or (info.st_dev, info.st_ino) != link.directory_identity
    ):
        raise ValueError(
            f"integration review directory identity or mode changed: {path}"
        )
    return path


def check_integration_test_launch_owners(store: TaskTestStore, repository: str) -> None:
    version = store._connection.execute("PRAGMA user_version").fetchone()[0]
    if version < _VERIFICATION_SCHEMA:
        return
    running = store._connection.execute(
        """SELECT t.integration_id, t.attempt
           FROM integration_test_attempts t JOIN integrations i USING (integration_id)
           WHERE i.repository = ? AND t.process_stopped IS NOT 1 LIMIT 1""",
        (repository,),
    ).fetchone()
    if running is not None:
        raise ValueError(
            f"integration test {running['integration_id']}/{running['attempt']} "
            "has no confirmed stopping facts"
        )
    if version >= _REWORK_SCHEMA:
        rework = store._connection.execute(
            """SELECT w.rework_id FROM integration_reworks w
               JOIN integrations i ON w.source_id = i.integration_id
               WHERE i.repository = ? AND w.process_stopped IS NOT 1 LIMIT 1""",
            (repository,),
        ).fetchone()
        if rework is not None:
            raise ValueError(
                f"integration rework {rework['rework_id']} has no confirmed stopping facts"
            )


def _attempt(row: sqlite3.Row) -> IntegrationTestAttempt:
    value = json.loads(row["request_payload"])
    rules = value["rules"]
    policy = value["policy"]
    for key in ("executable_identity", "tool_directories", "runtime_read_paths"):
        policy[key] = tuple(policy[key])
    request = IntegrationTestRequest(
        IntegrationCandidate(**value["candidate"]),
        FrozenProjectRules(
            rules["repository"],
            rules["baseline_commit"],
            rules["blob_oid"],
            rules["raw_text"],
            _rules(rules["rules"]),
        ),
        TaskTestPolicy(**policy),
        value["directory"],
    )
    raw = row["result_payload"]
    return IntegrationTestAttempt(
        row["attempt"],
        request,
        decode_integration_test_result(json.loads(raw)) if raw is not None else None,
    )


def _link(row: sqlite3.Row) -> IntegrationReviewLink:
    device, inode = json.loads(row["directory_identity"])
    return IntegrationReviewLink(
        row["round_id"],
        row["test_attempt"],
        row["snapshot_id"],
        row["directory"],
        (device, inode),
        bool(dict(row).get("auto_rework", False)),
    )


def _decode_member(item: dict[str, Any]) -> IntegrationMember:
    delivery = item["delivery"]
    return IntegrationMember(
        item["task_run_id"],
        item["planning_run_id"],
        item["attempt"],
        decode_task_input(task_execution_json(item["task_input"])),
        WorkspaceDelivery(
            delivery["baseline"],
            delivery["candidate"],
            tuple(delivery["changed_paths"]),
            delivery["digest"],
            delivery["ref"],
            delivery["tree"],
        ),
        tuple(
            DependencyReceipt(**receipt) for receipt in item["external_dependencies"]
        ),
    )


def _record(row: sqlite3.Row) -> IntegrationRecord:
    result: IntegrationResult = (
        IntegrationCandidate(
            row["candidate_ref"], row["candidate_commit"], row["candidate_tree"]
        )
        if row["conflict_paths"] is None
        else IntegrationConflict(tuple(json.loads(row["conflict_paths"])))
    )
    return IntegrationRecord(
        row["integration_id"],
        row["repository"],
        row["target_ref"],
        row["target_baseline"],
        tuple(_decode_member(item) for item in json.loads(row["members_payload"])),
        row["applied_count"],
        result,
    )


def _current_integration_test(
    store: TaskReviewStore, integration_id: str
) -> IntegrationTestAttempt | None:
    row = store._connection.execute(
        """SELECT * FROM integration_test_attempts WHERE integration_id = ?
           ORDER BY attempt DESC LIMIT 1""",
        (integration_id,),
    ).fetchone()
    return _attempt(row) if row is not None else None


def require_current_integration_test(
    store: TaskReviewStore, integration_id: str, attempt: int, evidence_hash: str
) -> IntegrationTestAttempt:
    current = _current_integration_test(store, integration_id)
    if (
        current is None
        or current.number != attempt
        or current.result is None
        or current.result.status != "succeeded"
        or current.result.process_stopped is not True
        or current.evidence_hash != evidence_hash
    ):
        raise ValueError("integration requires the current passed test evidence")
    return current


def read_integration_review_evidence(
    store: TaskReviewStore, round_id: str
) -> tuple[str, JSONPayload]:
    """Return the checkpoint hash and the exact review input included in it."""
    checkpoint = store._read_task_rework_checkpoint(round_id)
    snapshot = thaw_json(store.load_snapshot(checkpoint["review"]["input_snapshot_id"]))
    return task_execution_hash((checkpoint, snapshot)), snapshot


def read_integration_review_checkpoint(store: TaskReviewStore, round_id: str) -> str:
    return read_integration_review_evidence(store, round_id)[0]


def matches_reviewed_inputs(
    snapshot: JSONPayload, members: object, evidence_hash: str
) -> bool:
    """Preserve member order and JSON types while ignoring object key order."""
    return (
        isinstance(snapshot, dict)
        and snapshot.get("test_evidence_hash") == evidence_hash
        and task_execution_json(snapshot.get("members")) == task_execution_json(members)
    )


class UnresolvedConfirmationError(ValueError):
    """A confirmation on these files must be examined before another review."""

    def __init__(self, confirmation_id: str, message: str) -> None:
        self.confirmation_id = confirmation_id
        super().__init__(message)


class UnresolvedBehaviorError(ValueError):
    def __init__(self, round_id: str, inherited_from: str | None = None) -> None:
        self.round_id = round_id
        self.inherited_from = inherited_from
        message = f"unresolved behavior from integration review {round_id}"
        if inherited_from:
            message += (
                f" on integration {inherited_from}. Keep outstanding registered "
                "scenarios in the plan. Rerun the check on this commit and "
                "supply the result to integration review with --behavior-evidence. "
                "If this round already has other evidence, use a documented "
                "amendment with --supersede-behavior-evidence citing this round."
            )
        super().__init__(message)


def read_unresolved_behavior(
    store: TaskReviewStore,
    integration_id: str,
    latest_round: str,
    *,
    lookup_plan: Callable[[str], dict[str, Any] | None] | None = None,
) -> BehaviorReview | None:
    """Use the caller's connection, including in acceptance and continuation writes."""

    # A changed commit can contain exactly the same work. Retain only
    # outstanding checks. A peer's results never certify this candidate.
    def completed(identifier: str) -> bool:
        try:
            store._require_task_review_executions(identifier)
        except ValueError:
            return False
        return True

    history = _behavior_history(store, integration_id, latest_round)
    parents = _same_tree_rebases(store, integration_id, lookup_plan is not None)
    first = next(parents, None)
    if first is None:
        return unresolved_behavior(history, completed)
    local = tuple(history)
    pending = unresolved_behavior(local, completed)
    if pending:
        return pending
    # If a fresh reproduction itself failed, the local history check above
    # requires an explicit completed correction before it can count here.
    observations = [r for r in local if r.verdict is not True] + [local[-1]]
    for source, candidate in chain((first,), parents):
        prior = tuple(_behavior_history(store, source))
        # A registration can be extended between reviews. Revisit it
        # only for a new decision, never to rewrite an accepted receipt.
        if lookup_plan is not None and (registration := lookup_plan(source)):
            missing = local[-1].missing_registrations(
                registration["plan"],
                prior[-1] if prior else None,
                local,
                completed,
                candidate,
            )
            if missing:
                raise ValueError(
                    f"Register and measure the outstanding scenarios from "
                    f"integration {source} on this candidate: {', '.join(missing)}"
                )
        if prior and not local[-1].covers_scenarios(
            prior[-1], local, completed, candidate
        ):
            return replace(prior[-1], inherited_from=source, repeat_snapshot_id=None)
        for earlier in pending_reviews(prior, completed):
            if not any(remeasured(earlier, r, candidate) for r in observations):
                return replace(earlier, inherited_from=source, repeat_snapshot_id=None)
    return None


def _same_tree_rebases(
    store: TaskReviewStore, integration_id: str, deciding: bool = False
) -> Iterator[tuple[str, str]]:
    """Compare every outstanding check with the current commit only."""
    db = store._connection
    if db.execute("PRAGMA user_version").fetchone()[0] < _VERIFICATION_SCHEMA:
        return
    sources = [integration_id]
    for row in rebase_sources(store, integration_id):
        sources.append(row["integration_id"])
        if row["same_tree"]:
            yield row["integration_id"], row["candidate_commit"]

    if not deciding:
        return

    def predecessors(peer: str) -> Iterator[str]:
        for parent in rebase_sources(store, peer):
            yield parent["integration_id"]

    # Two paths can meet when a temporary file was present. Find related
    # work first, then compare each endpoint against the requested tree.
    for peer in repeated_stages(store, sources, predecessors):
        same = db.execute(
            """SELECT c.candidate_commit FROM integrations c JOIN integrations p
                 ON p.repository = c.repository AND p.candidate_tree = c.candidate_tree
               WHERE c.integration_id = ? AND p.integration_id = ?""",
            (integration_id, peer),
        ).fetchone()
        if same:
            yield peer, same["candidate_commit"]


def _behavior_history(
    store: TaskReviewStore, integration_id: str, latest_round: str | None = None
) -> Iterator[BehaviorReview]:
    rows = store._connection.execute(
        """SELECT i.round_id, i.test_attempt, r.snapshot_id, s.payload
           FROM integration_review_links i
           LEFT JOIN round_inputs r USING (round_id)
           LEFT JOIN snapshots s USING (snapshot_id)
           WHERE i.integration_id = ? ORDER BY i.rowid""",
        (integration_id,),
    )

    last = None
    for snapshot_id, group in groupby(rows, lambda row: row["snapshot_id"]):
        rounds = []
        attempts = set()
        payload = None
        for row in group:
            rounds.append(row["round_id"])
            attempts.add(row["test_attempt"])
            payload = row["payload"]
        raw = json.loads(payload or "null")
        if (
            not isinstance(raw, dict)
            or not isinstance(raw.get("behavior_evidence", {}), dict)
            or not isinstance(raw.get("acceptance_evidence", {}), dict)
            or raw.get("integration_id") != integration_id
            or raw.get("kind") != "executed_integration_review"
            or type(raw.get("test_attempt")) is not int
            or attempts != {raw["test_attempt"]}
            or task_payload_hash(raw) != snapshot_id
        ):
            raise ValueError("integration behavior history differs from its snapshot")
        last = rounds[-1]
        yield BehaviorReview.from_snapshot(tuple(rounds), snapshot_id, raw)
    if latest_round is not None and last != latest_round:
        raise ValueError("integration behavior history differs from current review")


class IntegrationStore(TaskReviewStore):
    """Integration outcomes are insert-only and preserve prior member versions."""

    def create_integration(
        self, record: IntegrationRecord, *, rebased_from: str | None = None
    ) -> None:
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            for member in record.members:
                self._check_current_member(member)
            self._insert_integration(record)
            if rebased_from is not None:
                self._connection.execute(
                    "INSERT INTO integration_rebases VALUES (?, ?)",
                    (record.integration_id, rebased_from),
                )

    def _insert_integration(self, record: IntegrationRecord) -> None:
        result = record.result
        candidate = result if isinstance(result, IntegrationCandidate) else None
        conflicts = (
            task_execution_json(result.paths)
            if isinstance(result, IntegrationConflict)
            else None
        )
        self._connection.execute(
            """INSERT INTO integrations (
                       integration_id, repository, target_ref, target_baseline,
                       members_payload, applied_count, candidate_ref,
                       candidate_commit, candidate_tree, conflict_paths
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                record.integration_id,
                record.repository,
                record.target_ref,
                record.target_baseline,
                task_execution_json(record.members),
                record.applied_count,
                candidate.ref if candidate else None,
                candidate.commit if candidate else None,
                candidate.tree if candidate else None,
                conflicts,
            ),
        )

    def _check_current_member(self, member: IntegrationMember) -> None:
        task = self._read_task(member.task_run_id)
        current = task.current_attempt
        candidate = task.current_candidate
        if (
            current is None
            or current.number != member.attempt
            or not task.candidate_ready
            or candidate is None
            or candidate.delivery != member.delivery
            or decode_task_input(self._task_row(member.task_run_id)["input_payload"])
            != member.task_input
            or self._planning_row(member.planning_run_id)["bound_task_run_id"]
            != member.task_run_id
        ):
            raise ValueError(
                f"integration member {member.task_run_id} differs from the current task source"
            )

    def load_integration(self, integration_id: str) -> IntegrationRecord:
        row = self._connection.execute(
            "SELECT * FROM integrations WHERE integration_id = ?", (integration_id,)
        ).fetchone()
        if row is None:
            raise KeyError(integration_id)
        return _record(row)

    def list_integration_candidates(
        self, repository: str
    ) -> tuple[IntegrationRecord, ...]:
        rows = self._connection.execute(
            """SELECT * FROM integrations
               WHERE repository = ? AND candidate_commit IS NOT NULL ORDER BY rowid""",
            (repository,),
        ).fetchall()
        return tuple(_record(row) for row in rows)

    def has_integration_verification(self) -> bool:
        return (
            int(self._connection.execute("PRAGMA user_version").fetchone()[0])
            >= _VERIFICATION_SCHEMA
        )

    def acceptance_plan(self, integration_id: str) -> dict[str, Any] | None:
        if self._connection.execute("PRAGMA user_version").fetchone()[0] < 24:
            return None
        row = self._connection.execute(
            """SELECT plan,registered_ns FROM integration_acceptance_plans WHERE integration_id=?
               ORDER BY revision DESC LIMIT 1""",
            (integration_id,),
        ).fetchone()
        if row is None:
            return None
        plan = json.loads(row["plan"])
        return {
            "plan": plan,
            "registered_ns": row["registered_ns"],
            "probes": {
                p: row["registered_ns"]
                for p in (
                    *[s["probe_sha256"] for s in plan["scenarios"]],
                    *plan.get("required_probes", []),
                )
            },
        }

    def _acceptance_sources(self, integration_id: str) -> Iterator[str]:
        ancestry = self.integration_ancestry(integration_id)
        yield from ancestry
        # Later registrations on repetitions do not rewrite an accepted plan.
        if self.load_integration_acceptance(integration_id) is None:
            yield from repeated_stages(self, ancestry, self.integration_ancestry)

    def acceptance_required(self, integration_id: str) -> bool:
        if self._connection.execute("PRAGMA user_version").fetchone()[0] < 24:
            return False
        return any(
            self.acceptance_plan(i) is not None
            for i in self._acceptance_sources(integration_id)
        )

    def inherited_acceptance_probes(self, integration_id: str) -> list[str]:
        """Execute explicit regression gates on replacement or repeated work."""
        return list(
            dict.fromkeys(
                probe
                for ancestor in self._acceptance_sources(integration_id)
                if ancestor != integration_id
                if (registration := self.acceptance_plan(ancestor)) is not None
                for probe in registration["plan"].get("required_probes", [])
            )
        )

    def require_inherited_probes(
        self, integration_id: str, plan: dict[str, Any]
    ) -> None:
        missing = set(self.inherited_acceptance_probes(integration_id)).difference(
            plan.get("required_probes", [])
        )
        if missing:
            raise ValueError(
                "register the required behavioral probes from the integration lineage "
                f"and review their results: {', '.join(sorted(missing))}"
            )

    def register_acceptance_plan(
        self, integration_id: str, plan: dict[str, Any], previous: dict[str, Any] | None
    ) -> None:
        import time

        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            self._require_unaccepted(integration_id)
            current = self.acceptance_plan(integration_id)
            self.require_inherited_probes(integration_id, plan)
            if current and task_execution_json(current["plan"]) == task_execution_json(
                plan
            ):
                return
            if task_execution_json(current) != task_execution_json(previous):
                raise ValueError("acceptance registration changed concurrently")
            if current and not permits_extension(current["plan"], plan):
                raise ValueError(
                    "cannot replace a registered executable, expectation or obligation"
                )
            self._connection.execute(
                """INSERT INTO integration_acceptance_plans
                   SELECT ?,COALESCE(MAX(revision),0)+1,?,? FROM integration_acceptance_plans WHERE integration_id=?""",
                (
                    integration_id,
                    task_execution_json(plan),
                    time.time_ns(),
                    integration_id,
                ),
            )

    def integration_parent(self, integration_id: str) -> str | None:
        row = self._connection.execute(
            "SELECT source_id FROM integration_rebases WHERE integration_id = ?",
            (integration_id,),
        ).fetchone()
        return str(row["source_id"]) if row is not None else None

    def current_integration_test(
        self, integration_id: str
    ) -> IntegrationTestAttempt | None:
        return _current_integration_test(self, integration_id)

    def load_integration_test_result(
        self, integration_id: str, attempt: int
    ) -> IntegrationTestResult:
        row = self._connection.execute(
            """SELECT result_payload FROM integration_test_attempts
               WHERE integration_id = ? AND attempt = ?""",
            (integration_id, attempt),
        ).fetchone()
        if row is None or row["result_payload"] is None:
            raise KeyError((integration_id, attempt))
        return decode_integration_test_result(json.loads(row["result_payload"]))

    def integration_test_history(
        self, integration_id: str
    ) -> tuple[tuple[IntegrationTestAttempt, tuple[IntegrationTestResult, ...]], ...]:
        rows = self._connection.execute(
            "SELECT * FROM integration_test_attempts WHERE integration_id = ? ORDER BY attempt",
            (integration_id,),
        ).fetchall()
        return tuple(
            (
                _attempt(row),
                tuple(
                    decode_integration_test_result(item)
                    for item in json.loads(row["late_results"])
                ),
            )
            for row in rows
        )

    def reserve_integration_test(
        self, record: IntegrationRecord, request: IntegrationTestRequest
    ) -> IntegrationTestAttempt:
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            self._require_unaccepted(record.integration_id)
            if (
                self.load_integration(record.integration_id) != record
                or request.candidate != record.result
                or request.rules.repository != record.repository
                or request.rules.baseline_commit != record.target_baseline
            ):
                raise ValueError(
                    "integration test does not match the fixed integration"
                )
            current = _current_integration_test(self, record.integration_id)
            attempt = transitions.reserve_integration_test(current, request)
            self._connection.execute(
                """INSERT INTO integration_test_attempts (integration_id, attempt, request_payload)
                   VALUES (?, ?, ?)""",
                (record.integration_id, attempt.number, task_execution_json(request)),
            )
            return attempt

    def finish_integration_test(
        self, integration_id: str, attempt: int, result: IntegrationTestResult
    ) -> Disposition:
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            current = _current_integration_test(self, integration_id)
            if current is None:
                raise ValueError("integration has no reserved test attempt")
            _, disposition = transitions.finish_integration_test(
                current, attempt, result
            )
            if disposition == Disposition.APPLIED:
                changed = self._connection.execute(
                    """UPDATE integration_test_attempts SET result_payload = ?, process_stopped = ?
                       WHERE integration_id = ? AND attempt = ? AND result_payload IS NULL""",
                    (
                        task_execution_json(result),
                        result.process_stopped,
                        integration_id,
                        attempt,
                    ),
                ).rowcount
            else:
                changed = self._connection.execute(
                    """UPDATE integration_test_attempts
                       SET late_results = json_insert(late_results, '$[#]', json(?))
                       WHERE integration_id = ? AND attempt = ?""",
                    (task_execution_json(result), integration_id, attempt),
                ).rowcount
            if changed != 1:
                raise ValueError("integration test is no longer a matching reservation")
            return disposition

    def _checked_review_payload(
        self,
        record: IntegrationRecord,
        snapshot_id: str,
        attempt: int,
        evidence_hash: str,
    ) -> dict[str, Any]:
        """Recheck the immutable review and its declaration sources in this write."""
        raw = thaw_json(self.load_snapshot(snapshot_id))
        if (
            not isinstance(raw, dict)
            or task_execution_hash(raw) != snapshot_id
            or raw.get("kind") != "executed_integration_review"
            or raw.get("integration_id") != record.integration_id
            or type(raw.get("test_attempt")) is not int
            or raw["test_attempt"] != attempt
            or not matches_reviewed_inputs(raw, record.members, evidence_hash)
            or not isinstance(record.result, IntegrationCandidate)
        ):
            raise ValueError("integration review differs from the tested integration")
        source = raw.get("source")
        if (
            not isinstance(source, dict)
            or source.get("repository") != record.repository
            or source.get("baseline") != record.target_baseline
            or source.get("candidate") != record.result.commit
        ):
            raise ValueError("integration review differs from the frozen candidate")
        expected = self._read_review_declarations(
            tuple(
                (m.task_run_id, m.planning_run_id, m.task_input) for m in record.members
            )
        )
        if ("user_declarations" in raw) != (
            expected is not None
        ) or task_execution_json(raw.get("user_declarations")) != task_execution_json(
            expected
        ):
            raise ValueError(
                "integration review declarations differ from the bound plans"
            )
        return raw

    def link_integration_review(
        self,
        integration_id: str,
        link: IntegrationReviewLink,
        test_evidence_hash: str,
    ) -> None:
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            self._require_unaccepted(integration_id)
            require_current_integration_test(
                self, integration_id, link.test_attempt, test_evidence_hash
            )
            if self._read_round(link.round_id).snapshot_id != link.snapshot_id:
                raise ValueError(
                    "integration review round has a different frozen snapshot"
                )
            self._checked_review_payload(
                self.load_integration(integration_id),
                link.snapshot_id,
                link.test_attempt,
                test_evidence_hash,
            )
            self._connection.execute(
                "INSERT INTO integration_review_links VALUES (?, ?, ?, ?, ?, ?)",
                (
                    link.round_id,
                    integration_id,
                    link.test_attempt,
                    link.directory,
                    task_execution_json(link.directory_identity),
                    link.auto_rework,
                ),
            )

    def integration_reviews(
        self, integration_id: str
    ) -> tuple[IntegrationReviewLink, ...]:
        rows = self._connection.execute(
            """SELECT i.*, r.snapshot_id FROM integration_review_links i
               JOIN round_inputs r USING (round_id)
               WHERE i.integration_id = ? ORDER BY i.rowid""",
            (integration_id,),
        ).fetchall()
        return tuple(_link(row) for row in rows)

    def load_integration_acceptance(
        self, integration_id: str
    ) -> IntegrationAcceptance | None:
        row = self._connection.execute(
            "SELECT payload FROM integration_acceptances WHERE integration_id = ?",
            (integration_id,),
        ).fetchone()
        if row is None:
            return None
        value = json.loads(row["payload"])
        value["candidate"] = IntegrationCandidate(**value["candidate"])
        return IntegrationAcceptance(**value)

    def unresolved_behavior(
        self,
        integration_id: str,
        round_id: str,
        purpose: Literal["history", "decision"] = "history",
    ) -> BehaviorReview | None:
        # A new plan can change eligibility, but cannot prevent a user
        # reading the previous result or supplying its missing evidence.
        lookup = None
        if (
            purpose == "decision"
            and self.load_integration_acceptance(integration_id) is None
        ):
            lookup = self.acceptance_plan
        return read_unresolved_behavior(
            self, integration_id, round_id, lookup_plan=lookup
        )

    def require_resolved_behavior(self, integration_id: str, round_id: str) -> None:
        pending = self.unresolved_behavior(integration_id, round_id, "decision")
        if pending is not None:
            raise UnresolvedBehaviorError(pending.round_id, pending.inherited_from)

    def _require_unaccepted(self, integration_id: str) -> None:
        if self.load_integration_acceptance(integration_id) is not None:
            raise ValueError("integration already has an immutable acceptance receipt")

    def integration_review_checkpoint(self, round_id: str) -> str:
        with self._connection:
            self._connection.execute("BEGIN")
            return read_integration_review_checkpoint(self, round_id)

    def require_current_review_authority(
        self, record: IntegrationRecord, link: IntegrationReviewLink
    ) -> Path:
        """Recheck mutable prerequisites outside the pinned round, including in a write."""
        registration = self.acceptance_plan(record.integration_id)
        if registration is not None:
            self.require_inherited_probes(record.integration_id, registration["plan"])
        self.require_confirmation_decisions(record)
        return integration_review_directory(link)

    def accept_integration(
        self, record: IntegrationRecord, receipt: IntegrationAcceptance
    ) -> None:
        integration_id = record.integration_id
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            self._require_unaccepted(integration_id)
            self.require_current_integration_revision(integration_id)
            if (
                self.load_integration(integration_id) != record
                or receipt.integration_id != integration_id
                or receipt.target_ref != record.target_ref
                or receipt.target_baseline != record.target_baseline
                or receipt.candidate != record.result
            ):
                raise ValueError("acceptance does not identify the fixed integration")
            require_current_integration_test(
                self, integration_id, receipt.test_attempt, receipt.test_evidence_hash
            )
            reviews = self.integration_reviews(integration_id)
            if not reviews or (
                reviews[-1].round_id,
                reviews[-1].test_attempt,
                reviews[-1].snapshot_id,
            ) != (
                receipt.review_round_id,
                receipt.test_attempt,
                receipt.snapshot_id,
            ):
                raise ValueError("acceptance requires the current integration review")
            raw = self._checked_review_payload(
                record,
                receipt.snapshot_id,
                receipt.test_attempt,
                receipt.test_evidence_hash,
            )
            if behavior_verdict(raw.get("behavior_evidence")) is not True:
                raise ValueError(
                    "acceptance requires passing behavior on the current test evidence"
                )
            self.require_resolved_behavior(integration_id, receipt.review_round_id)
            state = self._executed_round(receipt.review_round_id, kind="review")
            reports = _review_reports(state, raw)
            # A checkpoint proves identity, not approval. Cross-confirmation cannot
            # waive a blocker, even when another seat disagrees with it.
            if state.snapshot_id != receipt.snapshot_id or any(
                finding["severity"] in BLOCKING_SEVERITIES
                for report in reports.values()
                for finding in report["findings"]
            ):
                raise ValueError("acceptance requires a ready review")
            if self.acceptance_required(integration_id):
                active = self.acceptance_plan(integration_id)
                gate = raw.get("acceptance_evidence")
                if (
                    not active
                    or not isinstance(gate, dict)
                    or task_execution_json(gate.get("plan"))
                    != task_execution_json(active["plan"])
                    or gate.get("plan_sha256") != task_execution_hash(active["plan"])
                    or gate.get("passed") is not True
                ):
                    raise ValueError(
                        "acceptance requires the current registered and verified behavioral criteria"
                    )
                from multi_agent.core.acceptance_assessment import adjudicate

                reviewed = adjudicate(
                    gate,
                    reports,
                    (s.config.key for s in state.seats),
                    behavior_evidence=cast(
                        dict[str, Any] | None, raw.get("behavior_evidence")
                    ),
                )
                if not reviewed["passed"]:
                    raise ValueError(
                        "acceptance requires independent coverage of each original criterion"
                    )
            if (
                read_integration_review_checkpoint(self, receipt.review_round_id)
                != receipt.review_checkpoint_hash
            ):
                raise ValueError(
                    "integration review evidence changed before acceptance"
                )
            self.require_current_review_authority(record, reviews[-1])
            self._connection.execute(
                "INSERT INTO integration_acceptances VALUES (?, ?, ?, ?)",
                (
                    integration_id,
                    receipt.acceptance_id,
                    receipt.review_round_id,
                    task_execution_json(receipt),
                ),
            )

    def has_integration_rework(self) -> bool:
        return (
            int(self._connection.execute("PRAGMA user_version").fetchone()[0])
            >= _REWORK_SCHEMA
        )

    def integration_rework_parent(self, integration_id: str) -> str | None:
        """The incoming repair survives a later reservation by the same member."""
        if not self.has_integration_rework():
            return None
        row = self._connection.execute(
            "SELECT source_id FROM integration_reworks WHERE child_id = ?",
            (integration_id,),
        ).fetchone()
        return str(row["source_id"]) if row is not None else None

    def integration_ancestry(self, integration_id: str) -> tuple[str, ...]:
        ancestors = [integration_id]
        while True:
            parent = self.integration_parent(ancestors[-1])
            if parent is None:
                parent = self.integration_rework_parent(ancestors[-1])
                if parent is None:
                    return tuple(ancestors)
            ancestors.append(parent)

    def _lineage_rework(self, integration_id: str) -> sqlite3.Row | None:
        root = self.integration_ancestry(integration_id)[-1]
        return cast(
            sqlite3.Row | None,
            self._connection.execute(
                "SELECT * FROM integration_reworks WHERE lineage_id = ? ORDER BY rowid DESC LIMIT 1",
                (root,),
            ).fetchone(),
        )

    def superseding_integration(self, integration_id: str) -> str | None:
        """A later unfinished repair does not undo a published revision."""
        ancestors = self.integration_ancestry(integration_id)
        row = self._connection.execute(
            "SELECT child_id FROM integration_reworks WHERE lineage_id=? AND child_id IS NOT NULL ORDER BY rowid DESC LIMIT 1",
            (ancestors[-1],),
        ).fetchone()
        if row is None or row["child_id"] in ancestors:
            return None
        return str(row["child_id"])

    def require_current_integration_revision(self, integration_id: str) -> None:
        superseded = self.superseding_integration(integration_id)
        if superseded is not None:
            raise ValueError(f"integration was superseded by revision {superseded}")

    def integration_rework(self, integration_id: str) -> dict[str, Any] | None:
        row = self._connection.execute(
            "SELECT * FROM integration_reworks WHERE source_id = ?", (integration_id,)
        ).fetchone() or self._lineage_rework(integration_id)
        if row is None:
            return None
        result = row["result_payload"]
        return {
            "rework_id": row["rework_id"],
            "lineage_id": row["lineage_id"],
            "source_id": row["source_id"],
            "child_id": row["child_id"],
            "request": json.loads(row["request_payload"]),
            "result": json.loads(result) if result is not None else None,
            "late_results": json.loads(row["late_results"]),
        }

    def integration_repair_for_rebase(
        self,
        integration_id: str,
    ) -> (
        tuple[
            IntegrationRecord,
            IntegrationRecord,
            IntegrationMember,
            IntegrationRepairDelta,
        ]
        | None
    ):
        self.require_current_integration_revision(integration_id)
        root = self.integration_ancestry(integration_id)[-1]
        activity = self._connection.execute(
            "SELECT * FROM integration_reworks WHERE lineage_id=? AND child_id IS NOT NULL ORDER BY rowid DESC LIMIT 1",
            (root,),
        ).fetchone()
        if activity is None:
            return None
        data = json.loads(activity["result_payload"])["delta"]
        return (
            self.load_integration(activity["source_id"]),
            self.load_integration(activity["child_id"]),
            _decode_member(json.loads(activity["request_payload"])["member"]),
            IntegrationRepairDelta(
                data["base"], data["commit"], data["tree"], tuple(data["paths"])
            ),
        )

    def prior_repair_steps(
        self, integration_id: str
    ) -> Iterator[
        tuple[
            IntegrationRecord,
            IntegrationRecord,
            IntegrationMember,
            IntegrationRepairDelta,
        ]
    ]:
        """Return chronologically earlier approved deltas when rebuilding all original members."""
        root = self.integration_ancestry(integration_id)[-1]
        rows = self._connection.execute(
            "SELECT source_id, child_id, request_payload, result_payload FROM integration_reworks "
            "WHERE lineage_id = ? AND child_id IS NOT NULL ORDER BY rowid",
            (root,),
        ).fetchall()
        for row in rows[:-1]:
            data = json.loads(row["result_payload"])["delta"]
            yield (
                self.load_integration(row["source_id"]),
                self.load_integration(row["child_id"]),
                _decode_member(json.loads(row["request_payload"])["member"]),
                IntegrationRepairDelta(
                    data["base"], data["commit"], data["tree"], tuple(data["paths"])
                ),
            )

    def candidate_confirmed_reviews(self, record: IntegrationRecord) -> tuple[str, ...]:
        if not isinstance(record.result, IntegrationCandidate):
            return ()
        rows = self._connection.execute(
            """SELECT i.integration_id, i.round_id FROM integration_review_links i
               JOIN integrations s USING (integration_id)
               JOIN round_inputs c ON c.parent_round_id = i.round_id
               WHERE s.repository = ? AND s.candidate_tree = ?
               ORDER BY i.rowid""",
            (record.repository, record.result.tree),
        ).fetchall()
        if not rows:
            return ()
        root = self.integration_ancestry(record.integration_id)[-1]
        # Only de-duplicate lookups. Preserve every round in its original order.
        origins = {record.integration_id: root}
        for row in rows:
            identifier = row["integration_id"]
            if identifier not in origins:
                origins[identifier] = self.integration_ancestry(identifier)[-1]
        related = confirmation_roots(
            self, root, set(origins.values()), self.integration_ancestry
        )
        return tuple(
            str(row["round_id"])
            for row in rows
            if origins[row["integration_id"]] in related
        )

    def _executed_round(self, identifier: str, *, kind: str) -> RoundState:
        state = self._read_round(identifier)
        require_executed_seats(
            state,
            self._read_history(identifier),
            self.load_execution(identifier),
            kind=kind,
        )
        return state

    def require_confirmation_decisions(self, record: IntegrationRecord) -> None:
        """Read on the caller's connection, including inside the acceptance transaction."""
        for review_id in self.candidate_confirmed_reviews(record):
            confirmation_id = self.confirmation_for(review_id)
            assert confirmation_id is not None
            try:
                review = self._executed_round(review_id, kind="review")
                confirmation = self._executed_round(
                    confirmation_id, kind="confirmation"
                )
                reports = _review_reports(
                    review, self.load_snapshot(review.snapshot_id)
                )
                if not confirmation_resolved(review, confirmation, reports):
                    raise ValueError(
                        f"integration confirmation for {review_id} still requires resolution"
                    )
            except ValueError as error:
                raise UnresolvedConfirmationError(
                    confirmation_id, str(error)
                ) from error

    def _check_rework_source(
        self, record: IntegrationRecord, request: IntegrationReworkRequest
    ) -> None:
        identifier = record.integration_id
        self._require_unaccepted(identifier)
        if (
            self.load_integration(identifier) != record
            or request.integration_id != identifier
        ):
            raise ValueError("rework does not identify the fixed integration")
        require_current_integration_test(
            self, identifier, request.test_attempt, request.test_evidence_hash
        )
        links = self.integration_reviews(identifier)
        if not links or (
            links[-1].round_id,
            links[-1].test_attempt,
            links[-1].snapshot_id,
        ) != (request.review_round_id, request.test_attempt, request.snapshot_id):
            raise ValueError("rework requires the current integration review")
        self._checked_review_payload(
            record,
            request.snapshot_id,
            request.test_attempt,
            request.test_evidence_hash,
        )
        if (
            read_integration_review_checkpoint(self, request.review_round_id)
            != request.review_checkpoint_hash
        ):
            raise ValueError("integration review evidence changed before rework")
        if request.member not in record.members:
            raise ValueError("rework owner is outside the fixed integration")
        self._check_current_member(request.member)

    def reserve_integration_rework(
        self,
        record: IntegrationRecord,
        request: IntegrationReworkRequest,
        *,
        continue_current: bool = False,
    ) -> None:
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            self._check_rework_source(record, request)
            prior = self._lineage_rework(record.integration_id)
            if continue_current:
                if prior is None or prior["child_id"] != record.integration_id:
                    raise ValueError(
                        "continued repair requires the current rejected child, once per source"
                    )
                previous = json.loads(prior["request_payload"])
                if previous["member"] != task_execution_value(
                    request.member
                ) or previous["requested_actor"] != task_execution_value(
                    request.requested_actor
                ):
                    raise ValueError(
                        "continued repair must preserve the original frozen member and actor"
                    )
            else:
                transitions.reserve_integration_rework(
                    prior["rework_id"] if prior is not None else None
                )
            self._connection.execute(
                """INSERT INTO integration_reworks (
                    rework_id, lineage_id, source_id, review_round_id, request_payload
                ) VALUES (?, ?, ?, ?, ?)""",
                (
                    request.rework_id,
                    self.integration_ancestry(record.integration_id)[-1],
                    record.integration_id,
                    request.review_round_id,
                    task_execution_json(request),
                ),
            )

    def finish_integration_rework(
        self,
        record: IntegrationRecord,
        request: IntegrationReworkRequest,
        outcome: dict[str, Any],
        child: IntegrationRecord | None = None,
    ) -> Disposition:
        with self._connection:
            self._connection.execute("BEGIN IMMEDIATE")
            row = self._connection.execute(
                "SELECT * FROM integration_reworks WHERE rework_id = ? AND source_id = ?",
                (request.rework_id, record.integration_id),
            ).fetchone()
            if (
                row is None
                or row["rework_id"] != request.rework_id
                or row["request_payload"] != task_execution_json(request)
            ):
                raise ValueError("rework completion does not match its reservation")
            payload = task_execution_json(outcome)
            disposition = transitions.finish_integration_rework(
                row["result_payload"] is not None
            )
            if disposition == Disposition.HISTORY_ONLY:
                self._connection.execute(
                    """UPDATE integration_reworks SET late_results = json_insert(late_results, '$[#]', json(?))
                       WHERE rework_id = ?""",
                    (payload, request.rework_id),
                )
                return disposition
            if child is not None:
                self._check_rework_source(record, request)
                if (
                    outcome["status"] != "succeeded"
                    or outcome["process_stopped"] is not True
                    or not isinstance(record.result, IntegrationCandidate)
                    or not isinstance(child.result, IntegrationCandidate)
                    or outcome["delta"]["base"] != record.result.commit
                    or outcome["delta"]["commit"] != child.result.commit
                    or outcome["delta"]["tree"] != child.result.tree
                    or (
                        child.repository,
                        child.target_ref,
                        child.target_baseline,
                        child.members,
                    )
                    != (
                        record.repository,
                        record.target_ref,
                        record.target_baseline,
                        record.members,
                    )
                ):
                    raise ValueError(
                        "rework result does not match its frozen child integration"
                    )
                self._insert_integration(child)
            self._connection.execute(
                """UPDATE integration_reworks SET result_payload = ?, process_stopped = ?, child_id = ?
                   WHERE rework_id = ?""",
                (
                    payload,
                    outcome["process_stopped"],
                    child.integration_id if child else None,
                    request.rework_id,
                ),
            )
            return disposition
