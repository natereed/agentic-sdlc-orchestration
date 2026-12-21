# Design note: developer pull requests in the SDLC workflow

Status: case 1 implemented (commit 54de4eb); case 2 implemented (commits bba5488, 03292d5); case 3 implemented.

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
   `checkpoint_ref` and is stored in lineage. (It was also passed to
   `rollback_fn`, since replaced by the YAML setting `rollback: {to: last_good}`,
   which restores a recorded good commit.)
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

## Case 3: a developer is the executor for a stage (implemented)

Two parts: a stage a person does instead of an agent, and the "STAGE-BLOCKED →
issue" hybrid, where a blocked agent asks people for help.

### Decisions

- **A human stage is case 2 with a person as the author.** The assignment is an
  issue, the work arrives on the stage's branch, and from the first delivery on
  it's a PR reviewed and merged exactly like an agent's. The engine contributes
  what CI would: it runs the stage's exit gate on each push.
- **Issue first, then PR.** The note proposed "an issue (or draft PR)". GitHub
  won't open a PR with no commits, and the brief needs a home before there's
  work, so the issue carries the assignment and the PR is opened on the first
  push (or the person's own PR from that branch is adopted).
- **New status `AWAITING_HUMAN`**, distinct from `AWAITING_APPROVAL`: one waits
  for work, the other for a review. `run` returns `AWAITING_HUMAN` when that's
  all that's left.
- **Deadlines escalate, they don't fail.** Past `due_in`, `escalate_to` is
  mentioned on the issue once. Failing a stage because a person is late would
  only add a `rerun` for them to do.
- **Blocked issues are on by default** whenever there's a forge
  (`workflow.review.blocked_issues`).
- **Issues and PRs share numbering on the local forge**, as on GitHub, so
  "issue #1, PR #2" reads the same in either.

### Rules

1. **Assignment.** When a human stage becomes ready, the engine points
   `orchestrator/<run-id>/<stage>` at the base branch's HEAD, pushes it, and opens
   an issue with the brief (`brief:`, or the agent prompt), the inputs at that
   commit, the deliverable, the checks in words, and the due date.
2. **Each new commit on the branch is checked**: policy guard and exit gate, on
   the commit's files laid out as an agent's working folder (with `seed_from`
   files). The result is the `orchestrator/exit-gate` status plus a comment.
   Passing → `AWAITING_APPROVAL`; failing → `AWAITING_HUMAN` with the reason.
3. **Only the checked commit merges.** An approval counts only for the commit
   the checks ran on, and the merge is pinned to it (`--match-head-commit` on
   GitHub), so a push after approval needs checking and approving again. Case 2
   stages also merge pinned to the approved head now.
4. **Review goes back to the person.** Changes requested are posted on the issue
   and the stage returns to `AWAITING_HUMAN`; `max_rounds` doesn't apply.
5. **Authorship** comes from case 1: when the PR merges, the person's commits are
   recorded as external changes under their name, and the approver is written to
   the lineage row of the merged commit.
6. **Inputs changing** while assigned adds a comment asking the person to merge
   the base branch; the next push is checked against the new inputs.
7. **Closing the assignment** without a delivery fails the stage and closes any
   open PR; `rerun` assigns it again with a new issue.
8. **Blocked → issue.** A `STAGE-BLOCKED` reply opens an issue with the reason,
   the kept working files, and the inputs' commit; blocking again comments on the
   same issue. When the stage later passes (re-run by case 1's drift detection
   after someone commits a fix), the engine closes the issue, naming the commits
   and authors since the block. Closing it by hand dismisses it.

This is the QA-1/QA-2 loop from `live-test-001` with no manual steps: the tester
blocks, an issue says why, a developer commits the fix, the tester re-runs, and
the issue closes with the fix credited.

### Not built

- **Taking over a blocked stage.** A person could be offered the stage itself
  (seeded with the agent's kept files) instead of fixing an input. The pieces
  exist (rule 1 with a different seed), but there's no command for it.
- **Reassignment.** Changing assignees means editing the YAML and closing the
  issue, then `rerun`; there's no `task reassign`.
- **Calendars and working hours.** `due_in` is wall-clock time.
- **GitHub for every path.** Run against GitHub: assignment, escalation,
  failing and passing checks, a person merging, and a blocked issue closing
  itself. Tested on the local forge only: closing an assignment, adopting the
  person's own PR, and requested changes on a human stage (GitHub refuses
  reviews from a PR's author, and the orchestrator ran as the same account).

## Rollout

1. Case 1 — fixes the audit gap and the overwrite hazard; no external services. Done.
2. Case 2 — replaces promote and approve with the forge for opted-in stages. Done,
   except a verified bot identity and a separate orchestrator account on GitHub.
3. Case 3 — a stage done by a person, and blocked agents asking for help. Done.
