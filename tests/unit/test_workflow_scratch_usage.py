"""Compare the formal arm meter to scratch leaf and stage-review recorder slots."""

import json
from pathlib import Path


def test_scratch_leaf_and_review_count_once_and_keep_unreported_usage(
    tmp_path, monkeypatch
):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[2] / "scripts/workflow_benchmark")
    )
    from native_usage import summarize, transcripts
    from workbench_usage import collect_usage

    def write(directory, provider, records):
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / f"{provider}-{'a' * 32}.jsonl"
        path.write_text(
            "".join(
                json.dumps(dict(seq=i, **r)) + "\n" for i, r in enumerate(records, 1)
            )
        )
        return path

    product = tmp_path / "workbench-run" / "product"
    stage = product / ("stage-" + "b" * 32 + "-scratch")
    leaf = stage / ("leaf-" + "c" * 32)
    review = product / ("scratch-review-stage-" + "b" * 32)
    claude = [
        {
            "kind": "spawn",
            "argv": ["claude", "--model", "claude-sonnet-5-5", "--effort", "high"],
        },
        {
            "kind": "recv",
            "message": {
                "type": "system",
                "subtype": "init",
                "session_id": "session-leaf",
            },
        },
        {
            "kind": "recv",
            "message": {
                "type": "result",
                "session_id": "session-leaf",
                "usage": {
                    "input_tokens": 7,
                    "cache_read_input_tokens": 10,
                    "cache_creation_input_tokens": 3,
                    "output_tokens": 4,
                },
            },
        },
    ]
    submitted = write(leaf / "logs", "claude", claude)
    duplicate = write(leaf / "logs" / "copy", "claude", claude)
    codex = [
        {
            "kind": "send",
            "message": {
                "method": "turn/start",
                "params": {"model": "gpt-6.1-terra", "effort": "high"},
            },
        }
    ]
    pending = write(review / "logs", "codex", codex)
    write(leaf / "files", "claude", claude)
    write(stage / "leaf-unowned" / "logs", "claude", claude)
    write(product / "scratch-review-stage-unowned" / "logs", "codex", codex)
    (stage / ("leaf-" + "d" * 32)).symlink_to(leaf, target_is_directory=True)
    (product / ("scratch-review-stage-" + "e" * 32)).symlink_to(
        review, target_is_directory=True
    )

    assert set(transcripts(tmp_path)) == {submitted, duplicate, pending}
    raw = collect_usage(product)
    assert not raw["read_errors"]
    assert {row["role"] for row in raw["sessions"]} == {
        "scratch_implementation",
        "scratch_stage_review",
    }
    totals = summarize(tmp_path, arm="W")
    assert len(totals["sessions"]) == 2
    assert totals["totals"]["claude"]["total"] == {
        "complete_total": 24,
        "known_subtotal": 24,
        "missing_sessions": 0,
    }
    assert totals["totals"]["codex"]["total"] == {
        "complete_total": None,
        "known_subtotal": 0,
        "missing_sessions": 1,
    }
