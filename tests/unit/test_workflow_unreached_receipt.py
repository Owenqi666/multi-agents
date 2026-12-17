"""Check unmeasured receipt binding without running the observer or a candidate."""

import hashlib
import json
import sys
from pathlib import Path

import pytest


@pytest.fixture
def receipt(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[2] / "scripts/workflow_benchmark")
    )
    import workbench_behavior as behavior
    from workbench_acceptance_author import observer_launcher

    observer = Path(behavior.__file__).with_name("acceptance_observer.py").resolve()
    fixture = tmp_path / "fixture.py"
    declarations = tmp_path / "declarations.json"
    runtime = tmp_path / "runtime.json"
    launcher = tmp_path / "run.py"
    fixture.write_text("# No fixture is executed.\n")
    declarations.write_text('[{"id":"absent"},{"id":"projected"}]')
    runtime.write_text(json.dumps({"python": sys.executable}))
    sealed = {
        str(p): behavior.file_hash(p)
        for p in (fixture, declarations, runtime, observer)
    }
    launcher.write_text(observer_launcher(sealed, observer))
    probe = {
        "argv": [
            sys.executable,
            str(launcher),
            "--program",
            str(fixture),
            "--declarations",
            str(declarations),
            "--runtime",
            str(runtime),
        ],
        "files": sealed,
        "review_program": str(fixture),
        "sha256": behavior.file_hash(launcher),
    }
    checks = [
        {
            "kind": "unverified",
            "name": name,
            "reason": reason,
            "observation": {"boundary": boundary, "observations": i},
        }
        for i, (name, boundary, reason) in enumerate(
            [
                ("absent", "not_reached", "no selected public call observed"),
                ("projected", "projection", "missing key café"),
            ]
        )
    ]
    data = {"candidate": "a" * 40, "passed": None, "checks": checks}
    path = tmp_path / "execution.json"

    def build(*, code=0, rows=None):
        text = json.dumps(checks if rows is None else rows, sort_keys=True)
        output = "PUBLIC_OBSERVATIONS=" + text + "\n"
        value = {
            "argv": [sys.executable, "-ISB", "-c", "unused", str(tmp_path / "source")],
            "exit_code": code,
            "truncated": False,
            "output": output,
            "output_bytes": len(output.encode()),
        }
        return (json.dumps(value, indent=2) + "\n").encode()

    def read():
        return behavior._unreached(probe, tmp_path, data, replay_only=True)

    return path, checks, build, read


@pytest.mark.parametrize("code", [False, 0.0, 7])
def test_unreached_requires_an_integer_zero_exit(receipt, code):
    path, _, build, read = receipt
    path.write_bytes(build(code=code))
    with pytest.raises(ValueError, match="did not complete"):
        read()


@pytest.mark.parametrize("value", [False, 0.0, True, 1.0])
@pytest.mark.parametrize("side", ["execution", "result"])
def test_unreached_compares_nested_counts_by_type(receipt, side, value):
    path, checks, build, read = receipt
    rows = json.loads(json.dumps(checks))
    target = rows if side == "execution" else checks
    target[int(value)]["observation"]["observations"] = value
    path.write_bytes(build(rows=rows))
    with pytest.raises(ValueError, match="does not match"):
        read()


def test_unreached_hashes_the_same_bytes_it_decodes(receipt, monkeypatch):
    path, _, build, read = receipt
    first, later = build(), build(code=7)
    path.write_bytes(first)
    expected = hashlib.sha256(first).hexdigest()
    assert read()["observer_execution_sha256"] == expected
    original = Path.read_bytes
    reads = []

    def changing_bytes(self):
        if self != path:
            return original(self)
        reads.append(later if reads else first)
        return reads[-1]

    monkeypatch.setattr(Path, "read_bytes", changing_bytes)
    assert read()["observer_execution_sha256"] == expected
    assert reads == [first]
