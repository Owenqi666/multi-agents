"""The owner's selected public check follows the exact delivery through independent review."""

import hashlib
import json
import sys

import pytest
import test_owner_live_public_tests as live
import test_project_cli as projects
import test_project_owner as owners

from multi_agent.cli import project_owner
from multi_agent.cli.owner_selected_tests import run_selected_tests, selected_runtime
from multi_agent.core.integration import IntegrationCandidate

project = projects.project
synthetic_codex_auth_and_fake_environment = (
    live.synthetic_codex_auth_and_fake_environment
)


def measured_node(cwd, task, registration, node):
    index = json.loads((cwd / task["finding_evidence"]["file"]).read_bytes())["checks"]
    (ref,) = (
        ref
        for ref, check in index.items()
        if ref.startswith(registration + "/")
        and check.get("node") == node
        and check["status"] in {"passed", "failed"}
    )
    return ref


def test_same_sha_supplement_then_repair_repeats_the_registered_check(
    project, tmp_path, capsys, monkeypatch
):
    repo, _, data, goals, capture = project
    (repo / "test_feature.py").write_text(
        "def test_value():\n    from feature import value\n    assert value == 17\n"
    )
    projects._git(repo, "add", "test_feature.py")
    projects._git(
        repo,
        "-c",
        "user.name=T",
        "-c",
        "user.email=t@t",
        "commit",
        "-qm",
        "public test",
    )
    baseline = projects._git(repo, "rev-parse", "HEAD")
    project = repo, baseline, data, goals, capture
    gid = projects._confirm(capsys, project)["goal_id"]
    selected = {"pytest": ["test_feature.py::test_value"]}
    runtime = selected_runtime([[sys.executable]], [])
    receipts = []
    calls = []

    def turn(role, args, cwd, folder, prompt, schema, workspace=None):
        ctx = json.loads(prompt.rsplit("\n", 1)[-1])
        sha = ctx["candidate"]
        calls.append(folder.name)
        if workspace:
            if folder.name == "run-1":
                (cwd / "feature.py").write_text("value = 1\n")
            elif folder.name == "run-2":
                assert ctx["last_independent_review"]["outcome"] == "unverified"
                tree = projects._git(repo, "rev-parse", sha + "^{tree}")
                observed = run_selected_tests(
                    repo=repo,
                    baseline=baseline,
                    candidate=IntegrationCandidate(sha, sha, tree),
                    selection=selected,
                    runtime=runtime,
                    seconds=15,
                )
                # The implementation observed a genuine failure on the original delivered commit.
                assert observed["status"] == "failed", json.dumps(observed)
                archive = folder / "public-tests"
                archive.mkdir()
                observed["request_id"] = "initial"
                (archive / "001.json").write_text(json.dumps(observed))
            else:
                assert "previous_selected_test_results" not in ctx
                descriptor = ctx["repair_evidence"]["index"]
                raw = (cwd / descriptor["file"]).read_bytes()
                assert hashlib.sha256(raw).hexdigest() == descriptor["sha256"]
                index = json.loads(raw)
                assert index["candidate"] == sha
                record = index["records"]["owner/2/initial"]
                measured_raw = (cwd / record["file"]).read_bytes()
                assert hashlib.sha256(measured_raw).hexdigest() == record["sha256"]
                measured_result = json.loads(measured_raw)
                assert measured_result["candidate"] == sha
                assert measured_result["selection"] == selected
                assert measured_result["exit_code"] == 1
                (cwd / "feature.py").write_text("value = 17\n")
            return (
                {
                    "status": "delivered",
                    "summary": "Submitted for review",
                    "support_requests": [],
                },
                None,
                {},
            )

        if folder.name == "review-1":
            assert "revision_review" not in ctx
        else:
            revision = ctx["revision_review"]
            assert revision["findings"] == ["Verify the public value"]
            receipt = (
                folder.parent / revision["review_id"] / "receipt.json"
            ).read_bytes()
            assert revision["receipt_sha256"] == hashlib.sha256(receipt).hexdigest()
            assert "previous_selected_test_results" not in ctx
            if folder.name == "review-2":
                assert revision["review_id"] == "review-1"
                assert revision["candidate"] == sha
                assert "diff" not in revision
            else:
                assert revision["review_id"] == "review-2"
                assert revision["candidate"] != sha
                delta = revision["diff"]
                patch = (cwd / delta["file"]).read_bytes()
                assert patch == (folder / delta["file"]).read_bytes()
                assert hashlib.sha256(patch).hexdigest() == delta["sha256"]
                assert b"-value = 1\n+value = 17\n" in patch
                if folder.name == "review-3":
                    return None, {"detail": "Reviewer transport interrupted"}, {}
        outcome = "unverified"
        if folder.name != "review-1":
            info = ctx["selected_public_tests"]
            raw = (cwd / info["file"]).read_bytes()
            assert info["sha256"] == hashlib.sha256(raw).hexdigest()
            measured = json.loads(raw)
            receipts.append(measured)
            result = measured["runs"][0]["result"]
            assert "runtime" not in result
            assert result["candidate"] == measured["candidate"] == sha
            assert result["selection"] == selected
            assert (
                result["test_sources"]["test_feature.py"]["source_commit"] == baseline
            )
            assert len(result["checks"]) == 1
            assert result["checks"][0]["passed"] == (result["exit_code"] == 0)
            outcome = "approved" if result["exit_code"] == 0 else "needs_work"
        return (
            {
                "outcome": outcome,
                "summary": outcome,
                **(
                    {
                        "finding_dispositions": [
                            {
                                "finding": 1,
                                "kind": "direct",
                                "rationale": "The public assertion reads the single value from this revision.",
                                "evidence": [
                                    measured_node(
                                        cwd,
                                        ctx,
                                        "owner/2/initial",
                                        "test_feature.py::test_value",
                                    )
                                ],
                                "contrasts": [],
                            }
                        ]
                    }
                    if folder.name != "review-1"
                    else {}
                ),
                "findings": []
                if outcome == "approved"
                else ["Verify the public value"],
            },
            None,
            {},
        )

    monkeypatch.setattr(project_owner, "_turn", turn)

    def run():
        return owners.sh(
            project, capsys, gid, "run", "--implementation", "codex", "owner", "high"
        )

    def review(status=0):
        return owners.sh(
            project,
            capsys,
            gid,
            "review",
            "--seat",
            "codex",
            "independent",
            "high",
            status=status,
        )

    first = run()
    sha = first["candidate"]
    assert review()["status"] == "unverified"
    supplemented = run()
    assert supplemented["candidate"] == sha
    assert supplemented["status"] == "candidate_ready"
    measured = review()
    assert measured["status"] == "needs_work"
    assert (
        review() == measured
    )  # same candidate and registered evidence reuses the actual review
    repaired = run()
    assert repaired["candidate"] != sha
    assert review(status=1)["status"] == "failed"
    final = review()
    assert final["status"] == "approved"
    assert review() == final
    assert [r["candidate"] for r in receipts] == [sha, repaired["candidate"]]
    assert [r["runs"][0]["owner_attempt"] for r in receipts] == [2, 2]
    assert calls == [
        "run-1",
        "review-1",
        "run-2",
        "review-2",
        "run-3",
        "review-3",
        "review-4",
    ]


@pytest.mark.parametrize(
    "original_node,initial_status,replaced",
    [("missing", "unverified", True), ("test_empty", "failed", False)],
)
def test_replacing_a_selection_keeps_the_original_observation(
    project, tmp_path, capsys, monkeypatch, original_node, initial_status, replaced
):
    repo, _, data, goals, cap = project
    (repo / "test_api.py").write_text(
        "def test_empty():\n    from api import advance\n    assert advance(None) is None\n"
        "def test_one():\n    from api import advance\n    assert advance(1) == 2\n"
    )
    config = repo / ".multi-agent"
    config.mkdir()
    (config / "rules.yaml").write_text(
        json.dumps(
            {
                "version": 1,
                "commands": {
                    "smoke": {
                        "executable": sys.executable,
                        "args": ["-c", "print('public smoke')"],
                    }
                },
                "implementation": [],
                "protected_paths": [".multi-agent/**"],
            }
        )
    )
    projects._git(repo, "add", "test_api.py", ".multi-agent")
    projects._git(
        repo,
        "-c",
        "user.name=T",
        "-c",
        "user.email=t@t",
        "commit",
        "-qm",
        "public API contract",
    )
    baseline = projects._git(repo, "rev-parse", "HEAD")
    project = repo, baseline, data, goals, cap
    gid = projects._confirm(capsys, project)["goal_id"]
    runtime = selected_runtime([[sys.executable]], [])
    first = {"pytest": ["test_api.py::" + original_node]}
    correction = {
        "pytest": ["test_api.py::test_one"],
        "replaces_unverified": {
            "attempt": 2,
            "request_id": "first",
            "reason": "Select the correct public API check",
        },
    }

    def turn(role, args, cwd, folder, prompt, schema, workspace=None):
        ctx = json.loads(prompt.rsplit("\n", 1)[-1])
        sha = ctx["candidate"]
        if workspace:
            if folder.name == "run-1":
                (cwd / "api.py").write_text("def advance(n): return n + 1\n")
            else:
                select = first if folder.name == "run-2" else correction
                tree = projects._git(repo, "rev-parse", sha + "^{tree}")
                result = run_selected_tests(
                    repo=repo,
                    baseline=baseline,
                    candidate=IntegrationCandidate(sha, sha, tree),
                    selection=select,
                    runtime=runtime,
                    seconds=12,
                )
                result["request_id"] = (
                    "first" if folder.name == "run-2" else "correction"
                )
                assert result["status"] == (
                    initial_status if folder.name == "run-2" else "passed"
                ), json.dumps(result, ensure_ascii=False)
                d = folder / "public-tests"
                d.mkdir()
                (d / "001.json").write_text(json.dumps(result))
            return (
                {
                    "status": "delivered",
                    "summary": "Ready for independent review",
                    "support_requests": [],
                },
                None,
                {},
            )
        status = "unverified"
        if folder.name != "review-1":
            report = json.loads(
                (cwd / ctx["selected_public_tests"]["file"]).read_text()
            )
            assert report["candidate"] == sha
            if folder.name == "review-3":
                assert report["replacement_requests"][0]["applied"] is replaced
                if replaced:
                    assert len(report["runs"]) == 1
                    old = report["superseded"][0]["original_observation"]
                    assert old["selection"] == first and old["status"] == "unverified"
                    assert (
                        report["status"] == "passed"
                        and "actually covers the same obligation" in prompt
                    )
                else:
                    assert not report["superseded"]
                    assert [r["result"]["status"] for r in report["runs"]] == [
                        "failed",
                        "passed",
                    ]
            status = {
                "failed": "needs_work",
                "unverified": "unverified",
                "passed": "approved",
            }[report["status"]]
        return (
            {
                "outcome": status,
                "summary": status,
                **(
                    {
                        "finding_dispositions": [
                            {
                                "finding": 1,
                                "kind": "direct"
                                if status == "approved"
                                else "unverified",
                                "rationale": "The corrected public node directly asserts the requested API result.",
                                "evidence": [
                                    measured_node(
                                        cwd,
                                        ctx,
                                        "owner/3/correction",
                                        "test_api.py::test_one",
                                    )
                                ]
                                if status == "approved"
                                else [],
                                "contrasts": [],
                            }
                        ]
                    }
                    if folder.name != "review-1"
                    else {}
                ),
                "findings": [] if status == "approved" else ["Audit the API behavior"],
            },
            None,
            {},
        )

    monkeypatch.setattr(project_owner, "_turn", turn)

    def run():
        return owners.sh(
            project, capsys, gid, "run", "--implementation", "codex", "original", "high"
        )

    def review():
        return owners.sh(
            project, capsys, gid, "review", "--seat", "codex", "reviewer", "high"
        )

    sha = run()["candidate"]
    assert review()["status"] == "unverified"
    if replaced:
        # The ordinary work loop gives the same owner its pending evidence gap back.
        result = owners.sh(
            project,
            capsys,
            gid,
            "work",
            "--seat",
            "codex",
            "reviewer",
            "high",
            "--codex-bin",
            str(live._owner_transport(tmp_path)),
            "--timeout",
            "60",
        )
        assert result["workflow_outcome"] == "checks_and_review_passed", result
        assert result["candidate"] == sha
        assert [r["outcome"] for r in result["reviews"]] == [
            "unverified",
            "unverified",
            "approved",
        ]
        return
    assert run()["candidate"] == sha
    assert review()["status"] == "needs_work"
    assert run()["candidate"] == sha
    assert review()["status"] == ("approved" if replaced else "needs_work")
