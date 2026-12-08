"""A native reviewer transport can request and read a host check without editing the delivery."""

import asyncio
import json
import shutil
import sys
import time
from importlib.util import find_spec
from pathlib import Path

import pytest
import test_owner_reviewer_gate as gate
import test_project_cli as projects
import test_project_owner as owners
import test_runtime as runtime

from multi_agent.cli import project_owner

project = projects.project
synthetic_codex_auth_and_fake_environment = (
    runtime.synthetic_codex_auth_and_fake_environment
)


@pytest.mark.parametrize(
    "registered", [False, True], ids=["project-rules", "benchmark-config"]
)
def test_reviewer_requests_and_reads_frozen_candidate_check(
    project, tmp_path, capsys, monkeypatch, registered
):
    repo, _, data, goals, capture = project
    command = [str(Path(sys.executable).resolve()), "-V"]
    # Grant this fixture's public pytest dependencies without granting the workbench environment.
    libraries = tmp_path / "public-libraries"
    libraries.mkdir()
    for name in ("pytest", "_pytest", "iniconfig", "packaging", "pluggy", "pygments"):
        source = Path(find_spec(name).origin).parent
        shutil.copytree(
            source, libraries / name, ignore=shutil.ignore_patterns("__pycache__")
        )
    shutil.copy(Path(find_spec("py").origin), libraries / "py.py")
    if not registered:
        directory = repo / ".multi-agent"
        directory.mkdir()
        (directory / "rules.yaml").write_text(
            json.dumps(
                {
                    "version": 1,
                    "commands": {
                        "python": {"executable": command[0], "args": command[1:]}
                    },
                    "protected_paths": [".multi-agent/**"],
                    "implementation": [],
                }
            )
        )
    (repo / "allocation.py").write_text(
        'def remaining(n):\n    """Two allocated units with one already used leave one available.\n\n'
        "    >>> remaining(2)\n    1\n"
        '    """\n    return n\n'
    )
    (repo / "test_contract.py").write_text(
        "from allocation import remaining\ndef test_zero(): assert remaining(0) == 0\n"
    )
    projects._git(repo, "add", ".")
    projects._git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=t@localhost",
        "commit",
        "-qm",
        "register project",
    )
    baseline = projects._git(repo, "rev-parse", "HEAD")
    project = repo, baseline, data, goals, capture
    gid = projects._confirm(capsys, project)["goal_id"]
    finding = "A used portion must be excluded when computing the remaining allocation."
    cli = Path(runtime.fake(tmp_path, "codex"))
    marker = '    elif method == "turn/start":\n'
    behavior = {
        "python": "from allocation import remaining\ndef exercise():\n    remaining(2)",
        "observations": [
            {
                "id": "partial",
                "action": "exercise",
                "file": "allocation.py",
                "function": "remaining",
                "path": [],
                "select": "last",
                "expected_json": "1",
            }
        ],
    }
    wire = (
        """
        import hashlib
        text = params["input"][0]["text"]
        task = json.loads(text.rsplit("\\n", 1)[-1])
        assert task["revision_review"]["findings"] == [FINDING]
        assert "incremental diff" in text and "user-visible branches and combinations" in text
        assert "existing assertions have not established" in text and "concrete call path" in text
        assert "only what its assertions check" in text
        patch = Path(task["revision_review"]["diff"]["file"]).read_text()
        assert "return max(0, n)" in patch
        runs = json.loads(Path(task["selected_public_tests"]["file"]).read_bytes())["runs"]
        [evidence] = [run["result"] for run in runs]
        assert evidence["status"] == "passed" and evidence["candidate"] == task["candidate"]
        versions = evidence["test_sources"]
        for file, detail in versions.items():
            path = Path(detail["review_file"])
            assert hashlib.sha256(path.read_bytes()).hexdigest() == detail["file_sha256"]
            assert not (path.stat().st_mode & 0o222)
        assert versions["test_contract.py"]["review_file"] == "source/baseline/test_contract.py"
        early = Path(versions["test_routine.py"]["review_file"])
        assert early.parent.name == "selected-test-sources" and "assert remaining(3) == 3" in early.read_text()
        assert sorted(early.parent.iterdir()) == [early]
        assert "assert remaining(3) == 3" not in Path("source/candidate/test_routine.py").read_text()
        assert {phase["nodeid"] for c in evidence["checks"] for phase in c["observation"]["phase_results"]
                if phase.get("call") == "passed"} == {"test_contract.py::test_zero", "test_routine.py::test_routine", "test_routine.py::test_empty"}
        mailbox = Path("public-test-requests")
        policy = tomllib.loads((Path(os.environ["CODEX_HOME"]) / "config.toml").read_text())
        fs = policy["permissions"][policy["default_permissions"]]["filesystem"]
        assert fs[str(Path.cwd())] == "read"
        assert {p for p, access in fs.items() if access == "write"} == {str(mailbox.resolve())}
        assert fs[DB_PARENT] == "deny" and fs[SOURCE] == "deny"
        request = {"finding": 1, "boundary": "Two units allocated, one already used; expect one remaining.", "selection": DESIGN}
        (mailbox / ".workflow-public-test-selection-partial").write_text(json.dumps(request))
        (mailbox / ".workflow-public-test-request-partial").touch()
        result = mailbox / ".workflow-public-test-result-partial"
        until = time.monotonic() + 10
        while not result.exists() and time.monotonic() < until:
            time.sleep(0.01)
        observed = json.loads(result.read_bytes())
        assert observed["candidate"] == task["candidate"] and observed["exit_code"] == 1
        assert observed["checks"][0]["actual"] == 2 and observed["finding"] == FINDING
        assert "runtime" not in observed
        ref = "reviewer/review-2/partial/partial"
        report = {"outcome":"needs_work","summary":"Read actual remaining: 2","findings":[FINDING],
                  "finding_dispositions":[{"finding":1,"kind":"direct","rationale":"remaining(2) returned 2 instead of the specified 1.","evidence":[ref],"contrasts":[]}],
                  "red_attributions":[{"red":ref,"kind":"product","replacement":"","corroboration":"",
                  "contract":"baseline:allocation.py#L4-L5","rationale":"The frozen allocation contract specifies one remaining unit for this input."}]}
    """.replace("FINDING", repr(finding))
        .replace("DESIGN", repr(behavior))
        .replace("DB_PARENT", repr(str(data)))
        .replace("SOURCE", repr(str(repo)))
    )
    cli.write_text(cli.read_text().replace(marker, marker + wire.rstrip() + "\n"))
    native = project_owner._turn

    def provide(role, args, cwd, folder, prompt, schema, workspace=None):
        if workspace:
            (cwd / "allocation.py").write_text(
                "def remaining(n):\n    return n+1\n"
                if folder.name == "run-1"
                else "def remaining(n):\n    return max(0, n)\n"
            )
            if folder.name == "run-2":
                (cwd / "test_contract.py").write_text("# baseline case moved\n")
                source_test = cwd / "test_routine.py"
                source_test.write_text(
                    "from allocation import remaining\n"
                    "def test_routine(): assert remaining(3) == 3\n"
                    "def test_empty(): assert remaining(0) == 0\n"
                )
                observed = asyncio.run(
                    gate.request(
                        args._public_test_bridge,
                        "routine",
                        {
                            "pytest": [
                                "test_contract.py::test_zero",
                                "test_routine.py",
                            ],
                            "candidate_tests": ["test_routine.py"],
                        },
                        owner=True,
                    )
                )
                assert observed["status"] == "passed", observed
                source_test.write_text("# earlier assertions moved\n")
            return (
                {
                    "status": "delivered",
                    "summary": "Adjusted remaining",
                    "support_requests": [],
                },
                None,
                {},
            )
        if folder.name == "review-1":
            return (
                {"outcome": "needs_work", "summary": finding, "findings": [finding]},
                None,
                {},
            )
        return native(role, args, cwd, folder, prompt, schema, workspace)

    monkeypatch.setattr(project_owner, "_turn", provide)
    opts = [
        "--implementation",
        "codex",
        "model-1",
        "high",
        "--codex-bin",
        str(cli),
        "--runtime-read-path",
        str(libraries),
    ]
    if registered:
        policy = tmp_path / "registered.json"
        policy.write_text(
            json.dumps(
                {
                    "repo": str(repo),
                    "baseline": baseline,
                    "visible_command": command,
                    "runtime_read_paths": [str(libraries)],
                    "protected_paths": [],
                    "forbidden_runtime_paths": [],
                    "deadline_epoch": time.time() + 60,
                }
            )
        )
        opts += ["--public-test-config", str(policy)]
    review = [
        "--seat",
        "codex",
        "model-2",
        "high",
        "--codex-bin",
        str(cli),
        "--timeout",
        "20",
    ]
    owners.sh(project, capsys, gid, "run", *opts)
    assert owners.sh(project, capsys, gid, "review", *review)["status"] == "needs_work"
    revised = owners.sh(project, capsys, gid, "run", *opts)
    # A dirty operator checkout is never a source of behavior measurements.
    (repo / "allocation.py").write_text("def remaining(n):\n    return 1\n")
    verdict = owners.sh(project, capsys, gid, "review", *review)
    assert verdict["review"]["summary"] == "Read actual remaining: 2", verdict
    receipt = Path(verdict["review"]["receipt"]).parent / "public-tests/001.json"
    measured = json.loads(receipt.read_bytes())
    assert (
        measured["selection"] == behavior
        and measured["finding_review_id"] == "review-1"
    )
    assert (
        measured["candidate"] == revised["candidate"] and measured["runtime"]["python"]
    )
    assert measured["checks"][0]["actual"] == 2


def test_matched_public_inputs_require_observed_condition(tmp_path):
    from multi_agent.cli.owner_review_evidence import (
        contrast_evidence_error,
        review_evidence_index,
    )
    from multi_agent.cli.owner_selected_tests import (
        run_selected_tests,
        selected_runtime,
    )
    from multi_agent.core.integration import IntegrationCandidate

    repo = tmp_path / "source"
    repo.mkdir()
    (repo / "quota.py").write_text(
        "def limit(x, *, mode):\n    if mode == 'closed': raise KeyError('closed')\n"
        "    return x * (2 if mode == 'wide' else 1)\n"
        "class Quota:\n"
        "    def value(self):\n"
        "        if self.mode == 'wide':\n            return 2\n"
        "        return 2\n"
    )
    (repo / "test_public.py").write_text(
        "import pytest\nfrom quota import limit\n"
        "@pytest.mark.parametrize('mode', ['regular','wide'])\n"
        "def test_limit(mode): assert limit(2, mode=mode) == 2\n"
        "@pytest.mark.parametrize('mode', ['regular','wide'])\n"
        "def test_other_assert(mode):\n"
        "    assert limit(0, mode=mode) == 0\n"
        "    if mode == 'regular': assert limit(1, mode=mode) == 1\n"
        "    else: assert limit(2, mode=mode) == 2\n"
        "@pytest.mark.parametrize('mode', ['regular','wide'])\n"
        "def test_swallowed(mode): assert limit(2, mode='regular') == 2\n"
        "@pytest.fixture\ndef cleanup():\n    yield\n    raise AssertionError('cleanup failed')\n"
        "def test_setup(cleanup): assert limit(0,mode='regular') == 0\n"
        "def test_fixture_fault():\n    mode = {}['absent']\n    assert limit(1,mode=mode) == 2\n"
    )
    projects._git(repo, "init", "-q")
    projects._git(repo, "add", ".")
    projects._git(
        repo,
        "-c",
        "user.name=Test",
        "-c",
        "user.email=t@example.org",
        "commit",
        "-qm",
        "initial",
    )
    sha = projects._git(repo, "rev-parse", "HEAD")
    tree = projects._git(repo, "rev-parse", "HEAD^{tree}")
    candidate = IntegrationCandidate(sha, sha, tree)
    runtime = selected_runtime([[sys.executable]], [])
    assert runtime

    def run(request_id, plan, **fields):
        return dict(
            run_selected_tests(
                repo=repo,
                baseline=sha,
                candidate=candidate,
                selection=plan,
                runtime=runtime,
                seconds=15,
            ),
            request_id=request_id,
            **fields,
        )

    def design(mode, **changes):
        return {
            "python": "from quota import limit\ndef exercise(mode, n):\n    limit(n, mode=mode)",
            "inputs": {"mode": mode, "n": 2},
            "observations": [
                {
                    "id": "value",
                    "file": "quota.py",
                    "function": "limit",
                    "path": [],
                    "select": "first",
                    "action": "exercise",
                    "expected_json": "2",
                }
            ],
            **changes,
        }

    old = run("base", design("regular"))
    finding = "Honor the quota setting."
    live = {
        "review_id": "review-2",
        "finding_review_id": "review-1",
        "finding": finding,
        "dispatch_condition": "mode",
    }
    variant = run("wide", design("wide"), **live)
    raised = run("closed", design("closed"), **live)
    swallowed = (
        "from quota import limit\ndef exercise(mode,n): limit(n, mode='regular')"
    )
    constant = run("constant", design("regular", python=swallowed), **live)
    ignored = run("unused", design("wide", python=swallowed), **live)
    confounded_fixture = "from quota import limit\ndef exercise(mode,n): limit(n if mode=='regular' else n+1, mode=mode)"
    confounded = [
        run(mode + "_confounded", design(mode, python=confounded_fixture), **live)
        for mode in ("regular", "wide")
    ]
    lost_mode = design("adjusted")
    lost_mode["observations"][0]["expected_json"] = "4"
    ignored_by_product = run("adjusted", lost_mode, **live)
    state = "from quota import Quota\ndef exercise(mode,n):\n    q=Quota(); q.mode=mode; q.value()"
    state_checks = []
    for mode in ("regular", "wide"):
        plan = design(mode, python=state)
        plan["observations"][0]["function"] = "Quota.value"
        state_checks.append(run(mode + "_state", plan, **live))
    assert old["checks"][0]["actual"] == 2 and variant["checks"][0]["actual"] == 4
    param = run(
        "public",
        {
            "pytest": [
                "test_public.py::test_limit",
                "test_public.py::test_other_assert",
                "test_public.py::test_setup",
                "test_public.py::test_fixture_fault",
                "test_public.py::test_swallowed",
            ]
        },
    )
    index = review_evidence_index(
        [
            {
                "owner_attempt": 1,
                "registered_request": {"request_id": r["request_id"]},
                "result": r,
            }
            for r in (old, param)
        ],
        [
            variant,
            ignored,
            raised,
            constant,
            ignored_by_product,
            *state_checks,
            *confounded,
        ],
        candidate=sha,
        tree=tree,
        repo=repo,
    )
    pair = {
        "condition": "mode",
        "control": "owner/1/base/value",
        "contrast": "reviewer/review-2/wide/value",
    }
    assert contrast_evidence_error(pair, index, finding) is None
    assert index[pair["contrast"]]["status"] == "failed"
    swallowed_pair = {
        **pair,
        "control": "reviewer/review-2/constant/value",
        "contrast": "reviewer/review-2/unused/value",
    }
    assert contrast_evidence_error(swallowed_pair, index, finding)
    assert (
        index[swallowed_pair["control"]]["candidate_calls"]
        == index[swallowed_pair["contrast"]]["candidate_calls"]
    )
    ignored_pair = {**pair, "contrast": "reviewer/review-2/adjusted/value"}
    assert contrast_evidence_error(ignored_pair, index, finding) is None
    assert index[ignored_pair["contrast"]]["status"] == "failed"
    assert (
        index[ignored_pair["control"]]["candidate_calls"][0]["lines"]
        == index[ignored_pair["contrast"]]["candidate_calls"][0]["lines"]
    )
    state_pair = {
        **pair,
        "control": "reviewer/review-2/regular_state/value",
        "contrast": "reviewer/review-2/wide_state/value",
    }
    assert contrast_evidence_error(state_pair, index, finding) is None
    assert (
        index[state_pair["control"]]["actual"]
        == index[state_pair["contrast"]]["actual"]
        == 2
    )
    assert (
        index[state_pair["control"]]["candidate_calls"][0]["arguments"]
        == index[state_pair["contrast"]]["candidate_calls"][0]["arguments"]
        == {}
    )
    assert contrast_evidence_error(
        {
            **pair,
            "control": "reviewer/review-2/regular_confounded/value",
            "contrast": "reviewer/review-2/wide_confounded/value",
        },
        index,
        finding,
    )
    actual_raise = {**pair, "contrast": "reviewer/review-2/closed/value"}
    assert contrast_evidence_error(actual_raise, index, finding) is None
    assert index[actual_raise["contrast"]]["status"] == "failed"
    assert index[actual_raise["contrast"]]["actual"] == {"raises": "KeyError"}
    for changed in (
        {"condition": "n"},
        {"contrast": pair["control"]},
        {"contrast": "reviewer/review-2/unused/value"},
        {"contrast": "wrong-receipt"},
    ):
        assert contrast_evidence_error({**pair, **changed}, index, finding)
    assert contrast_evidence_error(pair, index, "Another finding")
    assert not review_evidence_index(
        [], [variant], candidate="other", tree=tree, repo=repo
    )
    assert not review_evidence_index(
        [], [variant], candidate=sha, tree="other", repo=repo
    )

    def phase_ref(check, case, assertion=None):
        phase = param["checks"][check]["observation"]["phase_results"][case]
        item = phase if assertion is None else phase["assertions"][assertion]
        return "owner/1/public/" + item["ref_suffix"]

    public = {
        "condition": "mode",
        "control": phase_ref(0, 0, 0),
        "contrast": phase_ref(0, 1, 0),
    }
    assert contrast_evidence_error(public, index, finding)
    assert contrast_evidence_error(
        {**public, "control": phase_ref(4, 0, 0), "contrast": phase_ref(4, 1, 0)},
        index,
        finding,
    )
    assert index[public["contrast"]]["status"] == "failed"

    from copy import deepcopy

    missing = deepcopy(index)
    missing[public["control"]]["assertions"].clear()
    assert contrast_evidence_error(public, missing, finding)
    two = deepcopy(index)
    two[pair["contrast"]]["inputs"]["n"] = 3
    assert contrast_evidence_error(pair, two, finding)

    assert contrast_evidence_error(
        {**public, "control": public["contrast"], "contrast": public["control"]},
        index,
        finding,
    )
    assert contrast_evidence_error(
        {**public, "control": phase_ref(1, 0, 0), "contrast": phase_ref(1, 1, -1)},
        index,
        finding,
    )
    assert index[phase_ref(2, 0)]["status"] == "unverified"
    assert (
        param["checks"][3]["passed"] is False
        and index[phase_ref(3, 0)]["status"] == "unverified"
    )

    # Reordering the actually collected calls leaves their assertion identities intact.
    reordered = deepcopy(param)
    reordered["checks"][0]["observation"]["phase_results"].reverse()
    result = review_evidence_index(
        [
            {
                "owner_attempt": 1,
                "registered_request": {"request_id": "public"},
                "result": reordered,
            }
        ],
        [],
        candidate=sha,
        tree=tree,
        repo=repo,
    )
    assert result[public["contrast"]] == index[public["contrast"]]
    assert result[public["control"]] == index[public["control"]]
