"""Recover a host-observed counterexample after the independent review process disappears."""

import asyncio
import hashlib
import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_owner_reviewer_gate as gate
import test_project_cli as projects
import test_project_owner as owners

from multi_agent.cli import owner_reviewer_tests, owner_selected_tests, project_owner
from multi_agent.cli.main import main

project = projects.project
synthetic_codex_auth_and_fake_environment = (
    gate.synthetic_codex_auth_and_fake_environment
)

APPROVAL = {"outcome": "approved", "summary": "Ready", "findings": []}


class LostController(BaseException):
    """Abort the host after the reviewer receives the result, before it reports a verdict."""


@pytest.fixture
def interrupted_review(project, tmp_path, capsys, monkeypatch, request):
    stop = getattr(request, "param", "lost-controller")
    repo, baseline, data, _, _ = project
    project[3][0].write_text(">>> cap(12)\n10\n")
    gid = projects._confirm(capsys, project)["goal_id"]
    policy = tmp_path / "public-policy.json"
    policy.write_text(
        json.dumps(
            {
                "repo": str(repo),
                "baseline": baseline,
                "visible_command": [str(Path(sys.executable).resolve()), "-V"],
                "runtime_read_paths": [],
                "forbidden_runtime_paths": [],
                "protected_paths": [],
                "deadline_epoch": time.time() + 60,
            }
        )
    )
    selection = {
        "python": "from limit import cap\ndef exercise():\n    cap(12)",
        "observations": [
            {
                "id": "upper",
                "action": "exercise",
                "file": "limit.py",
                "function": "cap",
                "path": [],
                "select": "first",
                "expected_json": "10",
            }
        ],
    }
    if stop == "lost-green":
        selection["observations"][0]["expected_json"] = "12"
    calls = []
    measurements = []
    real_measure = owner_selected_tests.run_selected_tests

    def measure(**kwargs):
        measured = real_measure(**kwargs)
        measurements.append(measured)
        return measured

    def turn(seat, args, cwd, folder, prompt, schema, workspace=None):
        calls.append(folder.name)
        if workspace:
            assert seat["model"] == "original-owner"
            expressions = {"run-1": "2*x", "run-2": "x", "run-3": "min(10, x)"}
            (cwd / "limit.py").write_text(
                f"def cap(x): return {expressions[folder.name]}\n"
            )
            return (
                {
                    "status": "delivered",
                    "support_requests": [],
                    "summary": "Delivered.",
                },
                None,
                {},
            )
        if folder.name == "review-1":
            return (
                {
                    "outcome": "needs_work",
                    "summary": gate.FINDING,
                    "findings": [gate.FINDING],
                },
                None,
                {},
            )
        if folder.name == "review-2":
            if stop.startswith("legacy-failed"):
                # Reproduce the pre-journal host. Keep the actual observation and
                # terminal failure exactly as written, without rewriting either.
                args._public_test_bridge.before_receipt_publish = None
            if stop == "legacy-failed-empty":
                raise RuntimeError("Transport failed before a public request.")
            observed = asyncio.run(
                gate.request(
                    args._public_test_bridge,
                    "counterexample",
                    selection,
                    condition="format" if stop == "lost-green" else None,
                )
            )
            expected = 12 if stop == "lost-green" else 10
            assert observed["finding"] == gate.FINDING and observed["exit_code"] == int(
                expected != 12
            )
            assert (
                observed["checks"][0]["expected"],
                observed["checks"][0]["actual"],
            ) == (expected, 12)
            if stop == "legacy-failed-red":
                raise RuntimeError(
                    "Transport failed after the reviewer received the counterexample."
                )
            raise LostController()
        if stop == "lost-green":
            task = json.loads(prompt.rsplit("\n", 1)[-1])
            inherited = task["revision_review"]["open_finding_evidence"][gate.FINDING]
            assert inherited["requires_dispatch"] and inherited["conditions"] == [
                "format"
            ]
            return (
                {
                    **APPROVAL,
                    "finding_dispositions": [
                        gate.direct("reviewer/review-2/counterexample/upper")
                    ],
                },
                None,
                {},
            )
        if folder.name == "review-4":
            return (
                {
                    **APPROVAL,
                    "finding_dispositions": [
                        gate.direct("reviewer/review-2/counterexample/upper")
                    ],
                },
                None,
                {},
            )
        if folder.name == "review-3" and stop == "lost-controller":
            ref = "reviewer/review-2/counterexample/upper"
            return (
                {
                    **APPROVAL,
                    "finding_dispositions": [gate.direct(ref)],
                    "red_attributions": [gate.product_red(ref)],
                },
                None,
                {},
            )
        return APPROVAL, None, {}

    monkeypatch.setattr(owner_selected_tests, "run_selected_tests", measure)
    monkeypatch.setattr(owner_reviewer_tests, "run_selected_tests", measure)
    monkeypatch.setattr(project_owner, "_turn", turn)
    run_args = [
        "--implementation",
        "codex",
        "original-owner",
        "high",
        "--public-test-config",
        str(policy),
    ]
    review_args = ["--seat", "codex", "independent", "high", "--timeout", "20"]

    def run():
        return owners.sh(project, capsys, gid, "run", *run_args)

    def review(status=0):
        return owners.sh(project, capsys, gid, "review", *review_args, status=status)

    run()
    assert review()["status"] == "needs_work"
    candidate = run()["candidate"]
    directory = data / "project-owners" / gid
    terminal = directory / "review-2/receipt.json"
    raw = directory / "review-2/public-tests/001.json"
    if stop in ("lost-controller", "lost-green"):
        with pytest.raises(LostController):
            review()
        assert not terminal.exists()
    else:
        assert review(status=1)["status"] == "failed"
        failed = json.loads(terminal.read_bytes())
        entry = failed["transition"]["entry"]
        assert failed["result"] is None and entry["status"] == "failed"
        assert "reviewer_receipt_hashes" not in entry
    if stop == "legacy-failed-empty":
        assert not raw.exists() and not measurements
    else:
        assert json.loads(raw.read_bytes())["candidate"] == candidate
        assert [m["candidate"] for m in measurements] == [candidate]
    return SimpleNamespace(
        run=run,
        review=review,
        candidate=candidate,
        raw=raw,
        selection=selection,
        calls=calls,
        measurements=measurements,
        baseline=baseline,
        directory=directory,
        reentry=[
            "--data-dir",
            str(data),
            "project",
            "owner",
            "review",
            gid,
            *review_args,
        ],
    )


def test_interrupted_reviewer_reuses_published_failure_before_new_sha(
    interrupted_review,
):
    case = interrupted_review
    observed = case.review()
    assert observed["status"] == "needs_work"
    assert observed["review"]["findings"] == [gate.FINDING]
    recovered = json.loads(
        (
            Path(observed["review"]["receipt"]).parent
            / observed["review"]["selected_public_tests"]["file"]
        ).read_bytes()
    )
    [row] = recovered["runs"]
    assert row["reused_receipt"] is True and row["review_id"] == "review-2"
    assert (
        row["result"]["candidate"] == case.candidate and row["result"]["exit_code"] == 1
    )
    assert (
        json.loads(Path(observed["review"]["receipt"]).read_bytes())["result"]
        == observed["review"]["reviewer_response"]
    )
    assert [(m["candidate"], m["exit_code"]) for m in case.measurements] == [
        (case.candidate, 1)
    ]
    repaired = case.run()["candidate"]
    assert repaired != case.candidate
    final = case.review()
    assert final["status"] == "approved" and final["review"]["candidate"] == repaired
    assert [(m["candidate"], m["checks"][0]["actual"]) for m in case.measurements] == [
        (case.candidate, 12),
        (repaired, 10),
    ]
    assert all(m["selection"] == case.selection for m in case.measurements)
    assert case.review() == final
    assert case.calls == [
        "run-1",
        "review-1",
        "run-2",
        "review-2",
        "review-3",
        "run-3",
        "review-4",
    ]


def test_interrupted_reviewer_finishes_attested_rename(interrupted_review):
    case = interrupted_review
    archived = case.raw.read_bytes()
    bound = json.loads((case.directory / "state.json").read_bytes())["reviews"][-1][
        "reviewer_receipt_hashes"
    ]
    assert bound[case.raw.name] == hashlib.sha256(archived).hexdigest()
    # Reconstruct the state immediately after durable registration, before final rename.
    temporary = case.raw.rename(case.raw.with_suffix(".tmp"))
    result = case.review()
    assert result["status"] == "needs_work" and result["review"]["findings"] == [
        gate.FINDING
    ]
    assert not temporary.exists() and case.raw.read_bytes() == archived
    assert [(m["candidate"], m["exit_code"]) for m in case.measurements] == [
        (case.candidate, 1)
    ]


@pytest.mark.parametrize(
    "damage",
    [
        "bytes",
        "foreign-file",
        "uncatalogued",
        "candidate",
        "finding",
        "legacy-no-hashes",
    ],
)
def test_interrupted_reviewer_damaged_evidence_not_dispatched(
    interrupted_review, tmp_path, damage
):
    case = interrupted_review
    if damage == "bytes":
        case.raw.write_bytes(case.raw.read_bytes() + b"\n")
    elif damage == "foreign-file":
        external = tmp_path / "same-bytes.json"
        case.raw.rename(external)
        case.raw.symlink_to(external)
    elif damage == "uncatalogued":
        (case.raw.parent / "002.json").write_bytes(case.raw.read_bytes())
    else:
        # Keep the genuine independently measured receipt byte-for-byte intact.
        # Displace its reservation or the review the delivery actually answered.
        path = case.directory / "state.json"
        state = json.loads(path.read_bytes())
        if damage == "legacy-no-hashes":
            del state["reviews"][-1]["reviewer_receipt_hashes"]
        elif damage == "candidate":
            state["reviews"][-1]["start_candidate"] = case.baseline
        else:
            state["attempts"][-1]["request"]["owner_review"] = "review-999"
        path.write_text(json.dumps(state))
    calls = case.calls[:]
    assert main(case.reentry) != 0
    assert case.calls == calls
    assert len(case.measurements) == 1


@pytest.mark.parametrize(
    "interrupted_review", ["legacy-failed-red", "legacy-failed-empty"], indirect=True
)
def test_legacy_failed_reviewer_checks_host_archive_before_retry(interrupted_review):
    case = interrupted_review
    terminal = case.directory / "review-2/receipt.json"
    failed_receipt = terminal.read_bytes()
    calls = case.calls[:]
    if case.raw.exists():
        raw = case.raw.read_bytes()
        assert main(case.reentry) != 0
        assert case.calls == calls and case.raw.read_bytes() == raw
        assert not (case.directory / "review-3").exists()
    else:
        retried = case.review()
        # A legacy outage without measurements can retry the model. Its bare
        # approval still has no disposition for the open finding.
        assert retried["status"] == "unverified"
        assert retried["review"]["candidate"] == case.candidate
        assert case.calls == [*calls, "review-3"] and not case.measurements
    assert terminal.read_bytes() == failed_receipt


@pytest.mark.parametrize("interrupted_review", ["lost-green"], indirect=True)
def test_reentry_keeps_declared_dispatch_even_after_only_control(interrupted_review):
    case = interrupted_review
    result = case.review()["review"]
    assert result["outcome"] == "unverified" and result["candidate"] == case.candidate
    assert result["finding_assessment"]["rows"][0]["requires_dispatch"]
    assert result["reviewer_response"]["outcome"] == "approved"
    assert len(case.measurements) == 1 and case.measurements[0]["exit_code"] == 0
