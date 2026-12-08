import hashlib
import json
from pathlib import Path

import pytest

from multi_agent.cli.scratch_review import review_files


def fixture(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "lib.py").write_text(
        "class A:\n    pass\nclass B:\n    def method(self): pass\n"
        "from other import helper as imported\nTABLE={'entry': imported}\n"
        "other = [n for n in ()]\n"
    )
    root = tmp_path / "delivery"
    root.mkdir()
    dep = "scratch-inputs/F/file.json"
    (root / dep).parent.mkdir(parents=True)
    (root / dep).write_text("upstream\n")
    (root / "report.md").write_text(f"[evidence]({dep})\n")
    doc = {
        "groups": [
            ["R", "build", "confirmed", "1"],
            ["R", "build", "present", "2-3"],
            ["S", "build", "investigate", "-"],
        ],
        "claims": [
            ["R", "lib.py", "A.method", "absent"],
            ["R", "lib.py", "B.method", "present"],
            ["R", "lib.py", "TABLE", "present"],
            ["R", "lib.py", "imported", "present"],
            ["S", "lib.py", "n", "absent"],
        ],
    }
    args = {
        "root": root,
        "source": source,
        "spec": {"ledger": "ledger.md", "report": "report.md"},
        "owners": {"build"},
        "findings": [
            {"id": str(i), "kind": "call", "confidence": c}
            for i, c in enumerate(("low", "high", "low"))
        ],
        "dependencies": {dep: hashlib.sha256((root / dep).read_bytes()).hexdigest()},
    }
    return args, doc


def write_index(root: Path, doc):
    (root / "ledger.md").write_text("```scratch-review\n" + json.dumps(doc) + "\n```\n")


def test_counts_scope_and_evidence_from_delivery(tmp_path):
    args, doc = fixture(tmp_path)
    write_index(args["root"], doc)
    result = review_files(**args)
    assert result["checks_passed"] and result["mapped_findings"] == 3
    assert result["counts_by_finding"]["disposition"] == {"confirmed": 1, "present": 2}
    assert result["confidence_by_kind"]["call"] == {"low": 2, "high": 1}
    assert [x["binding_lines"] for x in result["source_claims"]] == [
        [],
        [4],
        [6],
        [5],
        [],
    ]


def test_faults_in_same_named_scope_counts_and_link_bytes(tmp_path):
    args, doc = fixture(tmp_path)
    doc["claims"][1][-1] = "absent"
    doc["claims"].append(["S", "lib.py", "Missing.method", "absent"])
    doc["groups"][1] = ["R", "unknown", "present", "1-2"]
    (dep,) = args["dependencies"]
    (args["root"] / dep).write_text("different bytes")
    write_index(args["root"], doc)
    result = review_files(**args)
    assert not result["checks_passed"]
    assert result["missing_ids"] == ["2"]
    for term in (
        "multiple primary",
        "unrecognized owner",
        "B.method",
        "enclosing scope Missing",
        dep,
    ):
        assert any(term in error for error in result["errors"])


def test_old_annotation_requires_both_frozen_digests(tmp_path):
    args, doc = fixture(tmp_path)
    root = args["root"]
    (root / "ledger.md").write_text("old plain text\n")
    spec = args["spec"]
    spec["legacy"] = {
        k + "_sha256": hashlib.sha256((root / name).read_bytes()).hexdigest()
        for k, name in (("ledger", "ledger.md"), ("report", "report.md"))
    }
    spec["legacy"]["index"] = doc
    assert review_files(**args)["checks_passed"]
    (root / "report.md").write_text((root / "report.md").read_text() + "alteration")
    result = review_files(**args)
    assert result["index_source"] == "missing" and not result["checks_passed"]


@pytest.mark.parametrize("path", ["../private.py", "/private.py"])
def test_source_paths_are_frozen_relative_names(tmp_path, path):
    args, doc = fixture(tmp_path)
    doc["claims"][0][1] = path
    write_index(args["root"], doc)
    with pytest.raises(ValueError, match="exact relative"):
        review_files(**args)


def test_markdown_code_examples_are_not_clickable_links(tmp_path):
    args, doc = fixture(tmp_path)
    root = args["root"]
    original = (root / "report.md").read_text()
    (root / "report.md").write_text("Example only\n\n```md\n" + original + "```\n")
    write_index(root, doc)
    result = review_files(**args)
    assert not result["checks_passed"]
    assert result["dependency_links"][0]["linked"] is False


def test_source_only_rows_and_mixed_dispositions_do_not_inflate_totals(tmp_path):
    args, doc = fixture(tmp_path)
    write_index(args["root"], doc)
    result = review_files(**args)
    assert result["counts_by_row"] == {
        "owner": {"build": 2},
        "disposition": {"mixed": 1, "investigate": 1},
    }
    assert sum(result["counts_by_finding"]["owner"].values()) == 3


def test_required_subjects_expose_omissions_and_allow_row_or_status_changes(tmp_path):
    args, doc = fixture(tmp_path)
    args["spec"]["required_claims"] = [["lib.py", "B.method"], ["lib.py", "TABLE"]]
    doc["claims"][1] = ["S", "lib.py", "B.method", "investigate"]
    doc["claims"].pop(2)
    write_index(args["root"], doc)
    result = review_files(**args)
    assert not result["checks_passed"]
    assert result["required_claims_missing"] == [("lib.py", "TABLE")]
