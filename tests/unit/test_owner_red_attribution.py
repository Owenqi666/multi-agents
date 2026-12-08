"""Public contract attribution preserves raw observations and their exact repair witnesses."""

import json
import sys
from copy import deepcopy

import test_project_cli as projects

from multi_agent.cli.owner_red_evidence import qualify_red_evidence
from multi_agent.cli.owner_review_evidence import review_evidence_index
from multi_agent.cli.owner_selected_review import (
    current_reviewer_records,
    effective_review,
    review_selected_tests,
    reviewer_counterexamples,
    reviewer_selections,
    selected_requests,
)
from multi_agent.cli.owner_selected_tests import run_selected_tests, selected_runtime
from multi_agent.cli.snapshot import freeze_repository
from multi_agent.core.integration import IntegrationCandidate
from multi_agent.core.whole_task_flow import selected_verification_passed


def test_actual_corrected_and_confirmed_reds_on_two_trees(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    finding = "The public setter returns None and rejects quantities above 10."
    path = repo / "limits.py"

    def commit(body):
        path.write_text(body)
        projects._git(repo, "add", ".")
        projects._git(
            repo,
            "-c",
            "user.name=Test",
            "-c",
            "user.email=t@example.org",
            "commit",
            "-qm",
            "revision",
        )
        sha = projects._git(repo, "rev-parse", "HEAD")
        return IntegrationCandidate(
            sha, sha, projects._git(repo, "rev-parse", "HEAD^{tree}")
        )

    projects._git(repo, "init", "-q")
    original = commit(
        'def set_limit(n):\n    """Set the limit.\n    >>> set_limit(11)\n    Traceback (most recent call last):\n    ...\n    ValueError: limit exceeded\n    """\n    return None\n'
    )
    correct = commit("def set_limit(n):\n    if n>10: raise ValueError(n)\n")
    runtime = selected_runtime([[sys.executable]], [])
    assert runtime
    root = tmp_path / "workbench"
    owner = root / "run-1"
    reviewer = root / "review-2"
    plans = {}

    def publish(folder, name, stamp, n, expected, *, newline=False):
        fixture = "from limits import set_limit\ndef exercise(n): set_limit(n)"
        if folder == owner:
            fixture = (
                "from limits import set_limit\ndef independent(n):\n    set_limit(n)"
            )
        if newline:
            fixture += "\n"
        name_action = "independent" if folder == owner else "exercise"
        select = {
            "inputs": {"n": n},
            "python": fixture,
            "observations": [
                {
                    "id": "value",
                    "action": name_action,
                    "file": "limits.py",
                    "function": "set_limit",
                    "path": [],
                    "select": "outcome",
                    "expected_json": json.dumps(expected),
                }
            ],
        }
        result = run_selected_tests(
            repo=repo,
            baseline=original.commit,
            candidate=original,
            selection=select,
            runtime=runtime,
            seconds=15,
        )
        result.update(request_id=name, started_epoch=stamp, finished_epoch=stamp + 0.5)
        if folder == reviewer:
            result.update(
                finding=finding,
                finding_review_id="review-1",
                boundary="Set a public limit",
            )
        archive = folder / "public-tests"
        archive.mkdir(parents=True, exist_ok=True)
        file = archive / f"{len(list(archive.iterdir())) + 1:03d}.json"
        file.write_text(json.dumps(result))
        plans[name] = result

    passed = {"returns": None}
    publish(owner, "oracle", 1, 4, passed)
    publish(owner, "other_input", 2, 5, passed)
    publish(reviewer, "wrong", 4, 4, {"returns": ["ok", 4]})
    publish(reviewer, "corrected", 5, 4, passed)
    publish(reviewer, "upper", 6, 11, {"raises": "ValueError"})
    turns = [{"attempt": 1, "selected_requests": selected_requests(owner)}]
    selection = reviewer_selections(reviewer, original.commit, original.tree, 2, repo)
    rev = {"findings": [finding], "review_id": "review-1"}
    snap = freeze_repository(
        repo, original.commit, original.commit, finding, (finding,)
    )
    runs = review_selected_tests(root, turns, [], repo, original.commit, original, 90)[
        "runs"
    ]
    idx = review_evidence_index(
        runs,
        current_reviewer_records(reviewer, selection),
        candidate=original.commit,
        tree=original.tree,
        repo=repo,
    )
    wrong = "reviewer/review-2/wrong/value"
    fixed = "reviewer/review-2/corrected/value"
    upper = "reviewer/review-2/upper/value"
    records = [
        {
            "red": wrong,
            "kind": "expectation_error",
            "replacement": fixed,
            "corroboration": "owner/1/oracle/value",
            "contract": "contract:original#L1",
            "rationale": "The request mistakenly expected the fixture summary rather than the setter return.",
        },
        {
            "red": upper,
            "kind": "product",
            "replacement": "",
            "corroboration": "",
            "contract": "baseline:limits.py#L3-L6",
            "rationale": "11 exceeds the public maximum; the candidate returned instead of raising.",
        },
    ]
    response = {
        "outcome": "approved",
        "findings": [],
        "summary": "Reviewed",
        "red_attributions": records,
        "finding_dispositions": [
            {"finding": 1, "evidence": [upper, wrong], "contrasts": []}
        ],
    }

    def qualify(answer, r=snap, index=idx, old=(), repeated=runs, live=selection):
        return qualify_red_evidence(answer, index, r, rev, list(old), repeated, live)

    result = qualify(response)
    assert not result["issues"] and result["confirmed_failure"], result
    assert result["items"][wrong]["kind"] == "expectation_error"
    assert result["items"][upper]["kind"] == "product"
    assert (
        effective_review(response, selection, runs, red_assessment=result)["outcome"]
        == "needs_work"
    )
    history = {
        "attempt": 2,
        "reviewer_public_tests": selection,
        "red_assessment": result,
    }
    active = {v[1]["request_id"] for v in reviewer_counterexamples([history]).values()}
    assert active == {"upper", "corrected"}
    assert not selected_verification_passed(
        {
            "candidate": original.commit,
            "reviewer_public_tests": selection,
            "red_assessment": result,
        }
    )
    negative = deepcopy(response)
    negative["red_attributions"][0]["corroboration"] = "owner/1/other_input/value"
    assert qualify(negative)["items"][wrong]["kind"] == "unverified"
    negative["red_attributions"][0].update(
        kind="product", corroboration="", replacement=""
    )
    assert qualify(negative)["items"][wrong]["kind"] == "unverified"
    unsupported = deepcopy(response)
    unsupported["red_attributions"][1]["contract"] = "contract:original#L1"
    assert qualify(unsupported)["items"][upper]["kind"] == "unverified"
    paused = qualify(unsupported)
    pending = {
        v[1]["request_id"]
        for v in reviewer_counterexamples(
            [{**history, "red_assessment": paused}]
        ).values()
    }
    assert pending == {"corrected"}
    wrong_only = dict(
        selection,
        requests=[
            r
            for r in selection["requests"]
            if r["request_id"] in ("wrong", "corrected")
        ],
    )
    correct_result = qualify_red_evidence(
        {**response, "red_attributions": records[:1]},
        {k: v for k, v in idx.items() if k != upper},
        snap,
        rev,
        [],
        runs,
        wrong_only,
    )
    assert selected_verification_passed(
        {
            "candidate": original.commit,
            "reviewer_public_tests": wrong_only,
            "red_assessment": correct_result,
        }
    )
    # Distinct, earlier physical receipts from this same reviewer, even with a
    # distinct source hash, cannot independently substantiate either judgment.
    publish(reviewer, "selfgreen", 3, 4, passed, newline=True)
    publish(reviewer, "selfred", 3, 11, {"raises": "ValueError"}, newline=True)
    more = reviewer_selections(reviewer, original.commit, original.tree, 2, repo)
    more_index = review_evidence_index(
        runs,
        current_reviewer_records(reviewer, more),
        candidate=original.commit,
        tree=original.tree,
        repo=repo,
    )
    self_supported = deepcopy(unsupported)
    for row, witness in zip(
        self_supported["red_attributions"], ("selfgreen", "selfred"), strict=True
    ):
        row["corroboration"] = f"reviewer/review-2/{witness}/value"
        other = more_index[row["corroboration"]]
        initial = more_index[row["red"]]
        assert other["fixture_sha256"] != initial["fixture_sha256"]
        assert other["receipt_sha256"] != initial["receipt_sha256"]
    self_result = qualify(self_supported, index=more_index, live=more)
    assert all(
        self_result["items"][key]["kind"] == "unverified" for key in (wrong, upper)
    )
    # New candidate still has to satisfy the same proper counterexample.
    new = review_selected_tests(
        root, turns, [history], repo, original.commit, correct, 90
    )
    assert all(x["result"]["status"] == "passed" for x in new["runs"])
    assert {
        x["registered_request"]["request_id"] for x in new["runs"] if "review_id" in x
    } == active
    assert selected_verification_passed(
        {
            "selected_public_tests": {
                "candidate": correct.commit,
                "tree": correct.tree,
                "status": new["status"],
            }
        }
    )
    # Qualification on an independently changed SHA cannot discard a confirmed
    # counterexample if that SHA still exhibits the error.
    broken = commit("def set_limit(n):\n    return None  # still ignores the limit\n")
    retry = review_selected_tests(
        root, turns, [history], repo, original.commit, broken, 90
    )["runs"]
    proof = review_evidence_index(
        retry, [], candidate=broken.commit, tree=broken.tree, repo=repo
    )
    attempt = deepcopy(response)
    attempt["red_attributions"] = [dict(records[0], red=upper)]
    decision = qualify(
        attempt,
        freeze_repository(repo, original.commit, broken.commit, finding, (finding,)),
        proof,
        [history],
        retry,
        None,
    )
    assert (
        decision["items"][upper]["kind"] == "product"
        and decision["items"][upper]["inherited"]
    )
