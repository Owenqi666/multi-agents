"""Independent public nodes in a rejected selection, through the normal first and supplement paths."""

import hashlib
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_task_workflow_cli as cli
from test_workflow_acceptance_closeout import setup_case

from multi_agent.adapters import project_planner

workflow = cli.workflow


@pytest.fixture(autouse=True)
def scripts(monkeypatch):
    monkeypatch.syspath_prepend(str(cli.REPOSITORY / "scripts/workflow_benchmark"))


def node(name, function, file="test_names.py"):
    return {
        "id": name,
        "file": file,
        "function": function,
        "path": [],
        "action": "",
        "select": "pytest",
        "expected_json": '"passed"',
    }


def mixed(rows, parts):
    return {
        "python": "raise RuntimeError('the host executed the rejected fixture')",
        "observations": rows,
        "coverage": [
            {"criterion": "criterion-1", "extent": "complete", "parts": parts}
        ],
    }


def test_only_unique_unchanged_nodes_keep_their_exact_public_associations(tmp_path):
    from workbench_acceptance_author import (
        FixtureSelectionRejected,
        _public_subset,
        _repair_selection,
    )

    cli.git(tmp_path, "init", "-q")
    for file in ("test_names.py", "test_changed.py"):
        (tmp_path / file).write_text("def test_ok(): pass\n")
    cli.git(tmp_path, "add", ".")
    cli.git(tmp_path, "commit", "-qm", "public base")
    baseline = cli.git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "test_changed.py").write_text("def test_ok(): assert False\n")
    (tmp_path / "test_link.py").symlink_to("test_names.py")
    cli.git(tmp_path, "add", ".")
    cli.git(tmp_path, "commit", "-qm", "candidate")
    head = cli.git(tmp_path, "rev-parse", "HEAD")
    bench = SimpleNamespace(repo=tmp_path, job={"baseline": baseline})
    rows = [
        node("good", "test_ok"),
        node("floating", "test_unmapped"),
        node("changed", "test_ok", "test_changed.py"),
        node("absent", "test_ok", "test_absent.py"),
        node("link", "test_ok", "test_link.py"),
        node("malformed", "test_ok[True]"),
        node("duplicate", "test_one"),
        node("duplicate", "test_two"),
        node("other", "test_same"),
        node("alias", "test_same"),
        node("bad-action", "test_invalid") | {"action": []},
        node("bad-file", "test_ok") | {"file": None},
    ]
    source = "Exact original text and a second scope"
    p = {
        "part": "Exact original text",
        "observations": ["good", "changed", "absent", "link", "malformed"],
    }
    design = mixed(
        rows,
        [
            p,
            {"part": "invented", "observations": ["good"]},
            {"part": "second scope", "observations": ["good", "good"]},
        ],
    )
    catalog = [{"key": "criterion-1", "text": source}]
    recovered = _public_subset(design, catalog, bench, head)
    assert recovered == {
        "python": "",
        "observations": rows[:2],
        "coverage": [
            {
                "criterion": "criterion-1",
                "extent": "partial",
                "parts": [{"part": p["part"], "observations": ["good"]}],
            }
        ],
    }
    assert _public_subset(mixed(rows[2:], []), catalog, bench, head) is None
    duplicate = {**design, "coverage": design["coverage"] * 2}
    assert not _public_subset(duplicate, catalog, bench, head)["coverage"]
    with pytest.raises(FixtureSelectionRejected):
        _repair_selection(
            {k: v for k, v in design.items() if k != "coverage"}
            | {"finding_observations": {}, "control_observations": []},
            [],
        )


def test_collection_failure_preserves_checked_siblings_and_registered_addopts(
    tmp_path, monkeypatch
):
    from acceptance_observer import pytest_measure

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "pytest.ini").write_text(
        "[pytest]\naddopts = --some-uninstalled-suite-plugin\nfilterwarnings = error\n"
    )
    f = tmp_path / "test_local_nodes.py"
    f.write_text(
        "import warnings\ndef test_ok(): assert 3 == 3\ndef test_warning(): warnings.warn('test warning')\n"
    )
    sha = hashlib.sha256(f.read_bytes()).hexdigest()
    rows = [
        node(s, s, f.name) | {"public_test_sha256": sha}
        for s in ("test_ok", "test_missing", "test_warning")
    ]
    assert pytest_measure(rows[:1], tmp_path)[0]["kind"] == "unverified"
    result = {c["name"]: c for c in pytest_measure(rows, tmp_path, True)}
    assert result["test_ok"]["actual"] == "passed"
    assert result["test_missing"]["kind"] == "unverified"
    assert result["test_warning"]["actual"] == "failed"


def test_filtered_parameter_does_not_certify_the_whole_function(tmp_path, monkeypatch):
    from acceptance_observer import pytest_measure

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    test = tmp_path / "test_filtered_matrix.py"
    test.write_text(
        "import pytest\n@pytest.mark.parametrize('size', [1, 2])\n"
        "def test_sizes(size): assert size > 0\ndef test_control(): pass\n"
    )
    sha = hashlib.sha256(test.read_bytes()).hexdigest()
    rows = [
        node(name, name, test.name) | {"public_test_sha256": sha}
        for name in ("test_sizes", "test_control")
    ]
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k 'not 2'")
    matrix, control = pytest_measure(rows, tmp_path, owner_options=[])
    assert matrix["kind"] == "unverified" and control["passed"] is True
    evidence = matrix["observation"]
    assert evidence["pytest_exit"] == 0
    assert evidence["collected"] == ["test_filtered_matrix.py::test_sizes[1]"]
    assert evidence["deselected_nodes"] == ["test_filtered_matrix.py::test_sizes[2]"]
    assert [p["call"] for p in evidence["phase_results"]] == ["passed"]
    monkeypatch.delenv("PYTEST_ADDOPTS")
    complete = pytest_measure(rows[:1], tmp_path, owner_options=[])[0]
    assert complete["passed"] is True
    assert len(complete["observation"]["collected"]) == 2
    assert complete["observation"]["deselected_nodes"] == []


def test_serial_public_checks_collect_thread_unsafe_cases(tmp_path, monkeypatch):
    from acceptance_observer import pytest_measure

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    (tmp_path / "pytest.ini").write_text("[pytest]\nfilterwarnings = error\n")
    (tmp_path / "conftest.py").write_text(
        "def pytest_itemcollected(item):\n"
        "    if 'tmp_path' in item.fixturenames: item.add_marker('thread_unsafe')\n"
    )
    public = tmp_path / "test_serial.py"
    public.write_text(
        "def test_pass(tmp_path): assert tmp_path.is_dir()\n"
        "def test_fail(tmp_path): assert False\n"
    )
    sha = hashlib.sha256(public.read_bytes()).hexdigest()
    rows = [
        node(name, name, public.name) | {"public_test_sha256": sha}
        for name in ("test_pass", "test_fail")
    ]
    checks = pytest_measure(rows, tmp_path, clear_project_wide_pytest_addopts=True)
    assert {r["name"]: r.get("actual") for r in checks} == {
        "test_pass": "passed",
        "test_fail": "failed",
    }


@pytest.mark.skipif(sys.platform != "darwin", reason="uses registered public Seatbelt")
def test_mixed_first_and_supplement_preserve_rejection_and_partial_scopes(
    workflow, monkeypatch
):
    import arena
    from workbench_acceptance import selection_rejection
    from workbench_acceptance_author import author_stage

    (workflow.repository / "test_names.py").write_text(
        "from frontend.names import upper\n"
        "def test_one(): assert upper('bob') == 'BOB'\n"
        "def test_two(): assert upper('ann') == 'ANN'\n"
    )
    bench, plan, entry, _ = setup_case(workflow, monkeypatch, "still-missing")
    monkeypatch.setattr(arena, "excluded_packages", lambda *_: {"frontend"})
    libs = arena.test_libraries(workflow.base, "offline")
    bench.job["behavior_runtime_read_paths"] = [
        *bench.job["runtime_read_paths"],
        str(libs),
    ]
    inputs = []

    async def selector(req, **kwargs):
        current = json.loads((kwargs["cwd"] / "planning-input.json").read_bytes())
        inputs.append(current)
        name = "test_two" if "supplement" in current else "test_one"
        permitted = node(name, name)
        design = mixed(
            [permitted], [{"part": "Uppercase a nonempty name", "observations": [name]}]
        )
        if len(inputs) == 2:
            design["python"] = "class RejectedSecond: pass"
        return kwargs["parse_output"](design), None, {}

    monkeypatch.setattr(project_planner, "_run_project_turn", selector)
    with pytest.raises(ValueError, match="stage acceptance evidence is incomplete"):
        bench.stage(plan, entry)
    assert len(inputs) == 2
    first, again = inputs
    events = entry["acceptance_evaluations"]
    assert len(events) == 2
    first_error, second_error = events[-1]["unverified_reasons"]
    assert "Raise" in first_error["error"] and "ClassDef" in second_error["error"]
    assert again["supplement"]["selection_rejection"] == first_error["error"]
    criteria = [
        {
            "task_hash": first_error["criteria"][0][0],
            "ordinal": first_error["criteria"][0][1],
        }
    ]
    assert selection_rejection(events[-1], criteria) == second_error["error"]
    assert first["candidate"] == again["candidate"]
    packet = json.loads(Path(events[-1]["observation"]["path"]).read_bytes())
    assert [c["actual"] for c in packet["checks"]] == ["passed", "passed"]
    assert all(
        Path(p["review_program"]).read_bytes() == b""
        for p in [entry["stage_acceptance_probe"], *entry["supplemental_probes"]]
    )
    context = next(
        p.parent.parent
        for p in bench.data.glob("behavior-author-*/context/planning-input.json")
        if json.loads(p.read_bytes()) == first
    )
    integrated = {
        "integration_id": events[0]["integration_id"],
        "members": [{"task_input": {"card": c}} for c in first["cards"]],
        "candidate": {"commit": first["candidate"]},
    }
    replay, design = author_stage(
        bench,
        entry,
        integrated,
        first["criteria"],
        tag=context.name.removeprefix("behavior-author-"),
    )
    assert len(inputs) == 2 and design["fixture_rejection"] == first_error["error"]
    assert replay["sha256"] == entry["stage_acceptance_probe"]["sha256"]


@pytest.mark.parametrize(
    ("registered", "recognized", "clear"),
    [(False, True, False), (True, False, False), (True, True, True)],
)
def test_only_registered_public_wrapper_bytes_enable_config(
    tmp_path, monkeypatch, registered, recognized, clear
):
    import workbench_acceptance_author as author
    from arena import SELECTED_REGRESSION, SELECTED_REGRESSION_SOURCE

    repo = tmp_path / "repo"
    repo.mkdir()
    cli.git(repo, "init", "-q")
    wrapper = repo / SELECTED_REGRESSION
    wrapper.parent.mkdir()
    wrapper.write_text(
        SELECTED_REGRESSION_SOURCE
        if recognized
        else "raise AssertionError('untrusted wrapper')\n"
    )
    (repo / "test_names.py").write_text("def test_one(): pass\n")
    cli.git(repo, "add", ".")
    cli.git(repo, "commit", "-qm", "base")
    bench = SimpleNamespace(
        repo=repo,
        job={
            "python": sys.executable,
            "baseline": cli.git(repo, "rev-parse", "HEAD"),
            "visible_command": [
                sys.executable,
                "-ISB",
                SELECTED_REGRESSION if registered else ".multi-agent/public_check.py",
            ],
        },
    )
    root = tmp_path / "frozen"
    root.mkdir()
    monkeypatch.setattr(
        author,
        "freeze_public_runtime",
        lambda _, directory: (directory / "runtime.json").write_text("{}"),
    )
    design = {"python": "", "observations": [node("one", "test_one")], "coverage": []}
    spec = author.materialize_probe(bench, {"stage_id": "test"}, root, design)
    settings = json.loads((root / "runtime.json").read_bytes())
    assert settings.get("clear_project_wide_pytest_addopts", False) == clear
    assert author.materialize_probe(bench, {"stage_id": "test"}, root, design) == spec
