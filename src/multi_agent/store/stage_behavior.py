"""Recognize repetitions of the same delegated work, independently of branch names."""

import json
import sqlite3
from collections import deque
from collections.abc import Callable, Iterable, Iterator, Sequence
from typing import Any

from multi_agent.core.planning_events import PlanningSplitValidated
from multi_agent.core.task_execution import task_execution_json

from .task_review_store import TaskReviewStore


def rebase_sources(
    store: TaskReviewStore, integration_id: str, *, through_rework: bool = False
) -> Iterator[sqlite3.Row]:
    """Trace rebuilds, crossing a repair only to establish stage membership."""
    db = store._connection
    # The delegated-stage schema includes rework records. An ordinary rebase
    # lookup must still work on older archives and stop at the repaired tree.
    repairs = (
        """UNION
           SELECT w.source_id FROM integration_reworks w
           JOIN parents ON parents.id = w.child_id"""
        if through_rework
        else ""
    )
    return db.execute(
        f"""WITH RECURSIVE parents(id) AS (
               SELECT ?
               UNION
               SELECT r.source_id FROM integration_rebases r
               JOIN parents ON parents.id = r.integration_id
               {repairs}
           )
           SELECT p.integration_id, p.target_baseline, c.candidate_commit,
                  p.candidate_tree = c.candidate_tree AS same_tree
           FROM parents
           JOIN integrations p ON p.integration_id = parents.id
           JOIN integrations c ON c.integration_id = ?
           WHERE p.integration_id != c.integration_id
             AND p.repository = c.repository AND p.target_ref = c.target_ref
             AND p.members_payload = c.members_payload""",
        (integration_id, integration_id),
    )


def _stage_baseline(
    store: TaskReviewStore,
    members: list[dict[str, Any]],
    repository: str,
) -> str | None:
    if not members:
        return None
    # One planning run identifies at most one leaf. Read *all* current leaves
    # before comparing, including any whose tasks have not been bound yet.
    rows = store._connection.execute(
        """SELECT s.stage_run_id, s.execution_baseline, s.planning_run_id AS split_id, l.card_id,
                  l.planning_run_id, p.bound_task_run_id
           FROM project_stage_leaves seed
           JOIN project_stage_runs s USING (stage_run_id)
           JOIN project_plans x USING (plan_id)
           JOIN project_goals g USING (goal_id)
           JOIN projects j USING (project_id)
           JOIN project_stage_leaves l USING (stage_run_id)
           JOIN planning_runs p ON p.run_id = l.planning_run_id
           WHERE seed.planning_run_id = ? AND s.mode = 'delegate'
             AND j.git_common_dir = ?
             AND l.revision = (SELECT MAX(revision) FROM project_stage_leaves
                               WHERE stage_run_id = l.stage_run_id AND card_id = l.card_id)""",
        (members[0]["planning_run_id"], repository),
    ).fetchall()
    if (
        not rows
        or len(rows) != len(members)
        or {(r["planning_run_id"], r["bound_task_run_id"]) for r in rows}
        != {(m["planning_run_id"], m["task_run_id"]) for m in members}
    ):
        return None

    # A split can have cards that haven't even started. A continued stage
    # selects just its contracted card from the archived split.
    split = store._read_planning(rows[0]["split_id"])
    if split.planning_input.scratch_workspace_id is not None:
        return None
    cards = {row["card_id"] for row in rows}
    baseline = str(rows[0]["execution_baseline"])
    if continued := store.continued_member(rows[0]["stage_run_id"]):
        return baseline if cards == {continued["card_id"]} else None
    draft = split.current("draft")
    if draft:
        for event in draft.events:
            if isinstance(event, PlanningSplitValidated):
                return baseline if cards == {card.id for card in event.cards} else None
    return None


def stage_peers(store: TaskReviewStore, integration_id: str) -> Iterator[str]:
    """Yield other integrations of this exact stage at the same baseline."""
    db = store._connection
    if db.execute("PRAGMA user_version").fetchone()[0] < 11:
        return
    # A complete match shares one stage even if its first leaf differs.
    # Start with that lookup so standalone tasks avoid scanning integrations.
    rows = db.execute(
        """SELECT c.repository, c.target_baseline, c.members_payload,
                  p.integration_id, p.members_payload AS other
           FROM integrations c
           JOIN project_stage_leaves seed
             ON seed.planning_run_id = json_extract(c.members_payload, '$[0].planning_run_id')
           CROSS JOIN integrations p
             ON p.repository = c.repository AND p.target_baseline = c.target_baseline
             AND p.candidate_tree = c.candidate_tree AND p.integration_id != c.integration_id
           JOIN project_stage_leaves other_leaf
             ON other_leaf.planning_run_id = json_extract(p.members_payload, '$[0].planning_run_id')
             AND other_leaf.stage_run_id = seed.stage_run_id
           WHERE c.integration_id = ? ORDER BY p.rowid""",
        (integration_id,),
    )
    # When both targets moved, require *both* to trace back to the stage.
    # An independent create from a different baseline is not a repetition.
    baseline = None
    expected: list[str] = []
    for row in rows:
        if baseline is None:
            members = json.loads(row["members_payload"])
            baseline = _stage_baseline(store, members, row["repository"])
            if baseline is None:
                return
            if row["target_baseline"] != baseline and not any(
                p["target_baseline"] == baseline
                for p in rebase_sources(store, integration_id, through_rework=True)
            ):
                return
            expected = sorted(map(task_execution_json, members))
        if (
            row["other"] != row["members_payload"]
            and sorted(map(task_execution_json, json.loads(row["other"]))) != expected
        ):
            continue
        peer = row["integration_id"]
        if row["target_baseline"] == baseline or any(
            p["target_baseline"] == baseline
            for p in rebase_sources(store, peer, through_rework=True)
        ):
            yield peer


def confirmation_roots(
    store: TaskReviewStore,
    root: str,
    targets: set[str],
    ancestors: Callable[[str], Sequence[str]],
) -> set[str]:
    """Connect explicit lineages when an exact stage match joins them.

    A dispute on the same tree applies to the entire lineage, including a
    receipt issued before two rebuilds first coincided. This is deliberately
    separate from the one-way inheritance of probes and observations.
    """
    db = store._connection
    roots = {root}
    remaining = targets - roots
    if not remaining or db.execute("PRAGMA user_version").fetchone()[0] < 11:
        return roots
    pending = [root]
    checked: set[str] = set()
    while pending:
        rows = db.execute(
            """WITH RECURSIVE family(id) AS (
                   SELECT ?
                   UNION
                   SELECT b.integration_id FROM integration_rebases b
                   JOIN family ON b.source_id = family.id
                   UNION
                   SELECT w.child_id FROM integration_reworks w
                   JOIN family ON w.source_id = family.id WHERE w.child_id IS NOT NULL
               )
               SELECT id FROM family""",
            (pending.pop(),),
        )
        for (identifier,) in rows:
            if identifier in checked:
                continue
            checked.add(identifier)
            # A complete peer group shares one baseline, tree and member set.
            # Scan the group once, but still follow every new lineage.
            for peer in stage_peers(store, identifier):
                if peer in checked:
                    continue
                checked.add(peer)
                parent = ancestors(peer)[-1]
                if parent not in roots:
                    roots.add(parent)
                    remaining.discard(parent)
                    if not remaining:
                        return roots
                    pending.append(parent)
    return roots


def repeated_stages(
    store: TaskReviewStore,
    sources: Sequence[str],
    ancestors: Callable[[str], Iterable[str]],
) -> Iterator[str]:
    """Follow repetitions and their own predecessors, never their successors."""
    seen = set(sources)
    pending = deque(sources)
    while pending:
        for peer in stage_peers(store, pending.popleft()):
            if peer in seen:
                continue
            seen.add(peer)
            yield peer
            # A peer can have passed through a baseline this path skipped.
            # Its own peers are already in the same group, so only newly
            # discovered predecessors need another group lookup.
            for parent in ancestors(peer):
                if parent not in seen:
                    seen.add(parent)
                    pending.append(parent)
                    yield parent
