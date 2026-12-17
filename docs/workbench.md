# Running the workbench on a project

Start in the workbench source checkout. The [root README](../README.md#quick-start) covers installation. The [offline demo](../frontend/README.md) runs without provider credentials. For live runs, sign in to Codex with access to `gpt-6.3-astra` and `ultra`. The service prefers the macOS desktop CLI 0.177.3 and otherwise looks for `codex` on PATH. You can pass `--codex-bin` to select the binary. The [protocol snapshots](../protocol/) cover the original 0.169.0 CLI. The runtime separately validates the 0.177.3 configuration fields. Both require the same isolation and model checks.

The [model policy](../src/multi_agent/core/model_policy.py) applies to consultation, planning, drafting, implementation, review, repair and follow-up. Each seat starts a fresh session. A model mismatch, missing Ultra access or reported reroute to a different model blocks that attempt. An explicit retry can check availability again. No lower-tier fallback is scheduled. The standard model-call timeout is 1,200 seconds where no explicit budget was supplied. Whole-task delivery shares a separate 3,600-second default budget. Test command limits are independent.

Live model sessions can use your provider allowance or incur charges. Check your budget before starting a run or retrying a seat. The time limits do not cap spending.

Leave `MULTI_AGENT_PROFILE` unset for live work. The explicit `legacy-v1` setting is reserved for reproducing the old multi-provider fixtures. Viewing existing records requires no profile change.

The current browser requests the same model for both seats in a new dual review. The default profile runs them in separate sessions. The legacy profile requires distinct model IDs for a dual review, so that browser request cannot run there. Use the original fixture requests to reproduce a legacy experiment. Retrying an existing round keeps its frozen seats.

A setup check records the models and effort levels the selected executable advertised at that time. The last successful result stays in the history. Changing the executable or opening an older record without a matching program identifier can leave current options unconfirmed. Check the environment again on **New goal** after replacing the CLI or changing accounts. A local file identifier cannot detect an account change. A request records what the workbench asked for. Check the runtime report for what the provider confirmed. A missing report leaves that field unconfirmed. Neither the catalog nor the request establishes the quality of a result.

## Set the project rules

In the **target project**, create `.multi-agent/rules.yaml`. This example is for a Python project whose tests use `unittest`. The default implementation applies to every path that is eligible for editing.

```yaml
version: 1
commands:
  unit:
    executable: python3
    args: ["-m", "unittest", "discover", "-s", "tests"]
protected_paths: [".multi-agent/**", "tests/**"]
implementation: []
default_implementation:
  provider: codex
  default_model: gpt-6.3-astra
  default_effort: ultra
```

Use commands that work in a fresh checkout of your project. When migrating existing rules, keep project commands, scope restrictions and protected paths. Check every matching path and task-type rule for Codex, the exact Astra ID and Ultra effort. A conflicting frozen rule requires a compatible baseline and a new run. A task refers to each command by its registered name, such as `unit`. Arguments are passed separately to the executable. Paths under `protected_paths` are outside the implementation scope. Here that includes the test suite and the rules themselves.

Commit the file on the branch you will use as the project baseline. Planning and dispatch read that commit's Git object, so tasks keep the same rules when retried. [Rules reader](../src/multi_agent/cli/task_inputs.py)

## Start the service

From the workbench source checkout, point the service at the **target repository** and a private data directory outside that repository and its worktrees.

```sh
REPO="/absolute/path/to/your-project"
DATA="$HOME/.local/share/multi-agents/my-project"
uv run python -m multi_agent.web --repository "$REPO" --data-dir "$DATA" --port 0
```

Open the loopback URL printed by the process. The service serves the built frontend and API from the same origin. Choose a goal and baseline in the browser. You can assign the entire goal to an owner or generate a plan and claim its stages. If a test needs an executable outside the default search directories, use `--tool-directory` at startup. Additional system runtime files can be made available with `--runtime-read-path`. Both options can be repeated.

If you commit rules while the form is open, paste the new SHA into **Baseline commit** (基线提交) to use them. Rechecking the original SHA still checks the old rules. You can confirm a goal without rules or a provider login. Confirmation freezes the baseline for that goal.

## Run a whole task with an owner

After confirming a goal, open **Open whole-task workspace** from the project or its plan. Set the time limit. The owner and reviewer use separate Astra sessions. Select a support advisor if you want the owner to be able to ask a focused question. **Run whole-task workflow** can start before a project plan exists. The stage and delegated-card controls remain available on the plan.

The owner works in a managed checkout and publishes a Git commit for each explicit whole-task delivery. A request for help can carry a work-in-progress checkpoint. The owner resumes from that checkpoint with the advisor's answer. The workbench runs the public commands frozen at the original goal baseline against a delivered candidate. The reviewer receives the goal, candidate and test record. The workbench withholds the owner's summary, support requests and advisor replies from the independent review. Findings and failed checks go back to the same owner for revision. The goal page shows the candidate SHA, host test results and independent assessment separately. Accepting or merging the change is a separate decision.

The CLI runs the same workflow. The default time limit is 60 minutes. The CLI accepts seconds.

```sh
uv run python -m multi_agent --data-dir "$DATA" project owner work "$GOAL_ID" \
  --advisor codex gpt-6.3-astra ultra \
  --timeout 3600
uv run python -m multi_agent --data-dir "$DATA" project owner show "$GOAL_ID"
```

If `failure_category` is `cleanup_incomplete`, pause before retrying. Inspect `workflow_note` and the receipts in `attempts` and `reviews`. An earlier process can still be running even if its workspace has disappeared or a later review approved a patch. Preserve the task directory and Git references. Ask the operator to confirm that the runner and its children have stopped and released their resources. The CLI provides no override for a retained stop record. If the goal remains blocked after that check, start from a fresh isolated copy and a new confirmed goal. Test and review any recovered changes again.

A public suite can lose contact with its controller. Preserve `unconfirmed-suite.json` and the suite directory it names. If the suite has stopped but its result was never published, `public_verification` can remain `unverified`. On a recheck, `previous-check.json` in the new suite directory preserves the earlier result. Once the stop is confirmed and the workbench permits a retry, run the checks again and obtain a fresh review. Never restore the earlier result as the current one.

If the goal baseline has no rules or no registered commands, public verification stays `unverified` and the workflow stays `open`. A retry creates no suite directory. The goal's `checks/history/before-<check_id>.json` preserves the previous record, keyed by the new check ID. If registered commands fail during preparation, the suite directory still holds `previous-check.json` when there was an earlier result.

Keep the `owner-tests-…` directories when upgrading. An older runner may have left only the command receipts. If `process_stopped` is `false` or `null`, follow the `cleanup_incomplete` procedure above. Do not restart the task on the strength of a later approval. Conflicting checks for the same delivery can arrive in either order. After confirming the stop, run the checks and review again if allowed. A working preview or another delivery at the same commit does not settle that conflict.

For an interrupted review, preserve the review directory named in the note. A handoff to the reviewer can precede the first log entry. If the note identifies a support advisor, set `CONSULTATION_ID` to that consultation ID and inspect its seats.

```sh
uv run python -m multi_agent --data-dir "$DATA" project show "$CONSULTATION_ID"
```

Check the start and finish times and the seat evidence for `processes_stopped` and `resources_released`. A validation error can coexist with a failed cleanup. Keep any retained workspace for reconciliation. Older versions could replace the link to an earlier consultation on retry. Check the original records separately before resuming a goal affected by such a retry.

After a version change, an old job can show **Whole-task outcome unverified** when its reported stop reason conflicts with its exit code. The original job keeps its receipt. Use `project owner show` to read the current candidate and `workflow_outcome`. A confirmed timeout or cancellation stays in the history when a later attempt succeeds. If the latest failure cannot be identified, read `workflow_note` and compare both histories before acting on a retained error category.

To adopt a helper commit with `project owner run`, set `--candidate` to the current checkpoint and `--support-candidate` to the exact descendant commit. If the owner returns `needs_support`, read `checkpoint_candidate` for the next turn. The descendant can have the same files as the original baseline. The last complete `candidate` and its review still describe the earlier delivery. A final delivery must change files relative to the baseline.

An older version could leave that support checkpoint unrecorded after asking for help. Compare the attempt's `start_candidate` with the current `checkpoint_candidate`. Keep the helper's original commit available. The workbench can recover the starting point from the receipt and Git without changing the old attempt. If work already continued, the helper commit must be an ancestor of the later checkpoint. If that cannot be verified, preserve both branches and check their contents in a fresh isolated copy before starting a new goal.

To inspect the complete patch, take `baseline` and the delivered `candidate` from `project owner show`. Set `BASELINE` and `CANDIDATE` to those exact commit IDs. Use the target repository even if the shell is still in the workbench checkout.

```sh
git -C "$REPO" diff "$BASELINE" "$CANDIDATE" --
```

Use `project owner run` to run only implementation and `project owner review` to request an independent assessment of a particular candidate. You can add feedback from a file with `--feedback`. A test environment failure or missing registered command leaves public verification open. The candidate and its review remain available by goal ID.

In owner-selected test results, `output_bytes` and `truncated` describe the structured observation packet. A truncated packet leaves the run `unverified`. For the separate diagnostic stream, `diagnostic_bytes` counts raw bytes and `diagnostic_truncated` indicates whether the host discarded the prefix to keep the last 24 KiB. This limit alone does not change the verdict. The host decodes the retained bytes as UTF-8 with replacement and may append or substitute an explanation in `output`. If a record lacks the diagnostic fields, treat diagnostic truncation as unknown.

Keep public reference files stable across owner attempts. If a selected pytest file lives under `test/` or `tests/`, changes to Python helpers or common data files there can trigger a control run with the registered inputs. Both runs must pass. The control also covers directly imported repository modules named `oracle.py`, `expected.py` or `reference.py`. Keep the implementation separate from the source of expected values. Measuring another function in the same helper does not exempt the file.

When you combine pytest with a direct measurement, a `conftest.py` fixture and its direct imports in the test directory can still supply expected values. Mixed selections normally use `test_context_version` 3. Keep the original Git objects available for earlier selections. An earlier review may cover fewer inputs and require a fresh review.

A fixture marked `autouse=True` can supply answers even to a test with no parameters. For both pytest alone and mixed selections, version 4 tracks modules that can supply inputs and contain a directly tested function. A simple change to the function's return expression can stay in the control when the rest of the shared module is unchanged. If restoring the original inputs also replaces possible implementation code, two passing runs leave the result `unverified`. Keep the measured code and its reference values in separate files.

If the change itself repairs a test utility, select it directly with fixed inputs and expected outputs. A standalone pytest module with simple checks such as `from .adapter import double` and `def test_double(): assert double(3) == 6` keeps that utility at the delivered version. Complex uses under a test directory can restore the original utility in the control. Other directories, dynamic imports and transitive dependencies may lack a control. Check these cases independently. Older selections can require a fresh review after the upgrade. The workbench leaves their original records intact.

When selected tests read Python files or common text fixtures from extra runtime directories, the observer records a combined digest. If the observed inputs change, a passing rerun alone leaves the earlier selection unverified. Restore the original inputs before requesting a fresh review. A measured failure stays on record. The observer reads only files encountered by the Python process, with a limit of 1,024 entries and 32 MiB per process. It does not freeze the interpreter, installed packages, native code, or separate processes. Keep those environments reproducible independently.

For an older approved review that used extra reference directories, request a fresh review after upgrading. Check `runtime_inputs_version` in the selected test result. Version 3 also accounts for directory aliases such as `/tmp` and `/private/tmp` on macOS. It retains version 2 support for byte paths, `os.open` reads with an identifiable path, and mixed-case extensions. Keep the directories and their contents stable throughout each run. Older digests can omit a read even when the digest is present. If a rerun still shows `unverified`, compare the expected value with the original requirement and preserve the original registration. A fresh review cannot reconstruct an unrecorded input. Keep a separate fixed assertion for that requirement.

For an applied correction, compare `superseded[].original_observation` with `replacement_requests[].prior_measurement` in the current review's `selected-public-tests.json`. An owner observation may have passed before a later rerun left the result unverified. The prior measurement identifies the earlier review and its result for that selection only. Older summaries can have `summary_only` set. A correction based on the original observation alone has no prior measurement. Check that the replacement still tests the original requirement independently of any changed expected value.

If a previous input control displaced measured code, a replacement that still shares those same inputs can remain `unverified` even after its pytest call passes. Check `replacement_conflicts` for the affected paths. Select an independent assertion with a fixed expected value or separate the implementation from its reference.

Moving the implementation to a different file can still leave a replacement using a changed answer. For an affected correction, `reference_control_version` identifies the replay policy. Check `earlier_controls` for any additional input conflicts carried over from earlier reviews. The active result's `reference_controls` list shows the checks against those original inputs. Each required control must pass on the delivered implementation.

For simple imports, the runner follows the functions called by the selected tests through forwarding modules and re-exports. A test helper can sometimes provide an unchanged reference alongside one or more corrected return expressions. When the runner can isolate those changes in one shared module, it leaves the delivered code in place for the control. Look for `retained_implementation` in the control result. It identifies the functions, the old and new Git objects and the registered context digest. The control's own `test_context_sha256` covers the inputs actually used. Complex imports, pytest configuration or executable setup can prevent this check. If a control would undo a genuine repair, move the implementation outside the test inputs and rerun the original selection.

Application settings can also change what a test measures. When both the settings and the expected values change under the test directory, restoring every file together can hide a regression. For settings the runner can identify separately, `configuration_inputs` lists the paths and `configuration_control` records an additional run with the delivered settings and registered test inputs. All runs share the review deadline. If the combination fails, the roles overlap or the time runs out, check the recorded status before requesting a fresh review. A mixed set of files can be invalid even for a correct migration. Use an independent assertion for the required behavior. The runner cannot infer every data dependency or infer the intended contract from passing tests.

For a data change, compare `changed_data` with `data_reads` on the delivery and the input control. The latter groups tracked paths by their nearest recognized test or application caller. An additional control can reveal a third set of files. An unexpected setting, a shared file or a possible cached answer from the application can leave the result `unverified`. The observer limits recorded path and caller pairs to 1,024. It handles Python file opens in the test interpreter and the mixed selection's pytest worker. File existence checks, native file access, other processes and dynamically loaded code may go unobserved. Check the original requirement independently.

An input control with `input_control_version` 1 checks for re-exported implementations and shared data inputs. This version describes how the runner checked the control. The separate `test_context_version` describes the recorded input set. For a passing result with an older input control, the workbench reconstructs the required inputs from the original Git objects without rerunning project code. If the recorded runs did not cover those inputs on the delivered implementation, request a fresh review. This includes older approvals for data changes without read observations, even for a formatting edit. The old opinion remains in the history.

In the owner's next prompt, an earlier observation or prior measurement can show `phases_for_each_collected_node` once when every collected case had identical passing setup, call and teardown results. The ordered `collected` list still names every case. Check the overall status and any `missing_cases` separately. Current runs, reviewer inputs and saved evidence retain the full rows.

After an interrupted review, preserve `selected-public-tests.json` in its review directory. A completed measurement can still count even if the reviewer never returned an opinion. A failed pytest call remains a failure when teardown also fails, even if an older summary says unverified. A `replaces_unverified` request cannot retire that failure.

Before retrying, use `project owner show` to check for a pending publication, the current `candidate` and `review.review_id`. Finish any interrupted publication first. A fresh review cannot recreate missing evidence. If an older selection lacks `runtime_inputs_sha256` and its rerun reads external references, or the registration has `runtime_inputs_incomplete` set, restoring those files alone will not verify it. For a still-unverified selection, the owner can propose `replaces_unverified` with the original attempt, `request_id` and reason. Repair any measured failure.

If the original digest is available and the references have been restored, repeating the same review request can still return the saved opinion. Set `FEEDBACK` to a UTF-8 file outside the target repository and Git metadata, up to 1 MiB. Describe the restored inputs in public terms. If you supplied feedback before, change its contents. Renaming the file alone can reuse the same review.

The following command may start a new model session. Check your remaining allowance first, as the new session may incur charges. If the web service uses a custom Codex executable, set `CODEX_BIN` to the same path and append `--codex-bin "$CODEX_BIN"` to the review command. The CLI does not inherit this setting from the web service.

```sh
uv run python -m multi_agent --data-dir "$DATA" project owner review "$GOAL_ID" \
  --candidate "$CANDIDATE" --feedback "$FEEDBACK"
```

Check that `review.review_id` changed. Read `review.selected_public_tests.status`, `review.outcome` and `public_verification` separately. Restoring the references may reveal a failing test.

After an interruption, inspect `project owner show` before starting more work. If it reports a pending Git publication, repeat the original command with the same inputs. For example, keep the same `--review` round and feedback when recovering `project owner run`. The workbench can finish recording the published commit without another implementation turn. After recovery, a new run validates its inputs against the current checkpoint. A support checkpoint can contain unfinished work.

The [current benchmark](workflow-benchmark-run.md) compares whole-task delivery with two isolated direct runs of the same model. Historical results remain associated with their original protocol.

## Choose who splits a stage and implements its cards

Use **direct** for one cohesive change. Use **delegate** for separable cards with their own write scopes and dependencies. Delegation now defaults to two tiers. The splitter, card reviewer and leaf executor use separate Astra sessions. The review-only step lets you inspect a card before implementation.

```sh
uv run python -m multi_agent --data-dir "$DATA" project stage start "$PLAN_ID" "$STAGE_ID" --mode delegate
uv run python -m multi_agent --data-dir "$DATA" project stage leaf "$STAGE_RUN_ID" "$CARD_ID" --review-only
uv run python -m multi_agent --data-dir "$DATA" project stage leaf "$STAGE_RUN_ID" "$CARD_ID"
```

For HTTP clients, use `mode: "delegate"` and `topology: "two-tier"`. If the request supplies a splitter, reviewer or executor, use `{"provider":"codex","model":"gpt-6.3-astra","effort":"ultra"}`. Repeating a delegated start with the original plan ID, stage ID and mode recovers the saved claim. A conflicting choice returns HTTP 409.

### Continue a plan in a separate repository

Start with a consistent copy of the project database in the new data directory and a separate Git clone containing the original baseline and candidate objects. The CLI creates a linked goal and plan for the clone. The original goal text, plan document and planning evidence remain available through `source_plan_id`. Repeating the command for the same source and checkout returns the existing continuation.

```sh
uv run python -m multi_agent --data-dir "$NEW_DATA" project continue "$SOURCE_PLAN" --repo "$NEW_REPO"
uv run python -m multi_agent --data-dir "$NEW_DATA" project stage inherit-acceptance \
  "$CONTINUATION_PLAN" "$ACCEPTED_STAGE" --source-database "$SOURCE_DB"
```

The second command reopens a delegated stage in its original execution layout. Run it with the same workbench test-isolation policy used for the source. It verifies the tests and independent review, compares both copies of the stored acceptance, and checks the candidate tree in the new clone. The stage and acceptance keep their original identifiers.

After import, open `/plans/<plan_id>` in the new workspace, using the `plan_id` returned by `project continue`. A CLI-created plan may have no link in the project list. **Acceptance carried over** identifies a satisfied prerequisite. The stage list can include an optional `continued_prerequisites` array with the evidence for these stages. The workbench rechecks Git deliveries against the copied test, review and acceptance records and the new clone's commit and tree. The old checkout can be offline. **Claim again in this repository** opens the form. Select **Claim this stage** to submit it. Later claims will then wait for the local delivery.

If a later continuation returns to the original repository, the stage list can identify an earlier live stage in `local_stage_sources`. The workbench checks its current status in that workspace. A copied database alone cannot restore a missing execution directory.

To recover an existing claim, omit `--baseline` or specify a revision that still resolves to its frozen execution commit. An explicit different commit conflicts with the saved claim (HTTP 409).


### Run a read-only audit with external artifacts

Select **Read-only check: write artifacts to a stage directory outside the repository** (只读核查：将产物写入阶段专属的仓外目录) when claiming a delegated stage that produces a scanner, inventory or audit report. The CLI equivalent is `project stage start "$PLAN_ID" "$STAGE_ID" --mode delegate --stage-scratch`. HTTP clients set `stage_scratch` to `true` on the initial `project.stage.start`. The workbench allocates a private directory next to its database and freezes its identity with the stage. A repeated start or resume uses the same allocation.

Each card declares `"write_scope_root": "stage_scratch"` and concrete output names such as `"write_scope": ["scan.py", "reports/ledger.md"]`. Names are relative to the leaf’s assigned directory. The stage uses the frozen rules’ `default_implementation` for executor eligibility. Projected cards go through independent review using the frozen repository source. A review-only claim creates no output files.

```sh
uv run python -m multi_agent --data-dir "$DATA" project stage leaf "$STAGE_RUN_ID" "$CARD_ID" \
  --implementation codex gpt-6.3-astra ultra --review-only
uv run python -m multi_agent --data-dir "$DATA" project stage leaf "$STAGE_RUN_ID" "$CARD_ID"
uv run python -m multi_agent --data-dir "$DATA" project stage show "$STAGE_RUN_ID"
```

On execution the workbench writes the approved UTF-8 artifacts to the leaf directory and records their paths, sizes and hashes in `scratch_delivery`. Registered checks and selected Python scanners run against the read-only source snapshot on macOS. The receipt records the actual output and exit status. A dependent leaf receives verified copies of its predecessors’ artifacts. Scratch deliveries produce no Git patch. Project stages that require an accepted Git candidate still use the existing test and review gates.

For a reviewed card that requires a named result from a public interpreter, the operator supplies a private JSON file outside the repository and stage scratch. Pass it with `project stage leaf "$STAGE_RUN_ID" "$CARD_ID" --scratch-contract "$CONTRACT"` on first implementation. Use the identifiers and card hash returned by the independent review. The command name must exist in the frozen project rules. Supply only the specific, trusted runtime directories for this interpreter.

```json
{
  "stage_run_id": "<stage run ID>",
  "card_id": "T-0002",
  "card_hash": "<reviewed card SHA-256>",
  "command": "public",
  "runtime_read_paths": ["/absolute/path/to/public-interpreter", "/absolute/path/to/public-dependencies"],
  "scanner": {"script": "scan_baseline.py", "stdout": "baseline-scan.json"},
  "command_log": null,
  "environment_report": null
}
```

The scanner filename and JSON target must both be in the reviewed write scope. The host runs the approved script with the bound interpreter in isolated mode, passing the frozen source directory as an argument. It publishes the exact stdout bytes only after a successful exit and JSON validation. The delivery receipt links the script, actual command, exit status, stderr and output hashes. For a baseline observation card, set `scanner` to `null` and name its approved `command_log` or `environment_report` outputs. The host fills those files from the real registered command and requested probes. Each generated target is reserved for the host.

### Accept an original read-only stage

A verified leaf can supply another card in the same stage. A later stage needs an acceptance for the complete package. Once every original leaf is verified, request an independent review from the CLI. The first command below can start model work and records acceptance if the reviewer returns `ready`. The second command only reads the stage.

```sh
uv run python -m multi_agent --data-dir "$DATA" project stage review-scratch "$STAGE_RUN_ID"
uv run python -m multi_agent --data-dir "$DATA" project stage show "$STAGE_RUN_ID"
```

- A nonempty `scratch_acceptance_sha256` identifies the accepted package. The workbench checks the producing stage, its plan and baseline, and the stored file bytes. A dependent stage uses these frozen copies. If a leaf reports `scratch_delivery_unavailable`, the original files cannot be verified again.
- A missing digest means there is no confirmed package in this view. On an older service, check the CLI record before requesting review. If `scratch_acceptance_problem` is `review_started`, inspect the existing review directory and logs. A reserved directory alone cannot distinguish rejection from interruption. The same request will not start a second review. After a rejection, revise the plan and claim the corrected stage under that version.
- For `invalid_record`, inspect the producing plan, baseline and stored evidence. The workbench cannot use that record for a new dependency. Keep the original record for diagnosis.

### Review and revise a delivered scratch ledger

For a card with a Markdown ledger, a report and an upstream JSON finding catalog, run the local review against its sealed delivery.

```sh
uv run python -m multi_agent --data-dir "$DATA" project stage review-delivery \
  "$STAGE_RUN_ID" "$CARD_ID" --spec "$SPEC"
```

The JSON spec selects the two approved filenames with `ledger` and `report`. Set `findings` to the exact `scratch-inputs/<card-id>/<file>` path of a verified dependency. Its JSON must contain an ordered `findings` array with unique string IDs. The ledger supplies a fenced `scratch-review` JSON block. For example, a three-finding catalog with one mixed row can use this index.

```scratch-review
{
  "groups": [
    ["R1", "build", "confirmed", "1-2"],
    ["R1", "build", "investigate", "3"]
  ],
  "claims": [
    ["R1", "src/example.py", "Builder.run", "present"],
    ["R1", "src/example.py", "Builder.legacy_run", "investigate"]
  ]
}
```

Each group specifies a row ID, a stage ID from the frozen plan, a disposition (`confirmed`, `present` or `investigate`), and one-based positions in the frozen array. Use commas and inclusive ranges, or `-` for a source-only row. Every finding has one primary assignment. The review derives totals from those assignments and reads confidence directly from the catalog. Each Python claim names a source-relative file, a lexically qualified symbol, and `absent`, `present` or `investigate`. The review reports direct binding lines. Historical placement, inherited behavior and claims made only in prose require independent examination. The report's inline links to upstream files are checked against the actual published bytes.

For older documents, an operator can supply `legacy` in the spec with `ledger_sha256`, `report_sha256` and an `index` extracted from those documents. The result labels this provenance and requires both hashes to match. A revised ledger supplies its own index.

To detect subjects silently dropped during revision, put `[source-relative path, qualified name]` pairs in the optional `required_claims` array of the spec and apply the same spec to both deliveries. Subjects may move to different rows or be marked `investigate`. The result lists every required subject that lacks an explicit disposition.

Two optional spec fields check obligations against the frozen plan and source. Each `owner_obligations` entry names a `row`, its source-relative `source`, the expected stage ID in `owner`, and the file path quoted in that stage's deliverables in `plan_path`. The host checks the frozen deliverable, the finding or claim's file, the row's owner heading and its register assignments. A report can refer back to the ledger or give a single owner per clause.

Each `api_obligations` entry names a row, a Python source module file, a module-level API and a public test file using `row`, `source`, `name` and `test`. For a src-layout project, also supply `import_root`. In the human row, cite the exact symbol and source call, for example `` `parse` (absent, called at `tests/test_config.py:24`) ``. The host verifies the direct module binding is absent, the qualified claim is marked absent in the register, and the cited line calls an unshadowed name imported from that module. It records actual import and call lines plus file hashes. When a test establishes the missing API but the contents of the corresponding blank lines are uncertain, the rule may set `allowed_finding_dispositions` to `["confirmed", "investigate"]`. The default requires a confirmed finding. The lexical claim, missing binding and direct test citation are checked in both modes. This is a static check of explicit from-imports and direct calls. Running the test, resolving dynamic exports, interpreting the whole plan and admitting a stage require their own evidence.

To revise a completed scratch delivery, give the workbench a private feedback file and a dedicated directory for that revision. It retains the original card, implementation model, effort and evidence, saves the revised files and verified upstream attachments together, and returns the new manifest. Use the same directory to read back the recorded result.

```sh
uv run python -m multi_agent --data-dir "$DATA" project stage leaf \
  "$STAGE_RUN_ID" "$CARD_ID" --revise-delivery "$FEEDBACK" --revision-directory "$REVISION"
uv run python -m multi_agent --data-dir "$DATA" project stage review-delivery \
  "$STAGE_RUN_ID" "$CARD_ID" --spec "$SPEC" --revision-directory "$REVISION"
```

For a local correction to an existing revision, pass `--parent-revision "$REVISION"` and a **new** `--revision-directory`. Use `--revision-scope "$SCOPE"` to supply a JSON object mapping approved filenames to inclusive one-based line ranges in the parent, for example `{"report.md":[[8,9],[24,24]]}`. The model receives numbered excerpts and returns line edits. The host binds those edits to the sealed parent, checks the authorized ranges and replays them when verifying the new delivery.

### Recover a delegated stage

A stage with one coherent piece of work can return one card. That card goes through independent review, implementation, integration tests and acceptance. When the splitter returns an empty list, use the original stage's remaining split attempt with `project stage resume "$STAGE_RUN_ID"`. The benchmark driver does this once within the original deadline.

When a leaf reviewer returns `needs_revision`, select **Revise card using review feedback** (按审卡意见修订) on the stage page, or run the following command.

```sh
uv run python -m multi_agent --data-dir "$DATA" project stage leaf \
  "$STAGE_RUN_ID" "$CARD_ID" --revise --review-only
```

The original splitter receives the rejected card, the blocking issues and the source tree the reviewer saw, including completed dependencies. It can revise the card's instructions and acceptance criteria within its existing file scope and dependencies. The original reviewer checks the replacement before implementation. Each card gets one correction. The stage retains completed siblings and earlier stage acceptances. The page stops after review so you can inspect the replacement. The benchmark driver proceeds to implementation when the reviewer accepts it. The leaf's `leaf_revision` record links the rejection to the corrective split, including when the second review still requires changes.

## Choose the first implementation handoff

The host resolves the executor against the frozen rules. A verified Astra-to-Astra handoff defaults to the shorter v2 instructions and records `auto_astra_v2`. This is a design choice for the new profile. The [earlier paired experiments](model-handoff-routing.md) measured other models. They do not quantify an Astra performance gain.

Use the **Implementation handoff** control to request Automatic, v1 or v2. The same choices are available with `--implementation-template` on `task run`, `task run-batch`, a direct `project stage start`, or a one-click `project stage leaf`. Omitting the option requests automatic selection. Existing explicit names `implementation-managed-v1` and `implementation-handoff-v2` remain valid. A direct stage saves its preference when claimed. A review-only delegated claim defers this choice until first implementation.

A batch resolves each card separately. To override two reviewed cards in the same batch, add `--leaf-template "$PLAN_A" v1 --leaf-template "$PLAN_B" v2` to the batch command. For HTTP jobs use `implementation_template` for a common preference and `implementation_templates` for a mapping keyed by the planning run IDs in that batch. A per-card choice takes precedence over the common preference.

The attempt history records the concrete `prompt_template_version`, its selection reason, the frozen planning source and the dispatch decision. An ordinary retry keeps the first recorded template. A formally authorized rework uses its own rework template. Historical attempts retain the versions and evidence originally sealed. [Historical comparison and decision table](model-handoff-routing.md)

## Review two existing commits

A standalone review can also start from the terminal. This example reviews the latest commit against its parent. It requires a target repository with at least two commits and an existing requirements text file. Run these commands from the workbench source directory with the same `REPO` and `DATA` values as above.

```sh
BASELINE=$(git -C "$REPO" rev-parse HEAD^)
CANDIDATE=$(git -C "$REPO" rev-parse HEAD)
uv run python -m multi_agent --data-dir "$DATA" freeze \
  --repo "$REPO" --baseline "$BASELINE" --candidate "$CANDIDATE" \
  --requirements /absolute/path/to/requirements.txt \
  --acceptance "The total equals the sum of all input amounts."
```

Use the returned `snapshot_id` in the next commands. The snapshot contains the committed diff and requirements. To attach an existing test run, add `--tests evidence.json` to `freeze`. Each result identifies the candidate commit, command argument array, exit code and log text. Standalone freezing imports this evidence. The project workflow has a separate command runner that executes the registered tests on a fixed candidate.

```sh
SNAPSHOT_ID="paste-the-snapshot-id"
uv run python -m multi_agent --data-dir "$DATA" snapshot "$SNAPSHOT_ID"
uv run python -m multi_agent --data-dir "$DATA" run "$SNAPSHOT_ID" \
  --seat codex gpt-6.3-astra ultra --seat codex gpt-6.3-astra ultra
```

The final command starts two live reviewer sessions. Omit both `--seat` options for one reviewer. Dual review uses independent sessions with complementary instructions. Use the returned `round_id` with `show` to read the assessment, attempts and available evidence. With `retry`, the same snapshot and seats are reused for failed or unstarted attempts.

```sh
ROUND_ID="paste-the-round-id"
uv run python -m multi_agent --data-dir "$DATA" show "$ROUND_ID" --history
```

## Check the evidence before accepting

Start with the exact commit and the original goal. Check that each critical requirement has a test or a concrete observation that would fail on a plausible wrong patch. For example, an assertion that accepts both `ready` and `draft` cannot establish which one the user will see. Inspect boundary cases and the assertions behind any extra checks. Record remaining uncertainty before deciding.

| Workflow | What to check |
| --- | --- |
| Whole task | `delivery_verified` checks the delivered commit. Inspect `public_verification` and `independently_reviewed` separately. The combined `workflow_outcome` is `checks_and_review_passed` only when the current evidence agrees. Read `workflow_note` if it remains open. |
| Direct stage | Review the current task and test attempt. Retry missing seats while the source is current. For an incomplete execution receipt, start a new review. Earlier assessments stay in history. If `unresolved_confirmation_review_id` is present, open the named review before proceeding. |
| Delegated integration | Check the current target and candidate, the latest test attempt, registered observations, outstanding confirmations and review. `current_eligible` describes the current decision. A retest on the same commit needs fresh review. If required checks changed, update the plan and supply the missing evidence before review. |

A current, qualified integration review can satisfy a prerequisite before manual acceptance. If the target advances, only a matching acceptance receipt can preserve that proof for the original candidate. Its test and review must still verify. A superseded integration cannot supply that proof. Creating an integration and recording acceptance both leave merging to a separate Git operation.

The acceptance prompt identifies the candidate and test attempt. If it warns about missing coverage, cancel and compare each frozen condition with a test assertion. An ordinary review can still authorize acceptance when the tests allow a wrong result.

After a plan change, compare the integration's current `acceptance_evidence` with the last review's original packet and plan, when available. Check `source_current` and `current_eligible` before using a verdict. Historical observations cannot satisfy the new plan on their own.

Use the CLI to require evidence for individual conditions. Before review, link scenarios to the frozen conditions with `integration register-acceptance` and a candidate-specific `--plan`. Supply observations to `integration review` with `--behavior-evidence`. If you have no plan yet, `--require-acceptance-evidence` registers an empty one and leaves missing coverage unresolved even if the reviewer approves. A review can start model work.

Before the first review and after a retest, `integration show` lists the registered plan with no credit for previous measurements. The latest review retains its own frozen input. Use `--history` to see older rounds as well. The web review button can start model work without submitting new observations. Supply the results for this attempt with `integration review --behavior-evidence`.

If two probes both report a check named `status`, give their plan scenarios distinct IDs. For example, use `"id": "api-status", "check_name": "status"` with the API probe's `probe_sha256` and `expected`. Use a different ID for the other probe. Reviewers refer to the IDs. Keep the original name in each probe's output. A probe and check name can identify only one scenario. Omitting `check_name` uses the ID as before. Upgrade all readers before using this optional field.

If a prior review already checked registered evidence, extend the plan and use `--supplement-acceptance PRIOR_ROUND` with `--behavior-evidence FILE` for new measurements. The integration, members, candidate and test evidence must still match. If the prior review had no registration, start a new review after registering the plan. See the [worked example](../tests/unit/test_integration_acceptance_criteria.py).

Changing the registration or repeating the tests does not clear a failed or unverified behavior packet. If an expectation was wrong, run `integration review` with `--supersede-behavior-evidence PRIOR_ROUND` and `--behavior-evidence FILE`. The new measurements must cover the current plan. Include an `amendment` with the latest `prior_round`, its `prior_snapshot`, a `reason` and a nonempty `sources` list. Give each source a `label`, a `quote` and its lowercase `sha256`. Check the quoted requirement yourself. After a retest, review the new attempt before citing that round.

When combining registered probe results, keep each execution's `probe_sha256` and output digest together. Put that output's complete `checks` in its component, or use a `repair_check_slice` with a start index and an exclusive end index into the parent checks. Use ordered, nonoverlapping slices. Each check belongs to its original execution, including its input and any repeated rows. Putting all the right rows in the combined list is insufficient if a component assigns them to another probe.

A rebase can change the commit while leaving the files and members unchanged. Rerun outstanding checks on the **new commit**. An earlier result cannot be transferred. If you see `unresolved_behavior_integration_id` and `unresolved_behavior_round_id`, inspect that review. Check the most recent registered plan as well. A scenario added after the last review, or before the first one, has no review of its own yet.

Register every unmeasured or failed scenario against its original criterion, with the same name, probe and expectation. Include scenarios omitted from the earlier probe output. Keep the original selectors and inputs, including file paths and selected tests. For a combined packet identify the checks for each probe. An unmeasured extra case on a successful probe can remain optional if neither the probe nor the case is required. Supply the new measurements with `integration review --behavior-evidence FILE`. If you have already attached a different result to this commit, use the amendment procedure above.

If you find that a registered expectation was mistaken, check the original requirement **before registering the new commit**. A registration can only be extended. Keep the criterion, scenario and probe, and register the correct expectation on the new commit. First reproduce the original failure on that commit. Then cite that local review and snapshot in a documented correction. Repeat the same check with the same input and observed result, changing only the expectation and its verdict. A different input or an unrelated success cannot resolve the original failure.

Repeating a delegated stage can create a new integration ID. If the complete set of tasks, their versions, the baseline and the resulting files are identical, any outstanding checks still apply. Changing the branch name or the order of members does not clear them. This also applies if both integrations were rebased from the stage to the same new baseline. You still need the current candidate's tests and review. Explicitly required probes remain required through a rebase, even if files change. Existing acceptance receipts keep their original scope.

The same work can also have an outstanding cross-confirmation. Repeating a delegated stage cannot clear it. The workbench checks confirmations on matching file trees across the related integrations, including their explicit rebuilds. All required seats must finish and agree on every requested finding. Two rebuilds may first match after a receipt was issued. A dispute about that same tree then applies across both histories. It does not transfer passing tests, measurements or approvals between them. If an objection arrives after acceptance, the original receipt stays in history. A new or rechecked dependency still needs the outstanding confirmation resolved. Unrelated tasks that happen to produce identical files do not share this requirement.

Use `integration show ID --database DB --history` to investigate older decisions. If the latest review has an `unresolved_behavior_round_id`, inspect that earlier round. Set `ID` to the integration ID. For a workspace using the default database, use the absolute data directory already assigned to `DATA`.

```sh
DB="$DATA/reviews.sqlite3"
uv run python -m multi_agent --data-dir "$DATA" integration show "$ID" --database "$DB" --history
```

For an unaccepted candidate, run `integration review ID --database DB --repository REPO --directory NEW_DIR --no-auto-rework` without new observations. This starts a new review. Check your provider budget first. The review can incur charges even with `--no-auto-rework`. If `repeat_amendment` is true, the previous execution could not be verified. On the same test and unchanged input, the new review uses the exact amendment snapshot. Otherwise it can restore the missing packet. Check the resulting round and any remaining failures before proceeding. Fix the behavior on a new candidate or correct a mistaken expectation as above.

Choose a fresh name for `NEW_DIR` in the same directory as the database, outside the target worktrees and Git metadata. Do not create the directory yourself. With the default database above, start the new review with this command.

```sh
NEW_DIR="$DATA/review-$(uuidgen)"
uv run python -m multi_agent --data-dir "$DATA" integration review "$ID" \
  --database "$DB" --repository "$REPO" --directory "$NEW_DIR" --no-auto-rework
```

An existing receipt stays in the history. If an earlier failure remains unresolved, the receipt cannot qualify the integration for a later stage. Recheck affected downstream work already started and verify a corrected candidate before relying on it.

An incomplete direct review cannot authorize a handoff. Starting cross-confirmation suspends earlier approvals on that test while the request is open. Retry the missing seats on the original confirmation. If a seat failed without submitting an opinion, a complete independent review started after the request can still qualify. After a retest, review the new test result. A late response to an older review keeps its original request order.

An agreement confirms the original blocking finding. It does not certify a fix. A submitted cross-confirmation that disputes, questions or omits a blocking finding requires human judgement. Repeating the review or tests on the same implementation and commit does not clear it. Discussion notes preserve the original verdict and cannot authorize rework or release a dependent stage.

For a completed integration, keep its [acceptance receipt](../src/multi_agent/core/integration_verification.py). The receipt ties the target and candidate to `test_attempt`, `test_evidence_hash`, `review_round_id`, `snapshot_id` and `review_checkpoint_hash`. Reopening that receipt shows what was accepted then. Verify the current target again before a separate Git merge.

### Finish a missing integration confirmation

A tested integration may still be waiting on another review of the same files. Follow the unresolved cross-confirmation link to inspect the original seats. The optional `unresolved_confirmation_round_id` in `integration show` identifies the confirmation itself, even on a rebuild with no reviews yet.

Before retesting or changing the plan, use `integration retry-review` on the confirmation round. If a retest, registration change or target move has already made that round historical, inspect `integration show` with `--history` and the original confirmation. Use the original integration ID and the child confirmation ID for `CHILD`. Check the failed seat key and its last attempt number. For an unstarted seat use 0. This command can start a model call.

```sh
uv run python -m multi_agent --data-dir "$DATA" integration retry-review "$ID" \
  --database "$DB" --repository "$REPO" --review "$CHILD" \
  --historical-confirmation --seat seat-2 --expected-attempt 1
```

Replace the example seat and number with the ones you checked. Only the last review's original confirmation can be resumed. The pinned candidate, original test files, review directory and completed seats must still verify. Check that a previous process has stopped before considering `--recover`. It cannot override an unconfirmed completion.

Exit 1 with `historical_confirmation: true` means the old review cannot authorize delivery. Inspect `confirmation.seats` to see whether the seat finished. This operation never starts rework. Resolve any dispute, then obtain a fresh review of the current evidence. If the target moved, rebuild and test on the new target.

## Inspect a run through HTTP

Use the printed service URL as the origin. A job ID identifies one command invocation. The IDs listed in the job's `resources` lead to durable project, review or task records.

| Request | Use |
| --- | --- |
| `GET /api/workspace` | Read the repository, branch, HEAD, model choices and available rules. |
| `POST /api/jobs` | Submit an action with a JSON body containing `action` and `args`. HTTP 202 returns a job ID. |
| `GET /api/jobs/{job_id}` | Poll the state and inspect the exit code, result, error and linked resources. |
| `GET /api/jobs/{job_id}/activity` | Check live progress and available recovery actions. |
| `GET /api/resources/{kind}/{id}` | Reopen a domain record and locate available artifacts. |
| `GET /api/diffs/snapshot/{snapshot_id}` | Read the frozen patch used by a particular review. |
| `GET /api/artifacts/{artifact_id}?offset=0&limit=4096` | Read a page of a registered log. The response includes the next byte offset and the SHA-256 of the complete artifact. |

For example, `curl "$ORIGIN/api/workspace"` returns the same workspace data the browser receives when `ORIGIN` is set to the printed URL. [Recorded HTTP requests and responses](web-api/samples/README.md)

### Recover an unknown submission

If the browser loses the response, check the job list. To recover an unconfirmed submission, repeat the same action with unchanged inputs in the same tab. The browser waits for that explicit action. With tab storage available, it retains the pending request fingerprint and a random key across reloads. A new tab, different inputs or a fresh submission after confirmation can start a new job.

HTTP clients can send one optional `Idempotency-Key` header on `POST /api/jobs`. Generate a fresh random key for each intended action. Use 1–128 ASCII letters, digits, dots, underscores or hyphens. Reuse the key only with the same action and JSON arguments. Reordering object fields is fine.

* Repeating a recorded request returns the original HTTP 202 receipt, including the original job ID and `queued`, even after a service restart with the same saved state. Use `GET /api/jobs/{job_id}` for the current state and its `/activity` endpoint for recovery options.
* A different request with a recorded key returns HTTP 409 with `idempotency_conflict`. A `busy` response identifies an active job. Inspect it before deciding whether to submit another command.
* Without a key, the service cannot identify a repeated request after a lost response. [Receipt tests](../tests/unit/test_web_job_receipts.py)

## Open a read-only archive

Start a separate service with the original target repository, a sealed database, and a fresh private data directory. Keep any associated WAL alongside the database. Open the printed URL and choose the record type and ID in the archive view. Log content is available when the associated evidence files are accessible.

```sh
uv run python -m multi_agent.web --repository "$REPO" \
  --data-dir "$HOME/.local/share/multi-agents/archive-view" \
  --read-only-database /absolute/path/to/reviews.sqlite3 --port 0
```
