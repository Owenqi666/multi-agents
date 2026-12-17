"""The shared observer must retain real failures and separate independent measurements."""

import hashlib
import sys

import pytest
import test_owner_public_tree as public
import test_task_workflow_cli as cli
from test_workflow_mixed_public_selection import node

from multi_agent.cli.acceptance_evidence import _runtime_witness
from multi_agent.cli.owner_selected_tests import run_selected_tests, selected_runtime
from multi_agent.core.events import freeze_json
from multi_agent.core.review_input import behavior_verdict

repository = public.repository


@pytest.fixture
def stage(repository, monkeypatch):
    monkeypatch.syspath_prepend(str(cli.REPOSITORY / "scripts/workflow_benchmark"))
    monkeypatch.chdir(repository)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    from acceptance_observer import pytest_measure

    def check(suite, functions):
        sha = hashlib.sha256((repository / suite).read_bytes()).hexdigest()
        rows = [
            node(name, name, suite) | {"public_test_sha256": sha} for name in functions
        ]
        return pytest_measure(rows, repository)

    return check


def owner(repo, version, selection, seconds=12):
    runtime = selected_runtime([[sys.executable]], [])
    return run_selected_tests(
        repo=repo,
        baseline=version.commit,
        candidate=version,
        selection=selection,
        runtime=runtime,
        seconds=seconds,
    )


def test_empty_xfail_reason_is_still_an_expected_failure(repository, stage):
    file = "test_empty_xfail.py"
    version = public.commit(
        repository,
        **{
            file: """import pytest
@pytest.mark.xfail
def test_empty(): pass
@pytest.mark.xfail(reason="known")
def test_reason(): pass
@pytest.mark.xfail
def test_expected(): assert False
@pytest.mark.xfail(strict=True)
def test_strict(): pass
def test_normal(): pass
"""
        },
    )
    names = ["test_empty", "test_reason", "test_expected", "test_strict", "test_normal"]
    native = owner(
        repository, version, {"pytest": [file + "::" + name for name in names]}
    )
    for rows in (stage(file, names), native["checks"]):
        assert [r.get("actual", r["kind"]) for r in rows] == [
            "unverified",
            "unverified",
            "unverified",
            "failed",
            "passed",
        ]


def test_late_parameter_failure_keeps_a_concrete_witness(repository, stage):
    file = "test_late_parameter.py"
    version = public.commit(
        repository,
        **{
            file: """import pytest
@pytest.mark.parametrize("n",range(14))
def test_late(n): assert n != 13
"""
        },
    )
    (check,) = stage(file, ["test_late"])
    assert check["actual"] == "failed"
    assert _runtime_witness(check, repository, version.commit, ())
    assert len(check["observation"]["phase_results"]) == 14


@pytest.mark.parametrize(
    "fault", ["empty-xfail", "other", "partial", "duplicate", "excluded", "failed-call"]
)
def test_reported_pytest_phases_must_match_the_requested_case(repository, stage, fault):
    file = f"test_matrix_{fault.replace('-', '_')}.py"
    version = public.commit(
        repository,
        **{
            file: """import pytest
@pytest.mark.parametrize("n",[1,2])
def test_value(n): assert n > 0
def test_other(): pass
"""
        },
    )
    (original,) = stage(file, ["test_value"])
    details = owner(repository, version, {"pytest": [file + "::test_value"]})
    (measured,) = details["checks"]

    def eligible(row):
        packet = {"checks": [row], "passed": True, "exit_code": 0}
        return (
            _runtime_witness(row, repository, version.commit, ()),
            behavior_verdict(freeze_json(packet)) is True,
        )

    # Earlier named stage receipts contain no node IDs. The owner observer
    # records all cases and can also supply the richer, explicit witness.
    assert eligible(original) == eligible(measured) == (True, True)
    obs = measured["observation"]
    first, second = obs["phase_results"]
    if fault == "empty-xfail":
        first["wasxfail"] = ""
    elif fault == "other":
        first["nodeid"] = obs["collected"][0] = file + "::test_other"
    elif fault == "partial":
        obs["phase_results"] = [first]
    elif fault == "duplicate":
        first["nodeid"] = second["nodeid"]
    elif fault == "excluded":
        obs["deselected_nodes"] = [file + "::test_value[3]"]
    else:
        second["call"] = "failed"
    assert eligible(measured) == (False, False)


def test_real_call_failure_survives_cleanup_error_without_certifying_a_stage(
    repository, stage
):
    file = "test_bad_cleanup.py"
    version = public.commit(
        repository,
        **{
            file: """import pytest
@pytest.fixture
def resource():
    yield
    raise RuntimeError("cleanup failed")
def test_bad(resource): assert False
def test_cleanup_only(resource): pass
"""
        },
    )
    names = ["test_bad", "test_cleanup_only"]
    stage_checks = stage(file, names)
    assert all(row["kind"] == "unverified" for row in stage_checks)
    result = owner(repository, version, {"pytest": [file + "::" + n for n in names]})
    assert result["status"] == "failed"
    failed, incomplete = result["checks"]
    assert failed["actual"] == "failed"
    assert incomplete["kind"] == "unverified"
    phase = failed["observation"]["phase_results"][0]
    assert phase["call"] == phase["teardown"] == "failed"
    assert "cleanup failed" in phase["detail"]["teardown"]


def test_passing_sibling_cannot_clear_a_failed_call_with_broken_cleanup(
    repository, stage
):
    file = "test_mixed_cleanup.py"
    (repository / file).write_text(
        """import pytest
@pytest.fixture
def resource():
    yield
    raise RuntimeError("cleanup failed")
def test_bad(resource): assert False
def test_cleanup_only(resource): pass
@pytest.mark.xfail
def test_expected(): assert False
def test_good(): pass
"""
    )
    bad, cleanup, expected, good = stage(
        file, ["test_bad", "test_cleanup_only", "test_expected", "test_good"]
    )
    assert all(r["kind"] == "unverified" for r in (bad, cleanup, expected))
    (phase,) = bad["observation"]["phase_results"]
    assert phase["call"] == phase["teardown"] == "failed"
    assert good["passed"] is True and good["observation"]["pytest_exit"] == 1

    def verdict(*checks):
        return behavior_verdict(
            freeze_json({"checks": checks, "passed": True, "exit_code": 0})
        )

    assert verdict(good, cleanup, expected) is True
    assert verdict(good, cleanup, expected, bad) is None


def test_collection_retry_does_not_execute_overlapping_cases_twice(repository):
    file = "test_once.py"
    version = public.commit(
        repository,
        **{
            file: """counter=0
def test_once():
    global counter
    counter += 1
    assert counter==1
""",
            "test_other.py": "def test_present(): pass\n",
        },
    )
    requested = [file, file + "::test_once", "test_other.py::test_absent"]
    observed = owner(repository, version, {"pytest": requested})
    assert {
        row["name"]: row.get("actual", row["kind"]) for row in observed["checks"]
    } == {"test-1": "passed", "test-2": "passed", "test-3": "unverified"}
    assert observed["status"] == "unverified"


def mixed_selection():
    return {
        "python": "from feature import is_ready\ndef default(): is_ready()\n",
        "observations": [
            node("setup", "test_setup", "test_control.py"),
            {
                "id": "default",
                "action": "default",
                "file": "feature.py",
                "function": "is_ready",
                "select": "first",
                "path": [],
                "expected_json": "true",
            },
        ],
    }


@pytest.mark.parametrize("ready", [False, True])
def test_pytest_does_not_supply_a_false_default_to_behavior(repository, ready):
    version = public.commit(
        repository,
        **{
            "feature.py": f"ready = {ready}\ndef is_ready(): return ready\n",
            "test_control.py": "import feature\ndef test_setup():\n    feature.ready = True\n    assert feature.is_ready()\n",
        },
    )
    report = owner(repository, version, mixed_selection())
    assert [row["name"] for row in report["checks"]] == ["setup", "default"]
    assert report["checks"][0]["passed"] is True
    assert report["checks"][1]["actual"] is ready
    assert report["status"] == ("passed" if ready else "failed")


@pytest.mark.parametrize(
    "statement", ["import os; os._exit(0)", "import time; time.sleep(15)"]
)
def test_incomplete_mixed_run_never_passes(repository, statement):
    version = public.commit(
        repository,
        **{
            "feature.py": "def is_ready(): return True\n",
            "test_control.py": f"def test_setup(): {statement}\n",
        },
    )
    report = owner(repository, version, mixed_selection(), seconds=1.5)
    assert report["status"] == "unverified"
    if "sleep" in statement:
        assert report["exit_code"] == 124
