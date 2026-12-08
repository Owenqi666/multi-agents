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

The ordered cohort and baseline/candidate pairs can also feed a future patch-based grader. CooperBench’s multi-agent protocol would additionally need each feature’s patch; TeamBench’s role comparisons require its planner, executor and verifier access controls during the run. The current command exports FeatureBench predictions. [CooperBench settings](https://github.com/cooperbench/CooperBench#settings-solo--coop--team) · [TeamBench protocol](https://github.com/ybkim95/TeamBench)
