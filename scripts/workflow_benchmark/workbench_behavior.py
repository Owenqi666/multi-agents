"""Run preregistered, host-owned public checks against an exact cumulative commit."""

import hashlib
import json
import os
import subprocess
import time
from pathlib import Path

from cohort import git, save
from workbench import require, terminate_owned


def frozen_probe(job, stage_id):
    raw = job.get("behavior_probe", {})
    if raw.get("stage_id") == stage_id:
        return raw
    return raw.get(stage_id)


def _leaf_probes(probe):
    if "probes" in probe:
        for child in probe["probes"]:
            yield from _leaf_probes(child)
    else:
        yield probe


def _leaf_packets(packet):
    if "component_evidence" in packet:
        for child in packet["component_evidence"]:
            yield from _leaf_packets(child)
    else:
        yield packet


def bind_accepted_probe(entry, spec, observation, *, reviewed=None):
    """Remember only an executable check attested on the independently accepted candidate."""
    if spec is None:
        return
    accepted = entry["acceptance"]
    candidate = accepted["candidate"]["commit"]
    data = Path(observation["path"]).read_bytes()
    packet = json.loads(data)
    require(
        observation["candidate"] == packet["candidate"] == candidate
        and packet["passed"]
        and observation["sha256"] == hashlib.sha256(data).hexdigest(),
        "behavior gate differs from the accepted candidate or bytes",
    )
    if reviewed is not None:
        require(
            reviewed["round_id"] == accepted["review_round_id"]
            and reviewed.get("behavior_evidence") == packet,
            "accepted review did not bind the executable behavior evidence",
        )
    leaves, signed = list(_leaf_probes(spec)), list(_leaf_packets(packet))
    require(len(leaves) == len(signed), "behavior gate omits or adds a reviewed test")
    for leaf, sealed in zip(leaves, signed, strict=True):
        program = leaf.get("review_program")
        source_sha = leaf.get("files", {}).get(program) if program else None
        manifest_sha = hashlib.sha256(
            json.dumps(leaf, sort_keys=True).encode()
        ).hexdigest()
        require(
            sealed["probe_sha256"] == leaf["sha256"]
            and sealed.get("public_probe_source_sha256") == source_sha
            and sealed.get("probe_manifest_sha256", manifest_sha) == manifest_sha,
            "executable gate differs from the accepted behavior evidence",
        )
    entry["accepted_behavior"] = {
        "review_round_id": accepted["review_round_id"],
        "observation": observation,
        "probe": json.loads(json.dumps(spec)),
    }


def combined_gate(stage_id, leaves, extra):
    specs = list(leaves)
    for leaf in _leaf_probes(extra) if extra else ():
        if leaf not in specs:
            specs.append(leaf)
    if len(specs) > 1:
        return {"stage_id": stage_id, "probes": specs}
    return specs[0] if specs else None


def cumulative_probe(bench, entry, current):
    """Apply previously signed local gates once, then the current card's effective tests."""
    leaves = []
    earlier = (
        item
        for stage in bench.stages
        for item in [
            *(c["stage_entry"] for c in stage.get("upstream_corrections", [])),
            stage,
        ]
    )
    for stage in earlier:
        if stage is entry:
            break
        accepted = stage.get("acceptance")
        if not accepted:
            continue
        signed = stage.get("accepted_behavior")
        prior = (
            signed["probe"]
            if signed
            else stage.get("required_behavior_probe")
            or frozen_probe(bench.job, stage["stage_id"])
        )
        if prior is None:
            continue
        if signed:
            require(
                signed["review_round_id"] == accepted["review_round_id"],
                "behavior gate belongs to a different accepted review",
            )
            observed = signed["observation"]
        else:
            bench.read_code_acceptance(stage, stage["baseline"])
            observed = stage.get("reviewed_behavior")
            require(
                observed is not None,
                "previous gate lacks its accepted candidate observation",
            )
        if not signed:
            prior = combined_gate(stage["stage_id"], leaves, prior)
        bind_accepted_probe(stage, prior, observed)
        for leaf in _leaf_probes(prior):
            if leaf not in leaves:
                leaves.append(leaf)
    return combined_gate(entry["stage_id"], leaves, current)


def file_hash(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _unreached(probe, folder, data, *, replay_only=False):
    """Only the frozen host observer can report a complete run with no reached site."""
    from workbench_acceptance_author import RETIRED_OBSERVERS, observer_launcher

    from multi_agent.cli.behavior_evidence import unverified_check

    args = probe["argv"]
    require(
        len(args) == 8
        and args[2::2] == ["--program", "--declarations", "--runtime"]
        and args[3] == probe.get("review_program"),
        "unknown unverified observation runner",
    )
    program, declarations, runtime = map(Path, args[3::2])
    frozen = probe["files"]
    observer = next(
        (Path(p) for p in frozen if Path(p).name == "acceptance_observer.py"), None
    )
    trusted = {file_hash(Path(__file__).with_name("acceptance_observer.py"))}
    if replay_only:
        # The pre-F09 observer produced already-sealed all-unreached receipts.
        trusted.update(RETIRED_OBSERVERS)
    require(
        observer is not None and frozen[str(observer)] in trusted,
        "unverified results require the registered public observer",
    )
    sealed = {
        str(p): frozen[str(p)] for p in (program, declarations, runtime, observer)
    }
    require(
        Path(args[1]).read_text() == observer_launcher(sealed, observer),
        "registered public observer launcher changed",
    )
    declared = [r["id"] for r in json.loads(declarations.read_bytes())]
    checks = data.get("checks")
    require(
        data.get("passed", False) is None
        and isinstance(checks, list)
        and bool(checks)
        and all(unverified_check(r) for r in checks)
        and len(set(declared)) == len(declared)
        and sorted(declared) == sorted(r["name"] for r in checks),
        "unverified observations must account for every frozen declaration",
    )
    path = folder / "execution.json"
    require(
        not path.is_symlink(), "public observer execution receipt is not a regular file"
    )
    execution = json.loads(path.read_bytes())
    require(
        execution.get("exit_code") == 0
        and execution.get("truncated") is False
        and isinstance(execution.get("argv"), list)
        and len(execution["argv"]) == 5
        and execution["argv"][:3]
        == [json.loads(runtime.read_bytes())["python"], "-ISB", "-c"]
        and execution["argv"][-1] == str((folder / "source").resolve()),
        "public observer did not complete its isolated execution",
    )
    outputs = [
        line.removeprefix("PUBLIC_OBSERVATIONS=")
        for line in execution["output"].splitlines()
        if line.startswith("PUBLIC_OBSERVATIONS=")
    ]
    require(
        len(outputs) == 1 and json.loads(outputs[0]) == checks,
        "isolated execution does not match the unverified observations",
    )
    return {
        "observer_execution_sha256": file_hash(path),
        "declarations_sha256": sealed[str(declarations)],
    }


def run_behavior(
    bench, stage_id, candidate, probe, *, receipt_dir=None, replay_only=False
):
    from multi_agent.cli.behavior_evidence import decode_behavior_evidence

    if "probes" in probe:
        children = [
            run_behavior(
                bench,
                stage_id,
                candidate,
                child,
                receipt_dir=(receipt_dir / str(i) if receipt_dir is not None else None),
                replay_only=replay_only,
            )
            for i, child in enumerate(probe["probes"])
        ]
        return merge_observations(candidate, children)
    args = probe["argv"]
    require(
        len(args) >= 2 and all(isinstance(v, str) for v in args),
        "invalid public probe argv",
    )
    from workbench_acceptance_author import RETIRED_OBSERVERS, observer_launcher

    frozen = {**probe.get("files", {}), args[1]: probe["sha256"]}
    cached = receipt_dir is not None and (receipt_dir / "process.json").is_file()
    current_observer = Path(__file__).with_name("acceptance_observer.py").resolve()
    for value, expected in frozen.items():
        file = Path(value)
        actual = file_hash(file)
        if file.name == current_observer.name and expected in RETIRED_OBSERVERS:
            require(
                cached, "archived observer requires its original public process receipt"
            )
            require(
                args[2::2] == ["--program", "--declarations", "--runtime"]
                and file == file.resolve()
                and Path(args[1]).read_text()
                == observer_launcher(probe["files"], file),
                "archived public observer launcher changed",
            )
            if (
                file == current_observer
                and not file.is_relative_to(bench.repo)
                and actual == file_hash(current_observer)
            ):
                # The old launcher referenced the checkout, which has since been upgraded.
                # Its pinned old digest remains part of the signed argv and cached measurement.
                continue
        require(
            file.is_absolute()
            and not file.resolve().is_relative_to(bench.repo)
            and actual == expected,
            "public probe source differs from registration",
        )
    require(
        Path(args[0]).is_absolute() and Path(args[0]).is_file(),
        "invalid public probe interpreter",
    )
    require(
        git(bench.repo, "rev-parse", candidate + "^{commit}").decode().strip()
        == candidate,
        "behavior target must identify an exact available Git commit",
    )
    folder = receipt_dir or (
        bench.root / "behavior" / (str(len(bench.calls) + 1) + "-" + candidate)
    )
    if replay_only:
        require(
            receipt_dir is not None and (folder / "process.json").is_file(),
            "original public probe receipt is missing",
        )
    folder.mkdir(mode=0o700, parents=True, exist_ok=receipt_dir is not None)
    raw = folder / "probe.json"
    command = [
        *args,
        "--repo",
        str(bench.repo),
        "--candidate",
        candidate,
        "--output",
        str(raw),
    ]
    row = {
        "label": "behavior",
        "argv": command,
        "start_epoch": time.time(),
        "stdout": str(folder / "stdout"),
        "stderr": str(folder / "stderr"),
    }
    receipt = folder / "process.json"
    if receipt_dir is not None and receipt.exists():
        saved = json.loads(receipt.read_bytes())
        require(
            saved["argv"] == command
            and type(saved.get("exit_code")) is int
            and saved["exit_code"] in (0, 1, 2)
            and raw.is_file()
            and saved.get("raw_sha256") == file_hash(raw),
            "previous public probe has no verifiable terminal receipt",
        )
        code = saved["exit_code"]
    else:
        require(not replay_only, "original public probe process receipt disappeared")
        bench.remaining()
        if receipt_dir is not None:
            save(receipt, row)
        bench.calls.append(row)
        with (
            (folder / "stdout").open("wb") as stdout,
            (folder / "stderr").open("wb") as stderr,
        ):
            proc = subprocess.Popen(
                command,
                cwd=folder,
                env=bench.env,
                stdin=subprocess.DEVNULL,
                stdout=stdout,
                stderr=stderr,
                start_new_session=True,
            )
            try:
                code = proc.wait(timeout=bench.remaining())
            except BaseException:
                terminate_owned(proc)
                raise
            finally:
                row.update(end_epoch=time.time(), exit_code=proc.returncode)
        if receipt_dir is not None:
            save(
                receipt,
                {**row, "raw_sha256": file_hash(raw) if raw.is_file() else None},
            )
    require(
        code in (0, 1, 2) and raw.is_file() and not raw.is_symlink(),
        "public behavior probe failed to return evidence",
    )
    require(
        raw.stat().st_size <= 256 * 1024,
        "public behavior receipt exceeds review input limit",
    )
    data = json.loads(raw.read_bytes())
    passed = None if code == 2 else code == 0
    require(
        isinstance(data, dict)
        and data.get("candidate") == candidate
        and "passed" in data
        and data["passed"] is passed,
        "public behavior result differs from exit or commit",
    )
    # Do not feed arbitrary host paths, commands or entire raw logs to a reviewer.
    packet = decode_behavior_evidence(
        {
            "candidate": candidate,
            **(
                _unreached(probe, folder, data, replay_only=cached) if code == 2 else {}
            ),
            "passed": passed,
            "checks": data["checks"],
            "exit_code": code,
            "probe_sha256": probe["sha256"],
            "probe_manifest_sha256": hashlib.sha256(
                json.dumps(probe, sort_keys=True).encode()
            ).hexdigest(),
            "result_sha256": file_hash(raw),
            **(
                {
                    "repair_obligations": {
                        "findings": probe["finding_observations"],
                        "controls": probe["control_observations"],
                    },
                    **(
                        {"finding_source_sha256": probe["finding_source_sha256"]}
                        if "finding_source_sha256" in probe
                        else {}
                    ),
                }
                if "finding_observations" in probe
                else {}
            ),
        },
        candidate,
    )
    if "review_program" in probe:
        text = Path(probe["review_program"])
        require(
            str(text) in frozen and file_hash(text) == frozen[str(text)],
            "authored public probe changed",
        )
        packet = decode_behavior_evidence(
            {
                **packet,
                "public_probe_source": text.read_text(),
                "public_probe_source_sha256": frozen[str(text)],
            },
            candidate,
        )
    target = folder / "review-evidence.json"
    if cached and target.exists():
        require(
            json.loads(target.read_bytes()) == packet,
            "previous public review evidence differs from its execution",
        )
    else:
        save(target, packet)
        os.chmod(target, 0o600)
    return {
        "candidate": candidate,
        "passed": packet["passed"],
        "path": str(target),
        "sha256": file_hash(target),
        "raw": str(raw),
        "probe_sha256": probe["sha256"],
    }


def merge_observations(candidate, children):
    from multi_agent.cli.behavior_evidence import (
        combined_verdict,
        decode_behavior_evidence,
        repair_component_summaries,
        verdict_exit_code,
    )

    packets = [json.loads(Path(child["path"]).read_bytes()) for child in children]
    require(
        bool(children)
        and all(
            child["candidate"] == candidate
            and file_hash(Path(child["path"])) == child["sha256"]
            for child in children
        ),
        "behavior checks refer to different candidates or changed receipts",
    )
    passed = combined_verdict(packets)
    signature = hashlib.sha256(
        json.dumps([child["probe_sha256"] for child in children]).encode()
    ).hexdigest()
    packet = decode_behavior_evidence(
        {
            "candidate": candidate,
            "passed": passed,
            "exit_code": verdict_exit_code(passed),
            "probe_sha256": signature,
            "checks": [check for p in packets for check in p["checks"]],
            "component_evidence": repair_component_summaries(packets)
            or [{k: v for k, v in p.items() if k != "checks"} for p in packets],
        },
        candidate,
    )
    target = Path(children[-1]["path"]).with_name("combined-" + signature + ".json")
    if target.exists():
        require(
            json.loads(target.read_bytes()) == packet, "combined public receipt changed"
        )
    else:
        save(target, packet)
        os.chmod(target, 0o600)
    return {
        "candidate": candidate,
        "passed": passed,
        "path": str(target),
        "sha256": file_hash(target),
        "probe_sha256": signature,
        "components": children,
    }
