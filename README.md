# Agentic SDLC Orchestrator

Runs a software delivery workflow (requirements, then architecture, implementation, testing, documentation and release readiness) as a DAG of stages. Each stage is carried out by [Claude Code](https://claude.com/claude-code) running headlessly. The workflow is declared in YAML. The orchestrator stays deterministic around the agents: it decides what runs, what the agent may touch, what counts as done, and what happens when something goes wrong.

What it provides:

- **Declarative stages.** Each stage's agent role, prompt, allowed tools, dependencies and exit gates live in `workflows/sdlc.yaml`.
- **Staged, all-or-nothing output.** Every attempt works in a private staging folder. Nothing in the run's workspace changes until the policy check and exit gate pass.
- **Verifiable gates.** Gates check structure, run real commands such as compilers and test suites, and parse JSON, so they don't depend on what the agent says about its own work.
- **Recovery.** Failed attempts are retried with the failure fed back to the agent. Changing an upstream output re-runs everything after it. An agent can stop the run and explain why. A run can be stopped on its own, or every run with a kill switch; either cancels an agent call in progress. Agent attempts and checks have timeouts, and agent spend has budgets per stage and per run.
- **Every change has an author.** Each run's workspace is a git repository. Accepted stage output is committed by the orchestrator; a developer's commit to an artifact (a merged PR, a hand fix) is recorded with its author and re-runs whatever depends on it. Promotion never overwrites a change made while a stage ran. See [the design note](docs/design/developer-prs.md).
- **Code review through pull requests.** Stages marked `review: pr` don't commit to the run's branch: their output goes on a branch and a PR. Approval merges it; "changes requested" sends the review back to the agent, which pushes a revision. PRs live on a built-in local forge or on GitHub.
- **People as executors.** A stage marked `executor: human` is assigned to a person through an issue, with a brief, a branch and a due date. Each push is checked with the stage's exit gate; once it passes, the work is reviewed and merged as a PR. A blocked agent opens an issue asking for help, which closes itself once a fix gets the stage past the block.
- **Approval roles and separation of duties.** A gate can require a role, a number of distinct approvers, and approvers who weren't involved: not whoever wrote the request, committed to the work, or built or approved a stage it depends on. Refused, recorded and bypassed approvals are all in the audit log.
- **Human approval gates, lineage and a tamper-evident audit log**, all in SQLite. Each audit event is hash-chained to the one before, and each orchestrator commit records the chain's head, so an edited, removed or rewritten event shows up in `cli.py audit verify`.
- **Reliability metrics** from the audit log: success and first-pass rates, retry, fallback and rollback rates, failure causes, incidents and MTTR, and end-to-end latency split into agent time, approval waits and people's work, per run or across runs.

---

## Contents

- [Quick start](#quick-start)
- [The workflow DAG](#the-workflow-dag)
- [How a stage runs](#how-a-stage-runs)
- [Stage lifecycle](#stage-lifecycle)
- [Failure modes, walked through](#failure-modes-walked-through)
- [Workflow YAML reference](#workflow-yaml-reference)
- [CLI reference](#cli-reference)
- [Metrics and the audit log](#metrics-and-the-audit-log)
- [On-disk layout and state](#on-disk-layout-and-state)
- [Known limitations](#known-limitations)
- [Code map](#code-map)

---

## Quick start

Requirements: Python 3.9+ (developed on 3.13) and [uv](https://docs.astral.sh/uv/). Live runs also need the `claude` CLI, installed and signed in (tested with 2.1.353).

Run every command from the repository root. Paths such as `.orchestrator/` and `workflows/sdlc.yaml` are relative to it.

```bash
uv sync                                   # installs PyYAML into .venv

# Simulated end-to-end demo: no API calls. Shows retries, approval gates and
# upstream changes re-running later stages.
uv run python cli.py demo

# The same, with a stage done by a person (a threat model) and a blocked agent
# asking for help (workflows/sdlc-threat-model.yaml).
uv run python cli.py demo-people

# A live run with real Claude Code agents. It pauses at each approval gate.
uv run python cli.py run --live --run-id my-run \
  --request "Build an idempotent webhook ingestion API in Python 3 ..."
uv run python cli.py status  --run-id my-run
uv run python cli.py approve --live --run-id my-run --node architecture --approver ana
```

`sdlc.yaml` lists example people (`workflow.people`) and only lets them approve its gates (#16). Add yourself there with the roles you need, or pass `--approver` as one of them.

Without `--live`, stages are executed by `SimulatedClaudeExecutor`, which returns canned output for the stage IDs in `sdlc.yaml`.

### The example it built

[`examples/url-shortener-agentic`](examples/url-shortener-agentic) is the URL shortener built by the `urlshortener*.yaml` workflows. It's a git submodule: a separate repository, pinned here to one commit. The orchestrator runs without it. To get it too:

```bash
git clone --recurse-submodules https://github.com/natereed/agentic-sdlc-orchestration.git

# or, in a clone you already have:
git submodule update --init
```

Don't use the submodule as a run's workspace; use a separate clone.

To pin a newer version:

```bash
git submodule update --remote examples/url-shortener-agentic
git add examples/url-shortener-agentic    # then commit
```

### Tests

```bash
uv run python tests/run_all.py              # every check script, up to 4 at once (-j 1: one at a time)
uv run python tests/run_all.py pr approvals # just check_pr.py and check_approvals.py
uv run python tests/check_limits.py         # one script, with every check it makes
```

Each `tests/check_*.py` is a standalone script that prints `PASS`/`FAIL` per check and ends with `ALL PASS`; `run_all.py` exits 1 if any fails. They need no network or API access: agents are stand-in executors, and the GitHub and `claude` CLIs are stand-in scripts. Each builds its own temporary workspaces and state databases, so `.orchestrator/` is left alone. A full run takes a minute or two.

| Script | Covers |
|---|---|
| `check_staging.py` | Folder stages: retries in place, failed attempts never reach the workspace, hand edits re-run downstream |
| `check_external.py` | Developer commits recorded with their authors, uncommitted edits stop the run, a commit during a stage (#12, #13) |
| `check_pr.py` | Stages delivered as PRs on the local forge: reviews, fixups, rounds, conflicts, merges by people (#14) |
| `check_github.py` | The GitHub forge's git plumbing against a local bare remote, with a stand-in `gh` |
| `check_github_app.py` | Acting as a GitHub App against a stand-in API that verifies the JWTs: tokens, renewal, the bot identity, handing the token to `gh` and `git` without exposing it, config errors |
| `check_human.py` | Stages done by people and blocked-stage issues (#3, #15) |
| `check_failure.py` | Entry gates, fallback agents and rollback to the last good version (#2, #3a) |
| `check_limits.py` | Timeouts, stage and run budgets, stopping one run, the live executor's budget flag and cleanup (#9, #10) |
| `check_usage.py` | Pausing on a usage limit, and cost labels (#9) |
| `check_approvals.py` | Approval roles, approver counts and separation of duties, including the CLI (#16) |
| `check_audit.py` | The hash chain and its git anchors against each kind of tampering, concurrent writers, old databases; the metrics and `audit`/`metrics` commands |
| `check_extends.py` | `extends` lines: loading rules, each stage's own version, re-runs, developers' commits, rollback limits, a reviewed middle stage |
| `check_gates.py` | `{inputs_dir}` and `{workflow_dir}`, `requires` checks, `!` include patterns, the gate helpers in `workflows/gates/`, relative workspace paths, `urlshortener.yaml`'s contract and documentation gates, and that `urlshortener-brownfield.yaml` loads |
| `check_baseline.py` | Runs on an existing codebase: recording the starting commit, the read-only `baseline` input, earlier history not counted as outside changes or authorship, unusable starting points |
| `check_ambiguous.py` | Rehearses `urlshortener-ambiguous.yaml` up to the code, with its real gates: an incomplete decision, a choice that wasn't recommended, and a decision changed later |
| `check_status.py` | `cli.py` commands with the wrong workflow or an unknown run, or after stages were added or renamed |

---

## The workflow DAG

`workflows/sdlc.yaml` defines six stages. Independent stages run in parallel (`testing` and `documentation`), and stages marked with an approval gate pause for a human.

```mermaid
flowchart LR
    REQ[/"request.md<br/>run input"/]
    requirements["requirements<br/>requirements.md"]
    architecture{{"architecture<br/>architecture.md<br/>approval gate"}}
    implementation["implementation<br/>src/ folder"]
    testing["testing<br/>qa/ folder"]
    documentation["documentation<br/>README.md"]
    release{{"release_readiness<br/>release.json<br/>approval gate"}}

    REQ --> requirements --> architecture --> implementation
    implementation --> testing --> release
    implementation --> documentation --> release
    implementation -.->|"seed_from: read-only copy of src/ to test against"| testing

    classDef gate fill:#fff3cd,stroke:#b58900,color:#000
    class architecture,release gate
```

| Stage | Output | Exit gate (what "done" means) |
|---|---|---|
| `requirements` | `requirements.md` | At least 40 chars, and a line that *starts* with `FR-1` |
| `architecture` | `architecture.md` | A `## Trade-offs` heading, then human approval |
| `implementation` | `src/` (`**/*.py`) | `python -m compileall` succeeds on the staged folder |
| `testing` | `qa/` (new tests and `test_report.txt`) | The full suite passes when **the orchestrator** runs it, with no expected failures |
| `documentation` | `README.md` | At least 40 chars |
| `release_readiness` | `release.json` | Parses as JSON with `"ready": true` (a boolean), then human approval |

The run's request is not a stage. It is saved as `request.md` in the run workspace and given to every stage that has no dependencies.

---

## How a stage runs

Each stage gets a private area at `<run>/.staging/<stage>/`:

```
.staging/testing/
├── inputs/                  read-only snapshots of upstream outputs (the agent gets their paths)
│   └── implementation/…
└── work/                    the agent's working directory
```

```mermaid
flowchart TD
    A[Snapshot each input into inputs/, read-only] --> B[Reset work/ from this stage's last accepted output]
    B --> C[Attempt N: copy seed_from files into work/, read-only]
    C --> D["Run Claude Code in work/<br/>role, prompt, upstream file paths, --tools/--allowedTools"]
    D --> E{Reply contains<br/>STAGE-BLOCKED?}
    E -- yes --> F["Keep work/ in .blocked/STAGE/<br/>status FAILED, no retry"]
    E -- no --> G{Read-only seeded<br/>files unchanged?}
    G -- no --> R
    G -- yes --> H["Collect output<br/>file stage: the reply text<br/>folder stage: files matching include"]
    H --> I{Policy guard<br/>block_patterns}
    I -- violation --> R
    I -- ok --> J{Exit gate}
    J -- fail --> R
    J -- pass --> RV{review: pr?}
    RV -- yes --> PR["Commit to branch orchestrator/RUN/STAGE<br/>open or update its PR<br/>AWAITING_APPROVAL"]
    PR --> Z
    RV -- no --> CF{"Artifact committed to or edited<br/>since the stage started?"}
    CF -- yes --> ST["Discard output, STALE<br/>PROMOTE_CONFLICT; re-runs on top of the change"]
    CF -- no --> K["Promote output into the workspace and commit it<br/>COMPLETED, or AWAITING_APPROVAL"]
    R{Attempts left?} -- "yes: retry with the<br/>failure as feedback" --> C
    R -- "no, but a fallback agent is set:<br/>its attempts, same checks" --> C
    R -- no --> L["ROLLED_BACK; rollback settings<br/>run once no stage is running"]
    K --> Z[Delete .staging/STAGE/]
    F --> Z
    L --> Z
    ST --> Z
```

Key properties:

- **Two kinds of artifact.**
  - **File stages** (`artifact: x.md`): the agent's final reply *is* the file's contents.
  - **Folder stages** (`artifact_dir: src`): the agent writes files with its tools, and the reply is only a summary, recorded in lineage.
- **Promotion is the only write to the workspace.** A folder is built beside its target and swapped in with renames, so it is never half-written. A failed attempt never touches accepted output. Each promotion is a git commit by `SDLC Orchestrator`, with `Orchestrator-Run` and `Orchestrator-Stage` trailers; its SHA is the stage's `checkpoint_ref`, and is stored in lineage and approval events.
- **Retries keep their work.** `work/` persists across attempts, so the agent fixes its previous files in place instead of starting over.
- **Inputs are passed by path, not content.** The prompt lists each upstream file. The agent `Read`s what it needs from `inputs/`, which is granted with `--add-dir`. Snapshots are taken when the stage starts, so a stage sees exactly the version recorded in its lineage.
- **Outputs are hashed for change detection.** A folder's output is turned into one canonical text: its files sorted by relative path, each with a path header. That text is hashed for lineage and change detection, scanned by the policy guard, and checked by the exit gate. Build by-products such as `__pycache__` and `*.pyc` are left out.

---

## Stage lifecycle

```mermaid
stateDiagram-v2
    [*] --> PENDING
    PENDING --> RUNNING: dependencies COMPLETED
    STALE --> RUNNING: dependencies COMPLETED
    PENDING --> AWAITING_HUMAN: executor human, dependencies COMPLETED
    AWAITING_HUMAN --> AWAITING_APPROVAL: a push to its branch passes the checks
    AWAITING_APPROVAL --> AWAITING_HUMAN: a newer push fails the checks
    AWAITING_HUMAN --> FAILED: assignment issue closed
    AWAITING_HUMAN --> STALE: inputs changed, changes requested, or cli.py rerun
    STALE --> AWAITING_HUMAN: executor human (the issue says why)

    RUNNING --> COMPLETED: gates pass
    RUNNING --> AWAITING_APPROVAL: gates pass, requires_hitl
    AWAITING_APPROVAL --> COMPLETED: cli.py approve, or its PR approved and merged
    AWAITING_APPROVAL --> STALE: PR changes requested, or PR can't merge
    AWAITING_APPROVAL --> FAILED: PR closed, or review rounds exhausted

    RUNNING --> RUNNING: gate failed, retry with feedback
    RUNNING --> FAILED: STAGE-BLOCKED
    PENDING --> FAILED: entry gate failed
    STALE --> FAILED: entry gate failed
    RUNNING --> ROLLED_BACK: every attempt failed, fallback included
    ROLLED_BACK --> COMPLETED: rollback to last_good restored it
    STALE --> COMPLETED: restored by another stage's rollback
    RUNNING --> STALE: run stopped, SAFE_STOP, run budget used up, or a crash
    RUNNING --> ROLLED_BACK: stage budget used up
    RUNNING --> STALE: artifact changed while running (PROMOTE_CONFLICT)

    COMPLETED --> STALE: upstream output changed, request changed, or cli.py rerun
    AWAITING_APPROVAL --> STALE: upstream output changed, or cli.py rerun
    FAILED --> STALE: upstream output changed, or cli.py rerun
    ROLLED_BACK --> STALE: upstream output changed, or cli.py rerun
```

`run` returns one of these states:

- `COMPLETED`: every stage is complete.
- `AWAITING_APPROVAL`: nothing can run until someone approves a gate.
- `AWAITING_HUMAN`: nothing can run until a person delivers an assigned stage, and no gate is waiting.
- `BLOCKED_OR_FAILED`: nothing can run and no gate is waiting, because a stage is `FAILED` or `ROLLED_BACK`.
- `BUDGET_EXCEEDED`: an agent stage is ready but the run has spent `workflow.limits.max_cost_usd`.
- `USAGE_LIMIT`: Claude's plan hit its usage limit, so the run is paused (#9).
- `HALTED`: the run was stopped (`stop --run-id`), or SAFE_STOP is on.

Upstream changes are checked whenever `run`, `approve` or `rerun` starts, and again before each round of stages. Developers' commits to artifacts are recorded first (#12); then each accepted output is compared with what's on disk. If an output changed, every stage after it becomes `STALE`, including stages that previously failed, since their inputs are now different.

`run` raises `UncommittedChanges` (the CLI exits with status 1) if an artifact has uncommitted edits, because they would have no author on record (#12).

---

## Failure modes, walked through

Each walkthrough covers what triggers the failure, what the engine does, the audit events recorded, and how to recover. Examples marked **(live)** come from the run `live-test-001`, which built the webhook service in the quick-start example.

### 1. An exit gate fails, then a retry fixes it

**Trigger:** the output doesn't meet the gate. For example, an architecture with no `## Trade-offs` section, or a `release.json` that isn't valid JSON.

1. The gate returns `(False, reason)` and the engine raises `Exit gate failed: <reason>`.
2. If attempts remain (`max_retries` + 1 in total), the engine records `NODE_RETRY` with the error and calls the agent again. The prompt then includes `PREVIOUS ATTEMPT FAILED VALIDATION: <reason>`. For folder stages, it also says the previous files are still there to fix.
3. The next attempt passes and the stage completes.

**Events:** `NODE_RETRY` → `NODE_COMPLETED` (or `HITL_CHECKPOINT_PAUSED`).
**Demo:** step 1 of `cli.py demo` has `architecture` leave out its trade-offs on the first attempt, then pass on the retry.
**Recovery:** automatic.

### 2. Retries run out: fallback, then rollback

**Trigger:** every attempt fails, from the gate, the policy guard, a CLI error, or tampering (see #6).

1. **Fallback.** If the stage has a `fallback:`, the engine records `NODE_FALLBACK_STARTED` and keeps going with the fallback agent's settings: the stage's `agent:` settings with `fallback.agent` laid over them, such as another `model`, `role`, prompt or tools. It gets `fallback.max_retries` + 1 attempts (default 1), and its first prompt carries the last failure. Its output goes through the same guard and gates, and into a PR for `review: pr` stages. If it passes, the stage completes as usual (`NODE_FALLBACK_SUCCEEDED`), and its lineage rationale starts with `[fallback agent]`.
2. **ROLLED_BACK.** Once every attempt has failed, the stage is `ROLLED_BACK`. Failed attempts were never promoted, so the workspace is still at the last accepted version. The staging folder is deleted. Without `rollback:` settings, that's all: the engine records `NODE_ROLLBACK` with the last error.
3. **Rollback command.** With `rollback.command`, the command runs in the run workspace, to undo effects outside it (`{run_id}`, `{stage}`, `{good_commit}` and `{python}` are filled in, and it's stopped after `rollback.timeout`, default `10m`). If it fails, nothing more is done and `last_error` says so: something outside may still need a person.
4. **Rollback to the last good version** (`rollback: {to: last_good}`). Each time a stage is accepted, the engine checks that the stage and everything upstream of it are `COMPLETED`, consistent with each other (each built on the current version of its inputs) and committed. If so, HEAD is the stage's *good commit*. Rollback returns the stage, every stage upstream of it, and `request.md` to that commit, in one commit by the orchestrator (`Roll back <stage> and its inputs to <sha>`), recorded in lineage as `rollback` for each stage it changed:
    - those stages are `COMPLETED` again. They were all accepted at that commit, approvals included, so nothing re-runs and nobody re-approves;
    - other stages are checked against the restored files. One whose last accepted version was built on exactly those inputs is `COMPLETED` again (`NODE_RESTORED`); this is usually the stages after the failed one, which the reverted change had made `STALE`. One whose inputs no longer match what it was built on, such as a parallel stage that already ran on the reverted version, becomes `STALE` and re-runs;
    - an open PR for the failed stage is closed, and an open blocked-stage issue is closed with a note.

    The restore runs between rounds, when no stage is running. It is skipped, with the reason in `NODE_ROLLBACK` and `last_error`, if the stage was never accepted together with its inputs, if a stage upstream isn't `COMPLETED`, if those files have uncommitted changes, or if the run is stopped.

In effect, a change that the pipeline can't carry through is reverted, and the run returns to the last state in which everything was accepted. `NODE_ROLLBACK` lists what was reverted (`reverted`, which can include `request`); `status` shows `Rolled back to its last good version (...)` on the stage.

**Events:** `NODE_RETRY` × N → `NODE_FALLBACK_STARTED` → `NODE_RETRY` × M → `NODE_ROLLBACK` (→ `NODE_RESTORED` for stages restored after it).
**Example:** `workflows/sdlc.yaml` gives `implementation` an Opus fallback and `rollback: {to: last_good}`. If a new request leads to an architecture that neither agent can implement, the request, requirements and architecture go back to the versions the current implementation was built on.
**Recovery:** fix the cause, such as the prompt, the gate or an upstream output, then either:
- change an upstream output, so the stage becomes `STALE` and re-runs automatically; or
- run `cli.py rerun --node <stage>`.

After a rollback to the last good version, re-apply the reverted change (for example, run with the new request again) once the cause is fixed.

### 3. The agent can't do the work, and blocks

**Trigger:** the agent replies with a line `STAGE-BLOCKED: <reason>`. Every prompt tells the agent to do this instead of producing a placeholder when an input is missing or unusable. The `testing` prompt also tells it to do this when it finds a defect in the implementation.

1. The engine stops at once with no retry, since retrying won't supply a missing input or fix upstream code.
2. The agent's own working files are copied to `<run>/.blocked/<stage>/`, without the read-only upstream copies. That way, whoever fixes the problem has the agent's reproduction, such as the failing tests.
3. The stage becomes `FAILED`. Its `last_error`, shown by `cli.py status`, holds the reason and where the files were kept.
4. With a forge (and `blocked_issues`, on by default), an issue asks for help (`BLOCKED_ISSUE_OPENED`): the reason, the kept files, and the inputs with the commit they were at. If the stage blocks again after a re-run, the new reason is added to the same issue (`BLOCKED_ISSUE_UPDATED`).

**(live)** Testing found defect QA-2: a `db_busy_timeout_ms` above 2³¹−1 is silently treated as 0 by SQLite, so writes under contention fail with 503. Its reason gave the file, line and steps to reproduce:

```
testing   FAILED   1
  └─ Stage blocked: QA-2 (medium): Any `db_busy_timeout_ms` above 2147483647 ... passes config
     validation, but SQLite silently uses 0 instead ... Location: webhook_ingest/config.py:61 ...
```

**Recovery:** fix the cause upstream and resume with `cli.py run`. If you fixed it by committing a change to the upstream output, the change is recorded (#12) and detected (#7), and the failed stage is retried automatically. The `.blocked/` folder is cleared once the stage passes, and the issue closes itself (`BLOCK_RESOLVED`) with a comment naming the commits, and their authors, made since the block. Closing the issue by hand dismisses it (`BLOCKED_ISSUE_CLOSED`); the stage stays failed.

**Why this exists (live):** before this rule, the first live run gave `requirements` no request to analyze. Both `requirements` and `architecture` wrote polished "BLOCKED" placeholder documents, and both passed their text-matching gates. A placeholder that passes its gate is worse than a failure.

### 3a. An input fails a stage's entry gate

**Trigger:** before a stage starts, its `entry_gate` checks its inputs and one fails. Upstream stages' outputs passed their own exit gates, so this mostly catches what didn't: a developer's commit to an upstream artifact (#12), or what the stage needs beyond the upstream's own checks. For example, `architecture` in `sdlc.yaml` refuses requirements with `TBD` in them.

1. The agent isn't called. The stage becomes `FAILED` with `Entry gate failed: input '<id>': <reason>` (`ENTRY_GATE_FAILED`).
2. With a forge, an issue asks for the input to be fixed (`BLOCKED_ISSUE_OPENED`), as in #3.

**Recovery:** fix the input and commit it. The stage is retried once its input changes, and the issue closes itself with the fixing commits (`BLOCK_RESOLVED`).

### 4. The gate is fooled by the agent's report

**Trigger:** a gate checks the agent's *description* of its work instead of the work itself.

**(live)**, in three rounds:

1. `testing` was a file stage whose gate looked for the text `PASSED`. The report said "88 of 88 passed", but the 39 tests the agent wrote lived only in staging and were deleted. `release_readiness` then signed off based on the report.
2. After `testing` became a folder stage whose gate runs the tests, the agent marked a test that reproduced a real bug (QA-1) as `@unittest.expectedFailure`. `unittest` exits 0 on `OK (expected failures=1)`, so the gate passed. The release stage then approved "with known issues".
3. The gate now forbids that output with `shell_check_forbid: ['expected failures=\d+']`. Known defects have to go through #3 instead.

**The design rule this led to:** gates should check artifacts in ways the agent can't talk around. Compile the code, run the suite, parse the JSON, require a pattern at the start of a line. Don't search the agent's prose for a keyword.

### 5. Policy violation

**Trigger:** the output matches one of `workflow.global_policies.block_patterns`: an AWS access key, an `sk-…` API key, or `rm -rf /`. For folder stages, the check covers every file's contents.

**Engine:** raises `PermissionError("Policy violation: <reason>")`, which counts as a failed attempt. The agent is retried with the reason as feedback, and the output is never promoted. If the violation keeps happening, the stage ends as in #2.

### 6. The agent modifies read-only upstream files

**Trigger:** a stage with `seed_from` (testing, which works on a copy of `src/`) changes or deletes one of the copies. For example, it "fixes" the implementation so its tests pass.

**Engine:** the copies are made read-only and hashed before each attempt, and checked after it. Any difference fails the attempt with `Modified or deleted read-only files from ['implementation']: <paths>`. The next attempt starts from fresh copies. This guarantees that the tests ran against the exact code accepted upstream.

### 7. An upstream output changes

**Trigger:** a developer commits a change to an accepted output (#12), or a stage re-runs and produces different output.

1. When `run`, `approve` or `rerun` starts, the engine compares each accepted output's hash with what's on disk. For a changed output, it records `UPSTREAM_DRIFT_DETECTED` and accepts the new hash as that output's version.
2. It then walks the DAG and marks every later stage `STALE` (`NODE_MARKED_STALE`), including failed and rolled-back ones.
3. Those stages re-run against the new version, and approval gates have to be approved again.

**Demo:** step 3 of `cli.py demo` commits a new requirement to `requirements.md` as a developer, and everything after it re-runs.
**(live)** Hand-fixing QA-1 and QA-2 (before changes had to be committed) in `src/webhook_ingest/config.py` re-ran `testing`, `documentation` and `release_readiness`. The `FAILED` testing stage from #3 was included.

### 8. The request changes

**Trigger:** `cli.py run --request "<new text>"` on an existing run.

**Engine:** the first stages recorded a hash of the request as their input. When it no longer matches, they become `STALE` (`REQUEST_CHANGED`), followed by everything after them.

**(live)** Re-running `live-test-001` with the webhook request replaced the two "BLOCKED" placeholder documents described in #3.

### 9. Claude Code fails, hangs, or costs too much

**Trigger:** `claude` exits non-zero, or returns JSON with `"is_error": true`. Examples: an authentication problem, an API error, a tool denied in headless mode, or the call reaching its `--max-budget-usd`.

**Engine:** raises `Claude CLI error: ...`, which is retried like any other failed attempt (#1, then #2). The error text becomes the feedback. What the call cost still counts against budgets.

Every agent call is recorded as `AGENT_CALL`, with its duration, outcome (`ok`, `error`, `timeout`, `stopped` or `usage_limit`), the budget it was given and the cost Claude reported. Budgets are counted from these.

**What the dollar figures are.** The orchestrator doesn't price anything: it reads `total_cost_usd` from Claude Code's JSON reply. Claude Code computes that from the call's tokens at API list prices for the model. With an API key that's what you're billed. On a subscription plan (Pro, Max, Team) it isn't a charge: it's an *API-equivalent estimate* of how much work the agents did, which is why `status` shows `Agent usage: est. $…` and `metrics` reports `agent_cost_usd_est`. Budgets are still useful there, as a cap on how much of the plan a runaway stage can use.

- **Usage limit (subscription plans).** When the plan's limit is hit, Claude replies with a message like `You've hit your limit · resets 3pm` or `Claude AI usage limit reached|<time>`. The live executor recognises these (as an error, or as a short reply that isn't a deliverable) and raises `UsageLimitReached` instead of an ordinary error, because no retry can succeed until the limit resets. The engine then:
  - pauses the whole run (`runs.halted`, reason `usage limit reached; resets …`) and records `USAGE_LIMIT_REACHED` once;
  - cancels any other agent call running in parallel;
  - sets the interrupted stages to `STALE` (`NODE_INTERRUPTED`, reason `usage_limit`), **without counting the attempt**, so no retries, fallback or rollback are used up;
  - returns `USAGE_LIMIT`; `status` shows `PAUSED: usage limit reached; resets …`.

  Unlike a person's stop, the pause clears itself: the next `run`, `approve` or `rerun` lifts it (`RUN_RESUMED` by the orchestrator) and tries again. If the limit hasn't reset, the first call fails at once and the run pauses again. A stop set by a person is never cleared this way. API rate limits (HTTP 429) aren't usage limits: Claude Code retries those itself, and if it gives up they're ordinary errors.

- **Timeout.** Each attempt may take the stage's `timeout` (default `workflow.limits.stage_timeout`, 30 minutes). Past that, the engine cancels the call, and the executor kills Claude and everything it started. This is recorded as `AGENT_TIMEOUT`, and the attempt fails with `Agent call timed out after Ns`, so it's retried with that as feedback. An exit gate's `shell_check` likewise gets the gate's `timeout` (default `workflow.limits.check_timeout`, 10 minutes). After that the check is killed with its whole process group, and the attempt fails with `Shell check timed out`.
- **Stage budget** (`max_cost_usd` on a stage). This covers one run of the stage: all its attempts, the fallback's included. Each call is given what's left as `--max-budget-usd`. Once it's spent, no further attempt starts (`STAGE_BUDGET_EXCEEDED`), and the stage is `ROLLED_BACK` with its rollback settings, as in #2.
- **Run budget** (`workflow.limits.max_cost_usd`). This covers every agent call in the run, and calls are capped at what's left of it too. Once it's spent:
  - a stage between attempts is set to `STALE`, since it isn't the stage's fault (`NODE_INTERRUPTED`, reason `run_budget`);
  - no agent stage starts, and `run` returns `BUDGET_EXCEEDED` (`RUN_BUDGET_EXCEEDED` names the stages waiting);
  - people's stages, reviews and merges carry on.

  Raise the limit in the workflow and `run` again.

  On a subscription plan these budgets are counted in the same API-equivalent dollars; they cap work done, not money spent.

### 10. A run is stopped, SAFE_STOP, or a crash mid-run

**Trigger:**
- `cli.py stop --run-id ID [--reason TEXT] [--by WHO]` stops one run (`runs.halted`, `RUN_STOPPED`). Other runs carry on.
- `cli.py stop` creates `.orchestrator/SAFE_STOP`, which halts every run.
- Or the orchestrator process is killed.

- **A stop is checked before each batch of stages and before each attempt, and every second while an agent call is running.** A running call is cancelled; Claude and its child processes are killed. `run` returns `HALTED` and records `SAFE_STOP_TRIGGERED` with the reason.
- **The interrupted stage is set to `STALE`**, not left `RUNNING`, with `last_error` saying why (`Interrupted during attempt N (run stopped: <reason>)`, or `before attempt N`), and `NODE_INTERRUPTED` is recorded. Nothing from the attempt was promoted.
- **While stopped**, every `run`, `approve` or `rerun` returns `HALTED` at once (`approve` still records the approval), `status` shows `STOPPED:` with the reason, and pending rollbacks are skipped.
- **If the process dies mid-stage** (a crash, Ctrl+C or `kill`), the stage is left `RUNNING`. The next `run`, `approve` or `rerun` resets any `RUNNING` stage to `STALE` before scheduling, and records `NODE_INTERRUPTED` with reason `left_running`. Nothing from the interrupted attempt was promoted, so re-running it from scratch is safe.

**Recovery:** `cli.py stop --run-id ID --clear` (`RUN_RESUMED`) or `cli.py stop --clear`, then a plain `cli.py run`. The interrupted stage re-runs from attempt 1, and its message is cleared when it passes.

### 11. Waiting for a human

**Trigger:** a stage with `requires_hitl: true` passes its gates.

**Engine:** the stage becomes `AWAITING_APPROVAL`. Its output *is* promoted, so the reviewer reads the actual file. `run` returns `AWAITING_APPROVAL` once nothing else can run. `cli.py approve` records `HITL_APPROVED` with the approver and continues; if the stage has `approval` rules, they decide who may approve and how many must (#16). If an upstream output changes before approval, the stage becomes `STALE` and has to be produced and approved again. `HITL_APPROVED` records the commit SHA approved. For stages reviewed as pull requests, see #14; for stages done by a person, #15.

### 12. A developer changes an artifact

**Trigger:** someone changes a stage's output: a PR merged into the run workspace, or a direct fix such as QA-1.

- **Committed:** when a command starts, and before each round of stages, the engine lists commits since each stage's `checkpoint_ref` that touch its artifact and lack the orchestrator's trailer. Each one is recorded as `EXTERNAL_CHANGE` (SHA, author, subject, and PR number from `(#42)` or `Merge pull request #42`) and as a lineage row with attempt 0. The stage's `checkpoint_ref` moves to that commit, so it is reported once. Drift detection (#7) then re-runs everything downstream.
- **Not committed:** `run` stops with `UNCOMMITTED_CHANGES`, lists the paths, and prints the `git add` / `git commit` commands. Files outside artifact paths (scratch notes, say) are ignored.

```bash
git -C .orchestrator/workspace/<run-id> commit -am "Bound read_timeout to a finite range (#42)"
uv run python cli.py run --live --run-id <run-id>
uv run python cli.py history --run-id <run-id> --node implementation
```

**Demo:** step 3 commits as `dev@company.com` with `(#42)`; step 4b's history shows the external change between the orchestrator's attempts.

### 13. A developer changes an artifact while its stage runs

**Trigger:** a commit or edit to, say, `src/` lands while `implementation` is running.

**Engine:** the stage records `HEAD` when it starts. After its gates pass, and before promoting, it checks its artifact path for commits since then and for uncommitted edits. Either one means `PROMOTE_CONFLICT`: the attempt's output is discarded, never overwriting the change, and the stage becomes `STALE` with the reason in `last_error`.
- A committed change is recorded as `EXTERNAL_CHANGE` on the next round. The stage re-runs, starting from the current files, so the agent builds on the developer's version.
- An uncommitted change stops the run as in #12, until it's committed.

### 14. A pull request is reviewed

**Trigger:** a `review: pr` stage passes its gates. Instead of committing to the run's branch, the engine commits to `orchestrator/<run-id>/<stage>`, opens a PR (`PR_OPENED`), posts the exit gate's result as a check, and the stage waits in `AWAITING_APPROVAL`. Before every round, the engine reads what reviewers have done since the last one:

| Reviewer action | Engine |
|---|---|
| Approves the PR's current head | Merges it (a merge commit by the orchestrator) and pulls it in. The stage is `COMPLETED`, its `checkpoint_ref` is the merge, and the approver goes on the lineage row (`PR_MERGED`, `HITL_APPROVED`). Approvals of an older revision don't count |
| Requests changes | Marks the stage `STALE` with the review (body plus inline comments) as the next attempt's feedback (`PR_CHANGES_REQUESTED`). The agent starts from the PR's latest files and pushes a revision to the same PR (`PR_UPDATED`); the review stays in its feedback through any retries |
| Pushes commits to the PR branch | The next revision starts from them. When the PR merges, each is recorded as `EXTERNAL_CHANGE` under its author |
| Requests changes more than `max_rounds` times | `FAILED` (`PR_REVIEW_ROUNDS_EXHAUSTED`). The PR stays open: push a fix and approve, and it still merges |
| Closes the PR | `FAILED` (`PR_CLOSED`); `rerun --node` opens a fresh PR |
| Merges it on the forge themselves | Same as approval; the merger is recorded as approver. If the stage has `approval` rules that the PR's approvals don't meet, the merge stands (it can't be undone from here), but it's recorded as `APPROVAL_BYPASSED` and shown in `status` |

- **Who is asked:** if the stage has `approval` rules (#16), each new version of the PR requests a review from everyone in `people` who has a `github` login and whose approval would count (`REVIEW_REQUESTED`). Bots are never asked. A request the forge refuses, e.g. because the person has no access to the repository, is recorded as `REVIEW_REQUEST_FAILED` and doesn't stop the run. For a person's delivery (#15), reviews are requested once its checks pass.
- **The PR can't merge** (the base branch changed the same files): the PR is closed as superseded (`PR_MERGE_CONFLICT`), and the stage re-runs from the current base into a new PR.
- **The forge refuses the merge for another reason** (a required check is pending, branch protection, GitHub's transient "Base branch was modified"): the PR stays open, `PR_MERGE_BLOCKED` is recorded, and the merge is retried on later rounds.
- **A re-run produces exactly what's already on the base branch:** no PR is opened, and the stage completes (`PR_SKIPPED`). Re-approving unchanged code would be noise.

```bash
uv run python cli.py pr list   --run-id <run-id>
uv run python cli.py pr show   --run-id <run-id> --pr 1 [--diff]
uv run python cli.py pr review --run-id <run-id> --pr 1 --request-changes --body "Make dedupe atomic" --reviewer you@example.com --live
uv run python cli.py pr review --run-id <run-id> --pr 1 --approve --reviewer you@example.com --live
```

**Demo:** steps 2–5 of `cli.py demo` open the implementation PR, request a change (the dedupe check isn't atomic), approve the revision, then merge the testing PR. Step 7 shows `PR_SKIPPED` after the requirements change.

### 15. A stage is done by a person

**Trigger:** a stage with `executor: human` becomes ready. No agent runs. Instead the engine:

1. creates the branch `orchestrator/<run-id>/<stage>` at the base branch's HEAD (and pushes it, on GitHub);
2. opens an issue assigning the stage (`TASK_ASSIGNED`): the brief, the inputs and the commit they're at, the deliverable and branch, the checks in words, and the due date;
3. sets the stage to `AWAITING_HUMAN`.

Before every round, it looks at the branch:

| What happens | Engine |
|---|---|
| New commits on the branch | Runs the stage's policy guard and exit gate on the newest commit, laid out as an agent's working folder would be (including `seed_from` files, and the stage's inputs at `{inputs_dir}`). Opens the PR on the first delivery (or adopts one the person opened), posts the result as the `orchestrator/exit-gate` check and as a comment |
| The checks pass | `AWAITING_APPROVAL` (`DELIVERY_CHECKS_PASSED`): the PR is reviewed as in #14 |
| The checks fail | Stays `AWAITING_HUMAN` with the failure in `last_error` (`DELIVERY_CHECKS_FAILED`) |
| A reviewer requests changes | The review is posted on the issue and the stage goes back to `AWAITING_HUMAN`. There's no round limit for people |
| The PR is approved | Merged only if the approved commit is the one that was checked: a later push needs checking and approving again. The issue closes (`TASK_COMPLETED`), the person's commits are recorded under their name, and the approver goes on the lineage row of the merged commit |
| The due date passes without a passing delivery | `escalate_to` (or the assignees) are mentioned on the issue, once (`TASK_OVERDUE`) |
| The inputs change | A comment asks the person to merge the base branch in; the next push is checked against the new inputs |
| The issue is closed without a delivery | `FAILED` (`TASK_CLOSED`); any open PR is closed. `rerun --node` assigns it again |

`approve` on a human stage refuses until there's a PR to approve; on the local forge it then approves the PR.

```bash
uv run python cli.py task list     --run-id <run-id>
uv run python cli.py task show     --run-id <run-id> --node threat_model --workflow workflows/sdlc-threat-model.yaml
uv run python cli.py task checkout --run-id <run-id> --node threat_model --path ~/work/threat-model --workflow ...
# ...commit in ~/work/threat-model, then:
uv run python cli.py run           --run-id <run-id> --workflow ...
```

On the local forge, `task checkout` adds a git worktree of the branch: commits there land on the branch directly. On GitHub it prints how to clone and switch to the branch.

**Demo:** `cli.py demo-people` assigns a threat model, lets it go overdue, fails a draft without mitigations, merges the fixed version, then has the tester block because the implementation lacks mitigation M-1; a developer's commit fixes it and the issue closes itself.

**(GitHub)** The same flow ran against a private GitHub repository: the assignment issue (assigned, escalated after a 1-minute deadline), a failing then passing `orchestrator/exit-gate` status, the PR merged by a person and the issue closed, then a blocked-testing issue that closed itself after a push to the base branch.

### 16. Who may approve: roles and separation of duties

**Trigger:** someone approves a stage whose YAML has `approval:` (with `cli.py approve`, or by approving its PR).

```yaml
workflow:
  people:
    ana:  {roles: [architect], emails: [ana@example.com], github: ana-gh}
    ben:  {roles: [engineer, release-manager], emails: [ben@example.com]}
stages:
  - id: release_readiness
    approval:
      roles: [release-manager]        # each approver holds one of these
      min_approvers: 2                # distinct people
      separate_from: [author, requester, implementation, testing]
```

**Engine:** an approver is matched to a person by id, any of their emails, or their GitHub login, so `ana`, `Ana <ana@example.com>` and `ana-gh` are the same person. A GitHub no-reply address (`123+ana-gh@users.noreply.github.com`) counts as the login in it. Then, failing closed:

1. **Not listed:** refused. Someone who isn't in `people` can't be checked for conflicts.
2. **No matching role:** refused.
3. **A conflict from `separate_from`:** refused. Conflicts come from the run's own record:
   - `author`: anyone with a commit to the stage's output in the version being approved (a hand fix, a PR fixup, a person's delivery). The orchestrator's own commits don't count.
   - `requester`: whoever saved each version of `request.md` (`run --requested-by`, default `git config user.email`), and anyone who committed to it. If a version's author wasn't recorded (a run started before this, or an edit picked up without `--requested-by`), *everyone* is refused until the request is saved again with a name.
   - a stage id: anyone who committed to that stage's output or approved it.
   - If authors can't be checked (e.g. a PR head that isn't available), the approval is refused.
4. **Otherwise** the approval is recorded for that exact commit (the `approvals` table). With `min_approvers` > 1 the stage keeps waiting (`HITL_APPROVAL_RECORDED`, "1 of 2"); the same person approving twice counts once. Approvals of an earlier version don't count after a re-run.

A refusal is recorded as `APPROVAL_REJECTED` with the reason. `cli.py approve` and `pr review --approve` refuse it up front with that reason. A PR approval the rules don't accept is ignored: the PR doesn't merge, and the rejection is recorded once. `status` shows what each waiting gate still needs and who's excluded:

```
release_readiness    AWAITING_APPROVAL    1 ...
  └─ approval: 1 of 2 approvals (dana); needs 2 approvers; role release-manager; not author, requester, implementation, testing; excluded: ben, chen, pat
```

Stages without `approval` behave as before: anyone may approve.

**Who is "anyone"?** `cli.py` takes the identity from `--approver` / `--reviewer`, or from `git config user.email`. Both are self-asserted: on one machine these rules stop mistakes, not someone determined to get around them. GitHub reviews carry the reviewer's authenticated login, and GitHub itself stops a PR's author from approving it. For a stronger guarantee on GitHub, pair these rules with branch protection (required reviews, CODEOWNERS), so a person can't merge without them; a merge that skips them is recorded as `APPROVAL_BYPASSED`.

**Demo:** in step 8 of `cli.py demo`, ben (a release manager who approved the implementation PR) is refused for the release. dana's approval is recorded as 1 of 2, and eli's completes it. The requester (pat) and the testing approver (chen) are excluded throughout.

---

## Workflow YAML reference

```yaml
workflow:
  name: sdlc-full-lifecycle
  global_policies:
    block_patterns:                 # checked against every stage's output
      - pattern: 'AKIA[0-9A-Z]{16}'
        reason: "Hardcoded AWS Access Key detected"
  limits:
    max_cost_usd: 15                # all agent calls in a run, in Claude Code's API-equivalent dollars (default: no limit)
    stage_timeout: 30m              # each agent attempt, unless a stage sets timeout (default 30m)
    check_timeout: 10m              # each exit-gate shell_check, unless its gate sets timeout (default 10m)
  review:                           # for stages with review: pr
    forge: local                    # local (PRs in the state DB) or github (gh CLI + the workspace's remote)
    remote: origin                  # github only
    max_rounds: 3                   # change requests per PR before the stage fails
    blocked_issues: true            # a STAGE-BLOCKED agent opens an issue asking for help
    github_app:                     # github only: act as a GitHub App's bot (see below)
      app_id: 123456                # or client_id: Iv23li...
      private_key: ~/.config/sdlc-orchestrator/app.pem   # outside any repository
      installation_id: 7654321      # optional: looked up from the repository
  baseline:                         # only for runs that change an existing codebase (below)
    paths: [service, openapi.yaml]  # files or folders in the run's repository
    ref: v1.0                       # tag or commit (default: HEAD at the run's first start)
  people:                           # who may approve gated stages (#16)
    ana: {roles: [architect], emails: [ana@example.com], github: ana-gh}

stages:
  - id: testing                     # "request" and "baseline" are reserved
    dependencies: [implementation]
    artifact_dir: qa                # or  artifact: some_file.md   (exactly one)
    include: ["**/*", "!target/**"] # folder stages: which files count (default **/*); "!" leaves files out
    seed_from: [implementation]     # folder stages: read-only copies of these dependencies
    # extends: implementation       # folder stages: take over that stage's folder and build on it (below)
    # baseline: true                # also give the stage the existing code, read-only (below)
    requires:                       # outside conditions checked before the stage starts (below)
      - check: "docker info"
        message: "Docker isn't running: start it, then rerun this stage"
    requires_hitl: false
    review: pr                      # deliver as a pull request; review replaces requires_hitl
    approval:                       # who may approve the gate (requires_hitl, review: pr or human stages; #16)
      roles: [qa]                   # any one of these (default: any listed person)
      min_approvers: 1              # distinct people (default 1)
      separate_from: [author, implementation]   # author, requester, or stage ids
    max_retries: 2                  # attempts = max_retries + 1  (default 2)
    timeout: 20m                    # each agent attempt (s, m, h, d or w)
    max_cost_usd: 5                 # one run of the stage: all its attempts, fallback included
    agent:
      role: "QA & Verification Engineer"        # --append-system-prompt
      allowed_tools: ["Read", "Write", "Bash"]  # --tools and --allowedTools; empty = Claude defaults
      model: sonnet                             # --model; optional
      prompt_template: |
        ...
    entry_gate:                     # checks on inputs before the stage starts; see below
      implementation:               # an input: a dependency, or `request` for a stage with none
        required_files: [webhooks/handler.py]
    exit_gate: { ... }              # see below
    fallback:                       # after the attempts above fail (see walkthrough #2)
      max_retries: 1                # the fallback's own retries (default 0: one attempt)
      agent: { model: opus }        # replaces these agent settings: role, prompt_template, allowed_tools, model
    rollback:                       # once every attempt has failed
      to: last_good                 # or none (default): leave the workspace as it is
      command: "./undo.sh {stage}"  # optional; runs first, in the run workspace
      timeout: 10m                  # for the command (default 10m)

  - id: threat_model                # a stage done by a person
    dependencies: [requirements]
    artifact: threat-model.md
    executor: human                 # assigned through an issue; delivered on a branch; reviewed as a PR
    assignees: [security-engineer]  # forge logins
    due_in: 2d                      # m, h, d or w; optional
    escalate_to: [security-lead]    # mentioned once it's overdue (default: the assignees)
    brief: |                        # what to do (default: agent.prompt_template)
      ...
    exit_gate: { ... }              # checked on every push to the branch
```

Loading checks:
- every stage sets exactly one of `artifact` or `artifact_dir`, and `artifact_dir` is a subfolder of the run workspace;
- `seed_from` is only used on folder stages, and lists only stages that are also dependencies;
- no two stages write the same file or folder, or a folder inside another's, unless one `extends` the other; `extends` names a dependency with the same `artifact_dir` and `include`, at most one stage extends each, and a stage doesn't both extend and seed from the same stage;
- `requires` is a list of items with a `check` command and optional `message` and `timeout`;
- a stage with dependencies includes `Read` in a non-empty `allowed_tools`, since it couldn't open its inputs otherwise;
- the DAG has no cycles or unknown dependencies;
- `review` is `pr` or absent, and `workflow.review.forge` is `local` or `github`;
- `executor` is `agent` (the default) or `human`; `assignees`, `due_in`, `escalate_to` and `brief` only appear on human stages, which don't set `requires_hitl` (review is their approval);
- `exit_gate` and `entry_gate` use only the checks listed below; `entry_gate` names only the stage's inputs, and uses `required_files` only for folder inputs;
- `workflow.limits` uses only the three settings above; `max_cost_usd` values are positive numbers; `timeout` and `max_cost_usd` aren't set on human stages (they have `due_in`);
- `workflow.people` entries use only `roles`, `emails` and `github`, and no id, email or login belongs to two people;
- `approval` is only on gated stages, uses only `roles`, `min_approvers` (a positive integer) and `separate_from` (`author`, `requester` or other stage ids); each role is held by someone in `people`, so the gate can pass;
- `fallback.agent` changes at least one of `role`, `prompt_template`, `allowed_tools` and `model`, and keeps `Read` if the stage has inputs; `rollback.to` is `none` or `last_good`; human stages set neither.

**GitHub forge.** Add the remote to the run workspace before its first run (`git -C .orchestrator/workspace/<run-id> init -b main && git -C ... remote add origin <url>`), and authenticate `gh`. The engine pulls the base branch before each round, pushes its own commits, pushes PR branches, posts the exit gate as the `orchestrator/exit-gate` commit status, and merges with a merge commit (so branch protection rules apply). If the local and remote base branches both moved, it joins them with a merge commit rather than rebasing, so recorded SHAs stay valid.

Run the orchestrator as its own identity, not a reviewer's. GitHub doesn't let a PR's author approve it or request changes on it, so if the orchestrator opens PRs as you, you can only comment, push fixups, or merge or close the PR yourself. The way to do that without another GitHub account is a GitHub App.

**Acting as a GitHub App.** With `review.github_app`, PRs, comments, issues, commit statuses, pushes and the orchestrator's commits are all by the app's bot, `<app-slug>[bot]`, and you review its PRs like anyone else's. To set it up:

1. **Create the app**: Settings → Developer settings → GitHub Apps → New GitHub App (under your account or an organization). A homepage URL is required but can be anything; turn off the webhook. Repository permissions:

   | Permission | Access | For |
   |---|---|---|
   | Contents | Read and write | pushing the base branch and PR branches |
   | Pull requests | Read and write | opening, commenting on, merging and closing PRs |
   | Issues | Read and write | assignments and blocked-stage issues |
   | Commit statuses | Read and write | the `orchestrator/exit-gate` status |
   | Metadata | Read-only | (required) |

2. **Generate a private key** on the app's page, and keep the `.pem` file outside any repository (`*.pem` is git-ignored here as a backstop). Note the App ID.
3. **Install the app** on the repositories the runs push to (Install App → only select repositories).
4. **Configure** `review.github_app` as above, or point `ORCHESTRATOR_GITHUB_APP_KEY` at the key file instead of naming it in the YAML.

How it works:
- **Tokens.** The orchestrator signs a 9-minute JWT with the key (`openssl`, so no extra Python packages), finds the app's installation on the workspace's remote repository, and exchanges the JWT for an installation token limited to that one repository. Tokens last an hour and are renewed five minutes before they expire. Nothing is fetched until the forge first talks to GitHub, so `status` and local commands don't need the network.
- **Handing the token over.** `gh` gets it as `GH_TOKEN` (`GH_ENTERPRISE_TOKEN` and `GH_HOST` on GitHub Enterprise). `git fetch` and `git push` get an `Authorization` header through `GIT_CONFIG_*` environment variables, with ssh remotes rewritten to https and personal credential helpers turned off. The token is never in a command line, so it can't leak into error messages, `last_error` or the audit log.
- **Commits.** The orchestrator's commits are authored by `<app-slug>[bot] <<bot-id>+<app-slug>[bot]@users.noreply.github.com>`, so GitHub shows them under the bot, and lineage names the bot as their author. The `Orchestrator-Stage` trailer, not the author, is still what marks them as the orchestrator's.
- **Approvals.** List the bot in `workflow.people` with no roles if you like: it can then never approve a gate (#16).

**Exit gate options**, checked in this order. The first failure becomes the retry feedback.

| Option | Passes when |
|---|---|
| `min_length: N` | The output, stripped of surrounding whitespace, has at least N characters |
| `must_contain: [s, ...]` | Each string appears somewhere in the output |
| `must_match: [regex, ...]` | Each regex matches, in multiline mode, so `^` means start of line |
| `must_not_match: [regex, ...]` | No regex matches (multiline mode) |
| `json_fields: {path: value}` | The output parses as JSON, and each field equals the value with the same type. `a.b` reaches into nested objects |
| `required_files: [path, ...]` | Each file exists in the staging folder |
| `shell_check: "cmd"` | The command exits 0. It runs with the staging folder as its working directory |
| `shell_check_forbid: [regex, ...]` | The `shell_check` output (stdout and stderr) matches none of these |
| `timeout: 5m` | Not a check: how long `shell_check` may run before it's killed and fails |

**Entry gate checks** are set per input and use the text checks above: `min_length`, `must_contain`, `must_match`, `must_not_match` and `json_fields`, run on the input's text (a folder input's files bundled as in "How a stage runs"). A folder input can also use `required_files`, paths inside that input's folder.

Placeholders in `shell_check`:

| Placeholder | Meaning |
|---|---|
| `{python}` | The orchestrator's interpreter, so the check doesn't depend on PATH |
| `{artifact_dir}` | The staging folder |
| `{artifact_full_path}` | For file stages, the candidate file written into the staging folder |
| `{inputs_dir}` | The read-only copies of the stage's inputs, one folder per input: `{inputs_dir}/api_contract/openapi.yaml`, `{inputs_dir}/request/request.md` |
| `{workflow_dir}` | The workflow file's folder, for helper scripts kept beside it |

**Gate helpers** in `workflows/gates/`, for checks that compare a stage's output with its inputs. Each exits 0 on success, 1 with the problems on stderr (which becomes the retry feedback), and 2 on bad arguments.

| Helper | Checks |
|---|---|
| `openapi_coverage.py CONTRACT GENERATED [--only RE] [--exclude RE] [--strict]` | Every operation in the agreed contract is in the spec the service generates. Path parameter names may differ; `--only`/`--exclude` check part of the API; `--strict` also fails on operations the contract lacks |
| `trace_ids.py --ids FILE --pattern RE --in DIR [--glob G ...]` | Every id in FILE (e.g. `FR-\d+` in requirements, `M-\d+` in a threat model) is referenced in some file under DIR, such as the tests. `FR-1` isn't found inside `FR-10` |
| `decision_check.py options \| decision \| requirements DOC ...` | An ambiguous request was turned into options, a person's complete decision about each of them, and requirements that each name what in the decision they follow from |
| `threats_kept.py OLD NEW [--min-new N]` | An updated threat model keeps every mitigation's id and text, or explains the change |
| `compose_up.py --url URL` | Starts the folder's compose file under its own project name, waits for the URL to answer 200, then removes what it started |
| `quiet.py [--tail N] -- CMD ...` | Runs CMD (e.g. `mvn -q -B verify`); on failure prints only its last N lines (default 80), so the retry feedback stays readable |
| `unchanged_outside.py BASE WORK --allow G [--allow G ...]` | The stage changed only files matching the `--allow` globs, compared with BASE (e.g. a testing stage may add tests but not change the code under test) |

For example, a testing stage that extends implementation:

```yaml
exit_gate:
  timeout: 15m
  shell_check: >-
    cd {artifact_dir} && mvn -q -B verify &&
    {python} {workflow_dir}/gates/unchanged_outside.py {inputs_dir}/implementation {artifact_dir} --allow 'src/test/**' &&
    {python} {workflow_dir}/gates/trace_ids.py --ids {inputs_dir}/requirements/requirements.md
      --pattern 'FR-\d+' --in {artifact_dir} --glob 'src/test/**/*.java' --what requirements
```

**`requires`** lists conditions outside the workflow that a stage needs, such as a running Docker daemon for Testcontainers. Each `check` runs in the run workspace (with `{python}` and `{workflow_dir}`) before the entry gate's input checks and before any agent is called; it has the gate's `timeout` (default `workflow.limits.check_timeout`). If one fails, the stage fails its entry gate (#3a) with the `message` and the command's last line of output, and no attempt is spent. Once it holds, `rerun --node STAGE`.

**`extends`: stages that build on one folder in turn.** Normally each stage owns its file or folder. A stage that sets `extends: <stage>` takes over that stage's `artifact_dir` instead: it starts from the earlier stage's files and adds to them, so a service can be built in steps (core, then analytics, then tests), each with its own gate and PR. The earlier stage's output is then its own accepted commit, not the folder, so the later stage's work isn't seen as a change to it. Specifically:

- The later stage starts from the earlier stage's version. If it runs again, it starts from its own version, unless the earlier stage has changed since, in which case it starts from the new version and redoes its work on top.
- Stages that read an earlier stage of the line get that stage's version, not the folder.
- A developer's commit to the folder belongs to the furthest stage along the line that has output (#12).
- `rollback: {to: last_good}` doesn't restore a stage once a later stage of the line has built on it, since that would undo the later stage's work too; nor when an earlier stage of the line has changed since the good version.

**`baseline`: changing an existing codebase.** Stages normally see only the request and other stages' outputs. With `workflow.baseline`, a run starts from code that's already there: clone the repository (with its tags) into `.orchestrator/workspace/<run-id>` before the first run, instead of `git init`. Then:

- At its first start the run records the commit of `ref` (or `HEAD`) and the `paths` in the audit log (`BASELINE_RECORDED`). It keeps that starting point even if the tag moves or the workflow's `baseline` changes later. The run doesn't start if the workspace has no commits, or if the ref or a path is missing.
- Stages with `baseline: true` get those files, as of that commit, as a read-only input named `baseline`, recorded in lineage like any other. Gates find it at `{inputs_dir}/baseline/`: to compare a contract with the released one, for example, or run a regression test on the code from before the fix.
- A folder stage whose `artifact_dir` already exists starts from the files there.
- Commits up to the baseline are history: they aren't reported as developers' changes (#12), and their authors aren't authors of this run's output for `separate_from` (#16).

---

### One lifecycle, a path for each type of change

The greenfield and brownfield workflows are two passes through one product's lifecycle, not two systems. They run on the same engine, with the same approval rules, audit log, PR reviews and gate helpers, and the brownfield run starts from the greenfield run's tagged release. They're separate files because each type of change has to prove something different, and because a workflow has no conditional stages: every stage runs.

| | New build (`urlshortener.yaml`) | Change to a live system (`urlshortener-brownfield.yaml`) |
|---|---|---|
| Starts from | A request | A request and the released code (`baseline`) |
| Early step that matters most | Architecture | Impact analysis |
| Main risk | Building the wrong thing | Breaking what already works |
| Gates prove | Every requirement and mitigation is tested | The bug existed and is fixed, existing clients still work, released migrations are untouched |

In a team's real use there would be a workflow for each type of change: a new service, a feature, a bug fix, an urgent fix. An intake step would pick one from the request, for a person to confirm. The brownfield workflow bundles a fix, a refactor and a feature into one release to show all three.

A third workflow, `urlshortener-ambiguous.yaml`, takes a request that doesn't say what it wants ("Make links safer."). An agent sets out what it could mean, a person decides in writing (`executor: human`), and every requirement after that must name the part of the decision it comes from.

All three have been run live. What happened, including what failed, is written up for the [greenfield](docs/scenarios/greenfield.md), [brownfield](docs/scenarios/brownfield.md) and [ambiguous](docs/scenarios/ambiguous.md) runs.

## CLI reference

| Command | What it does |
|---|---|
| `run [--live] --run-id ID [--request TEXT \| --request-file PATH] [--requested-by WHO]` | Starts or resumes a run. A request is required on a run's first start; a new one re-runs the affected stages. Whoever saves a request is recorded (default `git config user.email`) for `separate_from: [requester]` |
| `approve [--live] --run-id ID --node STAGE [--approver WHO]` | Approves a stage waiting at a gate, then continues the run. On the local forge, for a `review: pr` stage, this approves its PR. The approver defaults to `git config user.email`; a stage's `approval` rules may refuse them (#16) |
| `pr list \| show --pr N [--diff] \| review --pr N (--approve \| --request-changes \| --comment) [--body TEXT] [--reviewer WHO] [--live] \| close --pr N [--by WHO]` | Pull requests on the local forge (`--run-id ID` on each). `review` continues the run unless it's a comment |
| `task list \| show --node STAGE \| checkout --node STAGE --path DIR \| close --node STAGE [--by WHO] [--comment TEXT]` | Assignments for human stages and issues for blocked stages (`--run-id ID` on each). `show` and `close` are for the local forge |
| `rerun [--live] --run-id ID --node STAGE` | Marks a stage and everything after it `STALE`, then continues. Use this after changing a stage's YAML or to recover from #2 |
| `status --run-id ID` | Shows each stage's status, attempt count, output hash and commit, plus the error for failed or stale stages and what each gate with `approval` rules still needs |
| `history --run-id ID [--node STAGE]` | Shows who changed each artifact: agent attempts and developer commits, with SHAs and authors |
| `metrics --run-id ID [--json]` | Reliability, latency, agent and governance metrics for a run, with a per-stage table; `--json` for everything |
| `metrics --all [--json]` | The same reliability figures across every run in the state database |
| `audit verify --run-id ID \| --all` | Recomputes the audit log's hash chain and checks it against the anchors in the run's git commits; exits 1 if anything was changed, removed or added |
| `audit export --run-id ID [--out PATH]` | Writes the run's audit events, with their hashes, as JSON lines |
| `stop --run-id ID [--reason TEXT] [--by WHO] [--clear]` | Stops one run, cancelling a running agent call within seconds; `--clear` lets it run again |
| `stop [--clear]` | Sets or clears the global SAFE_STOP, for every run |
| `demo` | Runs the simulated walkthrough. It resets `demo-sdlc-001` and `.orchestrator/demo_state.db` |
| `demo-people` | Runs the case 3 walkthrough on `workflows/sdlc-threat-model.yaml`. It resets `demo-people-001` and `.orchestrator/demo_people_state.db` |

`run`, `approve`, `rerun`, `status`, `pr` and `task` also accept `--workflow PATH` (default `workflows/sdlc.yaml`). Pass it every time for a run of another workflow. If you leave it out, or name another run's workflow, the command stops before changing anything and prints the one to use. If you renamed a stage, pass `--workflow` to confirm it. `run`, `approve` and `rerun` exit with status 1 if an artifact has uncommitted changes (#12).

---

## Metrics and the audit log

### Metrics

Every figure is computed from the run's audit events. A *stage execution* is one go at a stage, from `NODE_STARTED` to `NODE_FINISHED`: all its attempts, retries and fallback. `NODE_FINISHED` records how it ended:

| Outcome | Stage status afterwards | Meaning |
|---|---|---|
| `passed` | `COMPLETED` or `AWAITING_APPROVAL` | Passed its gates (approval may still be pending) |
| `failed` | `ROLLED_BACK` | Every attempt failed |
| `blocked` | `FAILED` | The agent blocked (#3), or a PR was refused |
| `interrupted` | `STALE` | Stopped, paused for a usage limit, out of run budget, or overtaken by a commit. Not counted for or against success |

| Metric | Definition |
|---|---|
| `success_rate` | passed / (passed + failed + blocked) |
| `first_pass_rate` | executions that passed on attempt 1, over the same denominator |
| `attempts_per_execution`, `retry_rate`, `rollback_rate` | attempts, `NODE_RETRY` and `NODE_ROLLBACK` per execution |
| `fallbacks`, `fallback_successes`, `rollbacks_restored` | fallback agents started and succeeded (#2); rollbacks that restored a last good version |
| `failed_attempt_causes` | every failed attempt (`ATTEMPT_FAILED`) by cause: `exit_gate`, `policy`, `timeout`, `agent_error`, `no_output`, `read_only_modified`, `other` |
| `incidents`, `incidents_open`, `mttr_seconds` | An incident starts when a stage fails, blocks, fails its entry gate, or a person's delivery fails its checks. It ends when the stage next passes its gates (or is restored by a rollback). MTTR is the mean time from start to end. Approval waits don't count |
| `end_to_end_seconds` | First event to `WORKFLOW_COMPLETED` (unset until the run completes); `elapsed_seconds` is first to latest event |
| `agent_seconds`, `approval_wait_seconds`, `human_work_seconds` | Time in agent calls (summed, so parallel stages overlap); from passing the gates to approval; from assignment to a passing delivery |
| `agents` | calls, timeouts, usage-limit pauses, budget stops, estimated spend (API-equivalent, #9) |
| `governance` | approvals, refused and bypassed approvals (#16), policy violations, developer commits, upstream and request changes, stops |

`metrics --all` adds executions and outcomes across runs, and weights MTTR by each run's recovered incidents.

### The audit log is hash-chained

Each event in `audit_events` has a per-run `seq`, the previous event's hash, and its own `hash`: SHA-256 over the previous hash and the event exactly as stored (run, seq, stage, type, duration, metadata, timestamp). The first event's "previous hash" is derived from the run id. Appends take a write lock on the database, so concurrent writers can't fork the chain.

Each commit the orchestrator makes (stage outputs, merges, rollbacks) carries an `Orchestrator-Audit: <seq>:<hash>` trailer with the chain's head at that moment. Git history, especially once pushed, is a record the state database can't rewrite. `cli.py audit verify` checks:

| Tampering | Detected by |
|---|---|
| An event's contents changed | its hash no longer matches |
| An event removed | a gap in `seq` |
| An event inserted, or one added without a hash | the next event's previous hash doesn't match; an unchained event after the chain began |
| The newest events removed | a commit's anchor names a `seq` that's gone |
| The whole chain recomputed after an edit | a commit's anchor has a different hash for that `seq` |

Events from before the chain existed (databases from earlier versions) are reported as unprotected, not as tampering; `verify` says `UNPROTECTED` for a run with none chained.

**Demo:** step 12 of `cli.py demo` verifies the run's log against its commits.

---

## On-disk layout and state

Everything the orchestrator writes is under `.orchestrator/`, which git ignores:

```
.orchestrator/
├── state.db                       SQLite: run state, lineage, audit log
├── SAFE_STOP                      present = all runs halt
└── workspace/<run-id>/            a git repository (created on first use, adopting any files there)
    ├── .git/  .gitignore          ignores .staging/, .blocked/, promote's swap folders, bytecode;
    │                              branches orchestrator/<run-id>/<stage> carry PR revisions
    │                              and people's deliveries
    ├── request.md                 the run's input
    ├── requirements.md  architecture.md  README.md  release.json   (file stages)
    ├── src/  qa/                  (folder stages)
    ├── .staging/<stage>/          inputs/ + work/ while the stage runs; then deleted
    └── .blocked/<stage>/          a blocked stage's working files, until it passes
```

| Table | Contents |
|---|---|
| `node_states` | Each stage's status, attempt count, input and output hashes, `checkpoint_ref` (the commit of its accepted output), last error, the input and output hashes of its last accepted version, and its good commit (#2) |
| `decision_lineage` | One row per accepted output: the input hashes it was built from, the artifact path, the rationale, the commit SHA and its author. Live runs include the role, tools, cost, and the agent's summary for folder stages. Developer commits are rows with attempt 0 and the commit subject as the rationale; rollbacks are rows with attempt 0 and prompt hash `rollback` |
| `stage_prs` | Each `review: pr` stage's current PR: number, URL, branch, base and head commits, state, review rounds, and review feedback waiting for the next revision |
| `stage_tasks` | Each stage's assignment or blocked-stage issue: number, URL, branch, base commit, state, the last commit checked, due date, whether it was escalated, and the blocked reason |
| `approvals` | Each accepted approval of a gated stage: the commit approved, the identity given, the person it matched, and whether it came from `approve` or a PR |
| `local_prs`, `local_issues`, `local_pr_activity` | The local forge: PRs and issues (one numbering, as on GitHub), and their reviews, comments and checks |
| `audit_events` | `NODE_COMPLETED`, `NODE_RETRY`, `NODE_ROLLBACK`, `NODE_RESTORED`, `NODE_BLOCKED`, `NODE_FALLBACK_STARTED`, `NODE_FALLBACK_SUCCEEDED`, `ENTRY_GATE_FAILED`, `NODE_STARTED`, `NODE_FINISHED`, `ATTEMPT_FAILED`, `HITL_CHECKPOINT_PAUSED`, `HITL_APPROVAL_RECORDED`, `HITL_APPROVED`, `APPROVAL_REJECTED`, `APPROVAL_BYPASSED`, `UPSTREAM_DRIFT_DETECTED`, `REQUEST_CHANGED`, `NODE_MARKED_STALE`, `NODE_INVALIDATED`, `NODE_INTERRUPTED`, `EXTERNAL_CHANGE`, `PROMOTE_CONFLICT`, `UNCOMMITTED_CHANGES`, `REQUEST_COMMITTED`, `PR_OPENED`, `PR_UPDATED`, `REVIEW_REQUESTED`, `REVIEW_REQUEST_FAILED`, `PR_CHANGES_REQUESTED`, `PR_MERGED`, `PR_CLOSED`, `PR_MERGE_CONFLICT`, `PR_MERGE_BLOCKED`, `PR_REVIEW_ROUNDS_EXHAUSTED`, `PR_SKIPPED`, `TASK_ASSIGNED`, `TASK_UPDATED`, `TASK_OVERDUE`, `TASK_CLOSED`, `TASK_COMPLETED`, `DELIVERY_CHECKS_PASSED`, `DELIVERY_CHECKS_FAILED`, `BLOCKED_ISSUE_OPENED`, `BLOCKED_ISSUE_UPDATED`, `BLOCKED_ISSUE_CLOSED`, `BLOCK_RESOLVED`, `BLOCK_ROLLED_BACK`, `AGENT_CALL`, `AGENT_TIMEOUT`, `USAGE_LIMIT_REACHED`, `STAGE_BUDGET_EXCEEDED`, `RUN_BUDGET_EXCEEDED`, `RUN_STOPPED`, `RUN_RESUMED`, `SAFE_STOP_TRIGGERED`, `WORKFLOW_COMPLETED`, each with timing and JSON metadata, and hash-chained per run (`seq`, `prev_hash`, `hash`) |

For a rough sense of cost: one full live pass of `sdlc.yaml` for the webhook request took about 12 minutes of agent time and about $3–4. `implementation` was the most expensive stage, at about $1.70.

---

## Known limitations

- **A stop doesn't interrupt a running exit-gate check**, only an agent call; the check finishes (or times out) first. People's stages aren't interrupted either: the engine just stops acting on them.
- **Usage-limit messages are matched by text.** If Claude Code changes the wording, a limit is treated as an ordinary error again (retried, then fallback and rollback). The patterns are `USAGE_LIMIT_RE` in `cli.py`. The engine doesn't wait for the reset time itself; you run the workflow again.
- **Budgets rely on the cost Claude reports**, an API-equivalent estimate (not a bill on a subscription plan). A call that's cancelled (timeout or stop) reports nothing, so its cost isn't counted; `--max-budget-usd` still capped it. Executors other than the live one report no cost unless they return it.
- **Developer changes are checked between rounds, not continuously.** A commit made while a round runs is caught at promotion for the stage that owns the artifact (#13), and at the next round for everything else.
- **The orchestrator trailer isn't a security boundary.** Anyone can add `Orchestrator-Stage:` to a commit and it won't be reported as external. On GitHub, branch protection on the base branch (PRs required) limits who can land such commits; verifying the orchestrator's identity (signed or bot-authored commits) isn't built.
- **Reviews are polled, not pushed.** The engine reads PRs when a command starts and between rounds; a review arriving later is acted on by the next `run`, `approve`, `rerun` or `pr review`. There's no webhook listener.
- **The GitHub forge is tested against GitHub with one account.** A run against a private GitHub repository opened, closed and merged real PRs: commit statuses, review and inline-comment parsing, a reviewer's fixup, a merge by a person, a closed PR, a direct push to `main`, and reopening a PR on a reused branch all worked. Approve and request-changes reviews weren't possible there (GitHub refuses them from the PR's author). Acting as a GitHub App removed that: a second run, on another private repository, had the app's bot push the run's commits, open the implementation PR and post its exit-gate status; a person requested changes, the agent pushed a revision, the person approved, and the bot merged. Every commit and the PR were the bot's, the reviews were the person's, and the audit log verified against the anchors in the pushed commits. Conflicts and refused merges are still tested against a stand-in `gh` only, and the GitHub merge commit itself carries no audit anchor (GitHub writes it).
- **A stage in an `extends` line redoes its work when an earlier stage changes.** It starts again from the earlier stage's new version, with its own previous version gone from its working folder; a three-way merge of its old changes onto the new version isn't attempted.
- **One identity for every agent.** With a GitHub App, all stages act as the same bot; telling the requirements agent from the QA agent on GitHub would take one app per role.
- **People's paths on GitHub, partly.** Assignment, escalation, failing and passing checks, a person merging, and a blocked issue closing itself ran against GitHub. Closing an assignment, adopting a PR the person opened, and requested changes on a human stage are tested on the local forge only.
- **A human stage's PR can touch other artifacts.** The person's branch is checked for the stage's own artifact, but if it also changes another stage's files, those changes merge too. They're recorded as that stage's external changes (#12) and re-run what depends on them, rather than being refused.
- **`request.md` is committed by the orchestrator** when the CLI saves it; who saved it is recorded in `REQUEST_COMMITTED` (`--requested-by`). A hand edit picked up by a later command is committed without a name, which makes `separate_from: [requester]` refuse everyone until the request is saved again with one.
- **Local identities are self-asserted.** `--approver`, `--reviewer`, `--requested-by` and `git config user.email` are whatever the person typing says. Approval rules stop honest mistakes on one machine; against someone acting deliberately, they're only as strong as the forge's identities (GitHub logins) and its branch protection. Commit authors are taken from git, which is also self-asserted unless commits are signed and verified (not built).
- **Separation of duties looks at this run only.** A person's involvement in another run, or outside the run's workspace, isn't seen.
- **The local forge has no remote.** With `forge: local`, getting a change from elsewhere into a run workspace (`git pull`) is left to you; with `forge: github` the engine pulls.
- **YAML changes aren't detected.** After editing a stage's prompt or gate, use `rerun --node <stage>`.
- **Agents aren't sandboxed.** The agent works inside its staging folder and inputs are read-only, but a stage allowed `Bash` can still write anywhere on disk or undo the read-only permissions. Read-only copies are protected by the hash check (#6), but other files aren't. For real isolation, use Claude Code's sandbox settings or a container.
- **Rollback to the last good version needs no approval.** It only returns to versions that were all accepted, approvals included, but it does revert newer approved work upstream, and the request, without asking anyone. Its scope is the failed stage and what's upstream of it; other stages are re-checked, not reverted. It acts on the run workspace only: undoing anything outside is up to `rollback.command`.
- **Runs from before rollback support have no good commits.** A stage gets one when it's next accepted; until then `rollback: {to: last_good}` is skipped with the reason recorded.
- **The audit log is tamper-evident, not tamper-proof.** Anyone who can write the state database can rewrite the whole chain consistently; only the git anchors expose that, and only for events up to the run's latest orchestrator commit. Later events (typically the final approvals) are covered by the chain alone: keep `audit verify`'s head, or an `audit export`, somewhere else (a release ticket) to cover them. Anchors are as trustworthy as the git history holding them: pushed to a protected branch, they're hard to change; in a local repo, they can be rewritten too. The chain isn't keyed (no HMAC or signatures).
- **Metric caveats.**
  - Runs from before execution events were recorded report no executions, outcomes or MTTR; their counts of retries, rollbacks, approvals and the like still hold.
  - Agent time is summed over calls, so stages running in parallel count twice.
  - An incident ends when the stage next passes its gates, not when a person approves it.
- **One process per run.** There's no locking, so two CLI processes working on the same run will conflict. Recovery from crashes depends on this: a starting process treats any `RUNNING` stage as abandoned, which would be wrong if another process were still working on it.
- **Prompt and simulator limits.** Upstream file lists are capped at 200 paths per dependency in the prompt. The simulator only knows the stage IDs in `sdlc.yaml` (`demo-people` adds a blocking tester).

---
- **Workflows can't share settings.** `people`, `global_policies` and `review` are copied into each workflow file, so a change to one has to be made in all of them.

## Code map

| File | Responsibility |
|---|---|
| `orchestrator/engine.py` | `StageSpec`, the DAG scheduler, entry gates, attempts, retries and fallback agents, rollback to the last good version, change detection, approvals (roles, approver counts and separation of duties), blocked stages, seeding and promotion, delivering stages as PRs (opening, revising, merging), and people's work: assignments, delivery checks, deadlines, and blocked-stage issues |
| `orchestrator/governance.py` | `workflow.people`, matching an identity to a person, and stage `approval` rules |
| `orchestrator/loader.py` | Turns workflow YAML into `StageSpec`s, the agent configs (fallbacks included), the policy guard, and the entry and exit gates; checks fallback and rollback settings |
| `orchestrator/gitrepo.py` | The run workspace's git history: orchestrator commits, uncommitted-change checks, developers' commits with authors and PR numbers, and PR branches (commits via temporary worktrees, export, merge) |
| `orchestrator/forge.py` | Where stage PRs and issues live: the `Forge` interface, the local forge (state DB) and the GitHub forge (`gh`) |
| `orchestrator/github_app.py` | Acting as a GitHub App: JWTs, installation tokens, the bot's identity, and the environment that hands the token to `gh` and `git` |
| `orchestrator/workspace.py` | Staging, canonical text of a folder's output, copying, read-only snapshots, swapping folders into place, and shell commands that can be killed with what they started |
| `orchestrator/state.py` | The SQLite store: node states, lineage, the hash-chained audit log and its verification, metrics, agent spend, stopping a run, SAFE_STOP |
| `tests/` | Check scripts and `run_all.py` (see [Tests](#tests)) |
| `cli.py` | The CLI, the live Claude Code executor (prompt, tools and folder access per stage), the simulator and the demo |
| `workflows/sdlc.yaml` | The SDLC workflow definition |
| `workflows/sdlc-threat-model.yaml` | The same pipeline with a threat model written by a person |
| `workflows/urlshortener.yaml` | The greenfield URL shortener: Spring Boot and Postgres, built in three `extends` steps, on GitHub as the app's bot. Request in `workflows/requests/urlshortener-greenfield.md`; the operations its contract must have in `workflows/contracts/` |
| `workflows/urlshortener-brownfield.yaml` | Version 1.1 of the URL shortener, starting from the released one: impact analysis, then a bug fix, a refactor and an enhancement as separate PRs. Request in `workflows/requests/urlshortener-brownfield.md`, plan in `docs/plans/brownfield-urlshortener.md` |
| `workflows/urlshortener-ambiguous.yaml` | Version 1.2 of the URL shortener, from a one-sentence request: options, a person's decision, then the change. Request in `workflows/requests/urlshortener-ambiguous.md`, plan in `docs/plans/ambiguous-urlshortener.md` |
| `examples/url-shortener-agentic` | The URL shortener those three workflows built (a git submodule; see [The example it built](#the-example-it-built)) |
| `workflows/gates/` | Exit-gate helpers: OpenAPI contract coverage and backward compatibility, id tracing, code citations that resolve, regression tests that fail without the fix, a compose file that starts, changes outside allowed files, quiet build output |
| `docs/design/developer-prs.md` | Design note: developer PRs in the workflow (cases 1, 2 and 3) |
