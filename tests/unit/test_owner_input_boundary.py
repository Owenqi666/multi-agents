"""A shared dependency can supply both the public API and its answer."""

import pytest
import test_owner_helper_roles as public

repository = public.repository
history = public.history
TEST = "tests/test_answer.py"
HELPER = "tests/fixture.py"
ORACLE = "tests/oracle.py"
APP = "from tests.fixture import actual\ndef scale(n): return actual(n)\n"
CHECK = (
    "from .oracle import expected\ndef test_answer(): assert scale(-3) == expected()\n"
)
ACTUAL = "def actual(n): return n * 3\n"
TARGET = "def target(): return -9\n"


@pytest.mark.parametrize(
    "route",
    [
        "oracle",
        "fixture",
        "constant",
        "module",
        "dotted",
        "local",
        "forward",
        "alias",
        "global",
        "nested",
        "layers",
        "cycle",
        "reexports",
        "wildcard",
        "module_alias",
    ],
)
def test_control_cannot_restore_both_sides_of_a_comparison(repository, history, route):
    _, register, review = history
    files = {"tests/__init__.py": "", "feature.py": APP}
    check, reference, helper = CHECK, TARGET, HELPER
    mixed = route in ("fixture", "module")
    if route == "fixture":
        files["tests/conftest.py"] = (
            "import pytest\nfrom .fixture import target\n"
            "@pytest.fixture\ndef expected(): return target()\n"
        )
        check = "def test_answer(expected): assert scale(-3) == expected\n"
    elif route == "local":
        helper = "tests/conftest.py"
        files["feature.py"] = APP.replace("tests.fixture", "tests.conftest")
        reference += "import pytest\n@pytest.fixture\ndef expected(): return target()\n"
        check = "def test_answer(expected): assert scale(-3) == expected\n"
    elif route == "constant":
        check = "from .fixture import target\ndef test_answer(): assert scale(-3) == target\n"
        reference = "target = -9\n"
    else:
        files[ORACLE] = "from .fixture import target\ndef expected(): return target()\n"
        if route == "module":
            files["feature.py"] = (
                "import tests.fixture as f\ndef scale(n): return f.actual(n)\n"
            )
        if route == "dotted":
            files["feature.py"] = (
                "import tests.fixture\ndef scale(n): return tests.fixture.actual(n)\n"
            )
        if route == "forward":
            files["feature.py"] = APP.replace("tests.fixture", "bridge")
            files["bridge.py"] = "from tests.fixture import actual\n"
        if route == "alias":
            files["tests/bindings.py"] = "from .fixture import target as answer\n"
            files[ORACLE] = (
                "from .bindings import answer\ndef expected(): return answer()\n"
            )
        if route in ("layers", "cycle"):
            files["feature.py"] = APP.replace("tests.fixture", "bridge")
            files["bridge.py"] = "from proxy import transform as actual\n"
            files["proxy.py"] = "from tests.fixture import actual as transform\n"
            if route == "cycle":
                files["proxy.py"] += "import bridge\ndef link(): return bridge.actual\n"
        if route == "reexports":
            files[ORACLE] = "from .bindings import answer as expected\n"
            files["tests/bindings.py"] = "from .proxy import truth as answer\n"
            files["tests/proxy.py"] = "from .fixture import target as truth\n"
        if route == "wildcard":
            files["feature.py"] = APP.replace("import actual", "import *")
        if route == "module_alias":
            files["feature.py"] = (
                "from bridge import helper\ndef scale(n): return helper.actual(n)\n"
            )
            files["bridge.py"] = "import tests.fixture as helper\n"
    files[TEST] = "from feature import scale\n" + check
    actual = ACTUAL
    broken = "def actual(n): return n if n < 0 else n * 3\n"
    if route == "global":
        actual = "FACTOR = 3\ndef actual(n): return n * (FACTOR if n < 0 else 3)\n"
        broken = actual.replace("FACTOR = 3", "FACTOR = 1")
    if route == "nested":
        reference = (
            "BASE = -9\ndef expected_value(): return BASE\n"
            "def target(): return expected_value()\n"
        )
    files[helper] = actual + reference
    original = public.commit(repository, **files)
    selection = (
        public.mixed(TEST, "feature.py", "scale", 9) if mixed else {"pytest": [TEST]}
    )
    first = register(1, "original", original, selection)
    assert first["status"] == "passed"

    # Only the negative input regresses. The independent +3 observation still passes.
    single = public.commit(repository, **{helper: broken + reference})
    failed = review(single)["runs"][0]["result"]
    assert failed["status"] == "failed"
    assert failed["checks"][0]["observation"]["phase_results"][0]["call"] == "failed"
    paired = public.commit(
        repository, **{helper: broken + reference.replace("-9", "-3")}
    )
    result = review(paired)
    row = result["runs"][0]["result"]
    control = row["input_control"]
    assert row["delivered_inputs"]["status"] == "passed"
    assert all(check["passed"] for check in control["checks"])
    assert control["test_context_sha256"] == first["test_context_sha256"]
    assert result["status"] == control["status"] == "unverified"
    assert control["displaced_modules"] == [helper]

    # Rewriting just an independent answer can still verify the delivered implementation.
    repaired = public.commit(
        repository, **{helper: actual + reference.replace("-9", "-9 + 0")}
    )
    assert review(repaired)["status"] == "passed"


@pytest.mark.parametrize("sibling", [False, True])
def test_two_internal_changes_do_not_imply_a_changed_answer(
    repository, history, sibling
):
    _, register, review = history
    files = {
        "tests/__init__.py": "",
        TEST: "from feature import scale\n" + CHECK,
        ORACLE: "def expected(): return -9\n",
        "feature.py": (
            "from tests.fixture import actual, target\n"
            "def scale(n): return actual(n) - target() - 9\n"
        ),
        HELPER: ACTUAL + TARGET,
        "tests/conftest.py": (
            "import pytest\nfrom .fixture import target\n"
            "@pytest.fixture\ndef unused(): return target()\n"
        ),
    }
    plan = TEST
    if sibling:
        files[TEST] += (
            "from .fixture import target\ndef test_other(): assert target() == -9\n"
        )
        plan += "::test_answer"
    first = public.commit(repository, **files)
    assert register(1, "first", first, {"pytest": [plan]})["status"] == "passed"
    revised = "def actual(n): return n * 3 + 1\ndef target(): return -8\n"
    after = public.commit(repository, **{HELPER: revised})
    result = review(after)
    assert result["status"] == "passed"
    assert result["runs"][0]["result"]["input_control"]["status"] == "passed"


@pytest.mark.parametrize("reexport", [False, True])
def test_control_must_not_restore_both_modules(repository, history, reexport):
    _, register, review = history
    reference = "tests/values.py" if reexport else ORACLE
    files = {
        "tests/__init__.py": "",
        "feature.py": APP,
        TEST: "from feature import scale\n" + CHECK.replace("expected()", "expected"),
        HELPER: ACTUAL,
        reference: "expected = -9\n",
    }
    if reexport:
        files[ORACLE] = "from .values import expected\n"
    start = public.commit(repository, **files)
    first = register(1, "first", start, {"pytest": [TEST]})
    assert first["status"] == "passed"
    broken = "def actual(n): return n * 3 if n >= 0 else n\n"

    def assess(actual, expected):
        return review(
            public.commit(repository, **{HELPER: actual, reference: expected})
        )

    assert assess(broken, files[reference])["status"] == "failed"
    result = assess(broken, "expected = -3\n")
    row = result["runs"][0]["result"]
    control = row["input_control"]
    assert row["delivered_inputs"]["status"] == "passed"
    assert all(c["passed"] for c in control["checks"])
    assert control["test_context_sha256"] == first["test_context_sha256"]
    assert result["status"] == control["status"] == "unverified"
    assert control["displaced_modules"] == [HELPER]
    assert assess(ACTUAL, files[reference])["status"] == "passed"
    assert assess(ACTUAL, "expected = -9 + 0\n")["status"] == "passed"


@pytest.mark.parametrize("measurement", ["stable", "actual", "redefined"])
def test_an_extra_observation_cannot_hide_a_changed_shared_implementation(
    repository, history, measurement
):
    _, register, review = history
    # A later definition of the same name is the one exercised by the test.
    prefix = "def actual(n): return 7\n" if measurement == "redefined" else ""
    stable = "def stable(n): return n * 3\n"
    original = prefix + ACTUAL + TARGET + stable + "def unrelated(): return 1\n"
    files = {
        "tests/__init__.py": "",
        "feature.py": APP,
        HELPER: original,
        "tests/conftest.py": (
            "import pytest\nfrom .fixture import target\n"
            "@pytest.fixture\ndef expected(): return target()\n"
        ),
        TEST: (
            "from feature import scale\n"
            "def test_answer(expected): assert scale(-3) == expected\n"
        ),
    }
    initial = public.commit(repository, **files)
    measured = "actual" if measurement == "actual" else "stable"
    selection = public.mixed(TEST, HELPER, measured, 9)
    first = register(1, "first", initial, selection)
    assert first["status"] == "passed"

    def assess(source):
        return review(public.commit(repository, **{HELPER: source}))

    # An independent rewrite and a comment leave both implementations intact.
    independent = original.replace("-9", "-9 + 0").replace("return 1", "return 2")
    assert assess(independent)["status"] == "passed"
    assert assess(original + "# Only a comment\n")["status"] == "passed"
    broken = original.replace(ACTUAL, "def actual(n): return n if n < 0 else n * 3\n")
    counterexample = assess(broken)["runs"][0]["result"]
    assert counterexample["status"] == "failed"
    assert [c["passed"] for c in counterexample["checks"]] == [False, True]

    result = assess(broken.replace("-9", "-3"))
    run = result["runs"][0]["result"]
    control = run["input_control"]
    assert run["delivered_inputs"]["status"] == "passed"
    assert all(c["passed"] for c in control["checks"])
    assert control["test_context_sha256"] == first["test_context_sha256"]
    assert result["status"] == control["status"] == "unverified"
    assert control["displaced_modules"] == [HELPER]
