"""Run a complete benchmark arm using the frozen workbench's public CLI."""

import argparse
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from cohort import git, save

from multi_agent.core.model_policy import FLAGSHIP
from multi_agent.core.review_input import behavior_verdict
from multi_agent.core.task_execution import task_execution_json

if __name__ == "__main__":
    sys.modules["workbench"] = sys.modules[__name__]

CLARIFICATION = "请依据原题和可见仓库自行判断"
SCRATCH_STAGE = "[stage-scratch]"
STAGE_INSTRUCTION = (
    "In the formal plan, start a stage's approach with [stage-scratch] only if its entire "
    "deliverable is read-only investigation or validation with external artifacts and no changes "
    "to tracked files. Keep ordinary code stages, including their internal read-only steps, as normal. "
    "Do not add a separate investigation stage unless your plan needs one."
)


class StageFailure(ValueError):
    """An exact cumulative candidate with a terminal public test or substantive independent rejection."""

    def __init__(self, stage_id, candidate, integration_id, test, review=None):
        super().__init__(f"stage {stage_id} failed verification on {candidate}")
        self.stage_id = stage_id
        self.candidate = candidate
        self.integration_id = integration_id
        self.test = test
        self.review = review


class WorkbenchInfrastructureError(ValueError):
    """A host or provider failure prevented a usable workflow result."""


class PublicTestInfrastructureError(WorkbenchInfrastructureError):
    """The test service could not attest a failing command on this candidate."""


def qualified_nonzero(command):
    code = command.get("exit_code")
    return (
        command.get("qualified") is True
        and command.get("request_attempted") is True
        and command.get("request_settled") is True
        and command.get("process_stopped") is True
        and type(code) is int
        and code != 0
        and code == command.get("reported_exit_code")
        and bool(command.get("manifest_path") and command.get("manifest_sha256"))
    )


def unqualified_test_failure(test):
    return bool(
        test
        and test["status"] == "failed"
        and not any(
            qualified_nonzero(c) for c in (test.get("result") or {}).get("commands", [])
        )
    )


def check_test_infrastructure(entry, integration_id, test):
    if not unqualified_test_failure(test):
        return
    result = test.get("result") or {}
    reason = result.get("reason") or "No qualified terminal command failure"
    entry["test_infrastructure"] = {
        "integration_id": integration_id,
        "candidate": test["candidate"]["commit"],
        "attempt": test["attempt"],
        "directory": test["directory"],
        "evidence_hash": test.get("evidence_hash"),
        "reason": reason,
        "commands": [
            {
                key: command.get(key)
                for key in (
                    "command",
                    "qualified",
                    "exit_code",
                    "manifest_path",
                    "manifest_sha256",
                )
            }
            for command in result.get("commands", [])
        ],
    }
    raise PublicTestInfrastructureError(
        f"Public integration test infrastructure failure in stage {entry['stage_id']}, "
        f"attempt {test['attempt']} on {test['candidate']['commit']}: {reason}; see {test['directory']}"
    )


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def ordered(items, key):
    """Stable topological order. A missing dependency or duplicate invalidates the plan."""
    pending = {item[key]: item for item in items}
    require(len(pending) == len(items) > 0, f"empty or duplicate {key}")
    done = []
    while pending:
        for name, item in pending.items():
            if set(item["depends_on"]).issubset(done):
                break
        else:
            raise ValueError(f"unresolved {key} dependencies: {list(pending)}")
        done.append(name)
        del pending[name]
    return done


def check_repair_scope(card, paths):
    from multi_agent.core.path_patterns import patterns_cover

    require(
        paths
        and all("*" not in path and "?" not in path for path in paths)
        and card["write_scope"]
        and all(patterns_cover(scope, tuple(paths)) for scope in card["write_scope"]),
        "correction write scope exceeds the frozen evidence",
    )


def checked_test(test, candidate, visible_command):
    commands = [
        [item["executable"], *item["args"]] for item in test["required_commands"]
    ]
    require(
        test["candidate"]["commit"] == candidate
        and test["status"] == "succeeded"
        and visible_command in commands
        and test["evidence_hash"]
        and not test["unconfirmed_commands"]
        and not test["unexecuted_commands"],
        "registered test did not verify the expected visible command on this candidate",
    )


def frozen_stage_workflow(fixed, plan_id, stage_id):
    """Project only this stage's public workflow from the host's verified split input."""
    planning_input = fixed["planning"]["details"].get("input")
    if (
        not planning_input
    ):  # Older stage views may not expose the frozen planning input.
        return None
    context = json.loads(planning_input["requirements"].partition("\n")[2])
    selected = context["selected_stage"]
    require(
        fixed["split_verified"]
        and context["plan_id"] == fixed["plan_id"] == plan_id
        and selected["stage_id"] == fixed["stage_id"] == stage_id
        and context["execution_baseline"] == fixed["execution_baseline"],
        "public workflow does not belong to the frozen stage split",
    )
    workflow = selected["workflow"]
    require(
        isinstance(workflow, list) and all(isinstance(step, str) for step in workflow),
        "invalid frozen stage workflow",
    )
    return {"plan_id": plan_id, "stage_id": stage_id, "workflow": workflow}


def empty_split_with_budget(stage):
    if stage.get("kind") != "project_stage" or stage["split_verified"]:
        return False
    planning = stage["planning"]
    if (
        planning["phase"] != "failed"
        or planning["verification"] != "verified"
        or planning["details"]["validation_error"]
        not in (
            "a delegated stage must have at least one card",
            "a delegated stage must have at least two cards",
        )
    ):
        return False
    draft = planning["attempts"]["draft"][-1]["runtime"]
    return (
        draft["status"] == "succeeded"
        and draft["result"] == {"cards": []}
        and planning["budget"]["draft"]["remaining"] > 0
    )


def matches_continued_card(original, projected, baseline, revision):
    from multi_agent.core.tasks import TaskCard, reviewed_amendment

    expected = {**original, "baseline_commit": baseline}
    return projected == expected or bool(
        revision
        and revision.get("split_phase") == "ready"
        and reviewed_amendment(
            TaskCard.from_dict(expected), TaskCard.from_dict(projected)
        )
    )


def rejected_card_with_budget(leaf):
    revision = leaf.get("leaf_revision") or {}
    if leaf.get("kind") != "project_leaf" or (
        revision and revision.get("kind") != "archived_contract_clarification"
    ):
        return False
    planning = leaf["planning"]
    if planning["phase"] != "revision_required":
        return False
    review = planning["attempts"]["review"][-1]["runtime"]
    return (
        review["status"] == "succeeded"
        and review["result"]["decision"] == "needs_revision"
        and planning["budget"]["draft"]["remaining"] > 0
        and planning["budget"]["review"]["remaining"] > 0
    )


def terminate_owned(process):
    # Some CLI adapters spawn children in their own sessions. Identify descendants
    # before interrupting their owner so a hard timeout does not orphan a worker.
    children = {}
    for line in subprocess.check_output(
        ["ps", "-axo", "pid=,ppid="], text=True
    ).splitlines():
        child, parent = map(int, line.split())
        children.setdefault(parent, []).append(child)
    owned = [process.pid]
    for parent in owned:
        owned.extend(children.get(parent, []))
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGKILL):
        for pid in reversed(owned):
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                pass
        if sig != signal.SIGKILL:
            time.sleep(0.4)
    process.wait()


class Workbench:
    def __init__(self, job, *, reopen=False):
        self.job = job
        self.started = time.time()
        self.deadline = min(float(job["deadline_epoch"]), self.started + 3600)
        self.root = Path(job["state_dir"]).resolve() / "workbench-run"
        if reopen:
            require(self.root.is_dir(), "original workbench run does not exist")
        else:
            self.root.mkdir(parents=True)
        self.data = self.root / "product"
        self.repo = Path(job["repo"]).resolve(strict=True)
        self.db = ["--database", self.data / "reviews.sqlite3"]
        self.registry = [*self.db, "--repository", self.repo]
        self.bins = ["--codex-bin", job["codex_bin"]]
        self.stages = []
        self.calls = []
        self.call_offset = (
            max(
                (
                    int(p.name.split("-", 1)[0])
                    for p in self.root.glob("[0-9]*-*.json")
                    if p.name.split("-", 1)[0].isdigit()
                ),
                default=0,
            )
            if reopen
            else 0
        )
        self.env = os.environ.copy()
        for key in (
            "MULTI_AGENT_PROFILE",
            "PYTHONPATH",
            "PYTHONHOME",
            "OPENAI_API_KEY",
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
        ):
            self.env.pop(key, None)
        tmp = self.root / "tmp"
        tmp.mkdir(mode=0o700, exist_ok=reopen)
        self.env.update(TMPDIR=str(tmp), PYTHONDONTWRITEBYTECODE="1")

    def remaining(self):
        seconds = self.deadline - time.time()
        require(seconds > 0, "one-hour arm deadline expired")
        return seconds

    def limits(self):
        return ["--timeout", str(self.remaining()), "--grace", "2"]

    def cli(self, label, *args, recoverable=None):
        seconds = self.remaining()
        index = getattr(self, "call_offset", 0) + len(self.calls) + 1
        stem = f"{index:03}-{label}"
        entry = self.job.get("isolated_workbench_entry")
        module = [entry] if entry is not None else ["-m", "multi_agent"]
        if label == "current-rework":
            binding = self.job.get("archived_member_reworks", {}).get(args[2])
            if binding:
                module = [
                    str(Path(__file__).with_name("archived_member_rework.py")),
                    self.job["workbench_src"],
                    binding,
                ]
        command = [self.job["python"], "-B", *module, "--data-dir", self.data, *args]
        row = {
            "label": label,
            "argv": list(map(str, command)),
            "start_epoch": time.time(),
            "stdout": str(self.root / (stem + ".json")),
            "stderr": str(self.root / (stem + ".err")),
        }
        self.calls.append(row)
        with open(row["stdout"], "wb") as out, open(row["stderr"], "wb") as err:
            p = subprocess.Popen(
                command,
                cwd=self.job["workbench_src"],
                env=self.env,
                stdout=out,
                stderr=err,
                stdin=subprocess.DEVNULL,
                start_new_session=True,
            )
            try:
                p.wait(timeout=seconds)
            except subprocess.TimeoutExpired as error:
                terminate_owned(p)
                raise TimeoutError(f"arm deadline reached during {label}") from error
            except BaseException:
                terminate_owned(p)
                raise
            finally:
                row.update(end_epoch=time.time(), exit_code=p.returncode)
        if p.returncode:
            # These two CLI operations publish a normal stage/leaf view when
            # blocked (exit 1). Signals and command errors keep their exit status.
            if p.returncode == 1 and recoverable is not None:
                try:
                    blocked = json.loads(Path(row["stdout"]).read_bytes())
                except (UnicodeDecodeError, json.JSONDecodeError):
                    blocked = None
                if isinstance(blocked, dict) and recoverable(blocked):
                    return blocked
            raise ValueError(
                f"{label} returned {p.returncode}; see {stem}.json and {stem}.err"
            )
        return json.loads(Path(row["stdout"]).read_bytes())

    def verify_ancestor(self, parent, candidate):
        git(self.repo, "merge-base", "--is-ancestor", parent, candidate)

    def execute(self):
        original = self.root / "original.txt"
        original.write_bytes(self.job["problem_statement"].encode("utf-8"))
        base = self.job["baseline"]
        require(
            self.job["arm"] == "W"
            and git(self.repo, "rev-parse", "HEAD").decode().strip() == base,
            "arm or checkout baseline differs from job",
        )
        require(
            not git(self.repo, "status", "--porcelain"), "dirty initial arm repository"
        )
        mode = self.job.get("workflow_mode")
        if mode == "whole_task_owner":
            from workbench_owner import run_whole_task

            return run_whole_task(self, original)
        require(mode is None or mode == "staged", "unknown registered workflow mode")
        inputs = ["--repo", self.repo, "--baseline", base, "--original-goal", original]
        advice = self.cli(
            "consult",
            "project",
            "consult",
            *inputs,
            "--advisor",
            *FLAGSHIP,
            *self.bins,
            *self.limits(),
        )
        require(advice["status"] == "succeeded", "Planning advice unavailable")
        draft = advice["draft"]
        confirmed = self.root / "confirmed.txt"
        text = (
            self.job["problem_statement"]
            + "\n\n[Planning advice]\n"
            + json.dumps(draft, ensure_ascii=False, indent=2)
            + "\n\n[Scope rule]\nThe original problem statement controls in case of conflict.\n"
            + STAGE_INSTRUCTION
        )
        if draft["questions"] or draft["remaining_disagreements"]:
            text += "\n\n[Clarification]\n" + CLARIFICATION
        confirmed.write_bytes(text.encode("utf-8"))
        goal = self.cli(
            "confirm",
            "project",
            "confirm",
            *inputs,
            "--consultation",
            advice["consultation_id"],
            "--adoption",
            "edited",
            "--confirmed-goal",
            confirmed,
        )
        plan = self.cli(
            "plan",
            "project",
            "plan",
            goal["goal_id"],
            "--planner",
            *FLAGSHIP,
            *self.bins,
            *self.limits(),
        )
        require(plan["status"] == "succeeded", "Project plan unavailable")
        stages = ordered(plan["document"]["stages"], "stage_id")
        self.plan = {"plan_id": plan["plan_id"], "expected_stages": stages}
        candidate = base
        plan_id = plan["plan_id"]
        for stage in stages:
            definition = next(
                item for item in plan["document"]["stages"] if item["stage_id"] == stage
            )
            entry = {
                "stage_id": stage,
                "scratch": definition["approach"].strip().startswith(SCRATCH_STAGE),
                "depends_on": definition["depends_on"],
                "baseline": candidate,
                "leaves": [],
            }
            self.stages.append(entry)
            try:
                candidate = self.stage(plan_id, entry)
            except StageFailure as failure:
                plan_id, candidate = self.resume_rejected(plan_id, entry, failure)
        self.plan["effective_plan_id"] = plan_id
        return self.final_candidate(plan_id, base)

    def resume_rejected(self, plan_id, entry, failure):
        from workbench_recovery import recover_stage

        if (
            self.job.get("source_database")
            and not entry.get("live_stage")
            and not entry.get("current_repairs")
        ):
            entry.setdefault("source_database", self.job["source_database"])
        return recover_stage(self, plan_id, entry, failure)

    def final_candidate(self, plan_id, base):
        plan = self.cli("read-plan", "project", "show", plan_id)
        expected = ordered(plan["document"]["stages"], "stage_id")
        accepted = []
        for entry in self.stages:
            for correction in entry.get("upstream_corrections", []):
                accepted.append(correction["stage_entry"]["stage_id"])
            accepted.append(entry["stage_id"])
        require(expected == accepted, "missing or inconsistent accepted stage")
        # Re-read each original receipt and the failed checkpoint of any repair.
        previous = base
        for entry in self.stages:
            for correction in entry.get("upstream_corrections", []):
                failed = correction["parent_failure"]
                repair = correction["stage_entry"]
                record = self.cli(
                    "read-failure",
                    "integration",
                    "show",
                    failed["integration_id"],
                    *self.db,
                )
                current_test = record["test"]
                require(
                    record["verification"] == "verified"
                    and not record["acceptance"]
                    and failed["baseline"] == previous
                    and record["candidate"]["commit"] == failed["candidate"]
                    and current_test["evidence_hash"] == failed["test_evidence_hash"]
                    and current_test["candidate"]["commit"] == failed["candidate"]
                    and repair["baseline"] == failed["candidate"],
                    "correction lineage differs from failed checkpoint",
                )
                if failed["review_round_id"] is not None:
                    review = record["reviews"][-1]
                    require(
                        review["round_id"] == failed["review_round_id"]
                        and review["verification"] == "verified"
                        and review["assessment"]["status"] == "needs_rework",
                        "correction blocking review changed",
                    )
                else:
                    require(
                        current_test["status"] == "failed",
                        "correction public failure changed",
                    )
                self.verify_ancestor(previous, failed["candidate"])
                previous = self.read_code_acceptance(repair, failed["candidate"])
            if "archived_baseline" in entry:
                first = entry["current_repairs"][0]
                require(
                    first["baseline"] == previous == entry["archived_baseline"]
                    and first["candidate"] == entry["baseline"],
                    "continued stage did not retain the rejected cumulative candidate",
                )
                failed = self.cli(
                    "read-current-failure",
                    "integration",
                    "show",
                    first["integration_id"],
                    "--database",
                    first["source_database"],
                )
                require(
                    not failed["acceptance"]
                    and failed["candidate"]["commit"] == first["candidate"]
                    and failed["reviews"][-1]["round_id"] == first["round_id"]
                    and failed["test"]["evidence_hash"] == first["test_evidence_hash"],
                    "archived rejection identity changed",
                )
                self.verify_ancestor(previous, first["candidate"])
                previous = first["candidate"]
            if entry.get("scratch"):
                stored = self.cli(
                    "read-scratch",
                    "project",
                    "stage",
                    "review-scratch",
                    entry["stage_run_id"],
                    "--seat",
                    *FLAGSHIP,
                )
                require(
                    task_execution_json(stored)
                    == task_execution_json(entry["scratch_acceptance"])
                    and stored["verified"] is True
                    and stored["baseline"] == previous
                    and entry["baseline"] == previous,
                    "scratch acceptance changed",
                )
                continue
            previous = self.read_code_acceptance(entry, previous)
        require(
            git(self.repo, "diff", "--name-only", base, previous), "empty final patch"
        )
        self.remaining()
        return previous

    def read_code_acceptance(self, entry, baseline):
        from workbench_behavior import observation_packet

        stored = self.cli(
            "read-acceptance",
            "integration",
            "show",
            entry["integration_id"],
            *(
                ["--database", entry["source_database"]]
                if entry.get("source_database")
                else self.db
            ),
        )
        accepted = stored["acceptance"]
        require(
            accepted
            and task_execution_json(accepted)
            == task_execution_json(entry["acceptance"])
            and stored["verification"] == "verified"
            and entry["baseline"] == baseline == accepted["target_baseline"],
            "final acceptance ledger mismatch",
        )
        reviewed = next(
            (
                r
                for r in stored.get("reviews", ())
                if r.get("round_id")
                and r["round_id"] == accepted.get("review_round_id")
            ),
            {},
        )
        require(
            reviewed.get("verification") == "verified"
            and behavior_verdict(reviewed.get("behavior_evidence")) is True,
            "final acceptance lacks a verified review and consistent behavior evidence",
        )
        receipts = entry.get("behavior_checks", []) + [
            item["after"]
            for item in entry.get("current_repairs", [])
            if "after" in item
        ]
        candidate = accepted["candidate"]["commit"]
        matched = None
        if receipts:
            signed = reviewed.get("behavior_evidence")
            require(
                isinstance(signed, dict) and signed.get("candidate") == candidate,
                "final review lacks a candidate-bound behavior observation",
            )
            for observation in reversed(receipts):
                if (
                    observation["candidate"] != candidate
                    or observation["passed"] is not True
                ):
                    continue
                packet = observation_packet(observation)
                if task_execution_json(signed) == task_execution_json(packet):
                    matched = observation
                    break
            else:
                raise ValueError(
                    "final review did not retain a passing candidate-bound behavior observation"
                )
        self.verify_ancestor(baseline, candidate)
        if matched is not None:
            entry["reviewed_behavior"] = matched
        return candidate

    def stage(self, plan_id, entry):
        baseline = entry["baseline"]
        fixed = self.cli(
            "split",
            "project",
            "stage",
            "start",
            plan_id,
            entry["stage_id"],
            "--mode",
            "delegate",
            "--topology",
            "two-tier",
            *(["--stage-scratch"] if entry.get("scratch") else []),
            *(
                ["--continue-member", entry["continued_source"]]
                if entry.get("continued_source")
                else []
            ),
            "--splitter",
            *FLAGSHIP,
            "--card-review",
            *FLAGSHIP,
            "--baseline",
            baseline,
            *self.bins,
            *self.limits(),
            recoverable=empty_split_with_budget,
        )
        run = fixed["stage_run_id"]
        entry["stage_run_id"] = run
        entry["live_stage"] = True
        if not fixed["split_verified"] and fixed["execution_baseline"] == baseline:
            fixed = self.cli("resume-split", "project", "stage", "resume", run)
        require(
            fixed["stage_run_id"] == run
            and fixed["execution_baseline"] == baseline
            and fixed["split_verified"],
            "split baseline mismatch",
        )
        workflow = frozen_stage_workflow(fixed, plan_id, entry["stage_id"])
        if workflow is not None:
            entry["stage_workflow"] = workflow
        else:
            entry.pop("stage_workflow", None)
        upstream = {proof["stage_id"]: proof for proof in fixed["dependencies"]}
        require(
            set(upstream) == set(entry["depends_on"]),
            "stage dependency set differs from plan",
        )
        previous = [
            item
            for item in self.stages
            if item.get("acceptance") or item.get("scratch_acceptance")
        ]
        previous.extend(
            correction["stage_entry"]
            for item in self.stages
            for correction in item.get("upstream_corrections", [])
            if correction["stage_entry"].get("acceptance")
        )
        require(
            set(upstream).issubset({item["stage_id"] for item in previous}),
            "unaccepted prerequisite",
        )
        for item in previous:
            proof = upstream.get(item["stage_id"])
            if proof is not None:
                if item.get("scratch"):
                    accepted = item["scratch_acceptance"]
                    require(
                        proof["scratch"] == accepted["sha256"]
                        and proof["scratch_baseline"] == accepted["baseline"]
                        and proof["stage_run_id"] == accepted["stage_run_id"],
                        "scratch dependency differs from accepted stage",
                    )
                    continue
                receipt = item["acceptance"]
                require(
                    proof["candidate"] == receipt["candidate"]["commit"]
                    and proof["integration"]["test_evidence_hash"]
                    == receipt["test_evidence_hash"]
                    and proof["review_round_id"] == receipt["review_round_id"],
                    "stage prerequisite differs from acceptance",
                )
        definitions = [leaf["definition"] for leaf in fixed["leaves"]]
        continued = entry.get("continued_card")
        if continued:
            require(
                len(definitions) == 1
                and matches_continued_card(
                    continued,
                    definitions[0],
                    baseline,
                    fixed["leaves"][0].get("leaf_revision"),
                )
                and fixed.get("continued_member", {}).get("source_planning"),
                "continued split must project the complete original reviewed card",
            )
        restricted = entry.get("recovery_write_paths")
        if restricted is not None:
            require(
                len(definitions) == 1, "correction must remain one original owner leaf"
            )
            for card_definition in definitions:
                check_repair_scope(card_definition, restricted)
        # Independent cards normally start from the stage baseline. For a graph
        # with a multi-parent join, use the product's supported accumulated base
        # so every upstream exact candidate remains in the dependency ancestry.
        has_join = any(len(card["depends_on"]) > 1 for card in definitions)
        leaf_base = baseline
        # The single continued card's original leaf dependencies are verified in its archived projection.
        card_order = [continued["id"]] if continued else ordered(definitions, "id")
        for card in card_order:
            args = (
                ["--baseline", leaf_base]
                if has_join and not entry.get("scratch")
                else []
            )
            claim = [
                "project",
                "stage",
                "leaf",
                run,
                card,
                "--implementation",
                *FLAGSHIP,
                *(
                    ["--review-only"]
                    if entry.get("scratch") or restricted is not None or continued
                    else ["--implementation-template", "auto"]
                ),
                *args,
            ]
            leaf = self.cli("leaf", *claim, recoverable=rejected_card_with_budget)
            if not leaf["review_ready"]:
                rejected_id = leaf["planning_run_id"]
                leaf = self.cli(
                    "revise-leaf",
                    *claim,
                    "--revise",
                    recoverable=rejected_card_with_budget,
                )
                if (
                    not leaf["review_ready"]
                    and (leaf.get("leaf_revision") or {}).get("kind")
                    == "archived_contract_clarification"
                ):
                    rejected_id = leaf["planning_run_id"]
                    leaf = self.cli("amend-archived-leaf", *claim, "--revise")
                require(
                    (leaf.get("leaf_revision") or {}).get("rejected_planning_run_id")
                    == rejected_id,
                    "revise-leaf returned 1; revised card does not reference the rejected review",
                )
            if restricted is not None or continued:
                require(
                    leaf["review_ready"],
                    "correction has no approved planning projection",
                )
                if continued:
                    projected = leaf["planning"]["card"]
                    require(
                        matches_continued_card(
                            continued, projected, baseline, leaf.get("leaf_revision")
                        ),
                        "reviewed continuation widened or changed the original scope",
                    )
                if restricted is not None:
                    check_repair_scope(leaf["planning"]["card"], restricted)
                leaf = self.cli(
                    "perform-repair-leaf",
                    "project",
                    "stage",
                    "leaf",
                    run,
                    card,
                    "--implementation",
                    *FLAGSHIP,
                    "--implementation-template",
                    "auto",
                    *args,
                )
            if entry.get("scratch"):
                require(
                    leaf["review_ready"],
                    "scratch execution requires a reviewed frozen card",
                )
                card_bytes = json.dumps(
                    leaf["planning"]["card"],
                    ensure_ascii=False,
                    sort_keys=True,
                    separators=(",", ":"),
                ).encode()
                runtime_roots = [
                    Path(path).resolve(strict=True)
                    for path in self.job["runtime_read_paths"]
                ]
                denied = [
                    Path(path).resolve() for path in self.job["forbidden_runtime_paths"]
                ]
                require(
                    not any(
                        root.is_relative_to(mask) or mask.is_relative_to(root)
                        for root in runtime_roots
                        for mask in denied
                    ),
                    "scratch runtime meets a preregistered deny path",
                )
                path = self.root / (
                    "scratch-runtime-" + leaf["planning_run_id"] + ".json"
                )
                policy = {
                    "stage_run_id": run,
                    "card_id": card,
                    "card_hash": hashlib.sha256(card_bytes).hexdigest(),
                    "command": "public",
                    "runtime_read_paths": list(map(str, runtime_roots)),
                    "scanner": None,
                    "command_log": None,
                    "environment_report": None,
                }
                # The scratch contract is private host input; the reviewed card never chooses a runtime root.
                with path.open("x") as out:
                    os.fchmod(out.fileno(), 0o600)
                    json.dump(policy, out)
                leaf = self.cli(
                    "scratch-leaf",
                    "project",
                    "stage",
                    "leaf",
                    run,
                    card,
                    "--implementation",
                    *FLAGSHIP,
                    "--scratch-contract",
                    path,
                )
                delivery = leaf.get("scratch_delivery") or {}
                reviewer = leaf["planning"]["attempts"]["review"][-1]["request"][
                    "request"
                ]
                executor = delivery.get("executor", {})
                require(
                    leaf["review_ready"]
                    and delivery.get("verified")
                    and delivery["stage_run_id"] == run
                    and delivery["card_id"] == card
                    and delivery["baseline"] == baseline
                    and not leaf["candidate"]
                    and [reviewer[k] for k in ("provider", "model", "effort")]
                    == list(FLAGSHIP)
                    and [executor[k] for k in ("provider", "model", "effort")]
                    == list(FLAGSHIP),
                    f"scratch leaf {card} did not deliver its exact reviewed artifact",
                )
                entry["leaves"].append(
                    {
                        "card_id": card,
                        "planning_run_id": leaf["planning_run_id"],
                        "baseline": baseline,
                        "scratch_delivery": delivery["manifest_sha256"],
                        "executor": executor,
                        "template": "dedicated scratch artifact protocol",
                    }
                )
                continue
            require(
                leaf["review_ready"] and leaf["candidate_verified"],
                f"unverified leaf {card}",
            )
            attempts = leaf["implementation"]["attempts"]
            require(len(attempts) == 1, "unexpected first implementation attempt count")
            dispatch = attempts[0]["request"]
            choice = dispatch["decision"]["choice"]
            require(
                [choice["provider"], choice["model"], choice["effort"]]
                == list(FLAGSHIP),
                "unregistered implementation seat",
            )
            reviewer = leaf["planning"]["attempts"]["review"][-1]["request"]["request"]
            require(
                [reviewer["provider"], reviewer["model"], reviewer["effort"]]
                == list(FLAGSHIP),
                "unregistered card review seat",
            )
            selection = dispatch["template_selection"]
            require(
                selection["request"] == "auto"
                and selection["source_kind"] == "delegated"
                and selection["planner_model"] == FLAGSHIP[1],
                "leaf handoff was not selected automatically",
            )
            leaf_base = leaf["candidate"]
            leaf_receipt = {
                "card_id": card,
                "candidate": leaf_base,
                "task_run_id": leaf["task_run_id"],
                "baseline": leaf["planning"]["card"]["baseline_commit"],
                "template": dispatch["prompt_template_version"],
                "selection": selection,
            }
            if "leaf_revision" in leaf:
                leaf_receipt["leaf_revision"] = leaf["leaf_revision"]
            entry["leaves"].append(leaf_receipt)
        if entry.get("scratch"):
            accepted = self.cli(
                "review-scratch",
                "project",
                "stage",
                "review-scratch",
                run,
                "--seat",
                *FLAGSHIP,
            )
            require(
                accepted["verified"] is True
                and accepted["baseline"] == baseline
                and accepted["stage_run_id"] == run
                and accepted["plan_id"] == plan_id,
                "scratch stage has no verified independent approval",
            )
            entry["scratch_acceptance"] = accepted
            return baseline
        integrated = self.cli("integrate", "project", "stage", "integrate", run)
        original = integrated["candidate"]["commit"]
        iid = integrated["integration_id"]
        require(
            integrated["target_baseline"] == baseline
            and integrated["verification"] == "verified",
            "integration coordinates mismatch",
        )
        self.verify_ancestor(baseline, original)
        options = []
        for key, flag in (
            ("tool_directories", "--tool-directory"),
            ("runtime_read_paths", "--runtime-read-path"),
        ):
            for value in self.job.get(key, []):
                options.extend([flag, value])
        test = self.cli(
            "test",
            "integration",
            "test",
            iid,
            *self.registry,
            "--directory",
            self.data / f"test-{run}",
            "--codex-bin",
            self.job["codex_bin"],
            *options,
            *self.limits(),
            recoverable=lambda result: result.get("test", {}).get("status") == "failed",
        )["test"]
        visible = self.job["visible_command"]
        if test["status"] == "failed" and test["candidate"]["commit"] == original:
            check_test_infrastructure(entry, iid, test)
            raise StageFailure(entry["stage_id"], original, iid, test)
        checked_test(test, original, visible)
        from workbench_acceptance import (
            finish_stage_review,
            prepare_stage_acceptance,
        )
        from workbench_behavior import (
            accept_stage,
            cumulative_probe,
            frozen_probe,
        )

        probe = entry.get("required_behavior_probe") or frozen_probe(
            self.job, entry["stage_id"]
        )
        combined, observation = prepare_stage_acceptance(
            self, entry, integrated, test, cumulative_probe(self, entry, probe)
        )
        if observation:
            entry.setdefault("behavior_checks", []).append(observation)
        full = self.cli(
            "review",
            "integration",
            "review",
            iid,
            *self.registry,
            "--directory",
            self.data / f"review-{run}",
            "--seat",
            *FLAGSHIP,
            "--test-attempt",
            str(test["attempt"]),
            "--require-acceptance-evidence",
            "--no-auto-rework",
            *(["--behavior-evidence", observation["path"]] if observation else []),
            *self.bins,
            *self.limits(),
            recoverable=lambda result: bool(
                (result.get("review") or {}).get("acceptance_evidence")
            ),
        )
        review = full["review"]
        combined, review = finish_stage_review(
            self, entry, integrated, test, review, combined
        )
        observation = entry["acceptance_evaluations"][-1]["observation"]
        candidate = original
        if (
            review["verification"] == "verified"
            and review["assessment"]["status"] == "needs_rework"
        ):
            raise StageFailure(entry["stage_id"], candidate, iid, test, review)
        require(
            (not observation or observation["passed"])
            and review["current_eligible"]
            and review["verification"] == "verified"
            and review["assessment"]["status"] == "ready",
            "stage lacks an eligible independent review",
        )
        seats = [
            [s["provider"], s["requested_model"], s["requested_effort"]]
            for s in review["seats"]
        ]
        require(seats == [list(FLAGSHIP)], "unregistered integration review seat")
        accept_stage(
            self,
            entry,
            iid,
            candidate,
            test,
            review,
            combined,
            observation,
            label="accept",
        )
        return candidate


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("job", type=Path)
    parser.add_argument(
        "--resume-acceptance",
        type=Path,
        metavar="ATTEMPT",
        help="Finish one reserved same-candidate supplementary review on its original clock",
    )
    args = parser.parse_args()
    job = json.loads(args.job.read_bytes())
    if args.resume_acceptance:
        from workbench_supplement import resume_command

        return resume_command(job, args.resume_acceptance)
    bench = Workbench(job)
    receipt = {
        "arm": "W",
        "status": "no_delivery",
        "candidate": None,
        "started_epoch": bench.started,
        "deadline_epoch": bench.deadline,
        "stages": bench.stages,
        "calls": bench.calls,
    }

    def interrupted(number, _frame):
        raise InterruptedError(f"arm received signal {number}")

    signal.signal(signal.SIGTERM, interrupted)
    try:
        candidate = bench.execute()
        receipt.update(
            status="delivered", candidate=candidate, delivered_epoch=time.time()
        )
    except WorkbenchInfrastructureError as error:
        receipt.update(failure_category="infrastructure", reason=str(error))
        if hasattr(error, "provider_category"):
            receipt["provider_failure_category"] = error.provider_category
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        subprocess.SubprocessError,
        KeyboardInterrupt,
    ) as error:
        receipt["reason"] = f"{type(error).__name__}: {error}"
    receipt["plan"] = getattr(bench, "plan", None)
    if hasattr(bench, "whole_task"):
        # The owner already published this candidate under the arm clock. A later
        # failed review must not turn a real whole-problem submission into no_delivery.
        receipt["whole_task"] = bench.whole_task
        receipt.update(status="delivered", candidate=bench.whole_task["candidate"])
    receipt["finished_epoch"] = time.time()
    from workbench_usage import collect_usage

    usage = bench.root / "usage.json"
    receipt["usage_file"] = str(usage)
    save(Path(job["receipt"]), receipt)
    save(usage, collect_usage(bench.data))


if __name__ == "__main__":
    raise SystemExit(main())
