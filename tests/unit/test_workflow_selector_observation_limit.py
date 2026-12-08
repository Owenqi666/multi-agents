"""The host quota covers the submitted list; only independently checked original pytest can survive."""

from types import SimpleNamespace

import pytest
import test_task_workflow_cli as cli
from test_workflow_mixed_public_selection import node


@pytest.fixture(autouse=True)
def scripts(monkeypatch):
    monkeypatch.syspath_prepend(str(cli.REPOSITORY / "scripts/workflow_benchmark"))


def observation(i):
    return {
        "id": f"o{i}",
        "action": "exercise",
        "file": "widget.py",
        "function": "value",
        "path": [],
        "select": "first",
        "expected_json": "3",
    }


def package(count):
    return {
        "python": "def exercise():\n    pass\n",
        "observations": [observation(i) for i in range(count)],
        "coverage": [],
    }


@pytest.mark.parametrize("invalid_fixture", [False, True])
def test_boundary_and_combined_rejection(invalid_fixture):
    from workbench_acceptance_author import (
        MAX_OBSERVATIONS,
        FixtureSelectionRejected,
        validate,
    )

    assert (
        validate(package(80))["observations"]
        == package(MAX_OBSERVATIONS)["observations"]
    )
    oversized = package(81)
    if invalid_fixture:
        oversized["python"] = (
            "from inspect import Parameter\n_EMPTY = Parameter.empty\n"
        )
    with pytest.raises(
        FixtureSelectionRejected, match="Received 81 observations. The maximum is 80."
    ) as rejected:
        validate(oversized)
    assert ("fixture line 2" in str(rejected.value)) == invalid_fixture


def test_late_public_node_only_and_conflicts_across_the_entire_draft(tmp_path):
    from workbench_acceptance_author import _public_subset

    cli.git(tmp_path, "init", "-q")
    (tmp_path / "test_names.py").write_text("def test_ok(): pass\n")
    cli.git(tmp_path, "add", ".")
    cli.git(tmp_path, "commit", "-qm", "original")
    ref = cli.git(tmp_path, "rev-parse", "HEAD")
    bench = SimpleNamespace(repo=tmp_path, job={"baseline": ref})
    catalog = [{"key": "criterion-1", "text": "The public command passes."}]
    draft = package(80)
    draft["observations"].append(node("public", "test_ok", "test_names.py"))
    draft["coverage"] = [
        {
            "criterion": "criterion-1",
            "extent": "complete",
            "parts": [
                {"part": "The public command passes.", "observations": ["o1", "public"]}
            ],
        }
    ]
    subset = _public_subset(draft, catalog, bench, ref)
    assert subset["python"] == ""
    assert subset["observations"] == draft["observations"][-1:]
    assert subset["coverage"] == [
        {
            "criterion": "criterion-1",
            "extent": "partial",
            "parts": [
                {"part": "The public command passes.", "observations": ["public"]}
            ],
        }
    ]
    draft["observations"][0]["id"] = "public"
    assert _public_subset(draft, catalog, bench, ref) is None


@pytest.mark.parametrize("size,all_pytest", [(81, True), (161, False)])
def test_no_truncation_or_repository_traversal_when_recovery_is_over_budget(
    monkeypatch, size, all_pytest
):
    import workbench_acceptance_author as author

    def unexpected(*args):
        pytest.fail("over-budget recovery must not traverse the repository")

    monkeypatch.setattr(author, "_unchanged_public_files", unexpected)
    draft = package(size)
    if all_pytest:
        draft["observations"] = [node(f"p{i}", f"test_{i}") for i in range(size)]
    else:
        draft["observations"][0] = node("public", "test_ok")
    assert (
        author._public_subset(
            draft, [], SimpleNamespace(repo=None, job={"baseline": "base"}), "candidate"
        )
        is None
    )


def test_targeted_repair_does_not_salvage_or_mix_finding_controls_above_limit():
    from workbench_acceptance_author import FixtureSelectionRejected, _repair_selection

    draft = package(81)
    draft["observations"][-1] = node("public", "test_ok")
    del draft["coverage"]
    draft.update(finding_observations={"F1": ["o1"]}, control_observations=["public"])
    with pytest.raises(FixtureSelectionRejected, match="Received 81 observations"):
        _repair_selection(draft, ["F1"])


def test_targeted_transport_gets_shared_quota_and_fixture_guidance(
    tmp_path, monkeypatch
):
    import workbench_acceptance_author as author

    class Inspected(Exception):
        pass

    def inspect(bench, directory, iid, inputs, prompt, schema, parse, role, *, repair):
        assert repair and author.OBSERVATION_BUDGET in prompt
        assert f"at most {author.MAX_OBSERVATIONS} observations" in prompt
        assert author.FIXTURE_SHAPE in prompt and author.FIXTURE_SHAPE in author.PROMPT
        assert "Define helper classes inside the zero-argument fixture action" in prompt
        assert (
            author.OBSERVATION_SOURCE in prompt
            and author.OBSERVATION_SOURCE in author.PROMPT
        )
        assert "source/pkg/module.py is declared as pkg/module.py" in prompt
        assert "maxItems" not in schema["properties"]["observations"]
        raise Inspected

    monkeypatch.setattr(author, "_select_once", inspect)
    with pytest.raises(Inspected):
        author.authored_repair_probe(
            SimpleNamespace(data=tmp_path),
            {"stage_id": "stage"},
            SimpleNamespace(
                integration_id="integration",
                candidate="candidate",
                review={"round_id": "round"},
            ),
            {"task_input": {"card": {"goal": "A real operation"}}},
            [{"id": "F1"}],
        )
