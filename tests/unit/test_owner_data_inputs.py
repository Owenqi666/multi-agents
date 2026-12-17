"""Selected pytest reads an answer file while public code delegates to tests/helpers."""

import json
import sys

import pytest
import test_owner_replacement_inputs as fixture

from multi_agent.cli.owner_evidence import _selected
from multi_agent.cli.owner_selected_review import registered_attempts
from multi_agent.cli.owner_selected_tests import run_selected_tests
from multi_agent.cli.workspaces import load_owner_scope
from multi_agent.core.whole_task_flow import (
    selected_evidence_key,
    selected_verification_passed,
)

history = fixture.history
raw_repo = fixture.repository
commit = fixture.commit
TEST = "tests/test_scale.py"
LITERAL = "tests/test_fixed.py"
HELPER = "tests/helpers/arithmetic.py"
GOOD = "def triple(n): return 3 * n\n"
BROKEN = "def triple(n): return 3*n if n >= 0 else 3*n + 1\n"
FIXED = "def triple(n): return n * 3\n"
FORWARD = (
    "from tests.helpers.arithmetic import triple\ndef scale(n): return triple(n)\n"
)


@pytest.fixture
def repository(raw_repo, request):
    ext = request.param
    rules = {
        "version": 1,
        "commands": {
            "pytest": {"executable": sys.executable, "args": ["-m", "pytest", TEST]}
        },
        "implementation": [],
        "protected_paths": [".multi-agent/**"],
    }
    answer = f"tests/answer.{ext}"
    read = f"Path('{answer}').read_text()"
    expected = f"int({read})" if ext == "txt" else f"json.loads({read})"
    commit(
        raw_repo,
        **{
            ".multi-agent/rules.yaml": json.dumps(rules),
            "README.md": "scale(n) = 3*n for every integer, including scale(-3) = -9.\n",
            "app.py": FORWARD,
            "tests/__init__.py": "",
            "tests/helpers/__init__.py": "",
            HELPER: GOOD,
            answer: "-9\n",
            TEST: "from app import scale\nfrom pathlib import Path\n"
            + ("import json\n" if ext == "json" else "")
            + f"def test_scale(): assert scale(-3) == {expected}\n",
            LITERAL: "from app import scale\ndef test_scale(): assert scale(-3) == -9\n",
        },
    )
    return raw_repo


@pytest.mark.parametrize("repository", ["txt", "json"], indirect=True)
@pytest.mark.parametrize(
    "case",
    [
        "matched_wrong",
        "matched_alias",
        "repaired",
        "answer_only",
        "helper_only",
        "outside",
        "literal",
        "unused_sibling",
    ],
)
def test_data_control(repository, history, request, case):
    attempts, register, review = history
    ext = request.node.callspec.params["repository"]
    answer = f"tests/answer.{ext}"
    first = {"notes.md": "Register the original scale contract.\n"}
    selected = TEST
    if case == "matched_alias":
        first["app.py"] = "from tests.helpers.arithmetic import triple as scale\n"
    if case == "literal":
        selected = LITERAL
    if case == "unused_sibling":
        selected = "tests/test_sibling.py"
        first[selected] = (
            (repository / LITERAL).read_text()
            + "def test_previews():\n    from pathlib import Path\n"
            + f"    assert int(Path('{answer}').read_text()) == -9\n"
        )
    start = commit(repository, **first)
    row = register(1, "original", start, fixture.plan(selected))
    assert row["status"] == "passed"
    if case != "unused_sibling":
        assert row["test_sources"][selected]["source_kind"] == "original"
    assert load_owner_scope(repository, row["baseline"], None).frozen is not None
    changes = {
        "matched_wrong": {HELPER: BROKEN, answer: "-8\n"},
        "matched_alias": {HELPER: BROKEN, answer: "-8\n"},
        "literal": {HELPER: FIXED, answer: "-8\n"},
        "unused_sibling": {HELPER: FIXED, answer: "-8\n"},
        "repaired": {HELPER: FIXED, answer: " -9\n"},
        "answer_only": {answer: "-8\n"},
        "helper_only": {HELPER: BROKEN},
        "outside": {"app.py": BROKEN.replace("triple", "scale"), answer: "-8\n"},
    }
    delivered = commit(repository, **changes[case])
    checked = review(delivered)
    result = checked["runs"][0]["result"]
    witness = run_selected_tests(
        repo=repository,
        baseline=row["baseline"],
        candidate=delivered,
        selection=fixture.plan(LITERAL),
        runtime=row["runtime"],
        seconds=15,
    )
    assert witness["candidate"] == result["candidate"] == delivered.commit
    assert witness["tree"] == result["tree"] == delivered.tree
    assert witness["test_sources"][LITERAL]["source_kind"] == "original"
    assert witness["status"] == (
        "passed"
        if case in {"repaired", "answer_only", "literal", "unused_sibling"}
        else "failed"
    )
    assert result["test_context_sha256"] != row["test_context_sha256"]
    readback(repository, attempts, checked, delivered, [])
    if case in {"matched_wrong", "matched_alias"}:
        restore_only_answer(repository, row, answer)
        assert checked["status"] == "failed"
        assert result["input_control"]["retained_implementation"]["functions"] == [
            "triple"
        ]
    if case in {"matched_wrong", "matched_alias", "outside", "repaired"}:
        assert result["delivered_inputs"]["status"] == "passed"
        control = result["input_control"]
        assert (
            control.get("retained_implementation", {}).get("registered_context_sha256")
            or control["test_context_sha256"]
        ) == row["test_context_sha256"]
    if case in {"repaired", "literal", "unused_sibling"}:
        assert checked["status"] == "passed"
    elif case in {"matched_wrong", "matched_alias"}:
        assert checked["status"] in {"failed", "unverified"}, (
            checked["status"],
            control["status"],
            witness["status"],
        )
    else:
        assert checked["status"] == "failed"


def readback(repository, attempts, checked, delivered, previous):
    root = repository.parent
    record = fixture.archive(root, len(previous) + 1, checked)
    record["request"]["selected_public_plans"] = selected_evidence_key(
        registered_attempts(root, attempts, repository)
    )
    _selected(
        root,
        repository,
        attempts,
        record,
        record,
        {"candidate": delivered.commit, "tree": delivered.tree},
        previous=previous,
    )
    accepted = selected_verification_passed(record)
    assert accepted == (checked["status"] == "passed")


@pytest.mark.parametrize("repository", ["txt", "json"], indirect=True)
@pytest.mark.parametrize("route", ["moved_wrong", "moved_good", "moved_literal"])
def test_reference_after_replacement(repository, history, request, route):
    attempts, register, review = history
    ext = request.node.callspec.params["repository"]
    answer = f"tests/answer.{ext}"
    combined = "tests/test_both.py"
    combined_test = (
        "from .helpers.arithmetic import expected\n"
        + (repository / TEST).read_text().rstrip()
        + " == expected()\n"
    )
    original_helper = GOOD + "def expected(): return -9\n"
    start = commit(repository, **{HELPER: original_helper, combined: combined_test})
    original = register(1, "first", start, fixture.plan(combined))
    assert original["status"] == "passed"
    interim = commit(
        repository,
        **{
            HELPER: BROKEN + "def expected(): return -8\n",
            answer: "-8\n",
        },
    )
    before = review(interim)
    assert before["status"] == "unverified"
    assert before["runs"][0]["result"]["input_control"]["displaced_modules"] == [HELPER]
    prior = [fixture.archive(repository.parent, 1, before)]
    target = LITERAL if route == "moved_literal" else TEST
    spec = fixture.plan(target, "first")
    # Restore all test Python files byte-for-byte, leaving only the data file changed.
    delivered = commit(
        repository,
        **{
            HELPER: original_helper,
            "app.py": (BROKEN if route == "moved_wrong" else FIXED).replace(
                "triple", "scale"
            ),
            answer: " -9\n" if route == "moved_good" else "-8\n",
            "notes.md": "The implementation was moved to app.py.\n",
        },
    )
    replacement = register(2, "next", delivered, spec)
    assert replacement["status"] == "passed"
    assert replacement["test_sources"][target]["source_kind"] == "original"
    checked = review(delivered, prior)
    assert checked["replacement_requests"][0]["applied"]
    assert (
        checked["replacement_requests"][0]["prior_measurement"]["sha256"]
        == prior[0]["selected_public_tests"]["sha256"]
    )
    result = checked["runs"][0]["result"]
    assert result["checks"][0]["passed"]
    witness = run_selected_tests(
        repo=repository,
        baseline=original["baseline"],
        candidate=delivered,
        selection=fixture.plan(LITERAL),
        runtime=original["runtime"],
        seconds=15,
    )
    assert witness["candidate"] == result["candidate"] == delivered.commit
    assert witness["tree"] == result["tree"] == delivered.tree
    assert witness["status"] == ("failed" if route == "moved_wrong" else "passed")
    readback(repository, attempts, checked, delivered, prior)
    if route == "moved_wrong":
        restore_only_answer(repository, replacement, answer)
        assert result["reference_controls"][0]["status"] == "failed"
    assert checked["status"] == ("failed" if route == "moved_wrong" else "passed")


def restore_only_answer(repository, registration, path):
    """Hold selected test and every implementation byte fixed, revert the data alone."""
    restored = commit(repository, **{path: "-9\n"})
    observed = run_selected_tests(
        repo=repository,
        baseline=registration["baseline"],
        candidate=restored,
        selection=fixture.plan(TEST),
        runtime=registration["runtime"],
        seconds=15,
    )
    assert (
        observed["test_sources"][TEST]["file_sha256"]
        == registration["test_sources"][TEST]["file_sha256"]
    )
    assert observed["status"] == "failed"
    phases = observed["checks"][0]["observation"]["phase_results"]
    assert len(phases) == 1 and phases[0]["call"] == "failed"
