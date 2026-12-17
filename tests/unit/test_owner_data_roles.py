"""Configuration restored together with an updated answer can hide an error."""

import pytest
import test_owner_replacement_inputs as inputs

history = inputs.history
repository = inputs.repository

PRICE = "tests/expected.json"
RULES = "tests/rules.json"
HEADER = "from pathlib import Path\nimport json\n"
CHECK = (
    HEADER
    + "from feature import scale\ndef test_scale(): assert scale(-3) == json.loads(Path('tests/expected.json').read_text())['expected']\n"
)


@pytest.mark.parametrize(
    "mode", ["separate", "same", "setup", "forwarded", "format", "plain", "old-fails"]
)
def test_configuration_is_still_delivered(repository, history, mode):
    _, register, review = history
    separate = mode not in ("same", "setup")
    rules = RULES if separate else PRICE
    reference = f"json.loads(Path('{rules}').read_text())['fee']"
    source = {
        "tests/__init__.py": "",
        inputs.TEST: CHECK,
        inputs.OTHER: inputs.INDEPENDENT,
        rules: '{"fee":0}\n',
        PRICE: '{"fee":0, "expected":-9}\n',
        "feature.py": HEADER + f"def scale(n): return n*3 + {reference}\n",
    }
    if mode == "setup":
        source["feature.py"] = "fee=0\ndef scale(n): return n*3 + fee\n"
        source["tests/conftest.py"] = (
            HEADER + "import pytest, feature\n@pytest.fixture(autouse=True)\n"
            f"def value(monkeypatch): monkeypatch.setattr(feature,'fee',{reference})\n"
        )
    if mode == "forwarded":
        source["tests/fees.py"] = source["feature.py"]
        source["feature.py"] = "from tests.fees import scale\n"
    if mode == "plain":
        source["feature.py"] = "def scale(n): return n*3\n"
    if mode == "old-fails":
        source[PRICE] = '{"expected":-8}\n'
    initial = inputs.commit(repository, **source)
    before = register(1, "registered", initial, inputs.plan(inputs.TEST))
    assert before["status"] == ("failed" if mode == "old-fails" else "passed")
    correct = mode in ("format", "plain", "old-fails")
    updates = {
        rules: '{"fee":1}\n',
        PRICE: '{"fee":1,"expected":-8}\n',
    }
    if correct:
        updates = {RULES: '{ "fee": 0 }\n', PRICE: '{ "expected": -9 }\n'}
    delivered = inputs.commit(repository, **updates)
    report = review(delivered)
    run = report["runs"][0]["result"]
    control = run["input_control"]
    fixed = register(2, "fixed", delivered, inputs.plan(inputs.OTHER))
    assert run["delivered_inputs"]["status"] == "passed"
    assert fixed["status"] == ("passed" if correct else "failed")
    assert control["test_context_sha256"] == before["test_context_sha256"]
    if mode == "old-fails":
        assert report["status"] == control["status"] == "failed"
    elif correct:
        assert report["status"] == control["status"] == "passed"
    else:
        assert report["status"] == control["status"] == "unverified"
        assert control["displaced_modules"] == [rules]
    if mode in ("separate", "forwarded", "format"):
        extra = control["configuration_control"]
        assert extra["candidate"] == fixed["candidate"] == delivered.commit
        assert extra["tree"] == fixed["tree"] == delivered.tree
        assert extra["status"] == fixed["status"]
        assert extra["configuration_inputs"] == [RULES]
        assert extra["test_context_sha256"] not in {
            before["test_context_sha256"],
            run["test_context_sha256"],
        }
    else:
        assert "configuration_control" not in control
