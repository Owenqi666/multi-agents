from multi_agent.cli.scratch_obligations import review_obligations


def check(
    tmp_path,
    *,
    cite=4,
    heading="configuration",
    report="",
    claim="absent",
    plan_path="commands/config.py",
    api_def="",
    test_source=None,
    finding="confirmed",
    allowed=None,
):
    source = tmp_path / "pkg/commands"
    source.mkdir(parents=True, exist_ok=True)
    (source / "config.py").write_text(
        "class Other:\n    def parse(self): pass\n" + api_def
    )
    tests = tmp_path / "tests"
    tests.mkdir(exist_ok=True)
    (tests / "test_config.py").write_text(
        test_source
        or "from pkg.commands.config import parse as read\n\n"
        "def test_it():\n    read()\n"
        "def test_shadow(read):\n    read()\n"
    )
    rules = {
        "owner_obligations": [
            {
                "row": "R-1",
                "owner": "configuration",
                "source": "pkg/commands/config.py",
                "plan_path": plan_path,
            }
        ],
        "api_obligations": [
            {
                "row": "R-1",
                "source": "pkg/commands/config.py",
                "name": "parse",
                "test": "tests/test_config.py",
            }
        ],
    }
    if allowed is not None:
        rules["api_obligations"][0]["allowed_finding_dispositions"] = allowed
    return review_obligations(
        rules,
        source=tmp_path,
        plan=[
            {
                "stage_id": "configuration",
                "deliverables": ["Restore `commands/config.py`"],
            },
            {"stage_id": "commands", "deliverables": ["Driver"]},
        ],
        ledger_prose=f"### 2.3 {heading}\n| R-1 | `pkg/commands/config.py` | `parse` (absent, called at `tests/test_config.py:{cite}`) |",
        report=report,
        register={"R-1": {"owner": {"configuration"}, "disposition": {finding}}},
        claims=[
            {
                "row": "R-1",
                "path": "pkg/commands/config.py",
                "name": "parse",
                "claim": claim,
            }
        ],
        finding_paths={"R-1": {"pkg/commands/config.py"}},
    )


def test_cross_directory_owner_and_absent_api(tmp_path):
    owner, api = check(tmp_path)
    assert owner["passed"] and api["passed"]
    assert api["test_import_lines"] == [1]
    assert api["test_call_lines"] == [4]


def test_absent_api_can_have_unknown_historical_location(tmp_path):
    assert not check(tmp_path, finding="investigate")[1]["passed"]
    allowed = ["confirmed", "investigate"]
    assert check(tmp_path, finding="investigate", allowed=allowed)[1]["passed"]
    assert not check(tmp_path, finding="investigate", allowed=allowed, cite=6)[1][
        "passed"
    ]


def test_registered_owner_cannot_overrule_human_heading_plan_or_report(tmp_path):
    assert not check(tmp_path, heading="commands")[0]["passed"]
    assert not check(tmp_path, report="R-1 goes to commands.")[0]["passed"]
    assert not check(tmp_path, plan_path="other/config.py")[0]["passed"]


def test_shadow_and_unrelated_symbols_cannot_substantiate_a_missing_api(tmp_path):
    assert not check(tmp_path, cite=6)[1]["passed"]
    assert not check(tmp_path, claim="investigate")[1]["passed"]
    assert not check(tmp_path, api_def="parse = object()\n")[1]["passed"]
    assert not check(
        tmp_path, test_source="from other import parse\n\ndef test_it():\n    parse()\n"
    )[1]["passed"]
