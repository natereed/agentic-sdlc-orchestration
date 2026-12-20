# Design note: developer pull requests in the SDLC workflow

Status: case 1 implemented (commit 54de4eb); case 2 implemented; case 3 proposed.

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

## Case 2: agent output becomes a PR (implemented)

A stage with `review: pr` is delivered as a pull request instead of a direct
commit, so agent code goes through the same review as a developer's.

### Decisions

- **Opt-in per stage.** `review: pr` on the stage; the workflow's `review:`
  block picks the forge and the round limit. In `sdlc.yaml` the code stages
  (`implementation`, `testing`) use it; the document stages keep CLI approval.
  This answers the open question: code stages by default, but any stage can opt in.
- **Two forges, one interface.** `LocalForge` keeps PRs in the state DB and is
  reviewed with `cli.py pr ...`, so the feature works offline and in tests.
  `GitHubForge` uses `gh` and the workspace's git remote.
- **PR state lives in its own table** (`stage_prs`), not in `node_states`
  columns as first proposed: a stage's PR has more fields (round count, pending
  feedback, last review seen) than fit naturally on the node.
- **Polling, not webhooks.** The engine reads PR state before each round. A
  webhook would only trigger the same `run`.

### Rules

1. **A passing attempt is committed to `orchestrator/<run-id>/<stage>`**, built
   in a temporary worktree so the workspace's checkout is untouched. The first
   revision branches from the base branch's HEAD; later ones build on the PR
   branch (after fetching it, so reviewer fixups are included). The exit gate
   result is posted as the `orchestrator/exit-gate` check. The stage is
   AWAITING_APPROVAL.
2. **Approval of the current head merges** with a merge commit; approvals of an
   older revision don't count, and a reviewer whose latest review requests
   changes on the head blocks it. The approver is written to the lineage row
   of the revision that merged; the merge SHA becomes `checkpoint_ref`.
3. **Changes requested become feedback.** The review body and inline comments
   are stored on the PR record, and the stage goes STALE. The next attempt starts
   from the PR's files (file stages get their previous revision as
   `previous/<file>`), receives the review, and pushes to the same PR. Gate
   failures during that revision are appended to, not substituted for, the review.
4. **Round limit.** More than `max_rounds` change requests fail the stage; the PR
   stays open, so a person can push a fix and approve it.
5. **Closed PR → stage FAILED.** `rerun` opens a fresh PR.
6. **Merge conflict → superseded.** The PR is closed with an explanation and the
   stage re-runs from the current base into a new PR.
7. **No diff, no PR.** A re-run that reproduces the base branch exactly completes
   without a PR (`PR_SKIPPED`), e.g. after an upstream change that didn't affect
   the code.
8. **Reviewer commits are attributed.** When the PR merges, commits on it without
   the orchestrator trailer are recorded as `EXTERNAL_CHANGE` (case 1's mechanism).
9. **GitHub base sync.** Before each round the base branch is pulled; the
   orchestrator's direct commits are pushed. If both sides moved, they're joined
   with a merge commit rather than rebased, so SHAs in lineage stay valid.

### Not built

- **Verified orchestrator identity.** The trailer still identifies orchestrator
  commits; signed or bot-authored commits would make it trustworthy. On GitHub,
  branch protection on the base branch is the practical control meanwhile.
- **External CI as a merge condition** beyond what the forge enforces. `gh pr
  merge` respects branch protection, so required checks there do apply.
- **A separate orchestrator account on GitHub.** The forge uses whatever
  account `gh` is logged in as. GitHub refuses approve and request-changes
  reviews from a PR's author, so the orchestrator needs its own bot user or
  GitHub App token; with a shared account, reviewers can only comment, push
  fixups, merge or close. The live test against a private repository found
  this; everything else it exercised worked (statuses, review and inline-comment
  parsing, fixups, a person merging, a closed PR, direct pushes to the base,
  reopening a PR on a reused branch). Approval and change requests are tested
  against a stand-in `gh` only.

The live test also found that GitHub refuses merges for reasons other than
conflicts, including a transient "Base branch was modified" just after a push.
Those now leave the PR open (`PR_MERGE_BLOCKED`) and are retried; only a refusal
while GitHub reports the PR as `CONFLICTING` supersedes it.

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

1. Case 1 — fixes the audit gap and the overwrite hazard; no external services. Done.
2. Case 2 — replaces promote and approve with the forge for opted-in stages. Done,
   except a verified bot identity and a separate orchestrator account on GitHub.
3. Case 3 — when a stage genuinely needs a person; the STAGE-BLOCKED → issue
   hybrid can come first, as it reuses case 1.
