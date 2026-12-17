"""An approval needs the observation that justified retiring a selection."""

import asyncio
import json

import pytest
import test_owner_recovery as recovery

from multi_agent.cli import owner_evidence, owner_selected_review, project_owner

project = recovery.project
ledger = recovery.ledger
synthetic_codex_auth_and_fake_environment = (
    recovery.synthetic_codex_auth_and_fake_environment
)

SELECT = {"pytest": ["test_status.py::test_status"]}
CORRECT = {
    "pytest": ["test_status.py::test_control"],
    "replaces_unverified": {
        "attempt": 1,
        "request_id": "first",
        "reason": "Verify the delivered path instead of the skipped check.",
    },
}
TEST = """import pytest
from feature import value
@pytest.mark.parametrize('n', [0 if value == 0 else 1])
def test_status(n):
    if value in (0, 2): pytest.skip('case not available')
    assert n == 1
def test_control():
    assert value in (2, 3)
"""


@pytest.mark.parametrize(
    "case", ["passed", "waiting", "changed_reason", "same_reason", "no_measurement"]
)
def test_only_an_opinion_missing_the_reason_for_retirement_needs_refresh(
    ledger, tmp_path, monkeypatch, case
):
    original = project_owner._turn
    ledger.change = False
    reports = []
    initially_unverified = case in ("same_reason", "changed_reason", "no_measurement")
    delivered = 3 if case == "changed_reason" else 2

    def turn(role, args, cwd, folder, prompt, schema, workspace=None):
        if workspace and folder.name in ("run-1", "run-2"):
            initial = folder.name == "run-1"
            if initial:
                value = (
                    0 if case == "changed_reason" else 2 if initially_unverified else 1
                )
                (cwd / "feature.py").write_text(f"value = {value}\n")
                (cwd / "test_status.py").write_text(TEST)
            observation = asyncio.run(
                args._public_test_bridge.selected_measure(
                    SELECT if initial else CORRECT, 20
                )
            )
            assert observation["status"] == (
                "unverified" if initial and initially_unverified else "passed"
            )
            archive = folder / "public-tests"
            archive.mkdir(exist_ok=True)
            observation["request_id"] = "first" if initial else "correction"
            (archive / "request.json").write_text(json.dumps(observation))
            if initial:
                (cwd / "feature.py").write_text(f"value = {delivered}\n")
        response = original(role, args, cwd, folder, prompt, schema, workspace)
        if not workspace:
            result = json.loads((cwd / "selected-public-tests.json").read_text())
            reports.append(result)
            if folder.name == "review-1" and case != "no_measurement":
                assert result["status"] == "unverified"
                if case == "changed_reason":
                    assert result["runs"][0]["result"]["missing_cases"] == [
                        "test_status.py::test_status[0]"
                    ]
                response[0].update(
                    outcome="unverified", summary="Original check incomplete"
                )
            else:
                assert result["status"] == "passed"
                assert result["replacement_requests"][0]["applied"]
                assert result["superseded"][0]["original_observation"]["status"] == (
                    "unverified" if initially_unverified else "passed"
                )
        return response

    monkeypatch.setattr(project_owner, "_turn", turn)
    # Recreate an old opinion which predates retention of the rerun.
    current_plan = owner_selected_review.review_plan

    def old_plan(*args, **kwargs):
        planned = current_plan(*args, **kwargs)
        for decision in planned[-1]:
            decision.pop("prior_measurement", None)
        return planned

    feedback = tmp_path / "feedback.txt"
    with monkeypatch.context() as old:
        old.setattr(owner_selected_review, "review_plan", old_plan)
        old.setattr(owner_evidence, "review_plan", old_plan)
        if case == "no_measurement":
            ledger.run("run")
            feedback.write_text(
                "Correct the skipped selection before the first review."
            )
            ledger.run("run", "--feedback", str(feedback))
        approved = ledger.run("work")
        assert approved["workflow_outcome"] == "checks_and_review_passed"
        previous = approved["review"]
        assert previous["review_id"] == (
            "review-1" if case == "no_measurement" else "review-2"
        )
        assert "prior_measurement" not in reports[-1]["replacement_requests"][0]
        if case == "waiting":
            ledger.help = ledger.change = True
            feedback.write_text("Ask for help with another revision.")
            pending = ledger.run("run", "--feedback", str(feedback))
            assert pending["status"] == "needs_support"
            assert pending["checkpoint_candidate"] != approved["candidate"]
            assert pending["review"] == previous
            request = ("--candidate", approved["candidate"])
        else:
            feedback.write_text(approved["public_evidence"]["text"])
            request = ("--feedback", str(feedback))

    files = [ledger.root / "state.json", *ledger.root.glob("review-*/*.json")]
    saved = {p: p.read_bytes() for p in files}
    current = ledger.run("show")
    assert all(p.read_bytes() == raw for p, raw in saved.items())
    assert current["review"] == previous and current["reviews"] == approved["reviews"]
    assert current["public_verification"]["status"] == "passed"
    assert current["delivery_verified"]
    count = len(ledger.turns)
    refreshed = ledger.run("review", *request)
    if case == "no_measurement":
        assert current["workflow_outcome"] == "checks_and_review_passed"
        assert refreshed["review"] == previous
        assert len(ledger.turns) == count
        return
    assert current["workflow_outcome"] == "open"
    assert not current["independently_reviewed"]
    assert refreshed["independently_reviewed"]
    assert refreshed["review"]["review_id"] == "review-3"
    assert len(ledger.turns) == count + 1
    proof = reports[-1]["replacement_requests"][0]["prior_measurement"]
    assert proof["result"] == reports[0]["runs"][0]["result"]
    assert proof["sha256"] == approved["reviews"][0]["selected_public_tests"]["sha256"]
    assert refreshed["workflow_outcome"] == (
        "open" if case == "waiting" else "checks_and_review_passed"
    )
    assert ledger.run("review", *request)["review"] == refreshed["review"]
    assert len(ledger.turns) == count + 1
    assert all(
        p.read_bytes() == raw for p, raw in saved.items() if p.name != "state.json"
    )
