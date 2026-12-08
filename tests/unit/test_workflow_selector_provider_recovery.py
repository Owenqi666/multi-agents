"""One frozen public selector, including an unbilled failure and its bounded recovery."""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_task_workflow_cli as cli
from test_workflow_acceptance_closeout import setup_case

from multi_agent.adapters import project_planner

workflow = cli.workflow


def auth_failure():
    counts = dict.fromkeys(
        (
            "input_tokens",
            "output_tokens",
            "cache_read_input_tokens",
            "cache_creation_input_tokens",
        ),
        0,
    )
    return (
        None,
        {"raw_type": "result", "failure_category": "auth_expired"},
        {
            "exit_code": 1,
            "processes_stopped": True,
            "outputs_complete": True,
            "resources_released": True,
            "usage": [{"raw_type": "result", "counts": counts}],
        },
    )


def harness(tmp_path, monkeypatch, outcomes, *, repair=False):
    monkeypatch.syspath_prepend(str(cli.REPOSITORY / "scripts/workflow_benchmark"))
    import workbench_acceptance_author as author

    now = [100.0]
    calls = []
    bench = SimpleNamespace(
        repo=tmp_path, job={"claude_bin": "offline"}, remaining=lambda: 2300.0 - now[0]
    )
    monkeypatch.setattr(author, "time", SimpleNamespace(time=lambda: now[0]))
    monkeypatch.setattr(
        author, "export_source", lambda repo, rev, dest, **kw: dest.mkdir()
    )

    async def native(req, **kwargs):
        calls.append((req, kwargs))
        now[0] += 3
        return outcomes.pop(0)

    monkeypatch.setattr(project_planner, "_run_project_turn", native)

    def select():
        return author._select_once(
            bench,
            tmp_path,
            "integration-id",
            {"candidate": "candidate"},
            "prompt",
            {},
            lambda v: v,
            "independent public testing",
            repair=repair,
        )

    return select, calls, now


def test_same_identity_recovery_shares_one_deadline_and_reuses_saved_declaration(
    tmp_path, monkeypatch
):
    result = {"observations": [{"id": "one"}]}
    select, calls, _ = harness(
        tmp_path, monkeypatch, [auth_failure(), (result, None, {})]
    )
    assert select() == select() == result
    assert len(calls) == 2 and calls[0][0] == calls[1][0]
    first, second = (it[1].copy() for it in calls)
    assert (first.pop("timeout"), second.pop("timeout")) == (1100, 1097)
    assert first == second
    first_receipt = json.loads((tmp_path / "auth-retry.json").read_bytes())
    assert (
        first_receipt["original_author"]["error"]["failure_category"] == "auth_expired"
    )
    assert (
        first_receipt["request_sha256"]
        == json.loads((tmp_path / "attempt.json").read_bytes())["request_sha256"]
    )
    assert json.loads((tmp_path / "author.json").read_bytes())["transport_attempt"] == 2


@pytest.mark.parametrize(
    "failure",
    [
        "charged",
        "unknown-usage",
        "in-flight",
        "timeout",
        "preflight",
        "repair",
        "retry-failed",
        "interrupted",
    ],
)
def test_ambiguous_charged_and_exhausted_requests_cannot_redispatch(
    tmp_path, monkeypatch, failure
):
    receipt = auth_failure()
    _, error, runtime = receipt
    if failure == "charged":
        runtime["usage"][0]["counts"]["input_tokens"] = 1
    elif failure == "unknown-usage":
        runtime["usage"][0]["counts"].pop("output_tokens")
    elif failure == "in-flight":
        runtime["processes_stopped"] = False
    elif failure == "timeout":
        error.update(failure_category="timeout")
    elif failure == "preflight":
        error.update(raw_type="environment")
    outcomes = (
        [receipt, auth_failure()]
        if failure in {"retry-failed", "interrupted"}
        else [receipt]
    )
    select, calls, _ = harness(
        tmp_path, monkeypatch, outcomes, repair=failure == "repair"
    )
    from workbench_acceptance_author import SelectionProviderFailure

    with pytest.raises(SelectionProviderFailure) as failed:
        select()
    assert failed.value.provider_category == error["failure_category"]
    if failure == "interrupted":
        # A host crash after claiming retry but before receiving its native result.
        marker = json.loads((tmp_path / "auth-retry.json").read_bytes())
        (tmp_path / "author.json").write_text(json.dumps(marker["original_author"]))
    with pytest.raises(SelectionProviderFailure) as replay:
        select()
    expected = "unconfirmed" if failure == "interrupted" else error["failure_category"]
    assert replay.value.provider_category == expected
    assert len(calls) == (2 if failure in {"retry-failed", "interrupted"} else 1)
    if failure == "repair":
        assert calls[0][1]["timeout"] == 2200


@pytest.mark.parametrize("stage", ["first", "supplement"])
def test_native_stage_stops_before_new_evidence_or_independent_review(
    workflow, monkeypatch, stage
):
    bench, plan_id, entry, choices = setup_case(workflow, monkeypatch, "first")
    from workbench_acceptance_author import SelectionProviderFailure
    from workbench_supplement import resume_stage_review

    normal_selector = project_planner._run_project_turn
    attempts = []

    async def select(request, **kwargs):
        data = json.loads((kwargs["cwd"] / "planning-input.json").read_bytes())
        attempts.append(data)
        if stage == "supplement" and "supplement" not in data:
            return await normal_selector(request, **kwargs)
        result, error, runtime = auth_failure()
        if stage == "supplement":
            error.update(failure_category="timeout")
            runtime.update(usage=[])
        return result, error, runtime

    monkeypatch.setattr(project_planner, "_run_project_turn", select)
    with pytest.raises(SelectionProviderFailure) as failed:
        bench.stage(plan_id, entry)
    expected = "auth_expired" if stage == "first" else "timeout"
    assert failed.value.provider_category == expected
    assert len(attempts) == 2
    if stage == "first":
        assert attempts[0] == attempts[1]
        assert not entry.get("acceptance_evaluations") and not entry.get(
            "acceptance_supplements"
        )
        assert not (bench.root / "acceptance").exists()
        assert not {
            "register-acceptance",
            "review",
            "supplement-acceptance",
        }.intersection(call["label"] for call in bench.calls)
    else:
        assert len(entry["acceptance_evaluations"]) == len(choices) == 1
        attempt = Path(entry["acceptance_supplements"][0]["attempt"])
        state = json.loads(attempt.read_bytes())
        assert (
            state["phase"] == "provider_failed"
            and state["provider_failure_category"] == expected
        )
        with pytest.raises(SelectionProviderFailure) as resumed:
            resume_stage_review(bench, entry, attempt)
        assert resumed.value.provider_category == expected
        assert len(attempts) == 2 and len(entry["acceptance_evaluations"]) == 1
