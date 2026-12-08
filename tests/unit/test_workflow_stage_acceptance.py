"""Check first-stage selection, execution and evidence reuse without calling a provider."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_task_workflow_cli as cli


@pytest.fixture(autouse=True)
def scripts(monkeypatch):
    monkeypatch.syspath_prepend(str(cli.REPOSITORY / "scripts/workflow_benchmark"))


def sourced(tmp_path):
    source = tmp_path / "sample.py"
    source.write_text(
        "def result(n):\n    if n < 0: raise ValueError('input')\n    return n * 2\n\n"
        "def append(items):\n    items.append('new')\n\n"
        "def selected(value):\n    return value\n"
    )
    spec = importlib.util.spec_from_file_location("sample", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def obs(name, action="exercise", function="result", expect=4, select="first", path=()):
    return {
        "id": name,
        "action": action,
        "file": "sample.py",
        "function": function,
        "expected_json": json.dumps(expect),
        "select": select,
        "path": list(path),
    }


def criterion(text="Return the doubled input"):
    return {
        "task_run_id": "task-original",
        "task_hash": "b" * 64,
        "ordinal": 1,
        "text": text,
    }


def test_host_measures_values_exceptions_and_side_effects(tmp_path):
    from acceptance_observer import measure

    sample = sourced(tmp_path)
    called = []

    def exercise():
        called.append(1)
        sample.result(2)

    actions = {
        "exercise": exercise,
        "raises": lambda: sample.result(-1),
        "constant": lambda: 4,
        "mutation": lambda: sample.append([]),
    }
    rows = measure(
        actions,
        [
            obs("good"),
            obs("wrong", expect=5),
            obs("constant", action="constant"),
            obs(
                "expected-exception",
                action="raises",
                select="outcome",
                expect={"raises": "ValueError"},
            ),
            obs("unexpected-exception", action="raises", expect=4),
            obs(
                "mutation",
                action="mutation",
                function="append",
                path=["arg:items"],
                expect={"before": [], "after": ["new"]},
            ),
        ],
        tmp_path,
    )
    got = {r["name"]: r for r in rows}
    assert called == [1]
    assert got["constant"]["kind"] == "unverified" and "passed" not in got["constant"]
    assert got["good"]["passed"] and not got["wrong"]["passed"]
    assert got["expected-exception"]["passed"] and got["unexpected-exception"][
        "actual"
    ] == {"raises": "ValueError"}
    assert got["mutation"]["passed"]


@pytest.mark.parametrize("valid_first", [True, False])
def test_sampling_freezes_only_the_selected_return(tmp_path, valid_first):
    from acceptance_observer import measure

    sample = sourced(tmp_path)
    sequence = [None, object()] if valid_first else [object(), None]

    def exercise():
        for value in sequence:
            sample.selected(value)

    selectors = ("first", "last", "all")
    result = {
        c["name"]: c
        for c in measure(
            {"exercise": exercise},
            [obs(s, function="selected", expect=None, select=s) for s in selectors],
            tmp_path,
        )
    }
    good, bad = ("first", "last") if valid_first else ("last", "first")
    assert result[good]["passed"] and result[good]["actual"] is None
    assert result[good]["observation"]["observations"] == 2
    for unavailable in (bad, "all"):
        assert result[unavailable]["kind"] == "unverified"
        assert result[unavailable]["reason"] == "TypeError"
        assert "passed" not in result[unavailable]


def test_public_value_views_and_exception_message(tmp_path):
    from acceptance_observer import measure
    from workbench_acceptance_author import validate

    sample = sourced(tmp_path)

    class Record:
        def __init__(self):
            self.enabled = True
            self.handler = sample.result

        def __getitem__(self, index):
            return ("alpha", "beta")[index]

        def __len__(self):
            return 2

        def __str__(self):
            return "record"

    rows = [
        obs("size", function="selected", path=["view:len"], expect=2),
        obs(
            "indexed", function="selected", path=["index:1", "view:text"], expect="beta"
        ),
        obs("string", function="selected", path=["view:text"], expect="record"),
        obs("enabled", function="selected", path=["attr:enabled"], expect=True),
        obs(
            "callback",
            function="selected",
            path=["attr:handler", "view:callable"],
            expect="sample.result",
        ),
        obs(
            "type",
            function="selected",
            path=["attr:enabled", "view:type"],
            expect="builtins.bool",
        ),
        obs("missing", function="selected", path=["attr:other"], expect=1),
        obs(
            "error",
            action="error",
            select="outcome",
            path=["exc:message"],
            expect={"raises": "ValueError", "message": "input"},
        ),
        obs(
            "normal",
            action="normal",
            select="outcome",
            path=["exc:message"],
            expect={"returns": True},
        ),
    ]
    code = "def exercise(): pass\ndef error(): pass\ndef normal(): pass\n"
    validate({"python": code, "observations": rows, "coverage": []})
    actions = {
        "exercise": lambda: sample.selected(Record()),
        "error": lambda: sample.result(-1),
        "normal": lambda: sample.result(1),
    }
    results = {r["name"]: r for r in measure(actions, rows, tmp_path)}
    assert results.pop("missing")["kind"] == "unverified"
    assert all(r["passed"] for r in results.values())


@pytest.mark.parametrize(
    "setup",
    [
        "import sample\nsample.result = lambda n: n\n",
        "import sample\nVALUE = sample.result(2)\n",
        "import sample\ndef factory():\n    sample.result = lambda n: n\n    return 2\nVALUE = factory()\n",
        "def factory(): return 2\nfrom sample import result as factory\nVALUE = factory()\n",
        "from sample import result\nresult = 2\n",
    ],
)
def test_module_setup_cannot_replace_behavior_or_compute_its_own_candidate_answer(
    setup,
):
    from workbench_acceptance_author import validate

    doc = {
        "python": setup + "def exercise(): pass\n",
        "observations": [obs("value")],
        "coverage": [],
    }
    with pytest.raises(ValueError, match="fresh input data"):
        validate(doc)


def test_partial_proposal_and_shared_witness():
    from workbench_acceptance import catalog_for, mapping

    a = criterion("Resolve both bare and qualified references.")
    b = {**criterion("Resolve bare references."), "ordinal": 2}
    design = {
        "observations": [obs("both")],
        "coverage": [
            {
                "criterion": "criterion-1",
                "extent": "complete",
                "parts": [{"part": "bare", "observations": ["both"]}],
            },
            {
                "criterion": "criterion-2",
                "extent": "complete",
                "parts": [{"part": b["text"], "observations": ["both"]}],
            },
        ],
    }
    got = mapping(design, catalog_for([a, b]), [a, b], {"sha256": "a" * 64})
    assert [r["coverage"] for r in got["rows"]] == ["partial", "complete"]
    assert len(got["scenarios"]) == 1


def test_separate_partial_runs_submit_the_full_original_clause_for_review():
    from workbench_acceptance import catalog_for, enroll, mapping

    row = criterion("List the count and the title.")
    source = [row]
    integrated = {"integration_id": "integration", "candidate": {"commit": "c" * 40}}

    def declared(label, quote):
        spec = {"sha256": hashlib.sha256(label.encode()).hexdigest()}
        design = {
            "observations": [obs(label)],
            "coverage": [
                {
                    "criterion": "criterion-1",
                    "extent": "partial",
                    "parts": [{"part": quote, "observations": [label]}],
                }
            ],
        }
        spec["acceptance_contract"] = mapping(design, catalog_for(source), source, spec)
        return spec

    first = declared("count", "count")
    second = declared("title", "title")
    assert (
        enroll([first, first], source, integrated)["rows"][0]["coverage"] == "partial"
    )
    result = enroll([first, second], source, integrated)
    assert result["rows"][0]["coverage"] == "joint"
    assert result["rows"][0]["text"] == row["text"]
    assert result["required_probes"] == [first["sha256"], second["sha256"]]
    assert [s["id"] for s in result["scenarios"]] == ["count", "title"]
    assert [r["text"] for r in result["rows"][0]["obligations"]] == ["count", "title"]


def test_common_runner_keeps_distinct_frozen_inputs_and_merges_identical_uses(tmp_path):
    from workbench_acceptance import enroll, unique_probes
    from workbench_behavior import file_hash

    runner = tmp_path / "run.py"
    runner.write_text("print('shared test driver')\n")
    cfg = tmp_path / "one.json"
    cfg.write_text("{}")
    old = file_hash(runner)
    row = criterion()
    spec = {
        "argv": [sys.executable, str(runner), str(cfg)],
        "sha256": old,
        "files": {str(cfg): file_hash(cfg)},
        "acceptance_contract": {
            "scenarios": [{"id": "a", "probe_sha256": old, "expected": True}],
            "rows": [
                {
                    **row,
                    "coverage": "complete",
                    "obligations": [
                        {"id": "o", "text": row["text"], "scenarios": ["a"]}
                    ],
                }
            ],
        },
    }
    other_criterion = {**row, "ordinal": 2}
    second_use = {
        **spec,
        "acceptance_contract": {
            **spec["acceptance_contract"],
            "rows": [{**spec["acceptance_contract"]["rows"][0], **other_criterion}],
        },
    }
    other_scenario = {
        "argv": [*spec["argv"], "other-input"],
        "files": spec["files"],
        "sha256": old,
    }
    bench = SimpleNamespace(root=tmp_path, job={"python": sys.executable})
    distinct = unique_probes(bench, [spec, second_use, other_scenario])
    assert len(distinct) == 2 and len({r["sha256"] for r in distinct}) == 2
    assert all(
        r["files"][str(runner)] == r["source_probe_sha256"] == old for r in distinct
    )
    head = "b" * 40
    plan = enroll(
        distinct,
        [row, other_criterion],
        {"integration_id": "iid", "candidate": {"commit": head}},
    )
    assert len(plan["scenarios"]) == 1 and len(plan["rows"]) == 2
    assert plan["scenarios"][0]["probe_sha256"] == distinct[0]["sha256"]
    assert plan["required_probes"] == [p["sha256"] for p in distinct]


def test_existing_native_command_receipt_is_reused_once_for_matching_scope(tmp_path):
    from workbench_acceptance import enroll
    from workbench_behavior import file_hash, run_behavior
    from workbench_registered_probe import command_probe

    from multi_agent.cli.acceptance_evidence import ledger, observed
    from multi_agent.cli.task_context import _json_bytes
    from multi_agent.core.review_input import ExecutedCommand, ExecutedLog
    from multi_agent.core.task_execution import task_execution_hash

    repo = tmp_path / "repo"
    repo.mkdir()
    cli.git(repo, "init", "-q")
    cli.git(repo, "commit", "--allow-empty", "-qm", "base")
    head = cli.git(repo, "rev-parse", "HEAD")
    counter = tmp_path / "runs"
    argv = [
        sys.executable,
        "-c",
        "import sys;open(sys.argv[1],'ab').write(b'x');print('done')",
        str(counter),
    ]
    run = subprocess.run(argv, capture_output=True, check=True)
    cmd = {"name": "visible", "executable": argv[0], "args": argv[1:]}
    out = tmp_path / "stdout.bin"
    out.write_bytes(run.stdout)
    manifest = {
        "candidate": head,
        "qualified": True,
        "command": cmd,
        "process_stopped": True,
        "actual_result": {"exit_code": run.returncode, "request_settled": True},
        "logs": [{"path": str(out), "sha256": file_hash(out)}],
    }
    saved = tmp_path / "manifest.json"
    saved.write_bytes(_json_bytes(manifest))
    verified = {
        "command": cmd,
        "qualified": True,
        "manifest_path": str(saved),
        "manifest_sha256": file_hash(saved),
    }
    test = {
        "candidate": {"commit": head},
        "required_commands": [cmd],
        "evidence_hash": "d" * 64,
        "result": {"commands": [verified]},
    }
    bench = SimpleNamespace(
        root=tmp_path,
        repo=repo,
        job={"python": sys.executable, "visible_command": argv},
        calls=[],
        env=None,
        remaining=lambda: 30,
    )
    source = [
        criterion("The registered public command exits 0."),
        {
            **criterion(
                "The registered public command exits 0 and writes the correct report."
            ),
            "ordinal": 2,
        },
        {**criterion("Render the correct report."), "ordinal": 3},
    ]
    spec = command_probe(bench, {"stage_id": "one"}, test, source)
    plan = enroll(
        [spec], source, {"candidate": {"commit": head}, "integration_id": "iid"}
    )
    registered = {"probes": {spec["sha256"]: time.time_ns()}}
    receipt = run_behavior(bench, "one", head, spec)
    packet = json.loads(Path(receipt["path"]).read_bytes())
    packet["acceptance_coverage"] = {
        "version": 1,
        "integration_id": "iid",
        "plan_sha256": task_execution_hash(plan),
        "executions": [
            {
                "probe_sha256": spec["sha256"],
                "sha256": file_hash(Path(receipt["raw"])),
                "path": receipt["raw"],
            }
        ],
    }
    executions = (
        ExecutedCommand(
            manifest=manifest,
            stdout=ExecutedLog(content=run.stdout),
            stderr=ExecutedLog(content=run.stderr),
        ),
    )

    def readings(evidence_hash):
        return ledger(
            plan,
            source,
            observed(plan, registered, packet, repo, executions, evidence_hash),
        )

    assert [r["status"] for r in readings(test["evidence_hash"])["rows"]] == [
        "passed",
        "unverified",
        "unverified",
    ]
    assert all(r["status"] == "unverified" for r in readings("f" * 64)["rows"])
    out.write_bytes(b"different")
    with pytest.raises(ValueError, match="return evidence"):
        run_behavior(bench, "one", head, spec)
    assert counter.read_bytes() == b"x"


def test_current_source_blocker_can_be_reproduced_despite_missing_other_evidence(
    tmp_path,
):
    from workbench_acceptance import record_acceptance_review

    item = {
        "plan": str(tmp_path / "plan.json"),
        "plan_sha256": "d" * 64,
        "unverified_reasons": [],
    }
    entry = {"acceptance_evaluations": [item]}
    gate = {
        "plan_sha256": item["plan_sha256"],
        "passed": False,
        "rows": [{"status": "unverified", "missing": ["unmeasured"], "failed": []}],
    }
    finding = {
        "severity": "P1",
        "side": "candidate",
        "reference_status": "verified",
        "path": "sample.py",
        "id": "a",
        "line_start": 1,
        "line_end": 1,
        "title": "Wrong public result",
        "quote": "return value",
        "impact": "Incorrect output",
        "rationale": "Candidate returns the original value.",
    }
    review = {
        "round_id": "r",
        "acceptance_evidence": gate,
        "verification": "verified",
        "source_current": True,
        "assessment": {
            "status": "needs_rework",
            "groups": [{"blocking": True, "members": [{"finding": finding}]}],
        },
    }
    record_acceptance_review(entry, review)
    assert item["criterion_results"][0]["status"] == "unverified"
    finding["severity"] = "P2"
    with pytest.raises(ValueError, match="incomplete"):
        record_acceptance_review(entry, review)


def test_public_test_uses_original_bytes_and_only_executed_nodes(tmp_path, monkeypatch):
    from acceptance_observer import pytest_measure

    monkeypatch.chdir(tmp_path)
    p = tmp_path / "test_sample.py"
    p.write_text(
        "import pytest\ndef test_ok(): assert True\ndef test_bad(): assert False\n"
        "@pytest.mark.skip(reason='not available')\ndef test_skip(): pass\n"
    )
    make = lambda n: {
        "id": n,
        "file": p.name,
        "function": n,
        "public_test_sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
    }
    checks = {
        r["name"]: r
        for r in pytest_measure(
            [
                make("test_ok"),
                make("test_bad"),
                make("test_skip"),
                {**make("test_changed"), "public_test_sha256": "0" * 64},
            ],
            tmp_path,
        )
    }
    assert checks["test_ok"]["passed"]
    assert checks["test_bad"]["actual"] == "failed"
    assert checks["test_skip"]["kind"] == checks["test_changed"]["kind"] == "unverified"


def test_frozen_public_test_observes_event_payload_and_callback_execution(
    tmp_path, monkeypatch
):
    from acceptance_observer import pytest_measure

    monkeypatch.chdir(tmp_path)
    (tmp_path / "event_sample.py").write_text(
        "import logging\n"
        "def emit(value, handler):\n"
        "    logging.getLogger('public-events').info('received %s', value)\n"
        "    handler(value)\n"
    )
    public_test = tmp_path / "test_events.py"
    public_test.write_text(
        "import logging\nfrom event_sample import emit\n"
        "def test_event_and_callback(caplog):\n"
        "    seen = []\n"
        "    with caplog.at_level(logging.INFO, 'public-events'): emit('v', seen.append)\n"
        "    assert caplog.record_tuples == [('public-events', logging.INFO, 'received v')]\n"
        "    assert seen == ['v']\n"
    )
    row = {
        "id": "event",
        "file": public_test.name,
        "function": "test_event_and_callback",
        "public_test_sha256": hashlib.sha256(public_test.read_bytes()).hexdigest(),
    }
    (check,) = pytest_measure([row], tmp_path)
    assert check["actual"] == "passed"
    assert check["observation"]["phase_results"] == [
        {"setup": "passed", "call": "passed", "teardown": "passed"}
    ]


@pytest.mark.skipif(sys.platform != "darwin", reason="uses the real public Seatbelt")
def test_first_stage_runs_frozen_test_and_preserves_missing_cumulative_gate(
    tmp_path, monkeypatch
):
    from public_runtime import clean_python
    from workbench import Workbench
    from workbench_acceptance import prepare_stage_acceptance, record_acceptance_review

    from multi_agent.adapters import project_planner
    from multi_agent.cli import acceptance_evidence as coverage
    from multi_agent.core.task_execution import task_execution_hash

    runtime = clean_python(tmp_path)
    libs = tmp_path / "lib"
    libs.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    cli.git(repo, "init", "-q")
    sourced(repo)
    secret = repo / ".multi-agent"
    secret.mkdir()
    (secret / "registration.json").write_text("injected host data")
    cli.git(repo, "add", ".")
    cli.git(repo, "commit", "-qm", "base")
    head = cli.git(repo, "rev-parse", "HEAD")
    work = tmp_path / "state"
    bench = Workbench(
        {
            "python": sys.executable,
            "repo": str(repo),
            "baseline": head,
            "state_dir": str(work),
            "problem_statement": "Double a public input.",
            "deadline_epoch": time.time() + 60,
            "visible_command": [str(runtime), "-ISB"],
            "codex_bin": "unused",
            "claude_bin": "unused",
            "runtime_read_paths": [str(runtime.parent.parent), str(libs)],
            "forbidden_runtime_paths": [],
        }
    )
    bench.data.mkdir()
    c = criterion()
    entry = {"stage_id": "step"}
    integrated = {
        "integration_id": "integration",
        "candidate": {"commit": head},
        "acceptance_criteria": [c],
        "members": [
            {
                "task_input": {
                    "card": {"id": "T-0001", "acceptance_criteria": [c["text"]]}
                }
            }
        ],
    }
    test = {
        "candidate": {"commit": head},
        "status": "succeeded",
        "required_commands": [
            {"name": "visible", "executable": str(runtime), "args": ["-ISB"]}
        ],
        "evidence_hash": "a" * 64,
        "unexecuted_commands": [],
        "unconfirmed_commands": [],
    }
    author_count = []

    async def fake(req, **kwargs):
        ctx = kwargs["cwd"]
        assert not (ctx / "source/.multi-agent").exists()
        inp = json.loads((ctx / "planning-input.json").read_bytes())
        assert set(inp) == {"problem", "candidate", "cards", "criteria"}
        assert not (ctx / "source/.git").exists() and all(
            k not in kwargs["prompt"] for k in ("previous findings:",)
        )
        author_count.append(1)
        answer = {
            "python": (
                "import zlib\ndef pack(parts):\n    text = ''.join(parts)\n    return zlib.compress(text.encode())\n"
                "ITEMS = ['2']\nDATA = pack(ITEMS)\nPAIRS = [('integer', DATA)]\n"
                "def exercise():\n    from sample import result\n    result(int(zlib.decompress(PAIRS[0][1])))\n"
            ),
            "observations": [obs("double")],
            "coverage": [
                {
                    "criterion": "criterion-1",
                    "extent": "complete",
                    "parts": [{"part": c["text"], "observations": ["double"]}],
                }
            ],
        }
        return kwargs["parse_output"](answer), None, {}

    monkeypatch.setattr(project_planner, "_run_project_turn", fake)
    registrations = []

    def register(label, *args):
        assert label == "register-acceptance"
        plan = json.loads(Path(args[-1]).read_bytes())
        start = time.time_ns()
        registrations.append((plan, start))
        bench.calls.append({"label": label})
        return {"acceptance_criteria": [c], "plan_sha256": task_execution_hash(plan)}

    bench.cli = register
    spec, observation = prepare_stage_acceptance(
        bench, entry, integrated, test, generate=False
    )
    assert (
        spec is observation is None
        and not registrations[-1][0]["scenarios"]
        and not author_count
    )
    spec, observation = prepare_stage_acceptance(bench, entry, integrated, test)
    assert author_count == [1] and observation["passed"]
    plan, start = registrations[-1]
    packet = json.loads(Path(observation["path"]).read_bytes())
    reg = {"probes": {spec["sha256"]: start}}
    actual = coverage.observed(plan, reg, packet, repo)
    gate = coverage.ledger(plan, [c], actual)
    assert gate["passed"] and gate["rows"][0]["status"] == "passed"
    assert packet["checks"][0]["observation"]["candidate_file"] == "sample.py"
    absent = {
        **spec,
        "argv": [sys.executable, str(tmp_path / "missing.py")],
        "sha256": "7" * 64,
    }
    absent.pop("acceptance_contract")
    cumulative = {"stage_id": "step", "probes": [spec, absent]}
    again, obs2 = prepare_stage_acceptance(bench, entry, integrated, test, cumulative)
    assert author_count == [1] and obs2["passed"] and len(again["probes"]) == 2
    second, start = registrations[-1]
    reg = {"probes": {h: start for h in second["required_probes"]}}
    packet2 = json.loads(Path(obs2["path"]).read_bytes())
    gate2 = coverage.ledger(second, [c], coverage.observed(second, reg, packet2, repo))
    assert not gate2["passed"] and {p["status"] for p in gate2["required_probes"]} == {
        "unverified",
        "passed",
    }
    with pytest.raises(ValueError, match="mandatory"):
        record_acceptance_review(entry, {"round_id": "r", "acceptance_evidence": gate2})


workflow = cli.workflow


@pytest.mark.skipif(sys.platform != "darwin", reason="uses the native public Seatbelt")
def test_frozen_stage_workflow_reaches_initial_and_resumed_supplement(
    workflow, monkeypatch
):
    import test_workflow_acceptance_closeout as fixture
    import workbench_supplement

    original = fixture._model_card
    workflow_steps = [
        "Initialize the public name registry in a temporary directory.",
        "Check names with this fresh registry.",
    ]
    unrelated = "Test the second-stage display only."

    def stage(stage_id, depends):
        return {
            **original(stage_id, depends),
            "workflow": workflow_steps if stage_id == "names" else [unrelated],
        }

    monkeypatch.setattr(fixture, "_model_card", stage)
    bench, plan_id, entry, choices = fixture.setup_case(workflow, monkeypatch, "first")

    class StopBeforeSupplement(BaseException):
        pass

    with monkeypatch.context() as stop:

        def interrupt(*args, **kwargs):
            raise StopBeforeSupplement

        stop.setattr(workbench_supplement, "author_stage", interrupt)
        with pytest.raises(StopBeforeSupplement):
            bench.stage(plan_id, entry)

    (attempt,) = (bench.root / "acceptance-supplements").glob("*/attempt.json")
    expected = {"plan_id": plan_id, "stage_id": "names", "workflow": workflow_steps}
    assert entry["stage_workflow"] == expected
    assert (
        json.loads(attempt.with_name("anchor.json").read_bytes())["stage_workflow"]
        == expected
    )
    _, review = workbench_supplement.resume_stage_review(
        bench, {"stage_id": "names"}, attempt
    )
    assert review["current_eligible"] and len(choices) == 2
    for choice in choices:
        inp = choice["input"]
        assert inp["stage_workflow"] == expected
        assert unrelated not in json.dumps(inp)
        assert "stage_workflow" not in inp["cards"][0]


def test_frozen_selection_without_workflow_replays_without_a_new_author(
    tmp_path, monkeypatch
):
    from workbench_acceptance_author import author_stage

    from multi_agent.adapters import project_planner

    bench = SimpleNamespace(
        data=tmp_path, job={"problem_statement": "Test a numeric transform."}
    )
    catalog = [{"key": "criterion-1", "text": "Return twice the input."}]
    candidate, card = "a" * 40, {"id": "T-0001"}
    integrated = {
        "integration_id": "i",
        "candidate": {"commit": candidate},
        "members": [{"task_input": {"card": card}}],
    }
    entry = {
        "stage_id": "transform",
        "stage_workflow": {
            "plan_id": "p",
            "stage_id": "transform",
            "workflow": ["Start with a fresh public input."],
        },
    }
    root = tmp_path / ("behavior-author-" + "7" * 32)
    ctx = root / "context/planning-input.json"
    ctx.parent.mkdir(parents=True)
    legacy = {
        "problem": bench.job["problem_statement"],
        "candidate": candidate,
        "cards": [card],
        "criteria": catalog,
    }
    raw = json.dumps(legacy, indent=4).encode()
    ctx.write_bytes(raw)
    design = {
        "python": "def exercise():\n    pass\n",
        "observations": [],
        "coverage": [],
    }
    result = root / "selection.json"
    result.write_text(json.dumps(design))

    def forbid(*args, **kwargs):
        pytest.fail("replay attempted a new model call")

    monkeypatch.setattr(project_planner, "_run_project_turn", forbid)
    result_bytes = result.read_bytes()
    assert author_stage(bench, entry, integrated, catalog, tag="7" * 32) == (
        None,
        design,
    )
    assert ctx.read_bytes() == raw and result.read_bytes() == result_bytes
    # A newly frozen workflow cannot be silently replaced by a different stage plan.
    ctx.write_text(
        json.dumps(
            {
                **legacy,
                "stage_workflow": {**entry["stage_workflow"], "plan_id": "different"},
            }
        )
    )
    with pytest.raises(ValueError, match="frozen selection inputs changed"):
        author_stage(bench, entry, integrated, catalog, tag="7" * 32)
    # A reserved, interrupted call must not be dispatched again or have its input rewritten.
    ctx.write_bytes(raw)
    result.unlink()
    (root / "attempt.json").write_text('{"phase":"authoring"}')
    with pytest.raises(ValueError, match="author was already requested"):
        author_stage(bench, entry, integrated, catalog, tag="7" * 32)
    assert ctx.read_bytes() == raw
