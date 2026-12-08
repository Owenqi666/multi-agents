"""Use the existing host observer from a read-only owner's independent review."""

import argparse
import asyncio
import hashlib
import json
import shutil
import time
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from typing import Any

from multi_agent.adapters.codex_isolation import REVIEW_REQUEST_DIR
from multi_agent.adapters.public_test_bridge import (
    REQUEST,
    RESPONSE,
    SELECTION,
    SELECTION_FORMAT,
    TestBridge,
)
from multi_agent.core.integration import IntegrationCandidate
from multi_agent.core.tasks import FrozenProjectRules

from .owner_selected_tests import run_selected_tests
from .project_owner_work import selection_runtime_for_project
from .workspaces import ExecutorLease


def review_test_instructions(attempt: int) -> str:
    return (
        "Prioritize a changed user-visible behavior or combination of inputs that the existing "
        "assertions have not established. Choose a public input where the contract and a plausible "
        "incorrect implementation give different results, and have the host execute it. In boundary, "
        "connect the original finding, changed code, input and expected observable result. Follow a "
        "downstream operation when the public contract or a concrete call path links it to that change. "
        "If existing evidence already distinguishes the behavior, cite it and proceed. "
        "For a dispatch contrast, name the single varying public input in the request envelope's "
        "'condition' field. The control and contrast must measure the same operation and observable "
        "on this candidate. Reuse exact refs from review-evidence.json when sufficient. For new "
        "behavior cases submit the same fixture source, action and observation projection in both "
        'requests with selection.inputs such as {"mode":"first"} then {"mode":"second"}. '
        "Define the fixture action with those named parameters and pass them to the real operation. "
        "Change only the named condition. An expected value may vary with the public contract. "
        "For a contrast the host must observe the varied scalar value at the actual candidate call "
        "or different executed lines at that same site. A pytest assertion supports a direct finding; "
        "pytest parameters alone do not identify a product call for a dispatch contrast. Use "
        "a behavior observation when that product evidence is missing. You must inspect the "
        "fixture and source to establish that the changed input actually selects the claimed path. "
        f"A live behavior ref is reviewer/review-{attempt}/request_id/check_id; for pytest use "
        f"reviewer/review-{attempt}/request_id/ followed by the assertion's ref_suffix from phase_results. "
        "Those refs identify the exact test source, inputs, node and assertion independently of collection order. "
        "The condition must be the actual input name, "
        "and the rationale must link the two inputs and their observed outcomes to this finding. "
        "Keep unexecuted or unreached cases unverified. The review sources are read-only. "
        f"The host reads requests in {REVIEW_REQUEST_DIR}/. Choose a fresh ID, e.g. audit1. "
        f"Write {REVIEW_REQUEST_DIR}/{SELECTION}audit1 as JSON with: "
        "'finding' (one-based number in revision_review.findings), 'boundary' (your input, "
        "expected outcome, and why it distinguishes the behavior), and 'selection' (the test "
        "object below). Then create "
        f"{REVIEW_REQUEST_DIR}/{REQUEST}audit1 and read {REVIEW_REQUEST_DIR}/{RESPONSE}audit1. "
        "The host runs the selection on a separate copy of this exact candidate. "
        "Use repository-relative paths in selections, without the review snapshot's source prefix. "
        f"To correct an unverified request for the same finding during this review, include "
        f"'replaces_unverified' in selection with attempt {attempt}, the prior request_id and reason. "
        "Use double quotes for JSON. Report the actual cases, skips, exceptions and observed "
        "values for each requested check, and identify the original finding in your verdict.\n"
        + SELECTION_FORMAT
        + " When selection.inputs is present, the host calls the action with those keyword arguments "
        "instead of calling it with zero arguments."
    )


@contextmanager
def reviewer_test_bridge(
    args: argparse.Namespace,
    lease: ExecutorLease,
    database: Path,
    folder: Path,
    cwd: Path,
    rules: FrozenProjectRules | None,
    delivery: dict[str, Any],
    baseline: str,
    candidate: IntegrationCandidate,
    revision: dict[str, Any],
) -> Iterator[TestBridge | None]:
    """The provider can write only in the mailbox, and cannot write the evidence or candidate."""
    policy: dict[str, Any] = {}
    if digest := delivery["request"].get("public_test_config_sha256"):
        raw = (
            folder.parent / f"run-{delivery['attempt']}" / "public-test-config.json"
        ).read_bytes()
        if hashlib.sha256(raw).hexdigest() != digest:
            raise ValueError(
                "registered public runtime differs from the owner delivery"
            )
        policy = json.loads(raw)
        if policy["baseline"] != baseline:
            raise ValueError(
                "registered public runtime belongs to a different baseline"
            )
        # In a restored copy the old source path and wall-clock deadline are historical.
        # Only the frozen command and runtime grants supply inputs to the new review.
        commands = [policy["visible_command"]]
    else:
        commands = (
            [list(command.argv) for command in rules.rules.commands] if rules else []
        )
    runtime = selection_runtime_for_project(
        args, lease, database, folder.parent, commands, policy
    )
    if runtime is None:
        yield None
        return

    def rejected(reason: str) -> dict[str, Any]:
        return {
            "kind": "rejected_public_selection",
            "exit_code": None,
            "status": "unverified",
            "output": reason,
            "candidate": candidate.commit,
            "tree": candidate.tree,
        }

    async def no_selection(token: str, left: float) -> dict[str, Any]:
        return rejected(
            "A reviewer request needs a structured selection for a historical finding"
        )

    async def measure(request: dict[str, Any], left: float) -> dict[str, Any]:
        index, boundary, selection = (
            request.get(k) for k in ("finding", "boundary", "selection")
        )
        findings = revision["findings"]
        if type(index) is not int or not 1 <= index <= len(findings):
            return rejected("Supply a finding number from revision_review.findings")
        binding = {
            "finding": findings[index - 1],
            "finding_review_id": revision["review_id"],
        }
        condition = request.get("condition")
        if condition is not None:
            if (
                not isinstance(condition, str)
                or not condition.isidentifier()
                or condition.startswith("_")
            ):
                return {
                    **rejected(
                        "condition must be the single public dispatch input name"
                    ),
                    **binding,
                }
            binding["dispatch_condition"] = condition
        if (
            not isinstance(boundary, str)
            or not boundary.strip()
            or not isinstance(selection, dict)
        ):
            return {
                **rejected(
                    "Supply a boundary and expected outcome, and a selection object"
                ),
                **binding,
            }
        observed = await asyncio.to_thread(
            run_selected_tests,
            repo=lease.repository,
            baseline=baseline,
            candidate=candidate,
            selection=selection,
            runtime=runtime,
            seconds=left,
        )
        return {
            **observed,
            **binding,
            "boundary": boundary,
        }

    mailbox = cwd / REVIEW_REQUEST_DIR
    mailbox.mkdir()
    try:
        with closing(
            TestBridge(
                mailbox,
                folder / "public-tests",
                time.time() + args.timeout,
                no_selection,
                reviewer_private_paths=(
                    database.parent,
                    lease.source,
                    lease.repository,
                ),
            )
        ) as bridge:
            bridge.selected_measure = measure
            yield bridge
    finally:
        shutil.rmtree(mailbox)
