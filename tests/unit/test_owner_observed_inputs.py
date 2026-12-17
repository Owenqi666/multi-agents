"""Use delivered and registered file reads when checking a public selection."""

import copy

import pytest
import test_owner_replacement_inputs as inputs

from multi_agent.cli import owner_selected_review

repository = inputs.repository
history = inputs.history
APP = "feature.py"
PRE = "from pathlib import Path\nimport json,os\n"
RULE = "tests/settings.json"
CASE = "tests/expect.json"
CHECK = (
    PRE
    + """from feature import scale
def test_scale():
    assert scale(-3) == int(Path('tests/expect.json').read_text())
"""
)


def compare(repository, history, source, patch, *, removed=()):
    _, register, review = history
    original = inputs.commit(
        repository, **(source | {inputs.OTHER: inputs.INDEPENDENT})
    )
    assert (
        register(1, "initial", original, inputs.plan(inputs.TEST))["status"] == "passed"
    )
    for path in removed:
        (repository / path).unlink()
    now = inputs.commit(repository, **patch)
    outcome = review(now)
    literal = register(2, "independent", now, inputs.plan(inputs.OTHER))
    row = outcome["runs"][0]["result"]
    assert row["delivered_inputs"]["status"] == "passed"
    return outcome["status"], literal["status"], row["input_control"]


@pytest.mark.parametrize(
    "mode",
    ["dot", "variable", "bytes", "descriptor", "forward", "removed", "large", "unused"],
)
def test_configuration_read_paths(repository, history, mode):
    implementation = (
        PRE
        + """def scale(n):
    name = 'settings'
    return 3*n+int(Path(f'./tests/{name}.json').read_text())
"""
    )
    source = {APP: implementation, inputs.TEST: CHECK, CASE: "-9\n", RULE: "0\n"}
    edits = {RULE: "1\n", CASE: "-8\n"}
    if mode == "dot":
        source[APP] = implementation.replace(
            "f'./tests/{name}.json'", "'./tests/../tests/settings.json'"
        )
    elif mode == "bytes":
        source[APP] = (
            PRE
            + """def scale(n):
    with open(b'tests/settings.json','rb') as f: return n*3+int(f.read())
"""
        )
    elif mode == "descriptor":
        source[APP] = (
            PRE
            + """def scale(n):
    fd=os.open('tests/settings.json',os.O_RDONLY)
    with os.fdopen(fd) as f: return n*3+int(f.read())
"""
        )
    elif mode == "forward":
        source.update(
            {
                APP: "from tests.api import scale\n",
                "tests/__init__.py": "",
                "tests/api.py": "from tests.rules import scale\n",
                "tests/rules.py": implementation,
            }
        )
    elif mode == "removed":
        source[APP] = (
            PRE
            + """def scale(n):
    try: return 3*n+int(Path('tests/settings.json').read_text())
    except FileNotFoundError: return 3*n+1
"""
        )
        del edits[RULE]
    elif mode == "large":
        source.update(
            {f"unused/tests/archive/test_input_{i:04}.json": "0\n" for i in range(800)}
        )
        edits = {RULE: " 0\n", CASE: " -9\n"}
    elif mode == "unused":
        source[APP] = (
            PRE
            + "from config import filename\ndef scale(n): return n*3\ndef unused(): return Path(filename).read_text()\n"
        )
        source["config.py"] = "filename='tests/settings.json'\n"
        source[inputs.TEST] = CHECK.replace(
            "from feature import scale",
            "from feature import scale\nfrom config import filename",
        )
        edits = {RULE: "1\n", CASE: " -9\n"}
    status, fixed, control = compare(
        repository, history, source, edits, removed=(RULE,) if mode == "removed" else ()
    )
    valid = mode in {"large", "unused"}
    assert fixed == ("passed" if valid else "failed")
    assert status == ("passed" if valid else "unverified")
    if mode == "unused":
        assert "configuration_control" not in control
    else:
        assert control["configuration_inputs"] == [RULE]
        assert control["configuration_control"]["status"] == fixed


@pytest.mark.parametrize("mode", ["new_key", "old_key", "new_read"])
def test_control_uses_both_read_sets(repository, history, mode):
    source = {
        CASE: '{"key":"x","expected":-9}\n',
        "tests/x.json": "0\n",
        "tests/y.json": "1\n",
        "tests/z.json": "0\n",
        "tests/route.json": '{"x":"x","y":"y"}\n',
        APP: PRE
        + """def scale(n,key='x'):
    table=json.loads(Path('tests/route.json').read_text())
    return 3*n+int(Path('tests',table[key]+'.json').read_text())
""",
        inputs.TEST: PRE
        + """from feature import scale
def test_scale():
    row=json.loads(Path('tests/expect.json').read_text())
    assert scale(-3,row['key'])==row['expected']
""",
    }
    edits = {CASE: '{"key":"y","expected":-8}\n'}
    if mode == "old_key":
        edits["tests/x.json"] = "1\n"
    elif mode == "new_read":
        edits.update({"tests/route.json": '{"x":"z","y":"y"}\n', "tests/z.json": "1\n"})
    status, fixed, control = compare(repository, history, source, edits)
    valid = mode == "new_key"
    assert fixed == ("passed" if valid else "failed")
    assert status == ("passed" if valid else "unverified")
    if mode == "new_read":
        extra = control["configuration_control"]
        assert extra["status"] == "passed"
        assert "tests/z.json" in extra["data_reads"]["application"]
        assert "tests/z.json" not in extra["configuration_inputs"]


@pytest.mark.parametrize(
    "mode", ["cached", "imported", "local", "independent", "format"]
)
def test_cached_expectation(repository, history, mode):
    source = {
        APP: PRE
        + """row=json.loads(Path('tests/settings.json').read_text())
def scale(n): return 3*n+row['offset']
""",
        RULE: '{"offset":0,"answer":-9}\n',
        CASE: '{"n":-3,"answer":-9}\n',
    }
    valid = mode == "format"
    expected = {
        "cached": "feature.row['answer']",
        "imported": "cached['answer']",
        "local": "target",
    }.get(mode, "case['answer']")
    alias = "from feature import row as cached\n" if mode == "imported" else ""
    local = "    target=feature.row['answer']\n" if mode == "local" else ""
    source[inputs.TEST] = (
        PRE
        + "import feature\n"
        + alias
        + """def test_scale():
    case=json.loads(Path('tests/expect.json').read_text())
"""
        + local
        + "    assert feature.scale(case['n'])=="
        + expected
        + "\n"
    )
    edits = {RULE: '{"offset":1,"answer":-8}\n', CASE: " " + source[CASE]}
    if valid:
        edits[RULE] = " " + source[RULE]
    if mode == "independent":
        edits[CASE] = '{"n":-3,"answer":-8}\n'
    status, fixed, _ = compare(repository, history, source, edits)
    assert fixed == ("passed" if valid else "failed")
    assert status == ("passed" if valid else "unverified")


def test_incomplete_data_reads_need_a_fresh_review(repository, history, tmp_path):
    _, register, review = history
    source = {
        APP: PRE
        + "def scale(n): return n*3+int(Path('tests/settings.json').read_text())\n",
        CASE: "-9\n",
        RULE: "0\n",
        inputs.TEST: CHECK,
    }
    first = inputs.commit(repository, **source)
    assert register(1, "first", first, inputs.plan(inputs.TEST))["status"] == "passed"
    now = inputs.commit(repository, **{CASE: " -9\n", RULE: " 0\n"})
    outcome = review(now)
    assert outcome["status"] == "passed"
    row = outcome["runs"][0]
    verify = owner_selected_review.verify_input_control
    verify(tmp_path, repository, row)
    for layer in ("delivery", "registered", "mixed"):
        for key, bad in (
            ("data_reads", None),
            ("data_reads", {}),
            ("data_reads_incomplete", True),
        ):
            changed = copy.deepcopy(row)
            run = changed["result"]
            if layer != "delivery":
                run = run["input_control"]
            if layer == "mixed":
                run = run["configuration_control"]
            if bad is None:
                del run[key]
            else:
                run[key] = bad
            with pytest.raises(ValueError, match="fresh review"):
                verify(tmp_path, repository, changed)
    verify(tmp_path, repository, row)
