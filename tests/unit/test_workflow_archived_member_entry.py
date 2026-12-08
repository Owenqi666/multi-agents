"""Route only the imported integration through its registered member policy."""

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts/workflow_benchmark"


@pytest.mark.parametrize(
    ("label", "iid", "uses_archived_member"),
    [
        ("current-rework", "imported", True),
        ("current-rework", "new-stage", False),
        ("inspect-failure", "imported", False),
    ],
)
def test_cli_selects_only_the_registered_integration(
    tmp_path, monkeypatch, label, iid, uses_archived_member
):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    from workbench import Workbench

    bench = SimpleNamespace(
        job={
            "python": sys.executable,
            "workbench_src": "checkout/src",
            "isolated_workbench_entry": "ordinary.py",
            "archived_member_reworks": {"imported": "binding.json"},
        },
        root=tmp_path,
        data=tmp_path,
        calls=[],
        remaining=lambda: 10,
        env={},
    )
    argv = []

    # The CLI parses this output like an actual successful child process.
    def successful(cmd, *, stdout, **kwargs):
        argv.extend(cmd)
        stdout.write(b"{}")
        return SimpleNamespace(wait=lambda timeout: 0, returncode=0)

    monkeypatch.setattr(subprocess, "Popen", successful)
    args = ("integration", "rework" if label == "current-rework" else "show", iid)
    assert Workbench.cli(bench, label, *args) == {}
    entry = (
        [str(SCRIPTS / "archived_member_rework.py"), "checkout/src", "binding.json"]
        if uses_archived_member
        else ["ordinary.py"]
    )
    assert argv == [sys.executable, "-B", *entry, "--data-dir", tmp_path, *args]


def test_archived_launcher_installs_the_policy_before_the_verifier_imports(tmp_path):
    isolation = (SCRIPTS / "isolation.py").read_bytes()
    setups = []
    for location in ("original", "restored"):
        state = tmp_path / location
        tools = state / "provider-tools"
        tools.mkdir(parents=True)
        (tools / "isolation-policy.py").write_bytes(isolation)
        setup = tools / "setup.json"
        setup.write_text(
            json.dumps(
                {
                    "policy": {
                        "state": str(state),
                        "repo": str(state / "repo"),
                        "protected": [".git"],
                        "forbidden": ["/neutral/denied"],
                    },
                    "module_sha256": hashlib.sha256(isolation).hexdigest(),
                }
            )
        )
        setups.append(str(setup))
    binding = {
        "source_setup": setups[0],
        "target_setup": setups[1],
        "integration_id": "neutral",
        "member": {},
        "native": {},
    }
    data = tmp_path / "restored/workbench-run/product"
    args = [
        "--data-dir",
        str(data),
        "integration",
        "rework",
        "neutral",
        "--database",
        str(data / "reviews.sqlite3"),
        "--repository",
        str(tmp_path / "restored/repo"),
        "--review",
        "latest",
    ]
    program = """
import json,sys
sys.path.insert(0, sys.argv[1])
from archived_member_rework import install_member
from multi_agent.adapters import test_isolation
old = test_isolation.test_policy_config
install_member(json.loads(sys.argv[2]), sys.argv[3:])
from multi_agent.cli import task_test_evidence
assert task_test_evidence.test_policy_config is test_isolation.test_policy_config
assert task_test_evidence.test_policy_config is not old
"""
    subprocess.run(
        [sys.executable, "-B", "-c", program, str(SCRIPTS), json.dumps(binding), *args],
        check=True,
    )
