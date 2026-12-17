"""An explicitly selected original file must prove every collected case before admission."""

import hashlib
import json
import sys
from pathlib import Path

import pytest
import test_task_workflow_cli as cli
from test_workflow_acceptance_closeout import setup_case
from test_workflow_mixed_public_selection import node

from multi_agent.adapters import project_planner
from multi_agent.cli.acceptance_evidence import _runtime_witness

workflow = cli.workflow


@pytest.fixture(autouse=True)
def scripts(monkeypatch):
    monkeypatch.syspath_prepend(str(cli.REPOSITORY / "scripts/workflow_benchmark"))


def test_whole_file_and_one_named_node_have_distinct_evidence(tmp_path, monkeypatch):
    from acceptance_observer import pytest_measure
    from workbench_acceptance_author import _repair_selection, validate

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    suite = tmp_path / "test_public_multicase.py"
    suite.write_text(
        "import pytest\n@pytest.mark.parametrize('k',range(15))\ndef test_one(k): assert k >= 0\ndef test_two(): assert True\n"
    )
    cli.git(tmp_path, "init", "-q")
    cli.git(tmp_path, "add", ".")
    cli.git(tmp_path, "commit", "-qm", "public test")
    head = cli.git(tmp_path, "rev-parse", "HEAD")
    whole = node("whole", "", suite.name)
    design = validate({"python": "", "observations": [whole], "coverage": []})
    with pytest.raises(ValueError, match="named observations"):
        _repair_selection(
            {
                "python": "",
                "observations": design["observations"],
                "finding_observations": {},
                "control_observations": [],
            },
            [],
        )
    sha = hashlib.sha256(suite.read_bytes()).hexdigest()
    declared = [
        d | {"public_test_sha256": sha}
        for d in (whole, node("single", "test_two", suite.name))
    ]
    checks = {r["name"]: r for r in pytest_measure(declared, tmp_path)}
    entire = checks["whole"]
    obs = entire["observation"]
    assert entire["passed"] and len(obs["collected"]) == len(obs["phase_results"]) == 16
    assert _runtime_witness(entire, tmp_path, head, ()) and _runtime_witness(
        checks["single"], tmp_path, head, ()
    )
    for incomplete in (
        {"phase_results": obs["phase_results"][:12]},
        {"deselected": True},
        {"collection_errors": ["collector failed"]},
        {"collected": [*obs["collected"][:-1], "another.py::test_case"]},
    ):
        assert not _runtime_witness(
            {**entire, "observation": {**obs, **incomplete}}, tmp_path, head, ()
        )
    monkeypatch.setenv("PYTEST_ADDOPTS", "-k test_two")
    (partial,) = pytest_measure(declared[:1], tmp_path)
    assert partial["kind"] == "unverified" and partial["observation"]["deselected"]
    suite.write_text("def test_replaced(): assert True\n")
    assert (
        pytest_measure(declared[:1], tmp_path)[0]["reason"]
        == "original public test absent or changed"
    )


@pytest.mark.skipif(sys.platform != "darwin", reason="uses registered public Seatbelt")
def test_complete_original_file_enters_real_stage_review(workflow, monkeypatch):
    import arena

    (workflow.repository / "test_names.py").write_text(
        "from frontend.names import upper\n"
        "def test_nonempty(): assert upper('bob') == 'BOB'\n"
        "def test_empty(): assert upper('') == ''\n"
    )
    bench, plan, entry, _ = setup_case(workflow, monkeypatch, "first")
    monkeypatch.setattr(arena, "excluded_packages", lambda *_: {"frontend"})
    libs = arena.test_libraries(workflow.base, "fixture")
    bench.job["behavior_runtime_read_paths"] = [
        *bench.job["runtime_read_paths"],
        str(libs),
    ]
    inputs = []

    async def select(_, **kwargs):
        args = json.loads((kwargs["cwd"] / "planning-input.json").read_bytes())
        inputs.append(args)
        if "supplement" in args:
            return (
                kwargs["parse_output"](
                    {"python": "", "observations": [], "coverage": []}
                ),
                None,
                {},
            )
        c = args["criteria"][0]
        design = {
            "python": "",
            "observations": [node("public-file", "", "test_names.py")],
            "coverage": [
                {
                    "criterion": c["key"],
                    "extent": "complete",
                    "parts": [{"part": c["text"], "observations": ["public-file"]}],
                }
            ],
        }
        return kwargs["parse_output"](design), None, {}

    monkeypatch.setattr(project_planner, "_run_project_turn", select)
    with pytest.raises(ValueError, match="no new executable public evidence"):
        bench.stage(plan, entry)
    first, second = inputs
    assert first["candidate"] == second["candidate"]
    assert first["member_deliveries"][0]["changed_paths"] == ["frontend/names.py"]
    (target,) = second["supplement"]["targets"]["rows"]
    assert target["criterion"] == "criterion-1"
    assert target["measured_sites"]["public-file"] == {"public_test": "test_names.py"}
    signed = entry["acceptance_evaluations"][-1]
    (row,) = signed["criterion_results"]
    assert row["measured_status"] == "passed" and row["status"] == "unverified"
    assert row["obligations"][0]["scenarios"][0]["status"] == "passed"
    checks = json.loads(Path(signed["observation"]["raw"]).read_bytes())["checks"]
    assert checks[0]["passed"] and len(checks[0]["observation"]["collected"]) == 2


def test_signed_gap_keys_bind_equal_text_and_registered_command_name():
    from workbench_acceptance import catalog_for
    from workbench_registered_probe import command_scope
    from workbench_supplement import _selection_targets

    rows = [
        {"task_run_id": x, "task_hash": x * 64, "ordinal": 1, "text": "Run the suite"}
        for x in ("a", "b")
    ]
    obligation = {"scenarios": [{"id": "measured", "probe_sha256": "a" * 64}]}
    gaps = [rows[1] | {"obligations": []}, rows[0] | {"obligations": [obligation]}]
    ledger = {
        "observations": [
            {
                "id": "measured",
                "probe_sha256": "a" * 64,
                "observation": {"public_test": "tests/test_ok.py::test_ok"},
            }
        ]
    }
    evaluation = {
        "unverified_reasons": [
            {
                "phase": "public_fixture_validation",
                "criteria": [["b" * 64, 1]],
                "error": "fixture failure",
            }
        ]
    }
    result = _selection_targets(rows, catalog_for(rows), gaps, ledger, evaluation)
    assert result["rows"][0] == {
        "criterion": "criterion-1",
        "task_run_id": "a",
        "ordinal": 1,
        "measured_sites": {"measured": {"public_test": "tests/test_ok.py::test_ok"}},
    }
    alias = {
        "plan": {
            "scenarios": [{**obligation["scenarios"][0], "check_name": "on_disk"}]
        },
        "observations": [
            {**ledger["observations"][0], "id": "on_disk"},
            {**ledger["observations"][0], "observation": {"public_test": "unrelated"}},
        ],
    }
    assert (
        _selection_targets(rows, catalog_for(rows), gaps, alias, evaluation) == result
    )
    assert result["fixture_rejections"] == [
        {"criteria": ["criterion-2"], "reason": "fixture failure"}
    ]
    text = "The registered `my regressions` command exits 0 at baseline and candidate; preserve all helpers."
    assert command_scope(text, ["runner"], "my regressions") == (
        "The registered `my regressions` command exits 0",
        False,
    )
    assert command_scope(text, ["runner"], "different") is None
