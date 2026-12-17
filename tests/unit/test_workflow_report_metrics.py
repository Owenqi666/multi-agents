"""Read-only comparisons of the formal ledger, native slots and queue clock."""

import json
import os

import pytest
import test_workflow_grade_recovery as recovery
import test_workflow_owner_delivery as owner

arm = owner.arm
submissions = recovery.submissions


def wire(logs, session="measured"):
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / ("codex-" + "c" * 32 + ".jsonl")
    messages = [
        ("send", {"id": 1, "method": "thread/start"}),
        ("recv", {"id": 1, "result": {"thread": {"id": session}}}),
        ("send", {"id": 2, "method": "turn/start", "params": {"threadId": session}}),
        ("recv", {"id": 2, "result": {"turn": {"id": "turn"}}}),
        (
            "recv",
            {
                "method": "thread/tokenUsage/updated",
                "params": {
                    "turnId": "turn",
                    "threadId": session,
                    "tokenUsage": {
                        "total": {
                            "inputTokens": 10,
                            "cachedInputTokens": 6,
                            "outputTokens": 3,
                            "totalTokens": 13,
                        }
                    },
                },
            },
        ),
        (
            "recv",
            {
                "method": "turn/completed",
                "params": {
                    "threadId": session,
                    "turn": {"id": "turn", "status": "completed"},
                },
            },
        ),
    ]
    path.write_text(
        "".join(
            json.dumps({"seq": i, "kind": kind, "message": msg, "t": i}) + "\n"
            for i, (kind, msg) in enumerate(messages, 1)
        )
    )
    return path


@pytest.fixture
def measured(arm, submissions):
    a = arm
    arena = a.root / "trusted/cases" / a.row()["case_id"] / "arenas.json"
    a.cohort.save(
        arena,
        {
            **a.cohort.read(arena),
            "arms": {"W": str(a.repo), "S": str(a.repo)},
            "problem_sha256": a.cohort.digest(a.job["problem_statement"].encode()),
        },
    )
    goal = a.private / "product/project-owners" / ("goal-" + "a" * 32)
    a.native = wire(goal / "run-1/logs")
    a.other = wire(goal / "review-1/logs", "review")
    sha = owner.commit(a.cohort, a.repo, "source", "new source\n")
    a.delivery.publish_whole_task(a.job, **owner.owner(a, 1, sha))
    a.batch.finalize(a.root, a.row(), a.db)
    owner.write_score(a)
    a.batch.grade(a.root, a.row(), a.db)
    assert not submissions
    a.usage = a.folder / "usage.json"
    a.terminal = a.folder / "terminal.json"
    return a


def comparison(a):
    doc = a.report.build(a.root)
    json.dumps(doc, allow_nan=False)
    a.report.markdown(doc)
    row = doc["rows"][a.row()["idx"]]
    assert row["scoreable"] and row["protocol_resolved"] is True
    return row, doc["summary"]["W"]


def test_report_preserves_matching_raw_counts_without_inventing_a_price(measured):
    a = measured
    v = a.cohort.read(a.usage)
    v["sessions"].reverse()
    a.cohort.save(a.usage, v)
    row, result = comparison(a)
    assert not row["integrity_errors"]
    assert (
        result["wall_seconds"]["complete_total"]
        == a.row()["ended"] - a.row()["started"]
    )
    assert result["providers"]["codex"]["total"]["complete_total"] == 26
    assert result["providers"]["codex"]["fresh_input"]["complete_total"] is None
    for provider in result["providers"].values():
        assert provider["client_estimated_usd"]["complete_total"] is None
        assert provider["actual_billed_usd"] is None


def _terminal_cohort(a):
    from native_usage import summarize

    # Keep the real registration and exporter. Other arms have a single
    # measured session each and deliberately deliver no patch.
    a.db.execute("UPDATE attempts SET phase='missing_score' WHERE phase='waiting'")
    a.db.commit()
    cases = a.cohort.active_protocol(a.root)["case_order"]
    for side in "WSO":
        instances = []
        for item in cases:
            identifier = item["instance_id"]
            instances.append(
                {
                    "instance_id": identifier,
                    "repository": str(a.repo),
                    "baseline": a.job["baseline"],
                }
            )
            folder = a.root / "runs" / item["case"] / side
            if folder == a.folder:
                continue
            state = folder / "state"
            logs = (
                "workbench-run/product/logs/projects" if side == "W" else "direct/logs"
            )
            wire(state / logs, item["case"] + side)
            a.cohort.save(folder / "job.json", {"arm": side, "state_dir": str(state)})
            a.cohort.save(folder / "usage.json", summarize(state, side))
            (folder / "predictions.jsonl").write_text(
                json.dumps(
                    {"instance_id": identifier, "model_patch": "", "success": False}
                )
                + "\n"
            )
        a.cohort.save(a.root / "manifests" / (side + ".json"), instances)
    return len(cases) * 3 - 1


@pytest.mark.parametrize(
    "damage", ["session", "total", "absent", "stale", "lost_dispatch", "intact"]
)
def test_closeout_and_report_use_the_same_session_evidence(measured, damage):
    import closeout

    a = measured
    others = _terminal_cohort(a)
    original = a.cohort.read(a.usage)
    if damage == "session":
        original["sessions"][0]["complete_counts"]["total"] = 888
        original["totals"]["codex"]["total"].update(
            known_subtotal=901, complete_total=901
        )
    if damage == "total":
        original["totals"]["codex"]["total"].update(
            known_subtotal=888, complete_total=888
        )
    if damage == "absent":
        a.usage.unlink()
    else:
        a.cohort.save(a.usage, original)
    if damage in ("stale", "lost_dispatch"):
        first = a.cohort.read(a.folder / "first-native-request.json")["native"]
        for path in (a.native, a.other):
            if (str(path) == first) == (damage == "lost_dispatch"):
                path.unlink()
        assert a.native.exists() != a.other.exists()
    completed = a.row()
    selected = a.report.cell(a.root, completed, a.ident)
    assert selected["official"]["resolved"] is True
    if damage == "lost_dispatch":
        assert selected["protocol_resolved"] is None
    else:
        assert selected["protocol_resolved"] is True
    valid = damage in ("intact", "total")
    assert bool(selected["usage"]) is valid
    closeout.build(a.root)
    ledger = a.cohort.read(a.root / "exports/physical-ledger.json")
    measured_total = ledger["by_provider"]["codex"]["total"]
    assert measured_total["known_subtotal"] == others * 13 + (26 if valid else 0)
    assert measured_total["complete_total"] == ((others + 2) * 13 if valid else None)
    assert ledger["actual_billed_usd"] is None
    if damage == "intact":
        assert not ledger.get("usage_errors")
    else:
        (error,) = ledger["usage_errors"]
        assert error["arm"] == "W" and error["case"] == completed["case_id"]
        assert error["errors"]
    assert a.row() == completed
    assert (a.root / "exports/W/predictions.jsonl").is_file()


def test_closeout_rejects_duplicate_physical_sessions(measured):
    import closeout
    from native_usage import summarize

    a = measured
    _terminal_cohort(a)
    other = a.folder.parent / "S"
    wire(other / "state/direct/logs", "measured")
    a.cohort.save(other / "usage.json", summarize(other / "state", "S"))
    with pytest.raises(ValueError, match="Native session reused"):
        closeout.build(a.root)


def test_ledger_corruption_cannot_change_a_score_or_invent_cost(measured):
    a = measured
    original = a.usage.read_bytes()
    for problem in [
        "total",
        "session",
        "bool",
        "estimate",
        "duplicate",
        "empty",
        "missing",
        "partial",
        "array",
    ]:
        v = json.loads(original)
        s = v["sessions"][0]
        if problem == "total":
            v["totals"]["codex"]["total"].update(known_subtotal=888, complete_total=888)
        elif problem == "session":
            s["complete_counts"]["total"] = 777
        elif problem == "bool":
            s["terminal"] = 1
        elif problem == "estimate":
            s["client_estimate_usd"] = 0.125
        elif problem == "duplicate":
            v["sessions"].append(s)
        elif problem == "empty":
            v["sessions"].clear()
        a.cohort.save(a.usage, v)
        if problem == "missing":
            a.usage.unlink()
        elif problem == "partial":
            a.usage.write_bytes(b'{"sessions":')
        elif problem == "array":
            a.usage.write_bytes(b"[5]")
        before = a.usage.read_bytes() if a.usage.exists() else None
        row, result = comparison(a)
        provider = result["providers"]["codex"]
        assert row["integrity_errors"], problem
        assert provider["client_estimated_usd"]["complete_total"] is None
        assert provider["total"]["complete_total"] == (
            26 if problem == "total" else None
        )
        assert provider["total"]["known_subtotal"] == (26 if problem == "total" else 0)
        assert row["wall_seconds"] > 0
        assert before == (a.usage.read_bytes() if a.usage.exists() else None)


def test_native_slot_must_still_match_the_preserved_ledger(measured):
    a = measured
    original = a.other.read_bytes()
    extra = a.other.with_name("codex-" + "d" * 32 + ".jsonl")
    for problem in ("changed", "missing", "added", "link", "broken", "same-id"):
        if problem == "changed":
            a.other.write_bytes(original + b'{"kind":"end","t":7}\n')
        elif problem == "missing":
            a.other.unlink()
        elif problem == "added":
            extra.write_bytes(original.replace(b"review", b"unknown"))
        elif problem == "link":
            backup = a.root / "backup"
            a.other.rename(backup)
            a.other.symlink_to(backup)
        elif problem == "broken":
            a.other.write_bytes(original + b"invalid\n")
        else:
            extra.write_bytes(original + b'{"kind":"end","t":7}\n')
        row, result = comparison(a)
        assert row["integrity_errors"], problem
        assert result["providers"]["codex"]["total"]["complete_total"] is None
        extra.unlink(missing_ok=True)
        a.other.unlink(missing_ok=True)
        a.other.write_bytes(original)
    # A byte-for-byte carried log is the same physical session.
    extra.write_bytes(original)
    row, result = comparison(a)
    assert not row["integrity_errors"]
    assert result["providers"]["codex"]["total"]["complete_total"] == 26


def test_clock_and_reason_corruption_does_not_break_the_cohort(measured):
    a = measured
    terminal = a.cohort.read(a.terminal)
    for bad in [-8.75, True, "unavailable", None, 0.25, float("nan"), float("inf")]:
        a.terminal.write_text(json.dumps({**terminal, "delivery_wall_seconds": bad}))
        row, result = comparison(a)
        assert row["integrity_errors"], bad
        assert row["wall_seconds"] is None and result["observed_wall_median"] is None
        assert result["providers"]["codex"]["total"]["complete_total"] == 26
    a.batch.update(a.db, a.row(), cause=None)
    a.cohort.save(a.terminal, {**terminal, "reason": {"kind": "aborted"}})
    row, _ = comparison(a)
    assert row["integrity_errors"] and row["wall_seconds"] > 0


def test_public_clock_error_does_not_discard_a_test_verdict(measured):
    a = measured
    check = a.private / "whole-task/checks" / a.row()["candidate"] / "public.json"
    a.cohort.save(
        check,
        {
            "scope": "whole_task",
            "candidate": a.row()["candidate"],
            "status": "passed",
            "started_epoch": 6,
            "finished_epoch": 1,
        },
    )
    row, result = comparison(a)
    assert row["integrity_errors"]
    assert result["passed_public_tests"] == 1
    assert result["public_test_seconds"]["complete_total"] is None


def test_non_regular_public_and_native_sources_are_never_read(arm):
    from native_usage import transcripts

    a = arm
    root = a.private / "whole-task"
    root.mkdir()
    fake = a.root / "foreign.json"
    fake.write_text('{"status":"candidate_ready","attempts":[null]}')
    (a.private / "002-owner-run.json").symlink_to(fake)
    logs = a.private / "product/project-owners" / ("goal-" + "1" * 32) / "run-2/logs"
    logs.mkdir(parents=True)
    os.mkfifo(logs / ("codex-" + "1" * 32 + ".jsonl"))
    assert not list(transcripts(a.folder / "state"))
    assert a.report.tests_and_rework(a.folder, {}, "W", True) == ([], 0)
    public = root / "checks" / ("a" * 40) / "public.json"
    public.parent.mkdir(parents=True)
    public.symlink_to(fake)
    assert a.report.tests_and_rework(a.folder, {}, "W", True) == ([], 0)


def test_non_monotone_recorder_clock_cannot_supply_wall_time(arm):
    from native_usage import meter

    path = wire(arm.private / "logs")
    rows = [json.loads(line) for line in path.read_text().splitlines()]
    rows[2]["t"] = 0
    path.write_text("".join(json.dumps(v) + "\n" for v in rows))
    result = meter(path)
    assert result["complete_counts"]["total"] == 13
    assert result["recorded_seconds"] is None


@pytest.mark.parametrize("session", ["independent", "measured"])
def test_native_session_cannot_be_charged_to_two_arms(measured, session):
    a = measured
    direct = a.db.execute(
        "SELECT * FROM attempts WHERE case_id=? AND arm='S'", (a.row()["case_id"],)
    ).fetchone()
    folder = a.batch.path_for(a.root, direct)
    a.batch.update(
        a.db,
        direct,
        phase="running",
        started=a.row()["started"],
        deadline=a.row()["deadline"],
    )
    direct = a.db.execute(
        "SELECT * FROM attempts WHERE idx=?", (direct["idx"],)
    ).fetchone()
    job = {**a.job, "arm": "S", "state_dir": str(folder / "state")}
    job.pop("workflow_mode")
    a.cohort.save(folder / "job.json", job)
    wire(folder / "state/direct/logs", session)
    a.batch.finalize(a.root, direct, a.db)
    doc = a.report.build(a.root)
    assert doc["rows"][a.row()["idx"]]["protocol_resolved"] is True
    assert doc["rows"][direct["idx"]]["class"] == "no_delivery"
    for arm, idx, count in [("S", direct["idx"], 13), ("W", a.row()["idx"], 26)]:
        values = doc["summary"][arm]["providers"]
        if session == "independent":
            assert not doc["rows"][idx]["integrity_errors"]
            assert values["codex"]["total"]["complete_total"] == count
            assert values["claude"]["total"]["complete_total"] == (
                0 if arm == "S" else None
            )
        else:
            assert doc["rows"][idx]["integrity_errors"]
            assert values["codex"]["total"]["complete_total"] is None


def test_damaged_log_does_not_prevent_a_later_native_dispatch_or_seal(arm):
    a = arm
    arena = a.root / "trusted/cases" / a.row()["case_id"] / "arenas.json"
    a.cohort.save(
        arena,
        {
            **a.cohort.read(arena),
            "problem_sha256": a.cohort.digest(a.job["problem_statement"].encode()),
        },
    )
    goal = a.private / "product/project-owners" / ("goal-" + "a" * 32)
    damaged = wire(goal / "run-1/logs")
    damaged.write_bytes(b"not-json\n")
    wire(goal / "run-2/logs")
    sha = owner.commit(a.cohort, a.repo, "source", "new\n")
    a.delivery.publish_whole_task(a.job, **owner.owner(a, 1, sha))
    a.batch.finalize(a.root, a.row(), a.db)
    assert a.row()["phase"] == "sealed" and a.row()["candidate"] == sha
    cell = a.report.cell(a.root, a.row(), a.ident)
    assert cell["scoreable"] and cell["native_dispatch_confirmed"]
    assert cell["usage"] is None and cell["integrity_errors"]


def test_only_the_registered_driver_can_supply_a_native_session(arm):
    from native_usage import first_event, summarize

    a = arm
    state = a.folder / "state"
    wire(state / "direct/logs")
    first_event(a.folder, a.job)
    assert not (a.folder / "first-native-request.json").exists()
    assert not summarize(state, "W")["sessions"]
    wire(a.private / "product/logs/consultations", "advisor")
    assert [s["session_id"] for s in summarize(state, "W")["sessions"]] == ["advisor"]
    for side in "SO":
        assert [s["session_id"] for s in summarize(state, side)["sessions"]] == [
            "measured"
        ]


def test_damaged_driver_summary_preserves_only_the_registered_arm(arm):
    wire(arm.folder / "state/direct/logs", "unrelated")
    wire(arm.private / "product/logs/consultations", "advisor")
    (arm.folder / "delivery.json").write_bytes(b'{"calls":')
    arm.batch.finalize(arm.root, arm.row(), arm.db)
    ledger = arm.cohort.read(arm.folder / "usage.json")
    assert [s["session_id"] for s in ledger["sessions"]] == ["advisor"]
    assert ledger["totals"]["codex"]["total"]["complete_total"] == 13
    assert "acceptance" not in ledger


def test_review_lost_between_workbench_and_supervisor_leaves_only_subtotals(arm):
    from workbench_usage import collect_usage

    (arm.private / "whole-task").mkdir()
    product = arm.private / "product"
    goal = product / "project-owners" / ("goal-" + "a" * 32)
    wire(goal / "run-1/logs", "first")
    wire(goal / "review-1/logs", "feedback")
    wire(goal / "run-2/logs", "second")
    last = wire(goal / "review-2/logs", "approval")
    arm.cohort.save(arm.private / "usage.json", collect_usage(product))
    last.unlink()
    arm.batch.finalize(arm.root, arm.row(), arm.db)

    row = arm.report.cell(arm.root, arm.row(), arm.ident)
    supervisor = arm.cohort.read(arm.folder / "usage.json")
    for ledger in (supervisor, row["usage"]):
        total = ledger["totals"]["codex"]["total"]
        assert total["complete_total"] is None
        assert total["known_subtotal"] == 39 and total["missing_sessions"] == 1
        phase = ledger["acceptance"]["phases"]["whole_task_review"]
        tokens = phase["tokens"]["codex"]["total"]
        assert tokens["complete_total"] is None and tokens["known_subtotal"] == 13
    assert any("approval" in error for error in row["integrity_errors"])
