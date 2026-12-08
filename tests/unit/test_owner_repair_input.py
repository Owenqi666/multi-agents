"""A cited measurement keeps its measured tree, exact input bytes, and registration."""

import hashlib
import json
import subprocess

import pytest

from multi_agent.cli.owner_repair_input import owner_repair_packet


def historical_record(tmp_path):
    workspace = tmp_path / "checkout"
    workspace.mkdir()

    def git(*args):
        return (
            subprocess.check_output(
                [
                    "git",
                    "-C",
                    workspace,
                    "-c",
                    "user.name=T",
                    "-c",
                    "user.email=t@t",
                    *args,
                ]
            )
            .decode()
            .strip()
        )

    git("init", "-q")
    file = "test_amount.py"
    source = b"def test_amount():\n    assert 2 + 3 == 5\n"
    (workspace / file).write_bytes(source)
    git("add", file)
    git("commit", "-qm", "public case")
    old = git("rev-parse", "HEAD")
    (workspace / file).write_text("def test_amount():\n    assert 2 + 4 == 6\n")
    git("commit", "-qam", "revised case")
    candidate = git("rev-parse", "HEAD")

    state = tmp_path / "owner"
    older = state / "review-1"
    (older / "public-tests").mkdir(parents=True)
    sealed = older / "public-tests/001.json"
    raw = {
        "request_id": "sample",
        "candidate": old,
        "source_candidate": old,
        "checks": [
            {
                "name": "row",
                "expected": 5,
                "actual": 5,
                "observation": {
                    "inputs": {"path": "/private/tmp/owner-selected-abc/test_amount.py"}
                },
            }
        ],
        "test_sources": {
            file: {
                "source_commit": old,
                "file_sha256": hashlib.sha256(source).hexdigest(),
                "review_file": "selected-test-sources/unavailable-in-this-checkout.py",
            }
        },
        "runtime": {"private": "never publish this"},
    }
    sealed.write_text(json.dumps(raw))
    ref = {
        "file": sealed.name,
        "request_id": "sample",
        "sha256": hashlib.sha256(sealed.read_bytes()).hexdigest(),
    }
    receipt = older / "receipt.json"
    receipt.write_text(
        json.dumps(
            {"transition": {"entry": {"reviewer_public_tests": {"requests": [ref]}}}}
        )
    )
    history = {
        "reviews": [
            {
                "attempt": 1,
                "receipt_sha256": hashlib.sha256(receipt.read_bytes()).hexdigest(),
            }
        ],
        "attempts": [],
    }
    task = {
        "candidate": candidate,
        "previous_finding_assessment": {
            "rows": [
                {
                    "finding": 1,
                    "text": "Measure the selected value.",
                    "status": "unverified",
                    "measurement_refs": [
                        "reviewer/review-1/sample/row",
                        "reviewer/review-1/absent/row",
                    ],
                }
            ]
        },
    }
    prior = {
        "candidate": candidate,
        "review_id": "review-2",
        "receipt_sha256": "0" * 64,
        "findings": ["Measure the selected value."],
    }
    folder = state / "run-3"
    folder.mkdir()
    return (
        (task, prior, "owner", folder, workspace, history),
        sealed,
        receipt,
        old,
        source,
    )


def test_cited_source_is_readable_from_prior_tree(tmp_path):
    args, sealed, _, old, source = historical_record(tmp_path)
    task, _, _, folder, cwd, _ = args
    original = sealed.read_bytes()

    def read(ref):
        raw = (cwd / ref["file"]).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == ref["sha256"]
        return json.loads(raw)

    with owner_repair_packet(*args):
        index = read(task["repair_evidence"]["index"])
        assert index["unavailable_request_ids"] == ["reviewer/review-1/absent"]
        result = read(index["records"]["reviewer/review-1/sample"])
        assert result["candidate"] == old != task["candidate"]
        assert result["historical_receipt"] == hashlib.sha256(original).hexdigest()
        src = result["test_sources"]["test_amount.py"]
        assert (cwd / src["review_file"]).read_bytes() == source
        assert hashlib.sha256(source).hexdigest() == src["file_sha256"]
        assert (
            result["checks"][0]["observation"]["inputs"]["path"]
            == "<public-checkout>/test_amount.py"
        )
        assert "runtime" not in result
    assert sealed.read_bytes() == original
    assert not list(cwd.glob(".workflow-public-test-result-*"))
    assert (folder / "repair-evidence" / src["review_file"]).read_bytes() == source


@pytest.mark.parametrize("damage", ["request", "source_round"])
def test_cited_receipt_mismatch_stops_projection(tmp_path, damage):
    args, selected, receipt, _, _ = historical_record(tmp_path)
    path = selected if damage == "request" else receipt
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(ValueError, match="differs from"), owner_repair_packet(*args):
        pytest.fail("a changed historical receipt reached the owner")
