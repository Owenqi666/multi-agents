"""Review a delivery against the registered pytest cases and their original public inputs."""

import hashlib
import json

import pytest
import test_owner_public_tree as public
import test_owner_selected_history as plans

from multi_agent.cli.owner_selected_review import selected_requests

repository = public.repository
history = plans.history
FILE = "tests/test_value.py"
SELECTION = {"pytest": [FILE + "::test_value"]}
FIXTURE = "import pytest\n@pytest.fixture(params=[0,1])\ndef n(request): return request.param\n"
CASES = "from feature import value\ndef test_value(n): assert value(n) == n + 1\n"
BAD = "def value(n): return n + 1 if n else 0\n"
GOOD = "def value(n): return n + 1\n"


def test_review_detects_lost_parameters_and_allows_supersets(repository, history):
    _, register, review = history
    first = public.commit(
        repository, **{"feature.py": BAD, FILE: CASES, "tests/conftest.py": FIXTURE}
    )
    assert register(1, "check", first, SELECTION)["status"] == "failed"
    narrow = public.commit(
        repository, **{"tests/conftest.py": FIXTURE.replace("[0,1]", "[1]")}
    )
    report = review(narrow)
    assert report["status"] != "passed"
    assert FILE + "::test_value[0]" in report["runs"][0]["result"]["missing_cases"]
    wider = public.commit(
        repository,
        **{
            "feature.py": GOOD,
            "tests/conftest.py": FIXTURE.replace("[0,1]", "[0,1,2]"),
            "tests/test_more.py": "def test_other(): pass\n",
        },
    )
    (row,) = review(wider)["runs"]
    assert row["result"]["status"] == "passed"
    assert len(row["result"]["checks"][0]["observation"]["collected"]) == 3
    assert row["result"]["input_control"]["status"] == "passed"


@pytest.mark.parametrize("legacy", [True, False])
def test_same_cases_cannot_hide_an_edited_oracle(repository, history, tmp_path, legacy):
    attempts, register, review = history
    public_test = """import json
from pathlib import Path
from feature import value
def test_value():
    assert value(0) == json.loads(Path('tests/expected.json').read_text())['zero']
"""
    first = public.commit(
        repository,
        **{"feature.py": BAD, FILE: public_test, "tests/expected.json": '{"zero":1}'},
    )
    assert register(1, "check", first, SELECTION)["status"] == "failed"
    if legacy:
        receipt = tmp_path / "run-1/public-tests/check.json"
        data = json.loads(receipt.read_bytes())
        data.pop("test_context_sha256", None)
        receipt.write_text(json.dumps(data))
        attempts[0]["selected_requests"] = selected_requests(receipt.parents[1])
    changed = public.commit(repository, **{"tests/expected.json": '{"zero":0}'})
    report = review(changed)
    assert report["status"] == "failed"
    row = report["runs"][0]["result"]
    assert row["input_control"]["status"] == "failed"
    assert row["input_control"]["source_candidate"] == first.commit
    assert row["candidate"] == changed.commit
    repaired = public.commit(
        repository,
        **{
            "tests/expected.json": '{"zero":1}',
            "feature.py": GOOD,
            "tests/other.json": "{}",
        },
    )
    assert review(repaired)["status"] == "passed"


@pytest.mark.parametrize("history_kind", ["current", "data-only", "unversioned"])
def test_python_helper_cannot_redefine_a_failing_case(
    repository, history, tmp_path, history_kind
):
    attempts, register, review = history
    module = """from feature import value
from .oracle import expected
def test_value(): assert value(0) == expected(0)
"""
    oracle = "tests/oracle.py"
    helper = "def expected(n): return n + 1\n"
    first = public.commit(
        repository,
        **{FILE: module, "feature.py": BAD, "tests/__init__.py": "", oracle: helper},
    )
    assert register(1, "strong", first, SELECTION)["status"] == "failed"
    receipt = tmp_path / "run-1/public-tests/strong.json"
    if history_kind != "current":
        data = json.loads(receipt.read_bytes())
        data.pop("test_context_version", None)
        if history_kind == "data-only":
            # Earlier registrations included fixtures and data, but no Python helpers.
            data["test_context_sha256"] = hashlib.sha256(b"{}").hexdigest()
        else:
            data.pop("test_context_sha256")
        receipt.write_text(json.dumps(data))
        attempts[0]["selected_requests"] = selected_requests(receipt.parents[1])
    archived = receipt.read_bytes()
    relaxed = public.commit(repository, **{oracle: "def expected(n): return n\n"})
    result = review(relaxed)
    assert result["status"] == "failed"
    (row,) = result["runs"]
    assert row["result"]["delivered_inputs"]["status"] == "passed"
    assert row["result"]["input_control"]["status"] == "failed"
    fixed = public.commit(
        repository,
        **{"feature.py": GOOD, oracle: helper, "tests/other.py": "value = 5\n"},
    )
    assert review(fixed)["status"] == "passed"
    assert receipt.read_bytes() == archived
    if history_kind == "data-only":
        data["test_context_sha256"] = "0" * 64
        receipt.write_text(json.dumps(data))
        attempts[0]["selected_requests"] = selected_requests(receipt.parents[1])
        with pytest.raises(ValueError, match="registered pytest input digest"):
            review(fixed)


def test_distinct_python_references_register_distinct_obligations(repository, history):
    _, register, review = history
    module = """from feature import value
from .oracle import expected
def test_value(): assert value(0) == expected
"""
    helper = "tests/oracle.py"
    first = public.commit(
        repository,
        **{
            FILE: module,
            "feature.py": BAD,
            "tests/__init__.py": "",
            helper: "expected = 0\n",
        },
    )
    assert register(1, "weak", first, SELECTION)["status"] == "passed"
    strong = public.commit(repository, **{helper: "expected = 1\n"})
    assert register(2, "strong", strong, SELECTION)["status"] == "failed"
    changed = public.commit(repository, **{helper: "expected = 0\n"})
    report = review(changed)
    assert report["status"] == "failed"
    assert len(report["runs"]) == 2


def test_case_drift_outside_fixture_directories_stays_unverified(repository, history):
    _, register, review = history
    module = """import pytest
from feature import cases, value
@pytest.mark.parametrize("n",cases)
def test_value(n):
    assert value(n)==n+1
"""
    first = public.commit(
        repository, **{FILE: module, "feature.py": BAD + "cases = [0,1]\n"}
    )
    assert register(1, "check", first, SELECTION)["status"] == "failed"
    narrow = public.commit(repository, **{"feature.py": BAD + "cases = [1]\n"})
    result = review(narrow)["runs"][0]["result"]
    assert result["status"] == "unverified"
    assert result["missing_cases"] == [FILE + "::test_value[0]"]
    fixed = public.commit(repository, **{"feature.py": GOOD + "cases = [0,1]\n"})
    assert review(fixed)["status"] == "passed"


def test_same_node_with_changed_fixture_bytes_keeps_both_obligations(
    repository, history
):
    _, register, review = history
    first = public.commit(
        repository,
        **{
            FILE: CASES,
            "feature.py": BAD,
            "tests/conftest.py": FIXTURE.replace("[0,1]", "[1]"),
        },
    )
    assert register(1, "weak", first, SELECTION)["status"] == "passed"
    strong = public.commit(repository, **{"tests/conftest.py": FIXTURE})
    assert register(2, "strong", strong, SELECTION)["status"] == "failed"
    last = public.commit(
        repository, **{"tests/conftest.py": FIXTURE.replace("[0,1]", "[1]")}
    )
    result = review(last)
    assert result["status"] == "failed"
    assert len(result["runs"]) == 2


def test_repeat_registration_protects_an_expanded_dynamic_matrix(repository, history):
    _, register, review = history
    module = """import pytest
from feature import cases, value
@pytest.mark.parametrize("n",cases)
def test_value(n):
    assert value(n)==n+1
"""
    one = public.commit(
        repository, **{FILE: module, "feature.py": BAD + "cases = [1]\n"}
    )
    assert register(1, "one", one, SELECTION)["status"] == "passed"
    both = public.commit(repository, **{"feature.py": BAD + "cases = [0,1]\n"})
    assert register(2, "both", both, SELECTION)["status"] == "failed"
    narrowed = public.commit(repository, **{"feature.py": BAD + "cases = [1]\n"})
    assert review(narrowed)["status"] == "unverified"
    fixed = public.commit(repository, **{"feature.py": GOOD + "cases = [0,1]\n"})
    assert review(fixed)["status"] == "passed"


def test_collection_correction_for_new_fixture_keeps_auditable_observation(
    repository, history
):
    _, register, review = history
    first = public.commit(
        repository,
        **{
            "feature.py": GOOD,
            FILE: CASES,
            "tests/conftest.py": "import missing_public_fixture\n",
        },
    )
    assert register(1, "missing", first, SELECTION)["status"] == "unverified"
    restored = public.commit(repository, **{"tests/conftest.py": FIXTURE})
    assert (
        register(2, "fixed", restored, SELECTION | plans.replace("missing"))["status"]
        == "passed"
    )
    report = review(restored)
    assert report["status"] == "passed"
    assert report["superseded"][0]["original_observation"]["candidate"] == first.commit
    assert len(report["runs"]) == 1
