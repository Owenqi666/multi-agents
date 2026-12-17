"""The public reference can change without a Git or interpreter path change."""

import json
import sys

import pytest
import test_owner_public_tree as public
import test_owner_replacement_inputs as inputs
import test_owner_selected_history as plans

from multi_agent.cli.owner_evidence import _selected
from multi_agent.cli.owner_selected_review import registered_attempts, selected_requests
from multi_agent.cli.owner_selected_tests import selected_runtime
from multi_agent.core.whole_task_flow import selected_evidence_key

repository = public.repository
history = plans.history
TEST = "tests/test_amount.py"
SUITE = {"pytest": [TEST]}
CHECK = """from amount import value
from reference import expected

def test_amount():
    assert value() == expected()
"""
REFERENCE = """from pathlib import Path
import json

def expected():
    return json.loads(Path(__file__).with_name("example.json").read_text())
"""
MIXED = {
    "python": "from amount import value\ndef check(): return value()\n",
    "observations": [
        {
            "id": "case",
            "file": TEST,
            "function": "test_amount",
            "path": [],
            "action": "",
            "select": "pytest",
            "expected_json": '"passed"',
        },
        {
            "id": "call",
            "file": "amount.py",
            "function": "value",
            "path": [],
            "action": "check",
            "select": "first",
            "expected_json": "7",
        },
    ],
}


@pytest.fixture
def examples(tmp_path, monkeypatch):
    folder = tmp_path / "examples"
    folder.mkdir()
    (folder / "reference.py").write_text(REFERENCE)
    (folder / "example.json").write_text("8")
    runtime = selected_runtime([[sys.executable]], [str(folder)])
    assert runtime
    monkeypatch.setattr(plans, "selected_runtime", lambda *_: runtime)
    return folder


@pytest.mark.parametrize(
    "selection,changed",
    [(SUITE, "reference.py"), (SUITE, "example.json"), (MIXED, "example.json")],
)
def test_reference_change_is_not_an_implementation_fix(
    repository, examples, history, selection, changed
):
    attempts, register, review = history
    bad = public.commit(
        repository, **{TEST: CHECK, "amount.py": "def value(): return 7\n"}
    )
    original = register(1, "check", bad, selection)
    assert original["status"] == "failed"
    path = examples / changed
    prior = path.read_bytes()
    path.write_text("7" if changed.endswith("json") else "def expected(): return 7\n")
    current = review(bad)
    assert current["status"] == "unverified"
    result = current["runs"][0]["result"]
    assert result["delivered_inputs"]["status"] == "passed"
    assert result["exit_code"] is None and "runtime" in result["output"]
    assert str(examples) not in json.dumps(current)
    assert register(2, "again", bad, selection)["status"] == "passed"
    first, second = [t["selected_requests"][0]["plan"] for t in attempts]
    assert first != second
    both = review(bad)
    assert [r["result"]["status"] for r in both["runs"]] == ["unverified", "passed"]
    path.write_bytes(prior)
    assert review(bad)["status"] == "failed"


@pytest.mark.parametrize(
    "filename,reader",
    [
        ("example.json", "open(os.fsencode(path))"),
        ("example.json", "os.fdopen(os.open(path, os.O_RDONLY))"),
        ("other.JSON", "path.open()"),
    ],
)
@pytest.mark.parametrize("selection", [SUITE, MIXED])
def test_reference_identity_includes_equivalent_python_reads(
    repository, examples, history, filename, reader, selection
):
    _, register, review = history
    data = examples / filename
    data.write_text("8")
    (examples / "reference.py").write_text(
        "from pathlib import Path\nimport json, os\ndef expected():\n"
        f"    path = Path(__file__).with_name({filename!r})\n"
        f"    with {reader} as stream: return json.load(stream)\n"
    )
    bad = public.commit(
        repository, **{TEST: CHECK, "amount.py": "def value(): return 7\n"}
    )
    assert register(1, "original", bad, selection)["status"] == "failed"
    data.write_text("7")
    changed = review(bad)
    assert changed["status"] == "unverified"
    assert changed["runs"][0]["result"]["delivered_inputs"]["status"] == "passed"
    assert str(examples) not in json.dumps(changed)
    data.write_text("8")
    assert review(bad)["status"] == "failed"


@pytest.mark.parametrize("with_reference", [False, True])
def test_rejected_selection_does_not_require_a_runtime(tmp_path, with_reference):
    folder = tmp_path.resolve() / "run-1"
    tests = folder / "public-tests"
    tests.mkdir(parents=True)
    denied = tests / "001.json"
    rejection = {
        "request_id": "missing",
        "kind": "rejected_public_selection",
        "selection": {"pytest": ["missing_test.py"]},
        "output": "public test is not present",
    }
    denied.write_text(json.dumps(rejection))
    extra = [str(tmp_path / "reference")] if with_reference else []
    runtime = selected_runtime([[sys.executable]], extra)
    assert runtime
    executed = tests / "002.json"
    registered = {
        "request_id": "corrected",
        "kind": "selected_public_tests",
        "status": "failed",
        "runtime": runtime,
        "selection": {**SUITE, **plans.replace("missing")},
    }
    executed.write_text(json.dumps(registered))
    refs = selected_requests(folder)
    assert [r["observed_status"] for r in refs] == ["not_registered", "failed"]
    attempts = [{"attempt": 1, "selected_requests": refs}]
    external = set()
    assert (
        registered_attempts(folder.parent, attempts, external_inputs=external)
        == attempts
    )
    assert external == ({refs[1]["sha256"]} if with_reference else set())
    denied.write_text(json.dumps({**rejection, "output": "different"}))
    with pytest.raises(ValueError, match="differs from its registration"):
        registered_attempts(folder.parent, attempts, external_inputs=set())
    denied.write_text(json.dumps(rejection))
    del registered["runtime"]
    executed.write_text(json.dumps(registered))
    with pytest.raises((KeyError, ValueError), match="runtime"):
        selected_requests(folder)


@pytest.mark.parametrize("older", [False, True])
def test_existing_pass_needs_the_complete_reference_observer(
    tmp_path, repository, examples, history, older
):
    attempts, register, review = history
    good = public.commit(
        repository, **{TEST: CHECK, "amount.py": "def value(): return 8\n"}
    )
    assert register(1, "original", good, SUITE)["status"] == "passed"
    measured = review(good)
    assert measured["status"] == "passed"
    if older:
        measured["runs"][0]["result"].pop("runtime_inputs_version", None)
    receipt = inputs.archive(tmp_path, 1, measured)
    receipt["request"]["selected_public_plans"] = selected_evidence_key(
        registered_attempts(tmp_path, attempts, repository)
    )
    delivery = {"candidate": good.commit, "tree": good.tree}
    path = tmp_path / "review-1/selected-public-tests.json"
    saved = path.read_bytes()

    def read_back():
        _selected(tmp_path, repository, attempts, receipt, receipt, delivery)

    if older:
        with pytest.raises(ValueError, match="fresh review"):
            read_back()
        assert review(good, [receipt])["status"] == "passed"
    else:
        read_back()
    assert path.read_bytes() == saved


def test_reference_bound_to_a_prior_pass_and_repair(repository, examples, history):
    _, register, review = history
    good = public.commit(
        repository, **{TEST: CHECK, "amount.py": "def value(): return 8\n"}
    )
    assert register(1, "check", good, SUITE)["status"] == "passed"
    broken = public.commit(repository, **{"amount.py": "def value(): return 7\n"})
    assert review(broken)["status"] == "failed"
    data = examples / "example.json"
    data.write_text("7")
    assert review(broken)["status"] == "unverified"
    data.write_text("8")
    (examples / "unused.json").write_text("7")
    repaired = public.commit(repository, **{"amount.py": "def value(): return 4 + 4\n"})
    assert review(repaired)["status"] == "passed"


def test_legacy_receipt_cannot_invent_original_runtime_inputs(
    repository, tmp_path, examples, history
):
    attempts, register, review = history
    initial = public.commit(
        repository, **{TEST: CHECK, "amount.py": "def value(): return 8\n"}
    )
    assert register(1, "check", initial, SUITE)["status"] == "passed"
    receipt = tmp_path / "run-1/public-tests/check.json"
    old = json.loads(receipt.read_bytes())
    old.pop("runtime_inputs_sha256", None)
    receipt.write_text(json.dumps(old))
    attempts[0]["selected_requests"] = selected_requests(receipt.parents[1])
    before = receipt.read_bytes()
    assert review(initial)["status"] == "unverified"
    assert receipt.read_bytes() == before


def test_runtime_input_limit_preserves_the_actual_observation(
    repository, examples, history
):
    _, register, _ = history
    (examples / "reference.py").write_text(
        "from pathlib import Path\ndef expected():\n"
        '    with Path(__file__).with_name("example.txt").open() as f: return int(f.read(1))\n'
    )
    data = examples / "example.txt"
    with data.open("w") as stream:
        stream.write("8")
        stream.truncate(33 * 1024 * 1024)
    bad = public.commit(
        repository, **{TEST: CHECK, "amount.py": "def value(): return 7\n"}
    )
    failed = register(1, "bad", bad, SUITE)
    assert failed["status"] == "failed" and failed["checks"][0]["passed"] is False
    good = public.commit(repository, **{"amount.py": "def value(): return 8\n"})
    uncertain = register(2, "good", good, SUITE)
    assert uncertain["status"] == "unverified"
    assert uncertain["checks"][0]["passed"] is True
    assert "runtime" in uncertain["output"]


def test_behavior_only_reference_rechecks_the_same_inputs(
    repository, examples, history
):
    _, register, review = history
    check = {**MIXED["observations"][1], "expected_json": "8"}
    selection = {"python": MIXED["python"], "observations": [check]}
    bad = public.commit(
        repository,
        **{
            "amount.py": "from reference import expected\ndef value(): return expected()\n"
        },
    )
    (examples / "example.json").write_text("7")
    assert register(1, "value", bad, selection)["status"] == "failed"
    (examples / "example.json").write_text("8")
    assert review(bad)["status"] == "unverified"


@pytest.fixture
def reference_alias(monkeypatch):
    """macOS exposes its system temporary directory as /tmp and /private/tmp."""
    from pathlib import Path
    from tempfile import TemporaryDirectory

    with TemporaryDirectory(dir="/tmp") as directory:
        link = Path(directory)
        root = link.resolve()
        if sys.platform == "darwin":
            assert link != root
        path = link / "example.json"
        path.write_text("8")
        assert path.samefile(root / "example.json")
        (root / "reference.py").write_text(
            "import json\ndef expected():\n"
            f"    with open({str(path)!r}) as source: return json.load(source)\n"
        )
        runtime = selected_runtime([[sys.executable]], [str(root)])
        assert runtime
        monkeypatch.setattr(plans, "selected_runtime", lambda *_: runtime)
        yield link


def test_runtime_registration_preserves_the_resolved_public_directory(
    examples,
):
    reference_alias = examples.parent / "public"
    reference_alias.symlink_to(examples, target_is_directory=True)
    normal = selected_runtime([[sys.executable]], [str(examples)])
    alternate = selected_runtime([[sys.executable]], [str(reference_alias)])
    assert normal and str(examples) in normal["runtime_read_paths"]
    assert alternate == normal


@pytest.mark.parametrize("selection", [SUITE, MIXED])
def test_directory_alias_cannot_hide_a_changed_reference(
    repository, reference_alias, history, selection
):
    _, register, review = history
    bad = public.commit(
        repository, **{TEST: CHECK, "amount.py": "def value(): return 7\n"}
    )
    original = register(1, "original", bad, selection)
    assert original["status"] == "failed"
    data = reference_alias.resolve() / "example.json"
    data.write_text("7")
    current = review(bad)
    assert current["status"] == "unverified"
    result = current["runs"][0]["result"]
    assert result["delivered_inputs"]["status"] == "passed"
    assert result["runtime_inputs_sha256"] != original["runtime_inputs_sha256"]
    assert str(reference_alias) not in json.dumps(current)
    data.write_text("8")
    assert review(bad)["status"] == "failed"


def test_earlier_reference_observer_requires_review_before_reuse(
    tmp_path, repository, reference_alias, history
):
    attempts, register, review = history
    good = public.commit(
        repository, **{TEST: CHECK, "amount.py": "def value(): return 8\n"}
    )
    observed = register(1, "original", good, SUITE)
    assert observed["status"] == "passed"
    measured = review(good)
    assert measured["status"] == "passed"
    result = measured["runs"][0]["result"]
    assert result["runtime_inputs_sha256"] == observed["runtime_inputs_sha256"]
    result["runtime_inputs_version"] = 2
    receipt = inputs.archive(tmp_path, 1, measured)
    receipt["request"]["selected_public_plans"] = selected_evidence_key(
        registered_attempts(tmp_path, attempts, repository)
    )
    delivery = {"candidate": good.commit, "tree": good.tree}
    path = tmp_path / "review-1/selected-public-tests.json"
    saved = path.read_bytes()
    with pytest.raises(ValueError, match="fresh review"):
        _selected(tmp_path, repository, attempts, receipt, receipt, delivery)
    assert review(good, [receipt])["status"] == "passed"
    assert path.read_bytes() == saved


@pytest.mark.parametrize("change_used", [True, False], ids=["used", "unused"])
def test_parent_after_reference_alias_tracks_the_opened_file(
    repository, reference_alias, history, change_used
):
    _, register, review = history
    root = reference_alias.resolve()
    release = root / "releases" / "v1"
    release.mkdir(parents=True)
    (root / "current").symlink_to("releases/v1", target_is_directory=True)
    used = release.parent / "example.json"
    used.write_text("8")
    unused = root / "example.json"
    path = reference_alias / "current" / ".." / "example.json"
    assert path.samefile(used)
    assert not path.samefile(unused)
    (root / "reference.py").write_text(
        "import json\ndef expected():\n"
        f"    with open({str(path)!r}) as source: return json.load(source)\n"
    )
    value = 7 if change_used else 8
    candidate = public.commit(
        repository,
        **{TEST: CHECK, "amount.py": f"def value(): return {value}\n"},
    )
    original = register(1, "original", candidate, SUITE)
    assert original["status"] == ("failed" if change_used else "passed")
    (used if change_used else unused).write_text("7")
    measured = review(candidate)
    result = measured["runs"][0]["result"]
    if change_used:
        assert measured["status"] == "unverified"
        assert result["delivered_inputs"]["status"] == "passed"
        assert result["runtime_inputs_sha256"] != original["runtime_inputs_sha256"]
        used.write_text("8")
        assert review(candidate)["status"] == "failed"
    else:
        assert measured["status"] == "passed"
        assert result["runtime_inputs_sha256"] == original["runtime_inputs_sha256"]
