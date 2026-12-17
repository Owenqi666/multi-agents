"""A public fixture stays an input even if its module supplies a second check."""

import hashlib
import json

import pytest
import test_owner_helper_roles as public
import test_project_cli as projects

from multi_agent.cli.owner_selected_review import (
    _registration,
    registered_attempts,
    selected_requests,
)

repository = public.repository
history = public.history


def selected_files(layout):
    test = "tests/test_answer.py"
    config = "tests/conftest.py"
    measured = config
    setup = "import pytest\n"
    helper = "def calibrate(n): return n\n"
    if layout in ("root", "root_helper"):
        test, config = "test_answer.py", "conftest.py"
        measured = config
    if layout in ("helper", "root_helper", "bare", "package", "init"):
        measured = "tests/adapter.py"
        prefix = ".adapter"
        if layout == "root_helper":
            prefix = "tests.adapter"
        if layout == "bare":
            prefix = "adapter"
        if layout == "package":
            measured = "tests/adapter/__init__.py"
        if layout == "init":
            measured, prefix = "tests/__init__.py", "."
        setup += f"from {prefix} import answer\n"
    files = {
        test: "from feature import value\ndef test_answer(expected): assert value == expected\n",
        config: setup + "@pytest.fixture\ndef expected(): return answer()\n",
    }
    if layout not in ("root", "bare"):
        files["tests/__init__.py"] = ""
    files[measured] = files.get(measured, "") + helper + "def answer(): return 1\n"
    selection = public.mixed(test, measured, "calibrate", 3)
    selection["python"] = selection["python"].replace(".__init__ import", " import")
    return files, selection, measured


@pytest.mark.parametrize(
    "layout", ["root", "direct", "helper", "root_helper", "bare", "package", "init"]
)
def test_measuring_a_second_function_cannot_release_fixture_inputs(
    repository, history, layout
):
    attempts, register, review = history
    files, selection, measured = selected_files(layout)
    first = public.commit(repository, **files)
    old = register(1, "original", first, selection)
    assert old["status"] == "failed"
    assert [row["passed"] for row in old["checks"]] == [False, True]
    changed = public.commit(
        repository, **{measured: files[measured].replace("return 1", "return 0")}
    )
    later = register(2, "revised", changed, selection)
    assert later["status"] == "passed"
    result = review(changed)
    assert result["status"] == "failed"
    assert [r["result"]["status"] for r in result["runs"]] == ["failed", "passed"]
    original = result["runs"][0]["result"]
    assert original["delivered_inputs"]["status"] == "passed"
    control = original["input_control"]
    assert control["candidate"] == changed.commit
    assert [row["passed"] for row in control["checks"]] == [False, True]
    assert control["test_context_sha256"] == old["test_context_sha256"]
    assert old["test_context_sha256"] != later["test_context_sha256"]
    assert (
        attempts[0]["selected_requests"][0]["plan"]
        != attempts[1]["selected_requests"][0]["plan"]
    )


@pytest.mark.parametrize("case", ["independent", "measured", "indirect"])
def test_changing_a_fixture_body_checks_which_implementation_the_control_ran(
    repository, history, case
):
    _, register, review = history
    files, selection, target = selected_files("helper")
    if case == "indirect":
        files[target] = (
            files[target].replace("return n", "return n if n >= 0 else adjust(n)")
            + "def adjust(n): return n\n"
        )
    original = public.commit(repository, **files)
    assert register(1, "first", original, selection)["status"] == "failed"
    # The intended repair is in feature.py. Rewriting an independent
    # fixture cannot invalidate a measurement of the same calibrate().
    helper = files[target].replace("return 1", "return 1 + 0")
    if case == "measured":
        helper = helper.replace("return n", "return abs(n)")
    if case == "indirect":
        helper = helper.replace("adjust(n): return n", "adjust(n): return abs(n)")
    repaired = public.commit(
        repository, **{"feature.py": "value = 1\n", target: helper}
    )
    result = review(repaired)
    expected = "passed" if case == "independent" else "unverified"
    assert result["status"] == expected
    observed = result["runs"][0]["result"]
    assert observed["delivered_inputs"]["status"] == "passed"
    assert observed["input_control"]["status"] == expected


@pytest.mark.parametrize("layout", ["direct", "helper"])
def test_delivery_repair_and_unrelated_fixture_need_no_control(
    repository, history, layout
):
    _, register, review = history
    files, selection, _ = selected_files(layout)
    first = public.commit(repository, **files)
    assert register(1, "original", first, selection)["status"] == "failed"
    repaired = public.commit(
        repository, **{"feature.py": "value = 1\n", "other/conftest.py": "# unused\n"}
    )
    result = review(repaired)
    assert result["status"] == "passed"
    run = result["runs"][0]["result"]
    assert run["candidate"] == repaired.commit
    assert "input_control" not in run


@pytest.mark.parametrize("version", [None, 2])
def test_prior_mixed_selection_requires_review_against_its_original_fixture(
    repository, history, tmp_path, version
):
    attempts, register, review = history
    files, selection, target = selected_files("direct")
    first = public.commit(repository, **files)
    assert register(1, "old", first, selection)["status"] == "failed"
    folder = tmp_path / "run-1"
    file = folder / "public-tests/old.json"
    prior = json.loads(file.read_bytes())
    # The old scope ignored the measured conftest. Only the package marker
    # belonged to its second-generation Python helper set.
    context = {}
    if version is None:
        prior.pop("test_context_version", None)
    else:
        prior["test_context_version"] = version
        context["tests/__init__.py"] = [
            "100644",
            projects._git(repository, "rev-parse", "HEAD:tests/__init__.py"),
        ]
    prior["test_context_sha256"] = hashlib.sha256(
        json.dumps(context, separators=(",", ":")).encode()
    ).hexdigest()
    file.write_text(json.dumps(prior))
    frozen = file.read_bytes()
    attempts[0]["selected_requests"] = selected_requests(folder)
    original = _registration(file.name, frozen, prior)
    current = registered_attempts(tmp_path, attempts, repository)
    assert original["plan"] != current[0]["selected_requests"][0]["plan"]
    changed = public.commit(
        repository, **{target: files[target].replace("return 1", "return 0")}
    )
    result = review(changed)
    assert result["status"] == "failed"
    assert result["runs"][0]["result"]["input_control"]["status"] == "failed"
    assert file.read_bytes() == frozen


def test_a_measured_tool_not_used_by_the_fixture_can_still_be_fixed(
    repository, history
):
    _, register, review = history
    files, selection, measured = selected_files("helper")
    config = "tests/conftest.py"
    files[config] = files[config].replace(
        "from .adapter import answer", "def answer(): return 0"
    )
    files[measured] = "def calibrate(n): return 0\n"
    first = public.commit(repository, **files)
    registered = register(1, "original", first, selection)
    assert [c["passed"] for c in registered["checks"]] == [True, False]
    changed = public.commit(repository, **{measured: "def calibrate(n): return n\n"})
    result = review(changed)
    assert result["status"] == "passed"
    assert "input_control" not in result["runs"][0]["result"]


@pytest.mark.parametrize("layout", ["helper", "bare", "package", "init"])
def test_fixed_value_measurement_is_not_an_unused_fixtures_input(
    repository, history, layout
):
    _, register, review = history
    files, _, target = selected_files(layout)
    config = "tests/conftest.py"
    imported = files[config].splitlines()[1].replace("answer", "triple")
    files[config] = (
        f"import pytest\n{imported}\n@pytest.fixture\ndef unused(): return triple(1)\n"
    )
    files["tests/test_answer.py"] = (
        f"{imported} as apply\ndef test_answer(): assert apply(-3) == -9\n"
    )
    files[target] = "def triple(n): return n\n"
    first = public.commit(repository, **files)
    selected = public.mixed("tests/test_answer.py", target, "triple", 9)
    selected["python"] = selected["python"].replace(".__init__ import", " import")
    old = register(1, "first", first, selected)
    assert old["status"] == "failed"
    assert [check["passed"] for check in old["checks"]] == [False, False]
    fixed = public.commit(repository, **{target: "def triple(n): return 3 * n\n"})
    result = review(fixed)
    assert result["status"] == "passed"
    assert "input_control" not in result["runs"][0]["result"]


@pytest.mark.parametrize("fixed", [False, True])
def test_a_new_fixture_import_keeps_the_original_direct_measurement(
    repository, history, fixed
):
    _, register, review = history
    files, selection, target = selected_files("helper")
    config = "tests/conftest.py"
    after = files[config]
    files[config] = "import pytest\n@pytest.fixture\ndef expected(): return 1\n"
    first = public.commit(repository, **files)
    assert register(1, "original", first, selection)["status"] == "failed"
    edits = (
        {"feature.py": "value = 1\n"}
        if fixed
        else {target: files[target].replace("return 1", "return 0")}
    )
    changed = public.commit(repository, **{config: after, **edits})
    result = review(changed)
    row = result["runs"][0]["result"]
    assert row["delivered_inputs"]["status"] == "passed"
    assert result["status"] == ("passed" if fixed else "failed")
    assert [c["passed"] for c in row["input_control"]["checks"]] == [fixed, True]


@pytest.mark.parametrize("layout", ["bare", "package", "init"])
def test_a_measured_module_can_supply_expected_values_directly(
    repository, history, layout
):
    _, register, review = history
    files, selection, target = selected_files(layout)
    source = files.pop("tests/conftest.py")
    imported = next(line for line in source.splitlines() if "import answer" in line)
    files["tests/test_answer.py"] = (
        f"{imported}\nfrom feature import value\n"
        "def test_answer(): assert value == answer()\n"
    )
    first = public.commit(repository, **files)
    original = register(1, "first", first, selection)
    assert [check["passed"] for check in original["checks"]] == [False, True]
    changed = public.commit(
        repository, **{target: files[target].replace("return 1", "return 0")}
    )
    result = review(changed)
    assert result["status"] == "failed"
    run = result["runs"][0]["result"]
    assert run["delivered_inputs"]["status"] == "passed"
    assert [check["passed"] for check in run["input_control"]["checks"]] == [
        False,
        True,
    ]


def test_bare_import_in_package_uses_the_first_nonpackage_parent(repository, history):
    _, register, review = history
    files, selection, target = selected_files("bare")
    for file in ("conftest.py", "test_answer.py"):
        files["tests/leaf/" + file] = files.pop("tests/" + file)
    files["tests/leaf/__init__.py"] = ""
    selection["observations"][0]["file"] = "tests/leaf/test_answer.py"
    first = public.commit(repository, **files)
    old = register(1, "first", first, selection)
    assert [check["passed"] for check in old["checks"]] == [False, True]
    changed = public.commit(
        repository, **{target: files[target].replace("return 1", "return 0")}
    )
    result = review(changed)
    assert result["status"] == "failed"
    assert result["runs"][0]["result"]["input_control"]["status"] == "failed"
