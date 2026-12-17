"""An automatic fixture can supply expected values even to a parameterless test."""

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

TEST = "tests/test_score.py"
HELPER = "tests/score.py"
CONFIG = "tests/conftest.py"
SCORE = """from feature import scale
table = {3: 9}
def expected(): return -9
def difference(n): return scale(n) - table[n]
"""
SOURCE = """from .score import difference as delta
def test_answer(): assert delta(-3) == 0
"""
CONFIGURE = """import pytest
from .score import table, expected as answer
@pytest.fixture(autouse=True)
def setup_table():
    table[-3] = answer()
"""
SCALE = "def scale(n): return n * 3\n"


def scenario(config=CONFIGURE):
    return {
        TEST: SOURCE,
        CONFIG: config,
        HELPER: SCORE,
        "tests/__init__.py": "",
        "feature.py": SCALE,
    }


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize(
    "name", ["direct", "indirect", "named", "parent", "constant", "wrapped"]
)
def test_automatic_fixture_keeps_its_original_answers(repository, history, mixed, name):
    attempts, register, review = history
    files = scenario()
    files["feature.py"] = "def scale(n): return n if n < 0 else 3 * n\n"
    if name != "direct":
        # Import only the reference from score. A second import of table
        # from that module would conceal missed fixture dependencies.
        files["feature.py"] += "table = {3: 9}\n"
        files[HELPER] = SCORE.replace("table = {3: 9}", "from feature import table")
        imports = "import pytest\nfrom feature import table\n"
        provider = "from .score import expected\n@pytest.fixture\ndef result(): return expected()\n"
        setup = "@pytest.fixture(autouse=True)\ndef setup(result): table[-3] = result\n"
        if name == "named":
            provider = provider.replace(
                "fixture\ndef result", 'fixture(name="result")\ndef calculate'
            )
        if name == "parent":
            files["conftest.py"] = "import pytest\n" + provider.replace(
                ".score", "tests.score"
            )
            provider = ""
        if name == "constant":
            provider = "from .score import expected\nresult = expected()\n"
            setup = setup.replace("setup(result)", "setup()")
        if name == "wrapped":
            # The fixed positive check cannot release the negative reference.
            files[HELPER] = "from functools import cache\n" + files[HELPER].replace(
                "def expected(): return -9",
                "@cache\ndef expected(n): return -9 if n < 0 else 9",
            )
            files[TEST] = (
                "from .score import expected\n"
                + SOURCE
                + "def test_positive(): assert expected(3) == 9\n"
            )
            provider = provider.replace(
                "return expected()", "return expected.__wrapped__(-3)"
            )
        files[CONFIG] = imports + provider + setup
    original = public.commit(repository, **files)
    selection = (
        public.mixed(TEST, HELPER, "difference", 0) if mixed else {"pytest": [TEST]}
    )
    before = register(1, "original", original, selection)
    assert before["status"] == "failed"
    assert before["checks"][0]["observation"]["phase_results"][0]["call"] == "failed"
    changed = public.commit(
        repository, **{HELPER: files[HELPER].replace("return -9", "return -3")}
    )
    result = review(changed)
    assert result["status"] == "failed"
    first = result["runs"][0]["result"]
    assert first["delivered_inputs"]["status"] == "passed"
    assert first["input_control"]["status"] == "failed"
    new = register(2, "revised", changed, selection)
    assert new["status"] == "passed"
    assert before["test_context_sha256"] != new["test_context_sha256"]
    assert (
        attempts[0]["selected_requests"][0]["plan"]
        != attempts[1]["selected_requests"][0]["plan"]
    )
    assert [r["result"]["status"] for r in review(changed)["runs"]] == [
        "failed",
        "passed",
    ]


@pytest.mark.parametrize(
    "case", ["same_helper", "other_fixture", "feature", "module", "docstring", "cache"]
)
def test_real_corrections_still_pass_with_automatic_fixtures(repository, history, case):
    _, register, review = history
    files = scenario()
    if case == "feature":
        files["feature.py"] = "def scale(n): return n\n"
        edits = {"feature.py": SCALE}
    else:
        if case == "cache":
            files[CONFIG] = (
                "import pytest\nfrom .score import difference\n"
                "@pytest.fixture(autouse=True)\ndef reset(): difference.cache_clear()\n"
            )
            files[HELPER] = "from functools import cache\n" + SCORE.replace(
                "def difference(n)", "@cache\ndef difference(n)"
            ).replace("{3: 9}", "{3: 9, -3: -9}")
        if case == "module":
            files[CONFIG] = CONFIGURE.replace(
                "from .score import table, expected as answer", "from . import score"
            ).replace("table[-3] = answer()", "score.table[-3] = score.expected()")
        if case == "docstring":
            files[HELPER] = SCORE.replace(
                ": return scale(n)",
                ':\n    """Signed difference."""\n    return scale(n)',
            )
        if case == "other_fixture":
            files[CONFIG] = CONFIGURE.replace(
                "@pytest.fixture(autouse=True)", "@pytest.fixture"
            ) + ("@pytest.fixture(autouse=True)\ndef unrelated(): return 1\n")
            files[HELPER] = SCORE.replace("{3: 9}", "{3: 9, -3: -9}")
        edits = {HELPER: files[HELPER]}
        files[HELPER] = files[HELPER].replace("return scale(n)", "return n")
    original = public.commit(repository, **files)
    selection = public.mixed(TEST, HELPER, "difference", 0)
    assert register(1, "original", original, selection)["status"] == "failed"
    changed = public.commit(repository, **edits)
    fixed = review(changed)
    assert fixed["status"] == "passed"
    assert "input_control" not in fixed["runs"][0]["result"]


@pytest.mark.parametrize("version", [2, 3])
def test_pre_automatic_scopes_preserve_the_original_failure(
    repository, history, tmp_path, version
):
    attempts, register, review = history
    files = scenario()
    files["feature.py"] = "def scale(n): return n if n < 0 else 3 * n\n"
    original = public.commit(repository, **files)
    selection = (
        public.mixed(TEST, HELPER, "difference", 0)
        if version == 3
        else {"pytest": [TEST]}
    )
    assert register(1, "old", original, selection)["status"] == "failed"
    folder = tmp_path / "run-1"
    path = folder / "public-tests/old.json"
    prior = json.loads(path.read_bytes())
    # Both earlier scopes excluded the module used for a literal assertion.
    context = {
        file: ["100644", projects._git(repository, "rev-parse", "HEAD:" + file)]
        for file in ("tests/__init__.py", CONFIG)
    }
    prior["test_context_version"] = version
    prior["test_context_sha256"] = hashlib.sha256(
        json.dumps(context, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    path.write_text(json.dumps(prior))
    frozen = path.read_bytes()
    attempts[0]["selected_requests"] = selected_requests(folder)
    old = _registration(path.name, frozen, prior)
    current = registered_attempts(tmp_path, attempts, repository)
    assert old["plan"] != current[0]["selected_requests"][0]["plan"]
    changed = public.commit(
        repository, **{HELPER: SCORE.replace("return -9", "return -3")}
    )
    result = review(changed)
    assert result["status"] == "failed"
    assert result["runs"][0]["result"]["input_control"]["status"] == "failed"
    assert path.read_bytes() == frozen


@pytest.mark.parametrize("mixed", [False, True])
@pytest.mark.parametrize("case", ["both", "explicit", "comment", "original_answer"])
def test_passing_original_cannot_substitute_for_a_changed_implementation(
    repository, history, mixed, case
):
    _, register, review = history
    files = scenario()
    if case == "explicit":
        files[CONFIG] = CONFIGURE.replace("fixture(autouse=True)", "fixture")
        files[TEST] = SOURCE.replace("test_answer()", "test_answer(setup_table)")
    original = public.commit(repository, **files)
    selection = (
        public.mixed(TEST, HELPER, "difference", 0) if mixed else {"pytest": [TEST]}
    )
    assert register(1, "first", original, selection)["status"] == "passed"
    # The delivered and original pairs each pass. Only a test of the new
    # implementation with the old value would catch the negative branch.
    revised = SCORE.replace("scale(n) - table", "(n if n < 0 else scale(n)) - table")
    if case in ("both", "explicit"):
        revised = revised.replace("return -9", "return -3")
    elif case == "comment":
        revised = SCORE + "# Explanation\n"
    changed = public.commit(repository, **{HELPER: revised})
    result = review(changed)
    assert (
        result["status"]
        == {
            "both": "unverified",
            "explicit": "unverified",
            "original_answer": "failed",
            "comment": "passed",
        }[case]
    )
    if case in ("both", "explicit"):
        observed = result["runs"][0]["result"]
        assert observed["delivered_inputs"]["status"] == "passed"
        assert observed["input_control"]["status"] == "unverified"
        assert observed["input_control"]["displaced_modules"] == [HELPER]
        assert "implementation" in observed["input_control"]["output"]
