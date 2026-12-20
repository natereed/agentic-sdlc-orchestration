# Design note: developer pull requests in the SDLC workflow

Status: case 1 implemented on branch `developer-prs`; cases 2 and 3 proposed.

## Problem

The orchestrator assumes agents are the only authors of a run's artifacts. In
practice people change them too. In run `live-test-001`, defects QA-1 and QA-2
were fixed by editing `src/webhook_ingest/config.py` by hand. Drift detection
noticed the change and re-ran `testing`, `docs` and `release_readiness`, which
was right, but:

- **Nobody is on record for the change.** Lineage and the audit log show the new
  output hash and nothing else: not who, not why, not which review approved it.
- **Promotion can destroy a person's work.** Promote swaps the whole artifact
  folder. A change made to `src/` while `implementation` is running is
  overwritten without trace.
- **Agent code skips the review process people go through.** Agent output lands
  in the workspace directly; the HITL gate is a CLI flag, not a code review.

## The model: a pull request is a change to an artifact

Most of what a PR is already exists in the engine under another name:

| Pull request              | Orchestrator today                                       |
|---------------------------|----------------------------------------------------------|
| PR branch                 | staging folder `.staging/<stage>/work`                   |
| CI checks                 | exit gate (`shell_check`, `shell_check_forbid`, ...)     |
| Required review           | HITL approval gate                                       |
| Review comments → commits | retry with feedback                                      |
| Merge                     | promote                                                  |
| Merge commit SHA          | output hash / `checkpoint_ref`                           |
| "Needs a human"           | `STAGE-BLOCKED`                                          |

The missing piece is history. If the run workspace is a git repository and
every accepted change is a commit, then the orchestrator and developers are
just two kinds of author, and the engine can tell them apart.

## Case 1: developer changes to the workflow's artifacts (implemented)

A developer changes an artifact the workflow produced — a fix merged from a PR,
or a commit made directly. The orchestrator records who made it and re-runs
whatever depends on it.

### Rules

1. **The run workspace is a git repository.** The engine creates it on first
   use (adopting any files already there in one orchestrator commit) with a
   `.gitignore` covering staging, blocked-files and build by-products.
2. **Every accepted stage output is a commit**, authored by
   `SDLC Orchestrator <orchestrator@localhost>` and carrying the trailers
   `Orchestrator-Run` and `Orchestrator-Stage`. The SHA becomes the stage's
   `checkpoint_ref`, is stored in lineage, and is passed to `rollback_fn`.
   Single-file artifacts are now written and committed by the engine, not by
   the CLI after the run.
3. **Any other commit touching a stage's artifact is an external change.** At
   the start of `run()` and before each scheduling round, the engine lists
   commits since the stage's `checkpoint_ref` that touch its path and lack the
   orchestrator trailer. Each one is recorded as:
   - an `EXTERNAL_CHANGE` audit event (SHA, author, subject, PR number parsed
     from `(#123)` or `Merge pull request #123`);
   - a lineage row (attempt 0) with the commit SHA and author.

   The stage's `checkpoint_ref` then advances to the newest such commit, so a
   change is reported once. Existing drift detection does the rest: changed
   output hash → downstream stages STALE → re-run.
4. **Uncommitted changes to artifacts stop the run.** They can't be attributed,
   so `run()` raises `UncommittedChanges` (event `UNCOMMITTED_CHANGES`) listing
   the paths, and the CLI prints the command to commit them with an author.
   Changes outside artifact paths are ignored.
5. **Promotion never overwrites a newer change.** A stage records `HEAD` when it
   starts. Before promoting it checks its path for commits since then, and for
   uncommitted edits. Either one is a `PROMOTE_CONFLICT`: the attempt's output
   is discarded and the stage is marked STALE. A committed change is recorded
   as an external change and the stage re-runs on top of it (folder stages are
   seeded from the current files, so the agent sees the developer's version).
   An uncommitted change stops the run as in rule 4.
6. **Approvals name what they approve.** `HITL_APPROVED` metadata includes the
   commit SHA of the output being approved.

### Flow

```mermaid
sequenceDiagram
    participant Dev as Developer
    participant Repo as Run workspace (git)
    participant Eng as Engine
    participant DB as State DB
    Eng->>Repo: commit implementation output (trailer: Orchestrator-Stage)
    Eng->>DB: implementation COMPLETED, checkpoint_ref = A
    Dev->>Repo: merge fix for QA-1 (#42) → commit B
    Dev->>Eng: orchestrator run --run-id ...
    Eng->>Repo: git log A..HEAD -- src (no orchestrator trailer)
    Repo-->>Eng: B by dev@company.com "Bound read_timeout (#42)"
    Eng->>DB: EXTERNAL_CHANGE + lineage row; checkpoint_ref = B
    Eng->>DB: UPSTREAM_DRIFT_DETECTED implementation → testing, docs STALE
    Eng->>Repo: re-run testing against B, commit its output
```

### Getting PRs into the workspace

Case 1 is deliberately local: whatever lands on the workspace's branch counts,
however it got there (`git pull` from a remote after a merge, a cherry-pick, a
direct commit). Wiring a GitHub merge webhook to `git pull && orchestrator run`
is a deployment concern, left out here.

### Limitations

- The orchestrator trailer is not a security boundary: anyone can forge it.
  Case 2 (signed or bot-authored commits via the forge) closes this.
- `request.md` is committed by the orchestrator when the CLI saves it, so a
  hand edit to it is attributed to the orchestrator.
- A change to an artifact that is AWAITING_APPROVAL is recorded, but the gate
  stays open; the approval event records the SHA approved, so a reviewer can
  see they approved the newer commit.
- Commits made while a stage runs are detected at promote (for that stage) and
  at the next scheduling round (for everything else). A stage that already
  consumed the old version in the same round is caught by drift on that round.

## Case 2: agent output becomes a PR (proposed)

Promote pushes `run/<id>/<stage>` and opens a PR against `run/<id>` instead of
committing directly.

- The exit gate runs as the PR's CI; the stage is AWAITING_APPROVAL while the
  PR is open with green checks.
- `approve` becomes a PR approval; the reviewer's forge login replaces
  `--approver`. Merge completes the stage, and the merge SHA is the
  `checkpoint_ref`.
- Review comments ("changes requested") become the next attempt's feedback.
- Orchestrator commits are made by a bot account and verified by the forge,
  replacing the trailer check from case 1.

Needs: a forge adapter (`gh` CLI to start), a new `node_states` column set
(`pr_url`, `head_sha`, `base_sha`), and a poll or webhook to learn about
reviews and merges. Open question: does every stage get a PR, or only code
stages (`artifact_dir`)? Documents could stay on the current path.

## Case 3: a developer is the executor for a stage (proposed)

`executor: human` in the YAML hands a stage to a person.

- The engine opens an issue (or draft PR) containing the rendered prompt and
  the input file list, and sets a new status `AWAITING_HUMAN`.
- The stage's exit gate runs as CI on the developer's PR; merge completes it.
- `max_retries` has no meaning; the stage needs a deadline (`due_in: 3d`) and an
  escalation path instead.

A useful hybrid: when an agent stage returns `STAGE-BLOCKED`, the engine opens
an issue for a person with the blocked reason and the kept working files. The
developer's fix arrives through case 1 and re-runs the blocked stage. This is
the QA-1/QA-2 loop from `live-test-001` with no manual steps.

## Rollout

1. Case 1 — fixes the audit gap and the overwrite hazard; no external services.
2. Case 2 — replaces promote and approve with the forge; needs a bot identity.
3. Case 3 — when a stage genuinely needs a person; the STAGE-BLOCKED → issue
   hybrid can come first, as it reuses case 1.
