# Export workbench candidates to FeatureBench

Use this offline bridge to evaluate a single agent, the current workbench and a new handoff on the same tasks. It exports Git patches for the independent FeatureBench grader. Each experimental arm gets its own results file and output directory.

## Register the tasks

Use the official instance IDs from the chosen data version and split. Prepare each repository from FeatureBench’s **initialized black-box workspace** and commit that tree as the baseline. The upstream repository commit alone can still contain the target implementation. Keep the grader’s tests and reference material outside agent workspaces. If the workbench needs repository rules, install identical rules in each arm before freezing its baseline. [Official instance initialization](https://github.com/LiberCoders/FeatureBench/blob/08b25d95421f65d4600d387c5cf74e5bb3756a20/featurebench/infer/run_infer.py#L870)

Write the full ordered cohort to `instances.json` before an experiment. Replace the placeholders with real IDs and full commit hashes. Repository paths can be absolute or relative to the manifest.

```json
[
  {"instance_id": "<first-instance-id>", "repository": "repos/first", "baseline": "<first-baseline-commit>"},
  {"instance_id": "<second-instance-id>", "repository": "repos/second", "baseline": "<second-baseline-commit>"}
]
```

## Export a run

For each task with a delivery, take the final candidate commit from the workbench receipt, or the final committed output of the single-agent baseline. The registered repository must contain that commit and its baseline. Record these in `results.json`. A missing row or a null candidate represents a task that produced no submission.

```json
[
  {"instance_id": "<first-instance-id>", "candidate": "<first-candidate-commit>"},
  {"instance_id": "<second-instance-id>", "candidate": null}
]
```

From the workbench checkout, run the exporter once per arm. Use a new output file and check the command's exit status before grading.

```sh
uv run python -m multi_agent benchmark export-featurebench \
  --instances instances.json --results results.json > predictions.jsonl
```

The exporter compares committed trees and emits one JSON object per registered instance in manifest order. A nonempty patch sets `success` to true, meaning a candidate was exported. No candidate or an unchanged tree emits an empty patch with `success` set to false. A malformed record, an unknown ID or an invalid commit relationship aborts the export. Use the official grader to determine whether a submission solved the task. [Prediction format](https://github.com/LiberCoders/FeatureBench/blob/08b25d95421f65d4600d387c5cf74e5bb3756a20/featurebench/harness/utils.py#L54)

## Grade separately

For a cohort registered on FeatureBench v1.1 `fast`, run the following command in a separately configured FeatureBench environment.

```sh
fb eval --data-version v1.1 --split fast -p /absolute/path/to/predictions.jsonl --include-failed
```

The flag includes explicit failures in the grading queue. Before reporting a resolved rate, reconcile the returned IDs with the registered cohort and report any missing grader results. Store the evaluator revision, data version, split, run budget, requested and reported models, number of attempts and workbench receipt IDs with the experiment. Use the same cohort and budget in every arm. [Official grading instructions](https://github.com/LiberCoders/FeatureBench/blob/08b25d95421f65d4600d387c5cf74e5bb3756a20/docs/eval.md)

### Read a workflow benchmark report

The [local batch supervisor](../scripts/workflow_benchmark/batch.py) keeps the exported prediction and up to two grading attempts. On recovery it checks both slots before scheduling a retry. A valid completed verdict can be recovered from disk. Conflicting completed verdicts, changed predictions and incomplete identity records require reconciliation. Preserve the original files. On restart, `batch.py run` checks each `missing_score` row once for a late verdict without launching another grading attempt for that row. It then resumes any unfinished work. Use `status` to inspect the queue without resuming it. A released batch runs its original frozen supervisor.

The supervisor binds a queued grading request to its queue row, export and attempt number. After waiting for the case lock, the wrapper checks that request and both attempt slots again. It checks the source and local prediction copy before dispatch. If an earlier request reaches the lock after a later attempt, preserve both directories and inspect the queue and `grader.log`. A `started.json` file alone records preparation. It cannot establish that the evaluator ran or returned a result.

* In batch status, `official_scored` counts completed rows with verifiable results. A valid official failure counts as scored. A delivery, a successful public test and an approval each answer a different question. If a grading receipt includes both timestamps, completion must be at or after the start.
* Restarting an already completed queue refreshes both status and report from the saved evidence. A late conflict can withdraw a result and its ranking without changing the original queue row or running the arm again. If another result arrives between those reads, refresh again.
* For direct and historical staged submissions, check the driver receipt even when it declares `no_delivery`. Its arm, job identity when supplied, status and candidate must agree. The recorded finish must fall between dispatch and observation. A missing arm, conflicting job, inconsistent clock or contradictory outcome leaves the result unverified. Preserve the original receipt and inspect `delivery_error` in the terminal record. The supervisor submits neither a patch nor an empty prediction for such a claim. New terminal records also bind an empty submission to its driver receipt, when present. A valid receipt outside the deadline still counts as late.
* The [comparison report](../scripts/workflow_benchmark/report.py) checks native dispatch separately. With confirmed dispatch, a terminal arm without a delivery counts as unresolved under the protocol. A delivered patch with no verifiable score leaves `protocol_resolved` unknown. Check `integrity_errors` and keep missing rows visible.
* Report usage by provider. Compare `known_subtotal` with `complete_total`. A missing or conflicting session can leave the full total unknown. Client estimates and `actual_billed_usd` are separate fields. Missing prices do not imply free execution.
* The [cohort export](../scripts/workflow_benchmark/closeout.py) checks the recorded sessions against the same native logs as the comparison report. Check `usage_errors` in `exports/physical-ledger.json` for each affected case and arm. A mismatched subtotal is recomputed from verified sessions. When the sessions cannot be reconciled, that arm contributes no known counts and the total remains unknown. Prediction export can still succeed. Reusing a physical session across arms stops the export.

The ordered cohort and baseline/candidate pairs can also feed a future patch-based grader. CooperBench’s multi-agent protocol would additionally need each feature’s patch; TeamBench’s role comparisons require its planner, executor and verifier access controls during the run. The current command exports FeatureBench predictions. [CooperBench settings](https://github.com/cooperbench/CooperBench#settings-solo--coop--team) · [TeamBench protocol](https://github.com/ybkim95/TeamBench)
