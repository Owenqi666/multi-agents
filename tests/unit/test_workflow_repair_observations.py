"""Only a measured, finding-bound candidate discrepancy can dispatch W's original implementer."""

import json
import sys
from pathlib import Path

import pytest
import test_task_workflow_cli as cli
from test_workflow_acceptance_closeout import setup_case

from multi_agent.adapters import project_planner

workflow = cli.workflow
pytestmark = pytest.mark.skipif(
    sys.platform != "darwin", reason="uses the registered Seatbelt"
)
SUBJECT = "frontend/names.py"
FINDING = "name-normalization"
DETAIL = '\n\ndef describe(name):\n    return {"normalized": upper(name)}\n'
CONTROL = "def control():\n    from frontend.names import upper\n    upper('')\n"


def observation(name, action, function, expected, *, selection="first", path=()):
    return {
        "id": name,
        "action": action,
        "function": function,
        "file": SUBJECT,
        "select": selection,
        "expected_json": json.dumps(expected),
        "path": list(path),
    }


def initial_or_supplement(nonempty):
    arg, expected, clause = (
        ("bob", "BOB", "Uppercase a nonempty name")
        if nonempty
        else ("", "", "preserve an empty name")
    )
    name = "nonempty" if nonempty else "empty"
    return {
        "python": f"def exercise():\n    from frontend.names import upper\n    upper({arg!r})\n",
        "observations": [observation(name, "exercise", "upper", expected)],
        "coverage": [
            {
                "criterion": "criterion-1",
                "extent": "partial",
                "parts": [{"part": clause, "observations": [name]}],
            }
        ],
    }


def repair_selection(mode):
    action = "def exercise():\n    from frontend.names import describe, upper\n    "
    if mode == "exception":
        action += "upper('bob')\n"
        selected = observation(
            "mapped", "exercise", "upper", {"returns": "BOB"}, selection="outcome"
        )
    elif mode == "control-only":
        action += "upper('')\n"
        selected = observation("mapped", "exercise", "upper", "")
    else:
        action += (
            "describe('bob')['absent']\n"
            if mode == "fixture-error"
            else "describe('bob')\n"
        )
        field = "absent" if mode == "wrong-field" else "normalized"
        selected = observation(
            "mapped", "exercise", "describe", "BOB", path=["item:" + field]
        )
    return {
        "python": action + "\n" + CONTROL,
        "observations": [
            selected,
            observation(
                "control",
                "control",
                "upper",
                "unrelated expectation" if mode == "control-only" else "",
            ),
        ],
        "finding_observations": {FINDING: ["mapped"]},
        "control_observations": ["control"],
    }


def use_offline_selector(workflow, bench, mode):
    provider = workflow.base / "bin/claude-finding-fixture"
    provider.with_suffix(".json").write_text(
        json.dumps(
            {
                "first": initial_or_supplement(False),
                "supplement": initial_or_supplement(True),
                "repair": repair_selection(mode),
                "transport": str(workflow.base / "bin/claude-transport.py"),
            }
        )
    )
    provider.write_text(
        f"#!{sys.executable}\n"
        + """import os, sys, json, runpy
from pathlib import Path
settings = json.loads(Path(sys.argv[0]).with_suffix('.json').read_bytes())
if '-p' in sys.argv:
    context = json.loads(Path('planning-input.json').read_bytes())
    schema = sys.argv[sys.argv.index('--json-schema')+1]
    role = 'repair' if 'finding_observations' in schema else 'supplement' if 'supplement' in context else 'first'
    os.environ['FAKE_RUNTIME_REPORT'] = json.dumps(settings[role])
runpy.run_path(settings['transport'], run_name='__main__')
"""
    )
    provider.chmod(0o755)
    bench.job["claude_bin"] = str(provider)


@pytest.mark.parametrize(
    "mode", ["wrong-field", "fixture-error", "control-only", "value", "exception"]
)
def test_source_review_needs_a_real_observation_before_dispatch(
    workflow, monkeypatch, mode
):
    real_turn = project_planner._run_project_turn
    bench, plan, entry, _ = setup_case(workflow, monkeypatch, "first")
    from workbench import StageFailure

    monkeypatch.setattr(project_planner, "_run_project_turn", real_turn)
    writer = Path(bench.job["claude_bin"])
    quote = (
        '        raise ValueError("nonempty")'
        if mode == "exception"
        else "    return name.lower()"
    )
    line = 3 if mode == "exception" else 2
    body = (
        ("    if name:\n" + quote + "\n    return name\n")
        if mode == "exception"
        else quote + "\n"
    )
    cli.configure(
        writer, writes={SUBJECT: ("def upper(name):\n" + body + DETAIL).encode().hex()}
    )
    use_offline_selector(workflow, bench, mode)
    original_cli = bench.cli

    def run_with_first_review(label, *args, **kwargs):
        if label == "review":
            # The independent seat quotes the frozen source even though the available empty-input check is green.
            evaluated = entry["acceptance_evaluations"][-1]
            (row,) = json.loads(Path(evaluated["plan"]).read_bytes())["rows"]
            facts = cli.blocking_report()["findings"][0] | {
                "id": FINDING,
                "path": SUBJECT,
                "line_start": line,
                "line_end": line,
                "quote": quote,
                "title": "Nonempty input does not produce its uppercase form",
                "impact": "The documented name normalization is broken.",
                "rationale": "This path fails the nonempty name contract.",
            }
            judgment = {
                **{k: row[k] for k in ("task_run_id", "task_hash", "ordinal")},
                "coverage": "partial",
                "scenarios": ["empty"],
                "covered": "An empty name returns empty.",
                "missing": ["Uppercase output for a nonempty name."],
            }
            report = {
                "summary": "Source defect at the original owner",
                "findings": [facts],
                "criterion_assessments": [judgment],
            }
            cli.configure(
                Path(bench.job["codex_bin"]),
                reports_by_candidate={evaluated["candidate"]: report},
            )
        return original_cli(label, *args, **kwargs)

    monkeypatch.setattr(bench, "cli", run_with_first_review)
    with pytest.raises(StageFailure) as rejected:
        bench.stage(plan, entry)
    failure = rejected.value
    assert failure.review["assessment"]["status"] == "needs_rework"
    assert failure.review["behavior_evidence"]["passed"] is True
    assert not entry.get("acceptance_supplements")
    wire = workflow.base / "acceptance-control-wire.jsonl"

    def implementations():
        return [r for r in cli.records(wire) if r["kind"] == "implementation"]

    assert len(implementations()) == 1
    cli.configure(
        writer,
        writes={
            SUBJECT: ("def upper(name):\n    return name.upper()\n" + DETAIL)
            .encode()
            .hex()
        },
    )
    if mode in {"wrong-field", "fixture-error", "control-only"}:
        # This fixture returns the same declaration when asked to revise it.
        reason = (
            "a failed projection needs a different public path"
            if mode == "wrong-field"
            else "did not reproduce"
        )
        with pytest.raises(ValueError, match=reason):
            bench.resume_rejected(plan, entry, failure)
        last_measurement = next(
            c for c in reversed(bench.calls) if c["label"] == "behavior"
        )
        stopped_packet = Path(last_measurement["argv"][-1])
        assert json.loads(stopped_packet.read_bytes())["candidate"] == failure.candidate

        assert len(implementations()) == 1
        assert not entry.get("acceptance") and all(
            c["label"] != "current-rework" for c in bench.calls
        )
    else:
        effective, candidate = bench.resume_rejected(plan, entry, failure)
        assert effective == plan and candidate != failure.candidate
        assert (
            len(implementations()) == 2
            and entry["acceptance"]["candidate"]["commit"] == candidate
        )
        (note,) = entry["current_repairs"]
        assert note["owner_task_run_id"] == entry["leaves"][0]["task_run_id"]
        assert note["before"]["passed"] is False and note["after"]["passed"] is True

    mapped = []
    for call in bench.calls:
        if call["label"] != "behavior":
            continue
        raw = Path(call["argv"][-1])
        packet = json.loads(raw.read_bytes())
        rows = {r["name"]: r for r in packet["checks"]}
        if "mapped" not in rows:
            continue
        assert (
            rows["control"]["passed"] is (mode != "control-only")
            and rows["control"]["actual"] == ""
        )
        evidence = json.loads(raw.with_name("review-evidence.json").read_bytes())
        assert evidence["repair_obligations"] == {
            "findings": {FINDING: ["mapped"]},
            "controls": ["control"],
        }
        mapped.append((packet["candidate"], rows["mapped"], raw))
    initial = [(row, path) for sha, row, path in mapped if sha == failure.candidate]
    assert initial
    if mode == "control-only":
        assert all(row["passed"] for row, _ in initial)
    elif mode in {"wrong-field", "fixture-error"}:
        assert all(
            row["kind"] == "unverified"
            and "KeyError" in row["reason"]
            and "passed" not in row
            for row, _ in initial
        )
    else:
        assert all(
            row["kind"] == "behavior" and row["passed"] is False for row, _ in initial
        )
        expected_actual = {"raises": "ValueError"} if mode == "exception" else "bob"
        assert initial[0][0]["actual"] == expected_actual
        repaired = [(r, path) for sha, r, path in mapped if sha == candidate]
        assert repaired and all(
            r["passed"] and r["actual"] == r["expected"] == initial[0][0]["expected"]
            for r, _ in repaired
        )
        after = json.loads(Path(note["after"]["path"]).read_bytes())
        reviewed = [
            json.loads(Path(c["stdout"]).read_bytes())["review"]
            for c in bench.calls
            if c["label"] in {"current-rereview", "supplement-acceptance"}
        ]
        assert reviewed[-1]["round_id"] == entry["acceptance"]["review_round_id"]
        assert (
            reviewed[-1]["behavior_evidence"]["candidate"]
            == after["candidate"]
            == candidate
        )
        from workbench_behavior import file_hash

        before_packet = json.loads(Path(note["before"]["path"]).read_bytes())
        (rework_call,) = (c for c in bench.calls if c["label"] == "current-rework")
        request = json.loads(Path(rework_call["stdout"]).read_bytes())["rework"][
            "request"
        ]
        assert request["member"]["task_run_id"] == note["owner_task_run_id"]
        assert request["requested_actor"]["decision"]["choice"] == {
            "provider": "claude-code",
            "model": "claude-sonnet-5-5",
            "effort": "high",
        }
        (same_probe,) = (
            p
            for p in reviewed[-1]["acceptance_evidence"]["required_probes"]
            if p["probe_sha256"] == before_packet["probe_sha256"]
        )
        assert same_probe["status"] == "passed" and same_probe["result_sha256"] in {
            file_hash(raw) for _, raw in repaired
        }
