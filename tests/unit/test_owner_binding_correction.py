"""A neutral end-to-end owner review corrects a binding on its live native thread."""

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest
import test_owner_reviewer_gate as gate
import test_project_cli as project_cli
import test_project_owner as owners
import test_runtime as runtime

from multi_agent.cli import project_owner

project = project_cli.project
synthetic_codex_auth_and_fake_environment = (
    gate.synthetic_codex_auth_and_fake_environment
)


@pytest.mark.parametrize(
    "mode",
    [
        "prose",
        "same-id",
        "invalid",
        "interrupted",
        "mixed",
        "cleanup",
        "isolation",
        "second-failed",
    ],
)
def test_correct_reference_on_same_thread(project, tmp_path, capsys, monkeypatch, mode):
    repo, baseline, data, _, _ = project
    project[3][0].write_text(">>> default_quantity(3)\n3\n")
    gid = project_cli._confirm(capsys, project)["goal_id"]
    policy = tmp_path / "policy.json"
    policy.write_text(
        json.dumps(
            {
                "repo": str(repo),
                "baseline": baseline,
                "visible_command": [sys.executable, "-V"],
                "runtime_read_paths": [],
                "forbidden_runtime_paths": [],
                "protected_paths": [],
                "deadline_epoch": time.time() + 60,
            }
        )
    )
    cap = tmp_path / "capture.jsonl"
    monkeypatch.setenv("FAKE_RUNTIME_CAPTURE", str(cap))
    cli = Path(runtime.fake(tmp_path, "codex"))
    marker = '    elif method == "turn/start":\n'
    finding = "Apply the selected public scale to the quantity."
    expected = {
        "condition": "scale",
        "control": "owner/2/base/value",
        "contrast": "owner/2/more/value",
    }
    original = {
        **expected,
        "contrast": "a different scale returns six"
        if mode != "same-id"
        else expected["control"],
    }
    first = {
        "outcome": "approved",
        "summary": "Both quantities were observed.",
        "findings": [],
        "finding_dispositions": [
            {
                "finding": 1,
                "kind": "dispatch",
                "rationale": "The scale changes the result of this public operation.",
                "evidence": ["candidate:units.py#L1"],
                "contrasts": [original],
            }
        ],
        "red_attributions": [],
    }
    correction = {
        "summary": "Referenced the actual two observations.",
        "bindings": [
            {
                "finding": 1,
                "pair": 1,
                "field": "contrast",
                "ref": expected["contrast"] if mode != "invalid" else "other/incorrect",
            }
        ],
        "red_attributions": [],
    }
    extra = ""
    other = "A quantity with no scale must keep its magnitude."
    if mode in ("mixed", "cleanup", "isolation", "second-failed"):
        reference = "reviewer/review-2/default/default"
        first["finding_dispositions"].append({**gate.direct(reference), "finding": 2})
        first["red_attributions"] = [gate.product_red(reference)]
        select = {
            "finding": 2,
            "boundary": "The default scale should return three.",
            "selection": {
                "python": "from units import default_quantity\ndef exercise(): default_quantity(3)",
                "observations": [
                    {
                        "id": "default",
                        "action": "exercise",
                        "file": "units.py",
                        "function": "default_quantity",
                        "select": "first",
                        "path": [],
                        "expected_json": "3",
                    }
                ],
            },
        }
        extra = f"""
            box = Path('public-test-requests')
            (box/'.workflow-public-test-selection-default').write_text(json.dumps({select!r}))
            (box/'.workflow-public-test-request-default').touch()
            until = time.monotonic() + 10
            while not (box/'.workflow-public-test-result-default').exists() and time.monotonic() < until: time.sleep(.02)
            assert json.loads((box/'.workflow-public-test-result-default').read_bytes())['checks'][0]['actual']==2
"""
    inject = f"""
        if 'bindings' in params.get('outputSchema',{{}}).get('properties',{{}}):
            assert 'No additional measurements' in params['input'][0]['text']
            turn_id = {("amendment-2" if mode == "second-failed" else "correction-2")!r}
            mode = {("review-continuation-failed" if mode == "second-failed" else "success")!r}
            report = {correction!r}
        else:
            report = {first!r}
{extra}
"""
    cli.write_text(cli.read_text().replace(marker, marker + inject))
    original_turn = project_owner._turn
    calls = []

    def turn(role, args, cwd, folder, prompt, schema, workspace=None):
        calls.append(folder.name)
        if workspace:
            (cwd / "units.py").write_text(
                "def quantity(n,scale): return n"
                + (" * scale" if folder.name == "run-2" else "")
                + "\n"
            )
            with (cwd / "units.py").open("a") as handle:
                handle.write("def default_quantity(n): return n-1\n")
            if folder.name == "run-2":
                for key, scale in (("base", 1), ("more", 2)):
                    selection = {
                        "python": "from units import quantity\ndef exercise(scale,n): quantity(n,scale)",
                        "inputs": {"scale": scale, "n": 3},
                        "observations": [
                            {
                                "id": "value",
                                "file": "units.py",
                                "function": "quantity",
                                "action": "exercise",
                                "path": [],
                                "select": "first",
                                "expected_json": str(3 * scale),
                            }
                        ],
                    }
                    observed = asyncio.run(
                        gate.request(
                            args._public_test_bridge, key, selection, owner=True
                        )
                    )
                    assert observed["checks"][0]["actual"] == 3 * scale
            return (
                {
                    "status": "delivered",
                    "summary": "Delivered.",
                    "support_requests": [],
                },
                None,
                {},
            )
        if folder.name == "review-1":
            return (
                {
                    "outcome": "needs_work",
                    "findings": [finding, other]
                    if mode in ("mixed", "cleanup", "isolation", "second-failed")
                    else [finding],
                    "summary": finding,
                },
                None,
                {},
            )
        result, error, evidence = original_turn(
            role, args, cwd, folder, prompt, schema, workspace
        )
        # Fault-inject the adapter terminal attestation after the real protocol exchange.
        if mode == "cleanup":
            evidence["resources_released"] = False
        if mode == "isolation":
            result, error = (
                None,
                {
                    "raw_type": "adapter.isolation_failed",
                    "detail": "Synthetic isolation failure.",
                },
            )
        return result, error, evidence

    monkeypatch.setattr(project_owner, "_turn", turn)
    options = [
        "--implementation",
        "codex",
        "model-1",
        "high",
        "--public-test-config",
        str(policy),
    ]
    reviewing = [
        "--seat",
        "codex",
        "model-2",
        "high",
        "--codex-bin",
        str(cli),
        "--timeout",
        "20",
    ]

    def review():
        return owners.sh(project, capsys, gid, "review", *reviewing)

    owners.sh(project, capsys, gid, "run", *options)
    assert review()["status"] == "needs_work"
    ready = owners.sh(project, capsys, gid, "run", *options)
    folder = data / "project-owners" / gid / "review-2"
    if mode == "interrupted":
        writer = project_owner._write

        class Interrupted(BaseException):
            pass

        def fail_before_publish(path, doc):
            if path == folder / "receipt.json":
                raise Interrupted()
            return writer(path, doc)

        with monkeypatch.context() as m:
            m.setattr(project_owner, "_write", fail_before_publish)
            with pytest.raises(Interrupted):
                review()
    answer = review()
    entry = answer["review"]
    assert entry["candidate"] == ready["candidate"]
    assert entry["outcome"] == (
        "unverified"
        if mode in ("invalid", "interrupted", "cleanup", "isolation")
        else "needs_work"
        if mode in ("mixed", "cleanup", "isolation", "second-failed")
        else "approved"
    )
    slot = entry["binding_correction"]
    assert slot["status"] == (
        "unverified"
        if mode in ("invalid", "interrupted", "cleanup", "isolation", "second-failed")
        else "corrected"
    )
    history = json.loads((folder / "receipt.json").read_bytes())
    assert history["result"] == first
    replay = review()
    assert replay["review"] == entry
    assert calls == ["run-1", "review-1", "run-2", "review-2"]
    wire = [
        json.loads(line)["message"]
        for line in cap.read_text().splitlines()
        if json.loads(line)["kind"] == "request"
    ]
    assert sum(row.get("method") == "thread/start" for row in wire) == 1
    starts = [row["params"] for row in wire if row.get("method") == "turn/start"]
    assert len(starts) == 2 and starts[0]["threadId"] == starts[1]["threadId"]
    assert starts[0]["model"] == starts[1]["model"] == "model-2"
    if mode != "interrupted":
        native = history["runtime"]["codex_continuation"]
        assert (native["first_turn_id"], native["second_turn_id"]) == (
            "turn-1",
            "amendment-2" if mode == "second-failed" else "correction-2",
        )
    assert (
        len(json.loads((folder / "selected-public-tests.json").read_bytes())["runs"])
        == 2
    )
    if mode in ("cleanup", "isolation", "interrupted"):
        assert not answer["independently_reviewed"] and "red_assessment" not in entry
        assert not project_owner.reviewer_counterexamples(answer["reviews"])
        assert "finding_assessment" in entry["untrusted_review_evidence"]
    elif mode == "second-failed":
        assert entry["red_assessment"]["confirmed_failure"]
        assert entry["outcome"] == "needs_work" and entry["findings"] == [other]
    elif mode == "mixed":
        assert entry["red_assessment"]["confirmed_failure"]
        assert entry["findings"] == [other]
        assert entry["finding_assessment"]["rows"][0]["status"] == "verified"
    else:
        assert not (folder / "public-tests").exists()
