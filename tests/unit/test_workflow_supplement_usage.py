"""Formal and workbench meters must agree on the expense of an actual supplement."""

import json
from pathlib import Path


def test_supplement_uses_its_journal_and_never_recharges_a_copied_review(
    tmp_path, monkeypatch
):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[2] / "scripts/workflow_benchmark")
    )
    from native_usage import summarize
    from workbench_usage import collect_usage

    run = tmp_path / "workbench-run"
    product = run / "product"
    author = product / ("behavior-author-" + "1" * 32)
    parent = product / "review-stage-replay"
    selection = product / ("behavior-author-" + "3" * 32)
    review = product / ("review-stage-" + "4" * 32)

    def record(slot, name, *, complete=True):
        folder = slot / "logs"
        folder.mkdir(parents=True, exist_ok=True)
        rows = [
            {"kind": "requested", "model": "model", "effort": "high", "t": 1},
            {
                "kind": "spawn",
                "argv": ["claude", "--model", "model", "--effort", "high"],
                "t": 2,
            },
            {
                "kind": "recv",
                "message": {"type": "system", "subtype": "init", "session_id": name},
                "t": 4,
            },
        ]
        if complete:
            rows.append(
                {
                    "kind": "recv",
                    "t": 8,
                    "message": {
                        "type": "result",
                        "session_id": name,
                        "usage": {
                            "input_tokens": 5,
                            "cache_creation_input_tokens": 1,
                            "cache_read_input_tokens": 4,
                            "output_tokens": 2,
                        },
                    },
                }
            )
        p = folder / f"claude-{name * 32}.jsonl"
        p.write_text(
            "".join(json.dumps({**v, "seq": i}) + "\n" for i, v in enumerate(rows, 1))
        )
        return p

    record(author, "a")
    (author / "attempt.json").write_text("{}")
    source = record(parent, "b")
    parent_round = "2" * 32
    linked = source.parent / parent_round / source.name
    linked.parent.mkdir()
    source.rename(linked)
    source = linked
    record(selection, "c")
    (selection / "attempt.json").write_text("{}")
    record(review, "d", complete=False)
    (review / "logs" / source.name).write_bytes(source.read_bytes())
    attempt = run / "acceptance-supplements" / ("5" * 64) / "attempt.json"
    attempt.parent.mkdir(parents=True)
    attempt.write_text(
        json.dumps(
            {
                "selection_directory": str(selection),
                "review_directory": str(review),
                "started_epoch": 100,
                "parent_round": parent_round,
                "candidate": "commit",
            }
        )
    )
    for result in [summarize(tmp_path, "W"), collect_usage(product)]:
        assert len(result["sessions"]) == 4
        costs = result["acceptance"]
        assert costs["read_errors"] == []
        assert costs["supplement_attempts"][0]["wall_seconds"] is None
        phases = costs["phases"]
        for role in ["initial_selection", "integration_review", "supplement_selection"]:
            row = phases[role]
            assert len(row["sessions"]) == 1
            assert row["tokens"]["claude"]["total"]["complete_total"] == 12
            assert row["recorded_seconds"] == 7
        last = phases["supplement_review"]
        assert len(last["sessions"]) == 1 and last["recorded_seconds"] == 3
        assert last["tokens"]["claude"]["total"] == {
            "complete_total": None,
            "known_subtotal": 0,
            "missing_sessions": 1,
        }
    meta = json.loads(attempt.read_bytes())
    attempt.write_text(json.dumps({**meta, "finished_epoch": 120}))
    assert (
        summarize(tmp_path, "W")["acceptance"]["supplement_attempts"][0]["wall_seconds"]
        == 20
    )


def test_host_probe_clocks_count_processes_and_keep_replay_separate(
    tmp_path, monkeypatch
):
    import hashlib

    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[2] / "scripts/workflow_benchmark")
    )
    from native_usage import summarize
    from workbench_usage import collect_usage

    state = tmp_path / "state"
    run = state / "workbench-run"
    candidate = "a" * 40
    probe = "d" * 64

    def save(path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))

    def clock(raw, start, end, *, launcher="runner.py", code=0):
        return {
            "label": "behavior",
            "argv": [
                "python",
                launcher,
                "--repo",
                "/repo",
                "--candidate",
                candidate,
                "--output",
                str(raw),
            ],
            "start_epoch": start,
            "end_epoch": end,
            "exit_code": code,
        }

    def reference(raw):
        return {"candidate": candidate, "raw": str(raw), "probe_sha256": probe}

    raw = run / "behavior/3/probe.json"
    second = run / "behavior/4/probe.json"
    imported = tmp_path / "earlier-run/behavior/1/probe.json"
    unknown = run / "behavior/9/probe.json"
    selection = {
        "candidate": candidate,
        "integration_id": "iid",
        "observation": {
            "components": [reference(f) for f in [raw, second, imported, unknown]]
        },
    }
    for n in (1, 2):
        save(run / f"acceptance/iid/{n}/evidence.json", selection)
    for item in (raw, second, unknown):
        save(item, {"candidate": candidate, "passed": True})
    attempt = run / "acceptance-supplements/key/attempt.json"
    fresh = attempt.parent / "measurement/probe.json"
    save(fresh, {"candidate": candidate, "passed": None})
    root = run / "product"
    save(
        attempt,
        {
            "spec": {"sha256": probe},
            "integration_id": "iid",
            "parent_round": "0" * 32,
            "selection_directory": str(root / "select"),
            "review_directory": str(root / "review"),
            "candidate": candidate,
            "started_epoch": 6,
            "finished_epoch": 16,
            "phase": "completed",
        },
    )
    process = clock(fresh, 10, 12.5, code=2)
    process["raw_sha256"] = hashlib.sha256(fresh.read_bytes()).hexdigest()
    save(fresh.with_name("process.json"), process)
    calls = [
        {"label": "register-acceptance", "argv": ["register-acceptance", "iid"]},
        clock(raw, 0, 2),
        clock(second, 2, 3, launcher=str(run / "registered-public-command/run.py")),
        process,
    ]
    save(tmp_path / "delivery.json", {"calls": calls})
    for output in [collect_usage(root), summarize(state, "W")]:
        usage = output["acceptance"]
        assert usage["read_errors"] == []
        measurements = usage["host_measurements"]
        first = measurements["initial"]
        assert (
            len(first["processes"]),
            first["known_seconds"],
            first["total_seconds"],
            first["missing_clocks"],
        ) == (3, 3, None, 1)
        assert [row.get("operation") for row in first["processes"]] == [
            "public_probe",
            "registered_command_receipt_read",
            None,
        ]
        assert [row["raw"] for row in measurements["external_receipts"]] == [
            str(imported)
        ]
        added = measurements["supplement"]
        assert added["total_seconds"] == 2.5 and len(added["processes"]) == 1
        assert added["processes"][0]["exit_code"] == 2
        assert usage["supplement_attempts"][0]["wall_seconds"] == 10
    # An unreadable or unrelated clock cannot account for the missing probe.
    save(fresh.with_name("process.json"), {**process, "raw_sha256": "b" * 64})
    failed = collect_usage(root)["acceptance"]
    assert failed["host_measurements"]["supplement"]["total_seconds"] is None
    assert failed["host_measurements"]["supplement"]["missing_clocks"] == 1
    assert "digest" in failed["read_errors"][0]["reason"]


def test_targeted_projection_readers_charge_two_selections_and_live_clocks(
    tmp_path, monkeypatch
):
    import hashlib

    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[2] / "scripts/workflow_benchmark")
    )
    from native_usage import summarize, transcripts
    from workbench_usage import collect_usage

    state = tmp_path / "state"
    product = state / "workbench-run/product"
    author = product / ("behavior-author-" + "5" * 32)
    revision = author / "projection-revision"
    archived = product / ("behavior-author-" + "6" * 32)
    candidate = "e" * 40

    def write(path, obj):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj))

    def record(directory, sid, seconds):
        write(
            directory / "repair-attempt.json",
            {"candidate": candidate, "integration_id": "iid"},
        )
        native = directory / "logs" / f"claude-{sid * 32}.jsonl"
        native.parent.mkdir()
        native.write_text(
            "".join(
                json.dumps({"kind": kind, "seq": i, "t": i, **payload}) + "\n"
                for i, (kind, payload) in enumerate(
                    [
                        ("spawn", {"argv": ["claude", "--model", "sonnet"]}),
                        (
                            "recv",
                            {
                                "message": {
                                    "type": "system",
                                    "subtype": "init",
                                    "session_id": sid,
                                }
                            },
                        ),
                        (
                            "recv",
                            {
                                "message": {
                                    "type": "result",
                                    "session_id": sid,
                                    "usage": {
                                        "input_tokens": 2,
                                        "cache_read_input_tokens": 5,
                                        "cache_creation_input_tokens": 1,
                                        "output_tokens": 2,
                                    },
                                }
                            },
                        ),
                    ],
                    1,
                )
            )
        )
        raw = directory / "measurement/probe.json"
        write(raw, {"candidate": candidate})
        call = {
            "label": "behavior",
            "argv": [
                "python",
                "runner",
                "--candidate",
                candidate,
                "--output",
                str(raw),
            ],
            "start_epoch": 10,
            "end_epoch": 10 + seconds,
            "exit_code": 0,
            "raw_sha256": hashlib.sha256(raw.read_bytes()).hexdigest(),
        }
        write(raw.with_name("process.json"), call)
        return native, call

    original, first = record(author, "a", 2)
    updated, second = record(revision, "b", 3)
    previous_native, previous = record(archived, "a", 7)
    # The receipt was restored from an earlier run and is absent from this run's calls.
    write(tmp_path / "delivery.json", {"calls": [first, second]})
    fake = author / "context/source/projection-revision"
    fake.mkdir(parents=True)
    (fake / "logs").symlink_to(revision / "logs", target_is_directory=True)
    alias = product / ("behavior-author-" + "7" * 32)
    alias.symlink_to(author, target_is_directory=True)

    assert set(transcripts(state)) == {original, updated, previous_native}
    for result in (summarize(state, "W"), collect_usage(product)):
        assert result["acceptance"]["read_errors"] == []
        sessions = result["sessions"]
        assert {row["session_id"] for row in sessions} == {"a", "b"}
        assert sum(r["complete_counts"]["total"] for r in sessions) == 20
        phases = result["acceptance"]["phases"]
        assert (
            phases["targeted_selection"]["tokens"]["claude"]["total"]["complete_total"]
            == 10
        )
        assert (
            phases["targeted_projection_revision"]["tokens"]["claude"]["total"][
                "complete_total"
            ]
            == 10
        )
        host = result["acceptance"]["host_measurements"]
        assert host["targeted_selection"]["total_seconds"] == 2
        assert host["targeted_projection_revision"]["total_seconds"] == 3
        assert len(host["targeted_projection_revision"]["processes"]) == 1
        assert not host["initial"]["processes"] and not host["supplement"]["processes"]
        assert any(
            row["raw"] == previous["argv"][-1] for row in host["external_receipts"]
        )
