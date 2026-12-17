"""Register a public post-state observation or stop after one read-only projection correction."""

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import test_task_workflow_cli as cli

workflow = cli.workflow
SCRIPTS = cli.REPOSITORY / "scripts/workflow_benchmark"
PRIVATE = ["post_arg:self", "attr:_parent", "attr:_name"]
PUBLIC = ["post_arg:self", "attr:parent", "attr:name"]

ACTIONS = """from service import Node

def rejected_move():
    Node('child', Node('original')).attach(Node('invalid'))

def valid_move():
    Node('child', Node('original')).attach(Node('allowed'))
"""
SERVICE = """class Node:
    def __init__(self, name, parent=None):
        self.name = name
        self._parent = parent

    @property
    def parent(self):
        return self._parent

    def attach(self, parent):
        self._parent = parent
        if parent.name == 'invalid':
            raise ValueError('invalid parent')
"""


def selection(path):
    return {
        "python": ACTIONS,
        "observations": [
            {
                "id": name,
                "action": action,
                "file": "service.py",
                "function": "Node.attach",
                "path": projection,
                "select": "outcome",
                "expected_json": json.dumps(expected),
            }
            for name, action, projection, expected in (
                (
                    "parent-after-error",
                    "rejected_move",
                    path,
                    {"raises": "ValueError", "after": "original"},
                ),
                ("successful-move", "valid_move", PUBLIC, {"returns": "allowed"}),
            )
        ],
        "finding_observations": {"attachment": ["parent-after-error"]},
        "control_observations": ["successful-move"],
    }


@pytest.mark.parametrize(
    "path", [PRIVATE, ["post_arg:self", "attr:_name"], ["exc:attr:_name"]]
)
def test_private_attribute_rejected_at_stage_and_target_registration(path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    monkeypatch.delenv("MULTI_AGENT_PROFILE", raising=False)
    from workbench_acceptance_author import (
        FixtureSelectionRejected,
        _repair_selection,
        validate,
    )

    proposal = selection(path)
    stage = {
        "python": proposal["python"],
        "observations": proposal["observations"],
        "coverage": [],
    }
    for parse in (
        lambda: validate(stage),
        lambda: _repair_selection(proposal, ["attachment"]),
    ):
        with pytest.raises(FixtureSelectionRejected) as caught:
            parse()
        assert "parent-after-error" in str(caught.value)
        assert next(
            token for token in path if "_" in token and "attr:" in token
        ) in str(caught.value)


def offline_selector(base, revise):
    provider = base / "bin/codex-projection-fixture"
    capture = base / "selector-inputs.jsonl"
    provider.with_suffix(".json").write_text(
        json.dumps(
            {
                "proposals": [
                    selection(PRIVATE),
                    selection(PUBLIC if revise else PRIVATE),
                ],
                "transport": str(base / "bin/codex-transport.py"),
                "capture": str(capture),
            }
        )
    )
    provider.write_text(
        f"#!{sys.executable}\n"
        + """import json, os, runpy, sys
from pathlib import Path
config = json.loads(Path(sys.argv[0]).with_suffix('.json').read_text())
if sys.argv[1:2] == ['app-server'] and Path('planning-input.json').is_file():
    inputs = json.loads(Path('planning-input.json').read_text())
    log = Path(config['capture'])
    index = len(log.read_text().splitlines()) if log.exists() else 0
    with log.open('a') as stream:
        stream.write(json.dumps(inputs) + '\\n')
    os.environ['FAKE_RUNTIME_REPORT'] = json.dumps(config['proposals'][index])
runpy.run_path(config['transport'], run_name='__main__')
"""
    )
    provider.chmod(0o755)
    return provider, capture


@pytest.mark.skipif(
    sys.platform != "darwin", reason="uses the registered public Seatbelt"
)
@pytest.mark.parametrize(
    "revise", [True, False], ids=["public-post-state", "second-rejection"]
)
def test_targeted_projection_revision_is_bounded_and_cached(
    workflow, monkeypatch, revise
):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    monkeypatch.delenv("MULTI_AGENT_PROFILE", raising=False)
    from public_runtime import clean_python
    from workbench import Workbench
    from workbench_acceptance_author import (
        FixtureSelectionRejected,
        authored_repair_probe,
    )
    from workbench_behavior import run_behavior

    repo = workflow.repository
    (repo / "service.py").write_text(SERVICE)
    cli.git(repo, "add", "service.py")
    cli.git(repo, "commit", "-qm", "public attachment operation")
    candidate = cli.git(repo, "rev-parse", "HEAD")
    executable, capture = offline_selector(workflow.base, revise)
    runtime = clean_python(workflow.base)
    bench = Workbench(
        {
            "repo": repo,
            "state_dir": workflow.base / "state",
            "baseline": candidate,
            "deadline_epoch": time.time() + 60,
            "python": sys.executable,
            "visible_command": [str(runtime), "-ISB"],
            "runtime_read_paths": [str(runtime.parent.parent)],
            "forbidden_runtime_paths": [],
            "codex_bin": str(executable),
        }
    )
    bench.data.mkdir()
    from multi_agent.adapters import project_planner

    original_turn = project_planner._run_project_turn
    timeouts = []

    async def record_timeout(request, **settings):
        timeouts.append(settings["timeout"])
        return await original_turn(request, **settings)

    monkeypatch.setattr(project_planner, "_run_project_turn", record_timeout)
    entry = {"stage_id": "attachment"}
    failure = SimpleNamespace(
        integration_id="integration", candidate=candidate, review={"round_id": "review"}
    )
    member = {
        "task_input": {
            "card": {"goal": "Keep the original parent after a rejected move."}
        }
    }
    facts = [
        {
            "id": "attachment",
            "path": "service.py",
            "title": "Rejected move changes the parent.",
        }
    ]

    def select():
        return authored_repair_probe(bench, entry, failure, member, facts)

    if revise:
        probe = select()
        assert select() == probe
        receipt = run_behavior(bench, entry["stage_id"], candidate, probe)
        packet = json.loads(Path(receipt["path"]).read_bytes())
        target, control = packet["checks"]
        assert target["name"] == "parent-after-error" and target["passed"] is False
        assert target["actual"] == {"raises": "ValueError", "after": "invalid"}
        assert control["name"] == "successful-move" and control["passed"] is True
        assert control["actual"] == {"returns": "allowed"}
        assert packet["repair_obligations"] == {
            "findings": {"attachment": ["parent-after-error"]},
            "controls": ["successful-move"],
        }
    else:
        for _ in range(2):
            with pytest.raises(FixtureSelectionRejected, match="attr:_parent"):
                select()
        assert not list(bench.data.rglob("run.py"))

    first_timeout, revision_timeout = timeouts
    assert 0 < revision_timeout < first_timeout <= 60
    initial, revised = [json.loads(line) for line in capture.read_text().splitlines()]
    assert initial["candidate"] == candidate and initial["current_findings"] == facts
    assert revised["rejected_selection"] == selection(PRIVATE)
    assert "attr:_parent" in revised["selection_rejection"]
    assert initial == {
        k: v
        for k, v in revised.items()
        if k not in {"selection_rejection", "rejected_selection"}
    }
    (root,) = bench.data.glob("behavior-author-*")
    assert not (root / "run.py").exists()
    assert len(list(root.rglob("author.json"))) == 2
