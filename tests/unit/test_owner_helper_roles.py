"""The delivered implementation and the original public expectations play different roles."""

import hashlib
import json

import pytest
import test_owner_selected_history as plans

from multi_agent.cli.owner_pytest_inputs import python_inputs
from multi_agent.cli.owner_selected_review import _registration, registered_attempts

repository = plans.repository
history = plans.history
commit = plans.public.commit


def mixed(test, file, name, expected):
    return {
        "python": f"from {file[:-3].replace('/', '.')} import {name}\ndef call(): return {name}(3)\n",
        "observations": [
            {
                "id": "test",
                "file": test,
                "function": "test_answer",
                "select": "pytest",
                "action": "",
                "path": [],
                "expected_json": '"passed"',
            },
            {
                "id": "direct",
                "file": file,
                "function": name,
                "select": "first",
                "action": "call",
                "path": [],
                "expected_json": str(expected),
            },
        ],
    }


@pytest.mark.parametrize("explicit", [False, True])
@pytest.mark.parametrize("argument", [3, -3])
def test_fixed_input_and_output_can_measure_a_test_utility(
    repository, history, explicit, argument
):
    _, register, review = history
    file, target = "tests/test_adapter.py", "tests/adapter.py"
    first = commit(
        repository,
        **{
            file: f"from .adapter import double\ndef test_answer(): assert double({argument}) == {2 * argument}\n",
            "tests/__init__.py": "",
            target: "def double(x): return x\n",
        },
    )
    selection = mixed(file, target, "double", 6) if explicit else {"pytest": [file]}
    assert register(1, "reg", first, selection)["status"] == "failed"
    repaired = commit(repository, **{target: "def double(x): return 2*x\n"})
    result = review(repaired)
    run = result["runs"][0]["result"]
    assert run["candidate"] == repaired.commit
    assert run["checks"][0]["passed"]
    assert result["status"] == "passed"
    assert "input_control" not in run


def test_an_unselected_literal_check_cannot_release_a_fixture_helper(
    repository, history
):
    _, register, review = history
    test = """from .adapter import double
from feature import value
def test_answer(expected): assert value == expected
def test_extra(): assert double(3) == 6
"""
    fixture = """import pytest
from .adapter import answer
@pytest.fixture
def expected(): return answer()
"""
    helper = "def double(n): return 2*n\ndef answer(): return 1\n"
    first = commit(
        repository,
        **{
            "tests/__init__.py": "",
            "tests/adapter.py": helper,
            "tests/test_adapter.py": test,
            "tests/conftest.py": fixture,
        },
    )
    selected = {"pytest": ["tests/test_adapter.py::test_answer"]}
    assert register(1, "input", first, selected)["status"] == "failed"
    changed = commit(
        repository, **{"tests/adapter.py": helper.replace("return 1", "return 0")}
    )
    assert register(2, "later", changed, selected)["status"] == "passed"
    result = review(changed)
    assert [r["result"]["status"] for r in result["runs"]] == ["failed", "passed"]


def test_docstrings_do_not_change_the_role_of_a_directly_tested_utility():
    test = b'''"""Public checks."""
from .adapter import double
def test_double():
    """Check doubling."""
    assert double(3) == 6
'''
    assert python_inputs({"tests/test_adapter.py": test}).implementations == {
        "tests/adapter.py"
    }


@pytest.mark.parametrize(
    "placement", ["helper", "mixed", "root", "qa", "package", "relative", "src"]
)
def test_test_reference_cannot_move_the_expected_value(repository, history, placement):
    attempts, register, review = history
    folder = "" if placement == "root" else "tests/"
    reference = "qa/" if placement in ("qa", "package") else folder
    if placement == "src":
        reference = "src/qa/"
    name = "helpers" if placement in ("helper", "relative") else "oracle"
    file, target = folder + "test_answer.py", reference + name + ".py"
    module = target.removeprefix("src/")[:-3].replace("/", ".")
    statement, answer = {
        "package": ("from qa import oracle", "oracle.expected()"),
        "relative": ("from . import helpers", "helpers.expected()"),
    }.get(placement, (f"from {module} import expected as answer", "answer()"))
    src = f"""{statement}
from feature import value
def test_answer(): assert value == {answer}
"""
    packages = {d + "__init__.py": "" for d in (folder, reference) if d}
    oracle = "def expected(): return 1\ndef calibrate(x): return x\n"
    first = commit(repository, **{file: src, target: oracle, **packages})
    selection = (
        mixed(file, target, "calibrate", 3)
        if placement in ("mixed", "relative")
        else {"pytest": [file]}
    )
    assert register(1, "original", first, selection)["status"] == "failed"
    changed = commit(repository, **{target: oracle.replace("return 1", "return 0")})
    assert register(2, "later", changed, selection)["status"] == "passed"
    result = review(changed)
    assert result["status"] == "failed"
    assert (
        attempts[0]["selected_requests"][0]["plan"]
        != attempts[1]["selected_requests"][0]["plan"]
    )
    assert [r["result"]["status"] for r in result["runs"]] == ["failed", "passed"]
    assert result["runs"][0]["result"]["input_control"]["status"] == "failed"


@pytest.mark.parametrize(
    "case", ["equivalent", "unused", "changed", "coupled", "indirect", "computed"]
)
def test_a_reference_change_still_requires_two_matching_measurements(
    repository, history, case
):
    _, register, review = history
    file, helper = "tests/test_result.py", "tests/oracle.py"
    module = """from .oracle import expected
from feature import value
def test_result(): assert value == expected()
def test_control(): assert value >= 0
"""
    control = case in ("unused", "indirect", "computed")
    selected = "test_control" if control else "test_result"
    source = "def expected(): return 1\n"
    files = {file: module, helper: source, "tests/__init__.py": ""}
    if case == "coupled":
        files[file] = module.replace("from feature", "from .fixture")
        files["tests/fixture.py"] = "value = 1\n"
    if case == "indirect":
        files["feature.py"] = (
            "from tests.oracle import expected as read, expected as actual\n"
            "value = actual() - read()\n"
        )
    if case == "computed":
        # A nonliteral global may depend on the restored module at runtime.
        files["feature.py"] = "value = sum([0])\n"
    original = commit(repository, **files)
    initial = register(1, "first", original, {"pytest": [file + "::" + selected]})
    assert initial["status"] == ("passed" if control or case == "coupled" else "failed")
    edits = {helper: "def expected(): return 0\n"}
    if case == "equivalent":
        edits = {
            helper: "def expected(): return 1 + 0\n",
            "feature.py": "value = 1\n",
            "tests/test_extra.py": "def test_extra(): pass\n",
        }
    elif case == "coupled":
        edits["tests/fixture.py"] = "value = 0\n"
    outcome = review(commit(repository, **edits))
    run = outcome["runs"][0]["result"]
    assert run["delivered_inputs"]["status"] == "passed"
    expected = {"changed": "failed", "equivalent": "passed", "unused": "passed"}.get(
        case, "unverified"
    )
    assert outcome["status"] == run["input_control"]["status"] == expected
    if expected == "unverified":
        assert run["input_control"]["displaced_modules"] == [helper]


@pytest.mark.parametrize(
    "name", ["__init__", "parent", "setup_values", "plugin", "fixture", "conftest"]
)
def test_a_fixed_answer_does_not_isolate_an_imported_subject(repository, history, name):
    _, register, review = history
    folder = "qa/tests" if name == "parent" else "tests"
    file, helper = f"{folder}/test_result.py", f"{folder}/oracle.py"
    source = "qa/__init__.py" if name == "parent" else f"{folder}/{name}.py"
    selection = {"pytest": [file + "::test_control"]}
    test = "from .oracle import expected\nfrom feature import value\n"
    answer = "def expected(): return 1\n"
    files = {f"{folder}/__init__.py": "", helper: answer, "feature.py": "value = 0\n"}
    if name in ("__init__", "parent", "setup_values", "plugin"):
        if name == "setup_values":
            test = "from .setup_values import offset\n" + test
        files[file] = test + (
            "def test_result(): assert value == expected()\n"
            "def test_control(): assert value >= 0\n"
        )
        module = ".tests.oracle" if name == "parent" else ".oracle"
        if name == "plugin":
            source, module = "measure_support.py", "tests.oracle"
            files["pytest.ini"] = "[pytest]\naddopts = -p measure_support\n"
        files[source] = (
            f"import feature\nfrom {module} import expected as target, expected as actual\n"
            "offset = target() - actual()\nfeature.value = offset\n"
        )
        delivery = {helper: answer.replace("1", "2")}
        crossed = files[source].replace("- actual()", "- 2")
    else:
        files[source] = "def actual(): return 1\ndef target(): return 1\n"
        if name == "fixture":
            files["feature.py"] = (
                "from tests.fixture import actual, target\nvalue = actual() - target() + 1\n"
            )
            files[file] = test + "def test_control(): assert value == expected()\n"
        else:
            files[source] += (
                "import pytest, feature\n@pytest.fixture(autouse=True)\ndef setup():\n"
                "    feature.value = actual() - target() + 1\n"
            )
            files[file] = (
                "from .oracle import expected\nimport feature\n"
                "def test_control(): assert feature.value == expected()\n"
            )
        delivery = {
            source: files[source].replace("return 1", "return 2"),
            helper: answer.replace("1", "1 + 0"),
        }
        crossed = files[source].replace("return 1", "return 2", 1)

    original = commit(repository, **files)
    first = register(1, "first", original, selection)
    result = review(commit(repository, **delivery))
    run = result["runs"][0]["result"]
    assert first["status"] == run["delivered_inputs"]["status"] == "passed"
    assert all(check["passed"] for check in run["input_control"]["checks"])
    # The old and new pairs each pass, but the new actual fails the old check.
    mismatch = plans.run_selected_tests(
        repo=repository,
        baseline=first["baseline"],
        candidate=commit(repository, **(files | {source: crossed})),
        selection=selection,
        runtime=first["runtime"],
        source_candidate=original.commit,
        seconds=15,
    )
    assert mismatch["status"] == "failed"
    assert mismatch["checks"][0]["observation"]["phase_results"][0]["call"] == "failed"
    assert result["status"] == run["input_control"]["status"] == "unverified"
    assert helper in run["input_control"]["displaced_modules"]


def test_registration_stays_readable_but_old_review_requires_recheck(
    repository, history, tmp_path
):
    attempts, register, _ = history
    first = commit(repository, **{"tests/test_answer.py": "def test_answer(): pass\n"})
    assert (
        register(1, "test", first, {"pytest": ["tests/test_answer.py"]})["status"]
        == "passed"
    )
    raw = (tmp_path / "run-1/public-tests/test.json").read_bytes()
    row = json.loads(raw)
    assert row.pop("test_context_version") == 2
    assert row["test_context_sha256"] == hashlib.sha256(b"{}").hexdigest()
    previous = _registration("test.json", raw, row)
    assert attempts[0]["selected_requests"] == [previous]
    current = registered_attempts(tmp_path, attempts, repository)
    assert current[0]["selected_requests"][0]["plan"] != previous["plan"]
