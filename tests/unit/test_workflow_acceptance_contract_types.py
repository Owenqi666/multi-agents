"""Keep JSON types intact when reusing a public acceptance probe."""

from pathlib import Path
from types import SimpleNamespace

import pytest

SOURCE = {"task_run_id": "run", "task_hash": "b" * 64, "ordinal": 1, "text": "Return x"}
INTEGRATION = {
    "integration_id": "i",
    "candidate": {"commit": "c" * 40},
    "acceptance_criteria": [SOURCE],
}


@pytest.fixture
def acceptance(monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).parents[2] / "scripts/workflow_benchmark")
    )
    import workbench_acceptance

    return workbench_acceptance


def probe(expected, ordinal=1):
    digest = "a" * 64
    row = {
        **SOURCE,
        "ordinal": ordinal,
        "coverage": "complete",
        "obligations": [{"id": "o", "text": SOURCE["text"], "scenarios": ["x"]}],
    }
    scenario = {"id": "x", "probe_sha256": digest, "expected": expected}
    return {
        "argv": ["python", "probe.py"],
        "sha256": digest,
        "acceptance_contract": {"rows": [row], "scenarios": [scenario]},
    }


@pytest.mark.parametrize("pair", [(True, 1), (1, 1.0), ({"x": [False]}, {"x": [0]})])
def test_shared_probe_cannot_replace_a_typed_expectation(acceptance, pair):
    specs = [probe(value) for value in pair]
    for inputs in (specs, acceptance.unique_probes(None, specs)):
        with pytest.raises(
            ValueError, match="conflicting executable or expected behavior"
        ):
            acceptance.enroll(inputs, [SOURCE], INTEGRATION)


@pytest.mark.parametrize("field", ["stage_acceptance_probe", "supplemental_probes"])
def test_reused_stage_probe_cannot_hide_a_conflict(
    acceptance, field, monkeypatch, tmp_path
):
    prior = probe(True)
    entry = {
        "stage_id": "s",
        field: [prior] if field == "supplemental_probes" else prior,
    }

    def reject_registration(label, *args):
        pytest.fail(f"Conflicting probes reached {label}")

    bench = SimpleNamespace(
        job={"visible_command": ["python"]},
        root=tmp_path,
        calls=[],
        registry=[],
        cli=reject_registration,
    )
    monkeypatch.setattr(acceptance, "checked_test", lambda *args: None)
    monkeypatch.setattr(acceptance, "command_probe", lambda *args: None)
    with pytest.raises(ValueError, match="conflicting executable or expected behavior"):
        acceptance.prepare_stage_acceptance(bench, entry, INTEGRATION, {}, probe(1))


@pytest.mark.parametrize("alias", [True, 1.0])
def test_bad_ordinal_cannot_complete_a_valid_partial_row(acceptance, alias):
    valid = probe(True)
    valid["acceptance_contract"]["rows"][0]["coverage"] = "partial"
    with pytest.raises(ValueError, match="invalid acceptance criterion identity"):
        acceptance.enroll([valid, probe(True, alias)], [SOURCE], INTEGRATION)


def test_equal_objects_share_one_registration(acceptance):
    specs = [probe({"a": True, "b": 1}), probe({"b": 1, "a": True})]
    unique = acceptance.unique_probes(None, specs)
    assert len(unique) == 1
    plan = acceptance.enroll(unique, [SOURCE], INTEGRATION)
    assert plan == acceptance.enroll(specs[:1], [SOURCE], INTEGRATION)


def test_combining_preserves_conflicts_for_registration(acceptance):
    from workbench_behavior import _leaf_probes, combined_gate

    def combined(second):
        gate = combined_gate("s", [probe(True)], probe(second))
        return list(_leaf_probes(gate))

    assert len(combined(True)) == 1
    with pytest.raises(ValueError, match="conflicting executable or expected behavior"):
        specs = acceptance.unique_probes(None, combined(1))
        acceptance.enroll(specs, [SOURCE], INTEGRATION)


def test_supplement_must_reconstruct_the_typed_parent_first(acceptance, tmp_path):
    from workbench_supplement import _add

    plan = acceptance.enroll([probe(True)], [SOURCE], INTEGRATION)
    prior = {"acceptance_evidence": {"plan": plan}}
    state = {"candidate": plan["candidate"], "phase": "completed"}

    # Stop at the completed state, before requesting any additional work.
    def replay(value):
        _add(
            None,
            {},
            INTEGRATION,
            [SOURCE],
            {},
            prior,
            probe(value),
            [],
            state,
            tmp_path,
            "s",
        )

    with pytest.raises(ValueError, match="already requested"):
        replay(True)
    with pytest.raises(ValueError, match="signed registration"):
        replay(1)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("alias", [True, 1.0])
def test_supplement_does_not_accept_an_aliased_attempt(acceptance, alias):
    from workbench_supplement import _show

    test = {"attempt": 1, "evidence_hash": "a" * 64}
    view = {
        "verification": "verified",
        "target_is_current": True,
        "test_evidence_verification": "verified",
        "test": dict(test),
    }
    bench = SimpleNamespace(cli=lambda *args: view, db=[])
    assert _show(bench, "i", test) is view
    view["test"]["attempt"] = alias
    with pytest.raises(ValueError, match="registered test attempt"):
        _show(bench, "i", test)
