"""Rebuild the checked-in samples by running each offline HTTP workflow."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from difflib import unified_diff
from itertools import islice
from pathlib import Path

import pytest
from web_support.offline_processes import stop_after_failure
from web_support.sample_comparison import comparison_value

REPOSITORY = Path(__file__).resolve().parents[2]
RECORDER = REPOSITORY / "tests" / "unit" / "web_support" / "record_samples.py"
SAMPLES = REPOSITORY / "docs" / "web-api" / "samples"


def _record_and_compare(tmp_path, scenario):
    with subprocess.Popen(
        [
            sys.executable,
            str(RECORDER),
            "--scenario",
            scenario,
            "--output",
            str(tmp_path),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as recorder:
        try:
            _, stderr = recorder.communicate(timeout=240)
        except BaseException as error:
            stop_after_failure(recorder, error)
            raise
    if recorder.returncode:
        pytest.fail(f"{scenario} recording failed\n{stderr}")
    known = SAMPLES / scenario
    recorded = tmp_path / scenario
    files = {file.name for file in known.glob("*.json")}
    assert "index.json" in files, scenario
    assert {file.name for file in recorded.glob("*.json")} == files, scenario
    for name in sorted(files):
        actual = _comparison_text(recorded / name)
        expected = _comparison_text(known / name)
        if actual != expected:
            diff = unified_diff(
                expected.splitlines(keepends=True),
                actual.splitlines(keepends=True),
                fromfile="checked in",
                tofile="re-recorded",
                n=2,
            )
            pytest.fail(f"{scenario}/{name}\n" + "".join(islice(diff, 30)))


def _comparison_text(path):
    value = json.loads(path.read_text(encoding="utf-8"))
    return (
        json.dumps(
            comparison_value(value), ensure_ascii=False, indent=2, sort_keys=True
        )
        + "\n"
    )


def test_offline_http_samples_match_recorded_responses(tmp_path):
    scenarios = ("accept", "rework", "dual-partial", "cancel")
    with ThreadPoolExecutor(max_workers=len(scenarios)) as executor:
        futures = [
            executor.submit(_record_and_compare, tmp_path, scenario)
            for scenario in scenarios
        ]
        for future in futures:
            future.result()


def test_flagship_dual_review_retries_only_the_failed_seat(monkeypatch):
    monkeypatch.delenv("MULTI_AGENT_PROFILE", raising=False)
    monkeypatch.syspath_prepend(str(RECORDER.parent))
    from record_samples import offline_session

    astra = {"provider": "codex", "model": "gpt-6.3-astra", "effort": "ultra"}
    with offline_session("standalone-review") as api:
        defaults = api.get("workspace")["defaults"]["task_plan"]
        assert defaults == {"draft": astra, "plan_review": astra}
        snapshot = api.job(
            "review.freeze",
            requirements="Check the amount threshold.",
            acceptance=["The amount meets the threshold."],
            diff="--- a/backend/amount.py\n+++ b/backend/amount.py\n"
            "@@ -3 +5 @@\n-AMOUNT = 0\n+AMOUNT = 1\n",
        )
        review = api.job(
            "review.run", snapshot_id=snapshot["snapshot_id"], seats=[astra, astra]
        )
        first, second = review["seats"]
        assert first["attempts"][0]["status"] == "succeeded"
        assert second["attempts"][0]["status"] == "failed"
        retried = api.job(
            "review.retry", round_id=review["round_id"], seat_keys=[second["key"]]
        )
        assert retried["snapshot_id"] == snapshot["snapshot_id"]
        assert retried["seats"][0] == first
        assert [attempt["status"] for attempt in retried["seats"][1]["attempts"]] == [
            "failed",
            "succeeded",
        ]
        confirmed = api.job("review.confirm", round_id=review["round_id"])
        assert len(confirmed["seats"]) == 2
        for seat in confirmed["seats"]:
            assert seat["requested_model"] == astra["model"]
            assert seat["requested_effort"] == astra["effort"]
            assert seat["attempts"][0]["status"] == "succeeded"


def test_flagship_retry_rechecks_model_after_unavailability(monkeypatch):
    monkeypatch.delenv("MULTI_AGENT_PROFILE", raising=False)
    monkeypatch.syspath_prepend(str(RECORDER.parent))
    from offline_fixture import EVIDENCE_PLANS, UNAVAILABLE_RETRY
    from record_samples import offline_session

    astra = {"provider": "codex", "model": "gpt-6.3-astra", "effort": "ultra"}
    with offline_session(UNAVAILABLE_RETRY) as api:
        plan = api.job(
            "plan.create",
            baseline=api.get("workspace")["head"],
            requirements=EVIDENCE_PLANS["codex"][2],
        )
        identifier = plan["planning_run_id"]
        failed = api.job("task.run", planning_run_id=identifier, exit_code=1)
        (attempt,) = failed["attempts"]
        assert attempt["runtime"]["failure_category"] == "model_unavailable"
        assert attempt["request"]["decision"]["choice"] == astra
        retried = api.job("task.retry", planning_run_id=identifier)
        first, second = retried["attempts"]
        assert first == attempt
        assert second["request"]["decision"]["choice"] == astra
        assert second["request"]["decision"]["selection_history"] == [
            {"choice": astra, "outcome": "selected_request"}
        ]
        assert retried["verification"] == "verified" and retried["candidate"]


def test_recorded_log_comparison_keeps_fixed_output_and_pages_exact():
    artifact = {
        "artifact_id": "art-test",
        "stream": "wire",
        "sha256": "hash",
        "byte_count": 31,
    }
    changed = artifact | {"byte_count": 32}
    assert comparison_value(artifact) == comparison_value(changed)
    assert comparison_value(artifact | {"byte_count": 0}) != comparison_value(artifact)

    stdout = artifact | {"stream": "stdout"}
    assert comparison_value(stdout) == stdout
    page = artifact | {"text": "line\n", "offset": 0, "next_offset": 5}
    assert comparison_value(page) == page


def test_offline_fixture_keeps_login_and_homes_inside_disposable_directory(tmp_path):
    from web_support.offline_fixture import create_fixture

    env = create_fixture(tmp_path, "accept")
    assert Path(env["HOME"]).resolve().parent == tmp_path
    assert Path(env["CODEX_HOME"]).resolve().parent == tmp_path
    login = json.loads((Path(env["CODEX_HOME"]) / "auth.json").read_text())
    assert login["tokens"]["access_token"] == "offline-fixture-access_token"
