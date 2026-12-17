"""Reading one task should not reconstruct seats for unrelated reviews."""

import pytest
import test_web_workspace as web
from test_task_store import create

from multi_agent.cli import task_cli
from multi_agent.core.state import RoundState, SeatConfig, SeatState
from multi_agent.store.task_review_store import TaskReviewStore
from multi_agent.web import server

repository = web.repository


def _round(store, key, *, task="run", kind="executed_task_review", parent=None):
    snapshot = "input-" + (parent or key)
    if not parent:
        source = {"task_run_id": task} if task else {}
        store.save_snapshot(
            snapshot,
            {
                "kind": kind,
                "executed_suite": {"prepared": {"checkout": {"input": source}}},
            },
        )
    seats = (SeatState(SeatConfig("first", "codex", "model", "high")),)
    store.create_review(
        key, RoundState(snapshot, "version", seats), {}, parent_round_id=parent
    )


def test_task_view_keeps_round_order_without_reading_foreign_seats(
    tmp_path, monkeypatch
):
    database = tmp_path / "reviews.db"
    with TaskReviewStore(database) as store:
        create(store)
        _round(store, "first")
        _round(store, "unrelated", task="other")
        _round(store, "second")
        _round(store, "other-kind", kind="executed_integration_review")
        _round(store, "confirm", parent="first")
        _round(store, "unrelated-confirm", parent="unrelated")
        _round(store, "later")
    original = database.read_bytes()
    monkeypatch.setattr(
        task_cli, "view_task_review", lambda db, key, history: (key, history)
    )
    with TaskReviewStore.open_readonly(database) as store:
        queries = []
        store._connection.set_trace_callback(queries.append)
        view = task_cli._task_view(store, database, "run", True)
    assert view["reviews"] == [
        (name, True) for name in ("first", "second", "confirm", "later")
    ]
    assert database.read_bytes() == original
    assert not [q for q in queries if "FROM seats " in q and "unrelated" in q]


def test_task_view_does_not_silently_omit_a_review_with_no_task_binding(tmp_path):
    database = tmp_path / "reviews.db"
    with TaskReviewStore(database) as store:
        create(store)
        _round(store, "missing", task=None)
    with pytest.raises(KeyError, match="task_run_id"):
        task_cli.view_task(database, task_run_id="run")


@pytest.mark.parametrize("related", [False, True])
def test_concurrent_rounds_only_conflict_if_the_task_keeps_changing(
    tmp_path, monkeypatch, repository, related
):
    database = tmp_path / "reviews.db"
    with TaskReviewStore(database) as store:
        create(store)
        _round(store, "first")

    seen = []
    original = TaskReviewStore.task_review_candidates

    def interleave(store, task):
        candidates = original(store, task)
        seen.append(candidates)
        with TaskReviewStore(database) as writer:
            _round(writer, f"later-{len(seen)}", task=task if related else "other")
        return candidates

    monkeypatch.setattr(TaskReviewStore, "task_review_candidates", interleave)
    monkeypatch.setattr(task_cli, "view_task_review", lambda db, key, history: key)

    def read(*_):
        return task_cli.view_task(database, task_run_id="run")

    monkeypatch.setattr(server, "read_resource", read)
    with web._serve(repository, tmp_path / "service", {}) as service:
        status, body = web._request(service, "GET", "/api/resources/task/run")
    if related:
        assert status == 409
        assert body["error"]["code"] == "task_changed"
        assert "retry" in body["error"]["message"]
    else:
        assert status == 200 and body["reviews"] == ["first"]
    assert seen == [("first",), ("first", "later-1") if related else ("first",)]


def test_unrelated_commit_does_not_retry_a_task_without_reviews(tmp_path, monkeypatch):
    database = tmp_path / "reviews.db"
    with TaskReviewStore(database) as store:
        create(store)
    original = TaskReviewStore.task_review_candidates
    seen = []

    def interleave(store, task):
        candidates = original(store, task)
        seen.append(task)
        with TaskReviewStore(database) as writer:
            _round(writer, f"other-{len(seen)}", task="other")
        return candidates

    monkeypatch.setattr(TaskReviewStore, "task_review_candidates", interleave)
    assert task_cli.view_task(database, task_run_id="run")["reviews"] == []
    assert seen == ["run"]
