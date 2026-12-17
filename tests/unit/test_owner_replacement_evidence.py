"""An applied correction carries the measurement that left its obligation open."""

import json

import test_owner_selected_history as plans

from multi_agent.cli.owner_records import write_record
from multi_agent.cli.owner_selected_review import selected_measurement_summary

repository = plans.repository
history = plans.history
commit = plans.public.commit

SOURCE = """import pytest
from feature import cases, value
@pytest.mark.parametrize("n", cases)
def test_status(n): assert n >= value
def test_control(): assert value >= 0
def test_distinct(): assert value == 0
"""


def archive(root, measured, number, delivery):
    path = root / f"review-{number}" / "selected-public-tests.json"
    path.parent.mkdir()
    digest = write_record(path, measured)
    return {
        "attempt": number,
        "request": {"delivery_attempt": delivery},
        "selected_public_tests": selected_measurement_summary(measured, digest),
        "summary": "unrelated reviewer opinion",
    }


def test_prior_measurement_tracks_generation_and_review(tmp_path, repository, history):
    _, register, review = history
    original = commit(
        repository,
        **{"test_status.py": SOURCE, "feature.py": "value = 0\ncases = [0,1]\n"},
    )
    first = register(1, "old", original, plans.SELECT)
    assert first["status"] == "passed"
    narrow = commit(repository, **{"feature.py": "value = 0\ncases = [1]\n"})
    warnings = review(narrow)
    assert warnings["status"] == "unverified"
    first_review = archive(tmp_path, warnings, 1, 1)
    # An independent recheck of the same delivery has a different receipt digest.
    second = review(narrow)
    second_review = archive(tmp_path, second, 2, 1)
    recorded = [first_review, second_review]
    assert (
        register(2, "correction", narrow, plans.CONTROL | plans.replace("old"))[
            "status"
        ]
        == "passed"
    )
    accepted = review(narrow, recorded)
    assert accepted["status"] == "passed"
    # Re-register the original plan and repeat this correction for a different generation.
    assert register(3, "fresh", original, plans.SELECT)["status"] == "passed"
    narrow = commit(repository, **{"feature.py": "value = 0\ncases = [0]\n"})
    third = review(narrow, recorded)
    recorded.append(archive(tmp_path, third, 3, 3))
    next_request = plans.replace("fresh")
    next_request["replaces_unverified"]["attempt"] = 3
    assert (
        register(
            4,
            "control",
            narrow,
            {"pytest": ["test_status.py::test_distinct"]} | next_request,
        )["status"]
        == "passed"
    )
    snapshots = {
        p: p.read_bytes()
        for p in tmp_path.glob("*-*/**/*.json")
        if "repository" not in p.parts
    }
    final = review(narrow, recorded)
    assert len(final["runs"]) == 2 and final["status"] == "passed"
    assert len(final["superseded"]) == 2
    assert all(
        r["original_observation"]["status"] == "passed" for r in final["superseded"]
    )
    assert all(p.read_bytes() == raw for p, raw in snapshots.items())
    old, fresh = final["replacement_requests"]
    assert old == accepted["replacement_requests"][0]
    assert old["target_plan"] == fresh["target_plan"]
    for decision, expected_review, report, owner in [
        (old, second_review, second, 1),
        (fresh, recorded[-1], third, 3),
    ]:
        assert decision["applied"] is True
        expected = next(r for r in report["runs"] if r["owner_attempt"] == owner)
        prior = decision["prior_measurement"]
        assert prior["review_attempt"] == expected_review["attempt"]
        assert prior["delivery_attempt"] == owner
        assert prior["sha256"] == expected_review["selected_public_tests"]["sha256"]
        assert prior["owner_attempt"] == owner
        assert prior["request_id"] == expected["registered_request"]["request_id"]
        assert prior["registration_sha256"] == expected["registered_request"]["sha256"]
        assert prior["result"] == expected["result"]
        assert prior["result"]["missing_cases"]
        assert "runtime" not in prior["result"]
        assert "unrelated reviewer opinion" not in json.dumps(decision)
        assert "superseded" not in prior


def test_registered_without_later_measurement_and_summary_only(
    tmp_path, repository, history
):
    _, register, review = history
    original = commit(
        repository,
        **{"test_status.py": SOURCE, "feature.py": "value = 0\ncases = [0,1]\n"},
    )
    assert (
        register(1, "typo", original, {"pytest": ["test_status.py::test_unknown"]})[
            "status"
        ]
        == "unverified"
    )
    typo = review(original)
    archived = archive(tmp_path, typo, 1, 1)
    assert (
        register(2, "correction", original, plans.CONTROL | plans.replace("typo"))[
            "status"
        ]
        == "passed"
    )
    no_prior = review(original)
    assert (
        no_prior["status"] == "passed"
        and "prior_measurement" not in no_prior["replacement_requests"][0]
    )
    summary_only = {
        "request": {"delivery_attempt": 1},
        "selected_public_tests": {
            "plan_statuses": archived["selected_public_tests"]["plan_statuses"]
        },
    }
    accepted = review(original, [archived, summary_only])
    assert accepted["status"] == "passed"
    note = accepted["replacement_requests"][0]["prior_measurement"]
    assert note["summary_only"] and note["status"] == "unverified"
    assert "sha256" not in note and "result" not in note
