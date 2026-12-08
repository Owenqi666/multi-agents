"""Revise through the normal leaf CLI while the completed delivery stays read-only."""

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
import test_project_stage as stages
import test_task_workflow_cli as cli

from multi_agent.cli.scratch_revision import _edits, _local_edits, _local_scope

workflow = cli.workflow


def test_revision_cli_freezes_prior_files_and_publishes_prerequisites(workflow):
    stages._direct_inputs(workflow)
    workflow.rules["default_implementation"] = {
        "provider": "claude-code",
        "default_model": "claude-sonnet-5-5",
        "default_effort": "high",
    }
    (workflow.repository / ".multi-agent/rules.yaml").write_text(
        json.dumps(workflow.rules)
    )
    cli.git(workflow.repository, "add", ".multi-agent/rules.yaml")
    cli.git(workflow.repository, "commit", "-qm", "Freeze scratch executor")
    workflow.baseline = cli.git(workflow.repository, "rev-parse", "HEAD").strip()
    plan = stages._planned_project(workflow)
    cards = [
        {
            "id": "T-0221",
            "write_scope_root": "stage_scratch",
            "write_scope": ["scan.json", "notes.txt"],
            "test_refs": [],
        },
        {
            "id": "T-0222",
            "write_scope_root": "stage_scratch",
            "write_scope": ["ledger.md", "report.md"],
            "test_refs": [],
            "depends_on": ["T-0221"],
        },
    ]
    codex = cli.executable(workflow, "codex", "stage-delegate", split_cards=cards)
    claude = cli.executable(
        workflow,
        "claude",
        "stage-delegate",
        split_cards=cards,
        scratch_response={
            "artifacts": [
                {
                    "path": "scan.json",
                    "content": '{"findings":[{"id":"id-1","kind":"blank"}]}\n',
                },
                {"path": "notes.txt", "content": "evidence\n"},
            ],
            "run_scripts": [],
        },
    )
    base = ["--data-dir", workflow.base, "project", "stage"]
    stage = cli.successful(
        *base,
        "start",
        plan["plan_id"],
        "write",
        "--mode",
        "delegate",
        "--stage-scratch",
        "--codex-bin",
        codex,
        "--claude-bin",
        claude,
        "--timeout",
        "20",
        "--grace",
        "0.2",
    )

    def leaf(card):
        return [*base, "leaf", stage["stage_run_id"], card]

    executor = ["--implementation", "claude-code", "claude-sonnet-5-5", "high"]
    cli.successful(*leaf("T-0221"), *executor)
    first = {
        "ledger.md": "# Ledger\nmarked wrong\n",
        "report.md": "[scan](scratch-inputs/T-0221/scan.json)\n",
    }
    cli.configure(
        claude,
        scratch_response={
            "artifacts": [{"path": p, "content": t} for p, t in first.items()],
            "run_scripts": [],
        },
    )
    original = cli.successful(*leaf("T-0222"), *executor)["scratch_delivery"]
    source = Path(original["root"])
    sha = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
    old_snapshot = (
        sha(workflow.base / "reviews.sqlite3"),
        sha(Path(original["manifest"])),
    )
    feedback = workflow.base / "feedback.md"
    feedback.write_text("Replace the incorrect ledger line; keep the report.")
    new_cli = cli.executable(workflow, "claude", "stage-delegate-revision")
    # Use the same checked-in provider protocol under an explicitly different wrapper.
    cli.configure(
        new_cli,
        role="stage-delegate",
        scratch_response={
            "edits": [{"path": "ledger.md", "old": "marked wrong", "new": "checked"}]
        },
    )
    root = workflow.base.parent / (workflow.base.name + "-revision")
    args = [
        *leaf("T-0222"),
        "--revise-delivery",
        feedback,
        "--revision-directory",
        root,
        "--revision-provider-bin",
        new_cli,
    ]
    receipt = cli.successful(*args)
    assert receipt["verified"] and receipt["native"]["adapter_turns"] == 1
    assert receipt["executor"]["model"] == original["executor"]["model"]
    assert (
        receipt["original_executor"]["executable_sha256"]
        == original["executor"]["executable_sha256"]
    )
    assert receipt["executor"]["executable"] == str(new_cli)
    assert receipt["original_manifest_sha256"] == original["manifest_sha256"]
    assert {a["path"] for a in receipt["artifacts"]} == set(first)
    assert {d["path"] for d in receipt["attached_inputs"]} == {
        "scratch-inputs/T-0221/scan.json",
        "scratch-inputs/T-0221/notes.txt",
    }
    files = Path(receipt["root"])
    scan = (files / "scratch-inputs/T-0221/scan.json").read_bytes()
    assert json.loads(scan)["findings"][0]["id"] == "id-1"
    assert (files / "ledger.md").read_text() == "# Ledger\nchecked\n"
    assert (files / "report.md").read_text() == first["report.md"]
    assert (source / "ledger.md").read_text() == first["ledger.md"]
    assert (root / "inputs/previous/ledger.md").read_text() == first["ledger.md"]
    capture = workflow.base / "stage-delegate-revision-wire.jsonl"
    before = cli.records(capture)
    assert (
        before and cli.successful(*args) == receipt and cli.records(capture) == before
    )

    # A stopped host can finish publication from a durable outcome without replaying
    # the dispatched turn. An unexplained dispatch never authorizes another charge.
    db = sqlite3.connect(root / "claim.sqlite3")
    with db:
        outcome = db.execute(
            "SELECT value FROM records WHERE key='outcome'"
        ).fetchone()[0]
        db.execute("DELETE FROM records WHERE key IN ('outcome','terminal')")
    (root / "revision.json").unlink()
    (files / "report.md").unlink()
    assert cli.successful(*args, code=1)["status"] == "dispatch_unresolved"
    with db:
        db.execute("INSERT INTO records VALUES ('outcome',?)", (outcome,))
    db.close()
    assert cli.successful(*args) == receipt and cli.records(capture) == before
    assert old_snapshot == (
        sha(workflow.base / "reviews.sqlite3"),
        sha(Path(original["manifest"])),
    )

    # A second, local revision starts from the sealed first revision. Stable
    # parent coordinates bind the editable bytes, regardless of changed line count.
    child = root.with_name(root.name + "-child")
    scope_file = workflow.base / "editable.json"
    scope_file.write_text(json.dumps({"ledger.md": [[2, 2]]}))
    cli.configure(
        new_cli,
        role="stage-delegate",
        scratch_response={
            "edits": [
                {"path": "ledger.md", "start_line": 2, "end_line": 2, "new": "reviewed"}
            ]
        },
    )
    child_args = [
        *leaf("T-0222"),
        "--revise-delivery",
        feedback,
        "--revision-directory",
        child,
        "--revision-provider-bin",
        new_cli,
        "--parent-revision",
        root,
        "--revision-scope",
        scope_file,
    ]
    result = cli.successful(*child_args)
    assert result["parent_revision"]["manifest_sha256"] == sha(
        Path(receipt["manifest"])
    )
    assert result["original_manifest_sha256"] == original["manifest_sha256"]
    assert result["local_edit_scope"] == {"ledger.md": [[2, 2]]}
    assert result["local_edits"] == [
        {"path": "ledger.md", "start_line": 2, "end_line": 2, "new": "reviewed"}
    ]
    assert (child / "inputs/previous/ledger.md").read_bytes() == (
        files / "ledger.md"
    ).read_bytes()
    assert "2: checked" in (child / "inputs/revision-excerpts.md").read_text()
    assert "marked wrong" not in (child / "inputs/revision-excerpts.md").read_text()
    assert (child / "files/ledger.md").read_text() == "# Ledger\nreviewed\n"
    assert (child / "files/report.md").read_text() == first["report.md"]
    assert (child / "files/scratch-inputs/T-0221/scan.json").read_bytes() == scan
    child_events = cli.records(capture)
    assert cli.successful(*child_args) == result and child_events == cli.records(
        capture
    )
    spec = workflow.base / "review.json"
    spec.write_text(
        json.dumps(
            {
                "ledger": "ledger.md",
                "report": "report.md",
                "findings": "scratch-inputs/T-0221/scan.json",
            }
        )
    )
    review_args = [
        *base,
        "review-delivery",
        stage["stage_run_id"],
        "T-0222",
        "--spec",
        spec,
        "--revision-directory",
        child,
    ]
    child_review = cli.successful(*review_args, code=1)
    assert child_review["ledger_sha256"] == sha(child / "files/ledger.md")
    assert child_review["delivery_manifest"] == str(child / "revision.json")

    feedback.write_text("unregistered change")
    refused = cli.module_cli(*args)
    assert refused.returncode and "different frozen inputs" in refused.stderr
    feedback.write_text("Replace the incorrect ledger line; keep the report.")
    (files / "scratch-inputs/T-0221/scan.json").chmod(0o600)
    tampered = cli.module_cli(*args)
    assert tampered.returncode and "mode changed" in tampered.stderr
    chained = cli.module_cli(*review_args)
    assert chained.returncode and "mode changed" in chained.stderr


def test_local_edits_authorize_only_disjoint_lines(tmp_path):
    original = {"doc.md": "before\r\nchanged\r\nkeep\r\nreplace\r\nafter\n"}
    scope_path = tmp_path / "scope.json"
    scope_path.write_text(json.dumps({"doc.md": [[2, 2], [4, 4]]}))
    scope = _local_scope(scope_path, original)
    edit = {"path": "doc.md", "start_line": 2, "end_line": 2, "new": "new"}
    assert _local_edits(
        {"edits": [{**edit, "start_line": 4, "end_line": 4, "new": ""}, edit]},
        original,
        scope,
    ) == {"doc.md": "before\r\nnew\r\nkeep\r\nafter\n"}
    for changes in (
        [edit, edit],
        [{**edit, "end_line": 4}],
        [{**edit, "start_line": True}],
        [{"path": "doc.md", "old": "", "new": "whole"}],
        [{**edit, "path": "outside"}],
    ):
        with pytest.raises(ValueError):
            _local_edits({"edits": changes}, original, scope)
    for ranges in (
        [[1, 5]],
        [[1, 2], [3, 5]],
        [[2, 4], [4, 4]],
        [[-1, 2]],
        [[1, 9999]],
    ):
        scope_path.write_text(json.dumps({"doc.md": ranges}))
        with pytest.raises(ValueError):
            _local_scope(scope_path, original)


@pytest.mark.parametrize(
    "edits",
    [
        [{"path": "scratch-inputs/T-0001/log", "old": "test", "new": "x"}],
        [{"path": "doc.md", "old": "a", "new": "b"}],
        [{"path": "doc.md", "old": "missing", "new": "b"}],
        [
            {"path": "doc.md", "old": "aa", "new": ""},
            {"path": "doc.md", "old": "aab", "new": "b"},
        ],
    ],
)
def test_directed_edits_reject_extra_ambiguous_missing_and_overlapping(edits):
    with pytest.raises(ValueError):
        _edits({"edits": edits}, {"doc.md": "aab"})


def test_whole_file_revision_is_exclusive_and_retains_the_other_original():
    original = {"one.md": "original", "two.md": "untouched"}
    whole = {"path": "one.md", "old": "", "new": "rewritten"}
    assert _edits({"edits": [whole]}, original) == {**original, "one.md": "rewritten"}
    anchor = {"path": "one.md", "old": "orig", "new": "new"}
    for changes in (
        [whole, anchor],
        [anchor, whole],
        [whole, whole],
        [{**whole, "new": "original"}],
    ):
        with pytest.raises(ValueError):
            _edits({"edits": changes}, original)
