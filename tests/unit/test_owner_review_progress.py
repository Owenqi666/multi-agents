"""A review can retire a previously passing test. Reselecting it adds coverage."""

import test_owner_replacement_inputs as inputs

from multi_agent.cli.owner_selected_review import review_progress_key

history = inputs.history
repository = inputs.repository


def test_reselect_after_review_uses_active_plan_set(tmp_path, repository, history):
    attempts, register, review = history
    original = inputs.commit(
        repository,
        **{
            "README.md": "For every integer n, scale(n) must return 3*n.\n",
            "tests/__init__.py": "",
            "feature.py": "from tests.fixture import actual\ndef scale(n): return actual(n)\n",
            inputs.TEST: inputs.CALL.rstrip() + "; assert scale(-1) == -3\n",
            inputs.OTHER: inputs.INDEPENDENT,
            inputs.ORACLE: "from .fixture import target\ndef expected(): return target()\n",
            inputs.HELPER: inputs.FIRST,
        },
    )
    assert (
        register(1, "first", original, inputs.plan(inputs.TEST))["status"] == "passed"
    )
    wrong = inputs.commit(
        repository, **{inputs.HELPER: inputs.BROKEN.replace("n >= 0", "n != -3")}
    )
    initial = review(wrong)
    assert initial["status"] == "unverified"
    prior = [inputs.archive(tmp_path, 1, initial)]
    correct = inputs.commit(repository, **{inputs.HELPER: inputs.FIRST})
    assert (
        register(2, "literal", correct, inputs.plan(inputs.OTHER, "first"))["status"]
        == "passed"
    )
    narrow = review(correct, prior)
    assert [row["registered_request"]["request_id"] for row in narrow["runs"]] == [
        "literal"
    ]
    narrow_key = review_progress_key(tmp_path, attempts, prior, repository)
    prior.append(inputs.archive(tmp_path, 2, narrow))
    assert (
        register(3, "restored", correct, inputs.plan(inputs.TEST))["status"] == "passed"
    )
    complete = review(correct, prior)
    assert len(complete["runs"]) == 2 and complete["status"] == "passed"
    complete_key = review_progress_key(tmp_path, attempts, prior, repository)
    assert complete_key != narrow_key
    prior.append(inputs.archive(tmp_path, 3, complete))
    assert (
        register(4, "duplicate", correct, inputs.plan(inputs.TEST))["status"]
        == "passed"
    )
    assert review_progress_key(tmp_path, attempts, prior, repository) == complete_key
