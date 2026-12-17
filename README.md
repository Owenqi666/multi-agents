# Multi-agents

Multi-agents is a local macOS workbench for building and reviewing software with Codex. Live roles use `gpt-6.3-astra` at `ultra` effort. Planning, implementation and review run in independent sessions. Each reviewer sees a frozen copy of the change, its requirements, and any available test evidence. You can trace a finding back to the code the reviewer saw.

You can plan a multi-stage project, start with a single task, or review existing work by choosing two Git commits or pasting a patch. Each instance serves one user and one repository. The interface is available in English and Chinese.

[Try the offline demo](#explore-the-recorded-demo) · [Run on your own repository](#run-against-your-own-repository) · [Whole-task workflow release](#whole-task-workflow-release)

## Whole-task workflow release

This checkout uses the Astra workflow. The following tag, demo and scores describe the earlier multi-provider release. The public baseline is tagged `workflow-v1.0.0-rc.1-public.1`. To use that exact version, run `git switch --detach workflow-v1.0.0-rc.1-public.1` after cloning. The tag versions the workflow independently of the Python package.

From a confirmed goal, choose **Open whole-task workspace**, set the time budget and optional advisor, then choose **Run whole-task workflow**. The owner delivers a Git commit. The host runs public checks against that commit, and review findings go back to the same owner. The workspace shows the candidate commit, test results and review decision. To inspect the full patch, [compare the baseline and candidate in your target repository](docs/workbench.md#run-a-whole-task-with-an-owner). For staged projects, the workbench can choose the implementation handoff format automatically or use your v1/v2 override. [Whole-task UI and CLI](docs/workbench.md#run-a-whole-task-with-an-owner) · [Handoff selection](docs/workbench.md#choose-the-first-implementation-handoff)

Two previously seen FeatureBench tasks received targeted follow-up work before independent CPU grading. These scores describe the delivered patches. Performance on new tasks under a matched budget remains open.

| Task | Official target tests | Official preservation tests | Official result |
| --- | ---: | ---: | --- |
| D01 | 18/18 | 101/101 scored | Solved |
| D02 | 22/29 | 66/78 | Unresolved |

D01 had six additional skips outside the scored denominator. D02's twelve preservation errors also occurred on the baseline. The [independent-review preview](https://github.com/Owenqi666/multi-agents/tree/codex/workflow-review-preview) exposes the exact test assertions to the reviewer and lets it request a boundary check. In a D02 replay the reviewer signed the original patch after a passing scalar check. All 107 official test outcomes matched the preceding replay. [Evaluation method](docs/featurebench.md)

## Follow a change from request to acceptance

The recorded demo fixes the backend value at `AMOUNT = 1`. The scripted reviewer expects `ready`, but the candidate still displays `draft`. The test accepts both values, so the command passes.

1. **Plan and implement.** Repository rules assign the backend to Codex and the frontend to Claude Code. The planner schedules the frontend after the backend. Independent tasks can run in separate Git worktrees. The home inbox links to stages, tasks, and reviews that need your attention.
2. **Test and review.** One or two independent reviewers inspect the tested candidate. In the demo, a reviewer flags `draft` and links to `frontend/status.js:1`. You can record your judgment, ask that reviewer a question about the frozen snapshot, or start a repair task linked to the finding.
3. **Repair and deliver.** A verified blocker traced to one task can trigger one repair cycle, followed by a full retest and a fresh review. When you accept the revised candidate, you get a receipt and can copy a Chinese Markdown summary with the commit, tests, and review. Merging is a separate Git operation. [Browser regression](frontend/e2e/rework.spec.ts)

<a href="docs/images/workbench.png"><img src="docs/images/workbench.png" alt="Two reviewers link findings to lines in the same frozen patch" width="640"></a>

*Two independent reviews of a frozen patch, captured in Chromium with scripted model responses.*

Before accepting, compare the requested behavior with the assertions the reviewer saw. For this demo, assert `ready` for the supplied input. If a real project also needs a fallback for a missing value, test that case separately. The recording only exercises the fixed input. A passing command and an approving review can both miss the same requirement. [How to read the evidence](docs/workbench.md#check-the-evidence-before-accepting)

## How a browser action reaches a model

| Layer | Design |
| --- | --- |
| React and TypeScript | Implementation and reviewer follow-ups use `POST /api/jobs`. The service returns HTTP 202 and the browser polls by job ID. A human decision on a finding goes to `POST /api/reviews/{id}/decisions`, which returns HTTP 201 with the saved decision. [Typed client](frontend/src/api/client.ts) |
| Python service and CLI | One loopback service serves the UI and API. It translates jobs into Python CLI invocations, owns the subprocess, and records its exit status. Codex communicates through its local App Server over JSON-RPC. The legacy adapter can still interpret Claude Code sessions. [Job controller](src/multi_agent/web/jobs.py) · [Provider adapters](src/multi_agent/adapters/runtime.py) |
| Git and SQLite | The workbench checks each candidate diff against the task's allowed paths before integration. SQLite records review attempts transactionally, so a late reply stays attached to its original attempt. At acceptance the service rechecks the candidate and target refs. [Candidate checks](src/multi_agent/cli/task_candidates.py) · [State transitions](src/multi_agent/core/transitions.py) · [Acceptance checks](src/multi_agent/cli/integration_verification.py) |

The job page shows each reviewer's progress. After an interruption, you can retry just the missing reviewers on the same snapshot once recovery is available. An eligible task test can run again on the same candidate under the original conditions. Earlier reviews stay attached to the test run they examined. You can reopen historical runs in a read-only archive. [Archive guide](docs/workbench.md#open-a-read-only-archive)

## Quick start

### Explore the recorded demo

Use Node.js 24.15 or later in the 24.x series with Corepack. The frontend pins pnpm 10.34.9.

```sh
git clone https://github.com/Owenqi666/multi-agents.git
cd multi-agents
(cd frontend && corepack pnpm install --frozen-lockfile && corepack pnpm mock)
```

Open the URL printed by Vite. The default scenario ends in acceptance. Append `?mock=rework` to inspect the missed requirement and its repair. Form submissions replay recorded outcomes. The demo runs entirely in the browser without a Python service or provider login. [All four scenarios](docs/web-api/samples/README.md)

### Run against your own repository

Install Git, Python 3.12 or later, uv, and the Node.js toolchain above. Sign in to Codex with access to `gpt-6.3-astra` and `ultra`. The workbench prefers the bundled macOS Codex CLI **0.177.3**. It also recognizes the original **0.169.0** protocol, whose model catalog can lack Astra. Supply `--codex-bin /path/to/codex` to choose an audited executable. Missing model access blocks the run. No Claude login is required for the current workflow.

From the workbench source checkout, point the service at a Git repository with at least one commit and a private data directory outside that repository and its worktrees.

```sh
uv sync --frozen
(cd frontend && corepack pnpm install --frozen-lockfile && corepack pnpm build)

REPO="/absolute/path/to/your-project"
DATA="$HOME/.local/share/multi-agents/my-project"
uv run python -m multi_agent.web --repository "$REPO" --data-dir "$DATA" --port 0
```

Open the printed URL. On **New goal**, check provider login status, inspect the rules and registered test commands for your chosen baseline, or copy a rules template. Commit your rules to `.multi-agent/rules.yaml` on that baseline. The setup check lists the commands. The first test run checks whether they execute in the test environment. [Project setup guide](docs/workbench.md#set-the-project-rules)

For an end-to-end change, confirm the goal and open its **whole-task workspace**. Set a time limit for the owner and independent reviewer to implement, test and revise a cumulative patch. [Whole-task workflow](docs/workbench.md#run-a-whole-task-with-an-owner)

## Verification

To submit frozen candidate commits to an independent coding benchmark, use the [FeatureBench prediction exporter](docs/featurebench.md).

```sh
scripts/verify.sh
(cd frontend && corepack pnpm run check)
(cd frontend && corepack pnpm run build)
(cd frontend && corepack pnpm exec playwright install chromium && corepack pnpm run e2e)
```

The Python checks cover linting, formatting, types, unit tests, and event replay. The frontend checks cover types, linting, and component tests. Chromium exercises the local service, CLI, Git, and SQLite with scripted providers, including recovery after a hard stop and reopening an accepted change. [Python checks](scripts/verify.sh) · [Workbench browser tests](frontend/e2e/workbench.spec.ts)
