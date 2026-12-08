"""Verify the existing native command receipt for an expressly matching success obligation."""

import argparse
import json
import re
from pathlib import Path

from cohort import save
from workbench import require
from workbench_behavior import file_hash


def command_scope(text, command, registered_name=None):
    """Recognize an explicit success clause. Surrounding requirements are always left partial."""
    names = [re.escape(" ".join(command))]
    if registered_name:
        names.append(
            r"(?:the\s+)?registered\s+`" + re.escape(registered_name) + r"`\s+command"
        )
    names.extend(
        re.escape(x) for x in command[1:] if "/" in x and not x.startswith("-")
    )
    names.append(
        r"(?:(?:the|a)\s+)?(?:registered|frozen|visible|public|configured|\.?multi-agent)(?:\s+(?:registered|visible|project|public|test|syntax|smoke))*\s+(?:command|check|test|suite)"
    )
    pattern = (
        r"(?<!\w)`?(?:"
        + "|".join(names)
        + r")`?\s+(?:exits?\s+(?:with\s+(?:(?:a|an)\s+)?(?:status|code)\s+)?(?:0|zero|successfully)|succeeds?|passes?)(?!\w)"
    )
    match = re.search(pattern, text, re.IGNORECASE)
    if not match:
        return None
    # Negative or conditional conditions require human/author interpretation.
    if re.search(
        r"\b(?:if|unless|not|never|without)\b", text[: match.end()], re.IGNORECASE
    ):
        return None
    full = text.strip(" \t\n.`").casefold() == match[0].strip(" \t\n.`").casefold()
    return match[0], full


def command_probe(bench, entry, test, source):
    argv = bench.job["visible_command"]
    cmd = next(
        (c for c in test["required_commands"] if [c["executable"], *c["args"]] == argv),
        None,
    )
    if not cmd or not cmd.get("name"):
        return None
    matches = [
        (row, scope)
        for row in source
        if (scope := command_scope(row["text"], argv, cmd["name"]))
    ]
    folder = bench.root / "registered-public-command"
    if not matches and not folder.exists():
        return None
    folder.mkdir(mode=0o700, exist_ok=True)
    settings = folder / "settings.json"
    cfg = {
        "visible_command": argv,
        "name": cmd["name"],
        "mode": "verified_registered_receipt",
    }
    if settings.exists():
        require(
            json.loads(settings.read_bytes()) == cfg,
            "registered public command configuration changed",
        )
    else:
        save(settings, cfg)
    verified = next(
        (
            c
            for c in (test.get("result") or {}).get("commands", [])
            if c["command"] == cmd and c["qualified"]
        ),
        None,
    )
    if not verified:
        return None
    manifest = Path(verified["manifest_path"])
    require(
        file_hash(manifest) == verified["manifest_sha256"],
        "registered public command receipt changed",
    )
    logged = json.loads(manifest.read_bytes())
    stdout = next(x for x in logged["logs"] if Path(x["path"]).name == "stdout.bin")
    candidate = test["candidate"]["commit"]
    proof = folder / (candidate + ".json")
    save(
        proof,
        {
            "candidate": candidate,
            "command": cmd,
            "workbench_stdout_sha256": stdout["sha256"],
            "test_evidence_hash": test["evidence_hash"],
            "manifest_sha256": file_hash(manifest),
            "manifest": str(manifest),
        },
    )
    if not matches:
        return None
    runner = Path(__file__).resolve()
    launcher = folder / "run.py"
    frozen = {str(runner): file_hash(runner), str(settings): file_hash(settings)}
    content = (
        "import hashlib,sys\nfrom pathlib import Path\n"
        + "frozen="
        + repr(frozen)
        + "\nfor p,h in frozen.items():\n    if hashlib.sha256(Path(p).read_bytes()).hexdigest()!=h: raise ValueError('registered command changed')\n"
        + "sys.path.insert(0,"
        + repr(str(runner.parent))
        + ")\nfrom workbench_registered_probe import main\nraise SystemExit(main())\n"
    )
    if launcher.exists():
        require(
            launcher.read_text() == content, "registered command executable changed"
        )
    else:
        launcher.write_text(content)
    digest = file_hash(launcher)
    key = "registered-command-" + digest[:16]
    rows = [
        {
            **row,
            "coverage": "complete" if full else "partial",
            "obligations": [
                {
                    "id": "registered-command",
                    "text": text,
                    "scenarios": [key],
                    "kind": "registered_command",
                    "command": cmd["name"],
                }
            ],
        }
        for row, (text, full) in matches
    ]
    return {
        "stage_id": entry["stage_id"],
        "argv": [bench.job["python"], str(launcher), "--settings", str(settings)],
        "sha256": digest,
        "files": frozen,
        "acceptance_contract": {
            "scenarios": [{"id": key, "expected": 0, "probe_sha256": digest}],
            "rows": rows,
        },
    }


def main():
    p = argparse.ArgumentParser()
    for n in ("settings", "repo", "output"):
        p.add_argument("--" + n, type=Path, required=True)
    p.add_argument("--candidate", required=True)
    a = p.parse_args()
    cfg = json.loads(a.settings.read_bytes())
    origin = json.loads((a.settings.parent / (a.candidate + ".json")).read_bytes())
    require(
        origin["candidate"] == a.candidate,
        "registered command proof on a different candidate",
    )
    manifest = Path(origin["manifest"])
    require(
        file_hash(manifest) == origin["manifest_sha256"],
        "registered test manifest changed",
    )
    raw = json.loads(manifest.read_bytes())
    require(
        raw["candidate"] == a.candidate
        and raw["qualified"]
        and raw["command"] == origin["command"],
        "invalid original registered execution",
    )
    native = raw["actual_result"]
    value = native["exit_code"]
    require(
        type(value) is int and raw["process_stopped"] and native["request_settled"],
        "registered process lacked a final exit",
    )
    log = next(log for log in raw["logs"] if Path(log["path"]).name == "stdout.bin")
    stdout = file_hash(Path(log["path"]))
    require(
        stdout == log["sha256"] == origin["workbench_stdout_sha256"],
        "original stdout changed",
    )
    digest = file_hash(a.settings.parent / "run.py")
    save(
        a.output,
        {
            "candidate": a.candidate,
            "passed": value == 0,
            "checks": [
                {
                    "kind": "behavior",
                    "name": "registered-command-" + digest[:16],
                    "expected": 0,
                    "actual": value,
                    "passed": value == 0,
                    "observation": {
                        "registered_command": cfg["name"],
                        "mode": "verified_registered_receipt",
                        "manifest_sha256": origin["manifest_sha256"],
                        "test_evidence_hash": origin["test_evidence_hash"],
                        "argv": cfg["visible_command"],
                        "workbench_stdout_sha256": origin["workbench_stdout_sha256"],
                        "stdout_sha256": stdout,
                        "exit_code": value,
                    },
                }
            ],
        },
    )
    return 0 if value == 0 else 1
