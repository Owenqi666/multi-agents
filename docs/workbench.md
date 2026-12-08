# Running the workbench on a project

Start in the workbench source checkout. The [root README](../README.md#quick-start) covers installation. The [offline demo](../frontend/README.md) runs without provider credentials. For live runs, the Codex isolation profile is pinned to Codex CLI 0.169.0, and the Claude implementation adapter checks Claude Code 2.1.325. Use the local login for each provider you select. The checked-in [protocol snapshots](../protocol/) correspond to these versions.

## Set the project rules

In the **target project**, create `.multi-agent/rules.yaml`. This example is for a Python project whose tests use `unittest`. It sends changes under `frontend/` to Claude and uses Codex as the default for other paths.

```yaml
version: 1
commands:
  unit:
    executable: python3
    args: ["-m", "unittest", "discover", "-s", "tests"]
protected_paths: [".multi-agent/**", "tests/**"]
implementation:
  - paths: ["frontend/**"]
    provider: claude-code
    default_model: claude-sonnet-5-5
    default_effort: medium
default_implementation:
  provider: codex
  default_model: gpt-6.2-sol
  default_effort: medium
```

Use commands that work in a fresh checkout of your project, and select models available to your account. A task refers to each command by its registered name, such as `unit`. Arguments are passed separately to the executable. Paths under `protected_paths` are outside the implementation scope. Here that includes the test suite and the rules themselves.

Commit the file on the branch you will use as the project baseline. Planning and dispatch read that commit's Git object, so tasks keep the same rules when retried. [Rules reader](../src/multi_agent/cli/task_inputs.py)

## Start the service

From the workbench source checkout, point the service at the **target repository** and a private data directory outside that repository and its worktrees.

```sh
REPO="/absolute/path/to/your-project"
DATA="$HOME/.local/share/multi-agents/my-project"
uv run python -m multi_agent.web --repository "$REPO" --data-dir "$DATA" --port 0
```

Open the loopback URL printed by the process. The service serves the built frontend and API from the same origin. Choose a goal and baseline in the browser. You can assign the entire goal to an owner or generate a plan and claim its stages. If a test needs an executable outside the default search directories, use `--tool-directory` at startup. Additional system runtime files can be made available with `--runtime-read-path`. Both options can be repeated.

## Run a whole task with an owner

After confirming a goal, open **Open whole-task workspace** from the project or its plan. Select an implementation model, a different reviewer and a time limit. Select a support advisor if you want the owner to be able to ask a focused question. **Run whole-task workflow** can start before a project plan exists. The stage and delegated-card controls remain available on the plan.

The owner works in a managed checkout and publishes a Git commit for each explicit whole-task delivery. A request for help can carry a work-in-progress checkpoint. The owner resumes from that checkpoint with the advisor's answer. The workbench runs the public commands frozen at the original goal baseline against a delivered candidate. The reviewer receives that candidate and the test record. Findings and failed checks go back to the same owner for revision. The goal page shows the candidate SHA, host test results and independent assessment separately. You can inspect the complete patch with `git diff BASELINE CANDIDATE`. Accepting or merging the change is a separate decision.

The CLI runs the same workflow. The default time limit is 60 minutes. The CLI accepts seconds.

```sh
uv run python -m multi_agent --data-dir "$DATA" project owner work "$GOAL_ID" \
  --implementation codex gpt-6.2-sol high \
  --seat codex gpt-6.1-terra high \
  --advisor claude claude-fable-5-2 high \
  --timeout 3600
uv run python -m multi_agent --data-dir "$DATA" project owner show "$GOAL_ID"
```

Use `project owner run` to run only implementation and `project owner review` to request an independent assessment of a particular candidate. You can add feedback from a file with `--feedback`. A test environment failure or missing registered command leaves public verification open. The candidate and its review remain available by goal ID.

New benchmark registrations select the whole-task owner for W. The registered owner, advisor and reviewer are Sol, Fable and Terra respectively, all at high effort. The benchmark runs the frozen public check, records any unsigned deliverable before the cutoff, and scores that exact patch with the official grader. Previously registered staged runs keep their original protocol and results.

## Choose who splits a stage and implements its cards

| Stage selection | Who drafts the cards | Who implements |
| --- | --- | --- |
| Direct | Sol drafts one card | The same Sol implements it |
| Delegate, three tiers | Sol or Opus | Terra or Sonnet, selected per leaf |
| Delegate, two tiers | Astra or Fable | Sol or Opus, selected per leaf |

Project advice and planning are separate choices. A Fable plan or a consultation with both Fable and Astra can feed either delegated topology. Each leaf's implementation must also satisfy its committed repository rules. For example, to allow the same frontend scope to use either Sonnet or Opus, add both exact model IDs to `allowed_models` under its `claude-code` rule before freezing the baseline.

To have Fable split a stage and Opus implement a leaf, use the stage and card IDs returned by the preceding command.

```sh
uv run python -m multi_agent --data-dir "$DATA" project stage start "$PLAN_ID" "$STAGE_ID" \
  --mode delegate --topology two-tier --splitter claude claude-fable-5-2 high
uv run python -m multi_agent --data-dir "$DATA" project stage leaf "$STAGE_RUN_ID" "$CARD_ID" \
  --implementation claude-code claude-opus-5-5 high
```

Omitting the topology selects three tiers on a new delegated stage. Its default splitter is Sol. The two-tier default splitter is Fable. By default, Sol reviews cards drafted by a Claude splitter, and Opus reviews cards drafted by a Codex splitter. An explicit `--card-review PROVIDER MODEL EFFORT` must use a different model from the splitter. The established `--sol MODEL EFFORT` option is available for Sol stages. Both delegated modes support review-only claims, subsequent single or batch implementation, and integration of the verified candidates.

For HTTP clients, `project.stage.start` takes `mode: "delegate"`, `topology` and a `splitter` object with `provider`, `model` and `effort`. A `project.stage.leaf` request supplies an `implementation` object. Claude planning requests use provider `claude`, and Claude implementation requests use `claude-code`. Stage detail and list responses recover the topology from the frozen splitter. To repeat a delegated start, send the same plan ID, stage ID and `mode: "delegate"`. The saved claim supplies any omitted topology, splitter and reviewer. A conflicting choice returns HTTP 409.

### Continue a plan in a separate repository

Start with a consistent copy of the project database in the new data directory and a separate Git clone containing the original baseline and candidate objects. The CLI creates a linked goal and plan for the clone. The original goal text, plan document and planning evidence remain available through `source_plan_id`. Repeating the command for the same source and checkout returns the existing continuation.

```sh
uv run python -m multi_agent --data-dir "$NEW_DATA" project continue "$SOURCE_PLAN" --repo "$NEW_REPO"
uv run python -m multi_agent --data-dir "$NEW_DATA" project stage inherit-acceptance \
  "$CONTINUATION_PLAN" "$ACCEPTED_STAGE" --source-database "$SOURCE_DB"
```

The second command reopens a delegated stage in its original execution layout. Run it with the same workbench test-isolation policy used for the source. It verifies the tests and independent review, compares both copies of the stored acceptance, and checks the candidate tree in the new clone. Subsequent stages can use that proof as a prerequisite. The stage and acceptance keep their original identifiers.


### Run a read-only audit with external artifacts

Select **只读核查：将产物写入阶段专属的仓外目录** when claiming a delegated stage that produces a scanner, inventory or audit report. The CLI equivalent is `project stage start "$PLAN_ID" "$STAGE_ID" --mode delegate --stage-scratch`. HTTP clients set `stage_scratch` to `true` on the initial `project.stage.start`. The workbench allocates a private directory next to its database and freezes its identity with the stage. A repeated start or resume uses the same allocation.

Each card declares `"write_scope_root": "stage_scratch"` and concrete output names such as `"write_scope": ["scan.py", "reports/ledger.md"]`. Names are relative to the leaf’s assigned directory. The stage uses the frozen rules’ `default_implementation` for executor eligibility. Projected cards go through independent review using the frozen repository source. A review-only claim creates no output files.

```sh
uv run python -m multi_agent --data-dir "$DATA" project stage leaf "$STAGE_RUN_ID" "$CARD_ID" \
  --implementation claude-code claude-sonnet-5-5 high --review-only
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

When a leaf reviewer returns `needs_revision`, select **按审卡意见修订** on the stage page, or run the following command.

```sh
uv run python -m multi_agent --data-dir "$DATA" project stage leaf \
  "$STAGE_RUN_ID" "$CARD_ID" --revise --review-only
```

The original splitter receives the rejected card, the blocking issues and the source tree the reviewer saw, including completed dependencies. It can revise the card's instructions and acceptance criteria within its existing file scope and dependencies. The original reviewer checks the replacement before implementation. Each card gets one correction. The stage retains completed siblings and earlier stage acceptances. The page stops after review so you can inspect the replacement. The benchmark driver proceeds to implementation when the reviewer accepts it. The leaf's `leaf_revision` record links the rejection to the corrective split, including when the second review still requires changes.

## Choose the first implementation handoff

Fable and Astra assign implementation to the middle tier (Sol or Opus). To use Terra or Sonnet under a top-tier project planner, choose a three-tier delegated stage and let Sol or Opus split the stage into leaf cards. For an ordinary card the host checks its frozen drafter. For a delegated leaf it checks the splitter who drafted that leaf. This restriction applies to new implementation launches, including the repository default, manual requests and fallbacks. For a known top-tier drafter, use an identifiable executor model. Opaque names such as `default` require an explicit model choice with a known tier. Review seats are selected independently. Historical attempts retain their original evidence.

The workbench resolves the implementation model under the frozen repository rules before choosing the handoff. Six of the 19 supported catalog routes use v2 by default. Each entry matches the verified card source and the exact planner and implementation model IDs.

| Frozen card source | Planner → selected implementer | Basis recorded in history |
| --- | --- | --- |
| Ordinary | Opus 5.5 → Sonnet 5.5 | Two independent cards, `auto_opus_sonnet` |
| Ordinary | Fable 5.2 → Sol 6.2, Opus 5.5 → Opus 5.5, Opus 5.5 → Terra 6.1 | Provisional from one paired card per route, `auto_single_card_v2` |
| Two-tier delegated leaf | Astra 6.2 → Opus 5.5, Fable 5.2 → Sol 6.2 | Provisional from one paired card per route, `auto_single_card_v2` |

The remaining 13 supported routes use v1. An unreported upstream model preserves the verified planning request. A recognized contradictory model report selects v1. These rules apply at supported effort levels. The adopted routes were measured at high effort. Archived launches retain the effective version and selection evidence that they recorded.

Use the **Implementation handoff** control to request Automatic, v1 or v2. The same choices are available with `--implementation-template` on `task run`, `task run-batch`, a direct `project stage start`, or a one-click `project stage leaf`. Omitting the option requests automatic selection. Existing explicit names `implementation-managed-v1` and `implementation-handoff-v2` remain valid. A direct stage saves its preference when claimed. A review-only delegated claim defers this choice until first implementation.

A batch resolves each card separately. To override two reviewed cards in the same batch, add `--leaf-template "$PLAN_A" v1 --leaf-template "$PLAN_B" v2` to the batch command. For HTTP jobs use `implementation_template` for a common preference and `implementation_templates` for a mapping keyed by the planning run IDs in that batch. A per-card choice takes precedence over the common preference.

The attempt history records the concrete `prompt_template_version`, its selection reason, the frozen planning source and the dispatch decision. An ordinary retry keeps the first recorded template. A formally authorized rework uses its own rework template. Historical attempts retain the versions and evidence originally sealed. [Live comparison and decision table](model-handoff-routing.md)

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
  --seat codex gpt-6.2-sol high --seat claude claude-opus-5-5 high
```

The final command starts two live reviewer sessions. Supply just one `--seat` for a single review. Replace the sample models and effort levels as needed. Use the returned `round_id` with `show` to read the assessment, attempts and available evidence. With `retry`, the same snapshot and seats are reused for failed or unstarted attempts.

```sh
ROUND_ID="paste-the-round-id"
uv run python -m multi_agent --data-dir "$DATA" show "$ROUND_ID" --history
```

## Inspect a run through HTTP

Use the printed service URL as the origin. A job ID identifies one command invocation. The IDs listed in the job's `resources` lead to durable project, review or task records.

| Request | Use |
| --- | --- |
| `GET /api/workspace` | Read the repository, branch, HEAD, model choices and available rules. |
| `POST /api/jobs` | Submit an action with a JSON body containing `action` and `args`. HTTP 202 returns a job ID. |
| `GET /api/jobs/{job_id}` | Poll the state and inspect the exit code, result, error and linked resources. |
| `GET /api/resources/{kind}/{id}` | Reopen a domain record and locate available artifacts. |
| `GET /api/diffs/snapshot/{snapshot_id}` | Read the frozen patch used by a particular review. |
| `GET /api/artifacts/{artifact_id}?offset=0&limit=4096` | Read a page of a registered log. The response includes the next byte offset and the SHA-256 of the complete artifact. |

For example, `curl "$ORIGIN/api/workspace"` returns the same workspace data the browser receives when `ORIGIN` is set to the printed URL. [Recorded HTTP requests and responses](web-api/samples/README.md)

## Open a read-only archive

Start a separate service with the original target repository, a sealed database, and a fresh private data directory. Keep any associated WAL alongside the database. Open the printed URL and choose the record type and ID in the archive view. Log content is available when the associated evidence files are accessible.

```sh
uv run python -m multi_agent.web --repository "$REPO" \
  --data-dir "$HOME/.local/share/multi-agents/archive-view" \
  --read-only-database /absolute/path/to/reviews.sqlite3 --port 0
```
