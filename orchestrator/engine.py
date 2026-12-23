import asyncio
import dataclasses
import functools
import re
import shlex
import shutil
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional, Set
from .forge import APPROVED, CHANGES_REQUESTED, CLOSED, MERGED, Forge, MergeBlocked, MergeConflict, PRStatus, Review
from .governance import ApprovalPolicy, People
from .gitrepo import ORCHESTRATOR_EMAIL, ORCHESTRATOR_NAME, Commit, GitError, RunRepo
from .state import NodeRecord, NodeStatus, StagePR, StageTask, StateStore, hash_content
from .workspace import (
    BLOCKED_DIRNAME,
    STAGING_DIRNAME,
    bundle_dir,
    copy_files,
    file_digest,
    list_files,
    make_read_only,
    promote,
    reset_staging,
    run_shell,
)


@dataclass
class StageSpec:
    node_id: str
    dependencies: List[str] = field(default_factory=list)
    # A stage produces either one file (artifact_path: the agent's reply becomes its
    # contents) or a folder (artifact_dir: the agent writes files with its tools).
    artifact_path: str = ""
    artifact_dir: Optional[str] = None
    include: List[str] = field(default_factory=lambda: ["**/*"])
    # Dependencies whose files are copied, read-only, into this stage's working folder
    # (e.g. testing runs against the implementation). They must stay unchanged, and
    # are not part of this stage's output.
    seed_from: List[str] = field(default_factory=list)
    # A stage that takes over an earlier stage's folder and builds on it (same
    # artifact_dir). The earlier stage's output is then its own accepted commit,
    # not the folder, which now holds the later stage's work.
    extends: Optional[str] = None
    # Also give the stage the run's baseline: the existing code the run started from,
    # as a read-only input named "baseline" (see OrchestrationEngine.baseline).
    baseline: bool = False
    requires_hitl: bool = False
    # "pr": output goes to a branch and a pull request instead of straight to the
    # run's branch. Review replaces requires_hitl: approval merges it, and
    # "changes requested" sends the review back to the agent.
    review: Optional[str] = None
    # "human": a person does the stage. The engine opens an issue assigning it,
    # checks each push to the stage's branch with the exit gate, and the work is
    # reviewed and merged as a PR (review is always "pr"). max_retries doesn't apply.
    executor: str = "agent"
    brief: str = ""  # what the person is asked to do (human stages)
    assignees: List[str] = field(default_factory=list)
    due_in: Optional[float] = None  # seconds from assignment until it's overdue
    escalate_to: List[str] = field(default_factory=list)  # mentioned once it's overdue
    gate_summary: str = ""  # the exit gate in words, for the assignment
    max_retries: int = 2
    # (node_id, {input id: text}) -> (ok, message). Checked before the stage starts:
    # inputs a person committed never passed their own stage's exit gate.
    entry_gate: Optional[Callable[[str, Dict[str, str]], tuple[bool, str]]] = None
    # (node_id, output, staging_dir) -> (ok, message)
    exit_gate: Optional[Callable[[str, str, Path], tuple[bool, str]]] = None
    # After the agent's retries run out, the stage is tried again with its fallback
    # agent settings (another model, prompt or tools), which get fallback_retries
    # retries of their own. Same guard and gates. None: no fallback.
    fallback_retries: Optional[int] = None
    # Which agent settings the executor should use: "primary" or "fallback".
    # The engine sets it on the copy of the spec it passes to the executor.
    agent_variant: str = "primary"
    # When every attempt has failed: "none" leaves the workspace as it is (failed
    # attempts never reach it); "last_good" restores this stage and everything
    # upstream of it to the last commit at which they were all accepted together.
    rollback_to: str = "none"
    # Runs first (in the run workspace), to undo effects outside it, e.g. a deployment.
    rollback_command: Optional[str] = None
    rollback_timeout: float = 600.0
    # Limits on one agent attempt (seconds) and on one run of the stage: all its
    # attempts, the fallback's included (dollars, as reported by the agent).
    timeout: Optional[float] = None
    max_cost_usd: Optional[float] = None
    # Set by the engine on the copy passed to the executor: the most this call
    # may spend, from what's left of the stage's and the run's budgets.
    call_budget_usd: Optional[float] = None
    # Who may approve the stage's gate (roles, how many people, separation of duties).
    approval: Optional[ApprovalPolicy] = None

    @property
    def artifact_ref(self) -> str:
        return f"{self.artifact_dir}/" if self.artifact_dir else self.artifact_path


# The run's request is an input, not a stage: stages with no dependencies receive
# it as their upstream artifact, under this id, as the file request.md.
REQUEST_ID = "request"
REQUEST_FILENAME = "request.md"

# The existing code a run starts from (workflow.baseline), an input like the request:
# stages with `baseline: true` get its files, as of the commit the run started at.
BASELINE_ID = "baseline"

# An agent that can't do its stage replies with this line instead of a deliverable.
# A blocked stage fails at once: retrying won't supply a missing input.
BLOCKED_RE = re.compile(r"^STAGE-BLOCKED:\s*(.+)$", re.MULTILINE)


class AgentStopped(Exception):
    """The run was stopped while an agent call was in progress; the call was cancelled."""


class AgentTimeout(TimeoutError):
    """An agent call ran past the stage's timeout and was cancelled. Counts as a failed attempt."""


# Halt reasons the engine sets itself start with this; the next run clears them.
USAGE_LIMIT_PAUSE = "usage limit reached"


class UsageLimitReached(Exception):
    """The agent's plan hit its usage limit. Not a failed attempt: the run pauses until it resets.

    Executors raise this (with the reset time, if known) instead of an ordinary error.
    """

    def __init__(self, message: str, resets: Optional[str] = None, cost_usd: Optional[float] = None):
        super().__init__(message)
        self.resets = resets
        self.cost_usd = cost_usd


# How a stage execution ended (NODE_FINISHED), by the stage's status afterwards.
EXECUTION_OUTCOMES = {
    NodeStatus.COMPLETED: "passed",          # accepted, or unchanged (PR_SKIPPED)
    NodeStatus.AWAITING_APPROVAL: "passed",  # passed its gates; waiting for a person
    NodeStatus.ROLLED_BACK: "failed",        # every attempt failed
    NodeStatus.FAILED: "blocked",            # the agent blocked, or a PR was refused
    NodeStatus.STALE: "interrupted",         # stopped, paused, out of budget, or overtaken by a commit
    NodeStatus.PENDING: "interrupted",
}


def failure_cause(err: Exception) -> str:
    """A failed attempt's cause, for metrics (ATTEMPT_FAILED)."""
    text = str(err)
    if text.startswith("Policy violation"):
        return "policy"
    if text.startswith("Exit gate failed"):
        return "exit_gate"
    if isinstance(err, AgentTimeout):
        return "timeout"
    if text.startswith("Claude CLI error") or type(err).__name__ == "AgentError":
        return "agent_error"
    if text.startswith("No files matching"):
        return "no_output"
    if "read-only" in text:
        return "read_only_modified"
    return "other"


# GitHub refuses PR descriptions and comments over 65,536 characters; this leaves room for the text around a summary.
MAX_SUMMARY_CHARS = 60_000


def fit_summary(text: str) -> str:
    """An agent's summary for a PR: whole, unless GitHub would refuse it, and then it says that it was cut."""
    text = text.strip()
    if len(text) <= MAX_SUMMARY_CHARS:
        return text
    return f"{text[:MAX_SUMMARY_CHARS]}\n\n_(Cut to fit GitHub's limit: {len(text):,} characters in all.)_"


class ApprovalRefused(RuntimeError):
    """The approver lacks the gate's role, or is disqualified by separation of duties."""


class UncommittedChanges(RuntimeError):
    """Artifacts were changed without a commit, so the change has no author on record."""

    def __init__(self, workspace_dir: Path, paths: List[str]):
        self.workspace_dir = workspace_dir
        self.paths = paths
        shown = ", ".join(paths[:10]) + (" ..." if len(paths) > 10 else "")
        super().__init__(f"Uncommitted changes to artifacts in {workspace_dir}: {shown}")


@dataclass
class UpstreamArtifact:
    """A dependency's output, handed to the agent as file paths rather than contents."""

    node_id: str
    root: Path  # read-only snapshot folder holding this dependency's files
    files: List[str]  # paths relative to root, sorted


# Signature for the worker that invokes Claude Code CLI/SDK:
# (spec, upstream, feedback, staging_dir) -> (reply, rationale), or
# (reply, rationale, usage) where usage may hold "cost_usd". An exception may
# carry a cost_usd attribute, so failed calls count against budgets too. The
# executor must clean up (e.g. kill its subprocess) when it's cancelled.
# staging_dir is the agent's working folder for this stage; for folder stages,
# the files it leaves there are the artifact.
AgentExecutorFn = Callable[
    [StageSpec, Dict[str, UpstreamArtifact], Optional[str], Path], Awaitable[tuple[str, str]]
]


class OrchestrationEngine:
    def __init__(
        self,
        store: StateStore,
        stages: List[StageSpec],
        executor: AgentExecutorFn,
        policy_guard: Callable[[str, str], tuple[bool, str]],
        workspace_dir: Path,
        forge: Optional[Forge] = None,
        max_review_rounds: int = 3,
        blocked_issues: bool = True,
        clock: Callable[[], float] = time.time,
        max_run_cost_usd: Optional[float] = None,
        poll_interval: float = 1.0,
        people: Optional[People] = None,
        baseline: Optional[dict] = None,
    ):
        self.store = store
        self.stages: Dict[str, StageSpec] = {s.node_id: s for s in stages}
        # extends lines: which stage took over each extended stage's folder.
        self.extended_by: Dict[str, str] = {s.extends: s.node_id for s in stages if s.extends}
        self.executor = executor
        self.policy_guard = policy_guard
        # Absolute: agents and gates run inside a stage's folder, where a relative path would point elsewhere.
        self.workspace_dir = Path(workspace_dir).resolve()
        # Every accepted output is a commit; other commits are developers' changes.
        self.repo = RunRepo(self.workspace_dir)
        self.forge = forge
        if forge is not None and getattr(forge, "repo", None) is not None:
            # Commit as the forge's identity (a GitHub App's bot), like its PRs.
            self.repo.identity = forge.repo.identity
        self.max_review_rounds = max_review_rounds
        # With a forge, a STAGE-BLOCKED reply opens an issue asking a person for help.
        self.blocked_issues = blocked_issues
        self.clock = clock  # replaceable in tests (deadlines)
        # Stages that failed this round and roll back to their last good version;
        # done between rounds, when no stage is running.
        self._pending_rollbacks: List[tuple[str, str]] = []
        # Dollars all agent calls in a run may spend (None: no limit).
        self.max_run_cost_usd = max_run_cost_usd
        # How often a waiting agent call checks for a stop request and its timeout.
        self.poll_interval = poll_interval
        # Who's who, for approval roles and separation of duties.
        self.people = people or People()
        # {"paths": [...], "ref": tag/commit or None}: the run changes an existing codebase.
        # The commit is fixed at the run's first start (BASELINE_RECORDED).
        self.baseline = baseline
        self._validate_dag()
        wants_baseline = [s.node_id for s in stages if s.baseline]
        if wants_baseline and not baseline:
            raise ValueError(f"Stages {wants_baseline} use baseline: true, which needs workflow.baseline")
        gated = [s.node_id for s in stages if s.approval]
        if gated and not self.people.people:
            raise ValueError(f"Stages {gated} have approval rules, which need the workflow's people")
        reviewed = [s.node_id for s in stages if s.review == "pr"]
        if reviewed and forge is None:
            raise ValueError(f"Stages {reviewed} use review: pr, which needs a forge")
        human = [s.node_id for s in stages if s.executor == "human"]
        if human and forge is None:
            raise ValueError(f"Stages {human} use executor: human, which needs a forge")
        for spec in stages:
            if spec.executor == "human" and (
                spec.fallback_retries is not None or spec.rollback_to != "none" or spec.rollback_command
            ):
                raise ValueError(f"Stage '{spec.node_id}': fallback and rollback apply to agent stages only")
            if spec.executor == "human" and (spec.timeout or spec.max_cost_usd):
                raise ValueError(f"Stage '{spec.node_id}': timeout and max_cost_usd apply to agent stages only")
            if spec.rollback_to not in ("none", "last_good"):
                raise ValueError(f"Stage '{spec.node_id}': rollback_to must be 'none' or 'last_good'")
        for spec in stages:
            if spec.executor == "human":
                spec.review = "pr"

    def _validate_dag(self):
        if REQUEST_ID in self.stages:
            raise ValueError(f"'{REQUEST_ID}' is reserved for the run's request; rename that stage")
        if BASELINE_ID in self.stages:
            raise ValueError(f"'{BASELINE_ID}' is reserved for the run's starting code; rename that stage")
        visited: Set[str] = set()
        visiting: Set[str] = set()

        def dfs(nid: str):
            if nid in visiting:
                raise ValueError(f"Cycle detected in SDLC DAG at '{nid}'")
            if nid in visited:
                return
            visiting.add(nid)
            for dep in self.stages[nid].dependencies:
                if dep not in self.stages:
                    raise ValueError(f"Unknown dependency '{dep}' for '{nid}'")
                dfs(dep)
            visiting.remove(nid)
            visited.add(nid)

        for nid in self.stages:
            dfs(nid)

    def load_artifacts(self, run_id: str, pending: Optional[NodeRecord] = None) -> Dict[str, str]:
        """The run's request and each stage's current output, read from the workspace.

        Folder outputs are bundled into one text, the form used for hashing and gates.
        A stage that another stage extends is read from its own accepted commit
        (pending: a record not saved yet, used in place of the stored one).
        """
        artifacts: Dict[str, str] = {}
        request_path = self.workspace_dir / REQUEST_FILENAME
        if request_path.exists():
            artifacts[REQUEST_ID] = request_path.read_text(encoding="utf-8")
        baseline = self._baseline(run_id)
        if baseline:
            artifacts[BASELINE_ID] = self._baseline_text(baseline)
        for nid, spec in self.stages.items():
            if spec.artifact_dir:
                bundle = bundle_dir(self._artifact_source(run_id, spec, pending), spec.include)
                if bundle:
                    artifacts[nid] = bundle
                continue
            path = self.workspace_dir / spec.artifact_path
            if path.exists():
                artifacts[nid] = path.read_text(encoding="utf-8")
        return artifacts

    def _baseline(self, run_id: str) -> Optional[dict]:
        """The run's recorded baseline ({"commit", "ref", "paths"}), or None.

        Read from the audit chain rather than the workflow: a run keeps the starting
        point it recorded, whatever the workflow or the repository's tags say later.
        """
        recorded = self.store.events_of(run_id, "BASELINE_RECORDED")
        return recorded[0] if recorded else None

    def _baseline_commit(self, run_id: str) -> Optional[str]:
        baseline = self._baseline(run_id)
        return baseline["commit"] if baseline else None

    @staticmethod
    def _baseline_text(baseline: dict) -> str:
        """What stages hash as this input: the commit fixes the contents of its paths."""
        return "\n".join([f"commit {baseline['commit']}", *baseline["paths"]])

    def _record_baseline(self, run_id: str):
        """At a run's first start, fixes the commit its existing code is read from."""
        if not self.baseline or self._baseline(run_id):
            return
        ref = self.baseline.get("ref")
        commit = self.repo.rev(ref) if ref else self.repo.head()
        if commit is None:
            raise ValueError(f"workflow.baseline.ref '{ref}' isn't in {self.workspace_dir}; fetch it (git fetch --tags)")
        if not self.repo.is_ancestor(commit, "HEAD"):
            raise ValueError(f"workflow.baseline.ref '{ref}' isn't part of the workspace branch's history")
        paths = list(self.baseline["paths"])
        missing = [p for p in paths if not self.repo.has_path(commit, p)]
        if missing:
            raise ValueError(f"workflow.baseline.paths {missing} don't exist at {commit[:10]}")
        self.store.emit_event(run_id, "BASELINE_RECORDED", metadata={"commit": commit, "ref": ref, "paths": paths})

    def _artifact_source(self, run_id: str, spec: StageSpec, pending: Optional[NodeRecord] = None) -> Path:
        """The folder holding a folder stage's current output.

        Usually the workspace folder. For a stage another stage extends, the folder
        holds the later stage's work, so its own output is its accepted commit's
        version, exported once per commit under .staging/.exports/.
        """
        live = self.workspace_dir / spec.artifact_dir
        if spec.node_id not in self.extended_by:
            return live
        if pending is not None and pending.node_id == spec.node_id:
            ref = pending.checkpoint_ref
        else:
            row = self.store.conn.execute(  # no row yet before the run's first start
                "SELECT checkpoint_ref FROM node_states WHERE run_id = ? AND node_id = ?", (run_id, spec.node_id)
            ).fetchone()
            ref = row["checkpoint_ref"] if row else None
        if not ref or not self.repo.has_commit(ref):
            return live
        export = self.workspace_dir / STAGING_DIRNAME / ".exports" / ref
        if not export.is_dir():
            partial = export.with_name(ref + ".partial")
            shutil.rmtree(partial, ignore_errors=True)
            try:
                self.repo.export(ref, spec.artifact_dir, partial)
            except GitError:
                partial.mkdir(parents=True, exist_ok=True)  # nothing under artifact_dir at that commit
            partial.rename(export)
        return export / spec.artifact_dir

    def _seed_source(self, run_id: str, spec: StageSpec) -> Path:
        """Where a folder stage's working copy starts: its own accepted version, so it edits.

        A stage that extends another starts from the earlier stage's current version
        instead when that changed since this stage last built on it (it re-applies
        its work on top); otherwise its own version already contains it.
        """
        own = self._artifact_source(run_id, spec)
        if not spec.extends:
            return own
        own_ref = self.store.get_node(run_id, spec.node_id).checkpoint_ref
        base_ref = self.store.get_node(run_id, spec.extends).checkpoint_ref
        if (
            own_ref and base_ref and self.repo.has_commit(own_ref) and self.repo.has_commit(base_ref)
            and self.repo.is_ancestor(base_ref, own_ref)
        ):
            return own
        return self._artifact_source(run_id, self.stages[spec.extends])

    def _folder_holder(self, run_id: str, spec: StageSpec) -> str:
        """In an extends line, the stage whose work the shared folder holds now.

        The furthest stage along the line that has accepted output (or the first, if
        none has). Developers' commits to the folder are credited to it alone.
        """
        root = spec
        while root.extends:
            root = self.stages[root.extends]
        holder, nid = root.node_id, root.node_id
        while nid in self.extended_by:
            nid = self.extended_by[nid]
            if self.store.get_node(run_id, nid).checkpoint_ref:
                holder = nid
        return holder

    def _sync_round(self, run_id: str, artifacts: Dict[str, str]) -> bool:
        """Brings the run up to date with the outside world before scheduling stages.

        In order: refuses uncommitted artifact edits, pulls the base branch from the
        forge, checks people's deliveries and issues, acts on PR reviews (merging
        approved PRs), and records developers' commits. Returns True if any artifact changed, after reloading artifacts
        in place so drift detection sees the new versions.
        """
        uncommitted = self.repo.dirty(spec.artifact_ref for spec in self.stages.values())
        if uncommitted:
            self.store.emit_event(run_id, "UNCOMMITTED_CHANGES", metadata={"paths": uncommitted})
            raise UncommittedChanges(self.workspace_dir, uncommitted)
        if self.forge:
            self.forge.sync_base(self.repo.current_branch())
        self._sync_tasks(run_id)
        merged = self._sync_reviews(run_id)
        external = self._sync_external_changes(run_id)
        if merged or external:
            fresh = self.load_artifacts(run_id)
            artifacts.clear()
            artifacts.update(fresh)
        return merged or external

    def _sync_external_changes(self, run_id: str) -> bool:
        """Records developers' commits to artifacts since the orchestrator last saw them."""
        found = False
        for nid, spec in self.stages.items():
            if (spec.extends or nid in self.extended_by) and self._folder_holder(run_id, spec) != nid:
                continue  # the folder holds a later stage's work: commits to it are that stage's
            rec = self.store.get_node(run_id, nid)
            # A stage with no accepted output yet: commits up to the baseline are the
            # existing code's own history, not changes made during this run.
            since = rec.checkpoint_ref or self._baseline_commit(run_id)
            commits = self.repo.external_commits(since, [spec.artifact_ref])
            if not commits:
                continue
            found = True
            for commit in commits:
                self._record_external_change(run_id, spec, commit)
            # Report each commit once: the stage's accepted version is now the developer's.
            rec.checkpoint_ref = commits[-1].sha
            self.store.upsert_node(rec)
        return found

    def _record_external_change(self, run_id: str, spec: StageSpec, commit: Commit):
        self.store.emit_event(run_id, "EXTERNAL_CHANGE", spec.node_id, metadata=commit.to_dict())
        self.store.log_lineage(
            run_id=run_id,
            node_id=spec.node_id,
            attempt=0,  # not an agent attempt
            prompt_hash="external",
            upstream_hashes={},
            artifact_path=spec.artifact_ref,
            rationale=commit.subject,
            commit_sha=commit.sha,
            author=commit.author,
        )

    def _commit_request(self, run_id: str, requested_by: Optional[str] = None):
        """The CLI writes request.md; commit it so the request's history is in the repo too."""
        if self.repo.dirty([REQUEST_FILENAME]):
            sha = self.repo.commit([REQUEST_FILENAME], "Update the run's request", run_id, REQUEST_ID)
            self.store.emit_event(run_id, "REQUEST_COMMITTED", metadata={"commit": sha, "by": requested_by})
            self._publish_base()

    def _publish_base(self):
        """Pushes the orchestrator's direct commits, so PRs are opened against them."""
        if self.forge:
            self.forge.publish_base(self.repo.current_branch())

    def propagate_upstream_drift(self, run_id: str, current_artifacts: Dict[str, str]):
        """Dynamic re-planning: marks downstream nodes STALE if upstream artifact hashes changed."""
        changed_nodes: Set[str] = set()
        for nid, spec in self.stages.items():
            rec = self.store.get_node(run_id, nid)
            if rec.status == NodeStatus.COMPLETED and nid in current_artifacts:
                live_hash = hash_content(current_artifacts[nid])
                if rec.output_hash and live_hash != rec.output_hash:
                    rec.output_hash = live_hash
                    self._accept(spec, rec)
                    self.store.upsert_node(rec)
                    changed_nodes.add(nid)
                    self.store.emit_event(run_id, "UPSTREAM_DRIFT_DETECTED", nid)

        # A changed request invalidates the stages that consumed it, and so everything after them.
        if REQUEST_ID in current_artifacts:
            for nid, spec in self.stages.items():
                if spec.dependencies:
                    continue
                expected = self._live_input_hash(spec, current_artifacts)
                rec = self.store.get_node(run_id, nid)
                if rec.status in (
                    NodeStatus.COMPLETED, NodeStatus.AWAITING_APPROVAL, NodeStatus.AWAITING_HUMAN
                ) and rec.input_hash != expected:
                    rec.status = NodeStatus.STALE
                    self.store.upsert_node(rec)
                    changed_nodes.add(nid)
                    self.store.emit_event(run_id, "REQUEST_CHANGED", nid)

        self._mark_downstream_stale(run_id, changed_nodes)

    def invalidate(self, run_id: str, node_id: str):
        """Forces a stage, and everything after it, to re-run (e.g. after its config changed)."""
        if node_id not in self.stages:
            raise ValueError(f"Unknown stage '{node_id}'")
        rec = self.store.get_node(run_id, node_id)
        rec.status = NodeStatus.STALE
        self.store.upsert_node(rec)
        self.store.emit_event(run_id, "NODE_INVALIDATED", node_id)
        self._mark_downstream_stale(run_id, {node_id})

    def _mark_downstream_stale(self, run_id: str, changed_nodes: Set[str]):
        # BFS downstream to invalidate dependent nodes
        queue = list(changed_nodes)
        while queue:
            parent = queue.pop(0)
            for nid, spec in self.stages.items():
                if parent in spec.dependencies:
                    rec = self.store.get_node(run_id, nid)
                    # Failed stages are included: their inputs changed (e.g. a defect they
                    # reported was fixed upstream), so they deserve another attempt.
                    # An assigned person is told their inputs changed.
                    if rec.status in (
                        NodeStatus.COMPLETED,
                        NodeStatus.AWAITING_APPROVAL,
                        NodeStatus.AWAITING_HUMAN,
                        NodeStatus.FAILED,
                        NodeStatus.ROLLED_BACK,
                    ):
                        rec.status = NodeStatus.STALE
                        self.store.upsert_node(rec)
                        self.store.emit_event(run_id, "NODE_MARKED_STALE", nid)
                        queue.append(nid)

    def approve_node(self, run_id: str, node_id: str, approver: str, via: str = "cli") -> Optional[str]:
        """Records an approval. Returns None once the gate passes, or what it still needs.

        Raises ApprovalRefused if the stage's approval rules don't allow this approver.
        """
        spec = self.stages.get(node_id)
        if spec is not None and spec.executor == "human" and not self._open_pr(run_id, spec):
            task = self.store.get_task(run_id, node_id)
            where = f" (assignment #{task.number}: {task.url})" if task and task.state == "OPEN" else ""
            raise RuntimeError(
                f"'{node_id}' is done by a person{where}: it's approved by reviewing their pull request"
            )
        if spec is not None and spec.review == "pr":
            pr = self._open_pr(run_id, spec)
            where = f"PR #{pr.number} ({pr.url})" if pr else "its pull request"
            raise RuntimeError(f"'{node_id}' is approved by reviewing {where}, not with approve")
        rec = self.store.get_node(run_id, node_id)
        if rec.status != NodeStatus.AWAITING_APPROVAL:
            raise RuntimeError(f"Node '{node_id}' is in state {rec.status}, not AWAITING_APPROVAL")
        approvers = [approver]
        if spec is not None and spec.approval:
            refusal = self.approval_refusal(run_id, spec, approver, rec.checkpoint_ref)
            if refusal:
                self.store.emit_event(run_id, "APPROVAL_REJECTED", node_id, metadata={
                    "approver": approver, "reason": refusal, "commit": rec.checkpoint_ref, "via": via,
                })
                raise ApprovalRefused(f"{approver} can't approve '{node_id}': {refusal}")
            person = self.people.resolve(approver).id
            self.store.add_approval(run_id, node_id, rec.checkpoint_ref, approver, person, via)
            approvers = sorted({a["person"] for a in self.store.approvals(run_id, node_id, rec.checkpoint_ref)})
            if len(approvers) < spec.approval.min_approvers:
                waiting = (f"{len(approvers)} of {spec.approval.min_approvers} approvals "
                           f"({', '.join(approvers)}); needs {spec.approval.describe()}")
                self.store.emit_event(run_id, "HITL_APPROVAL_RECORDED", node_id, metadata={
                    "approver": person, "approvers": approvers, "needed": spec.approval.min_approvers,
                    "commit": rec.checkpoint_ref, "via": via,
                })
                return waiting
        rec.status = NodeStatus.COMPLETED
        if spec is not None:
            self._accept(spec, rec)
        self.store.upsert_node(rec)
        if rec.checkpoint_ref:
            self.store.set_lineage_approval(run_id, node_id, rec.checkpoint_ref, ", ".join(approvers))
        # Name the exact version approved: a developer may have committed to it since.
        self.store.emit_event(
            run_id, "HITL_APPROVED", node_id,
            metadata={"approver": ", ".join(approvers), "approvers": approvers, "commit": rec.checkpoint_ref, "via": via},
        )
        return None

    def _mark_interrupted(self, run_id: str, rec: NodeRecord, message: str, reason: str):
        rec.status = NodeStatus.STALE
        rec.last_error = message
        self.store.upsert_node(rec)
        self.store.emit_event(run_id, "NODE_INTERRUPTED", rec.node_id, metadata={"reason": reason})

    def _recover_interrupted(self, run_id: str):
        """Resets stages left RUNNING by a process that died mid-stage.

        Nothing is RUNNING between invocations unless the previous process crashed or
        was killed (only one process works on a run at a time). Such a stage's
        staging was never promoted, so re-running it from scratch is safe.
        """
        for nid in self.stages:
            rec = self.store.get_node(run_id, nid)
            if rec.status == NodeStatus.RUNNING:
                self._mark_interrupted(
                    run_id, rec, "Interrupted while running (process stopped); re-run on resume",
                    reason="left_running",
                )

    async def run(
        self, run_id: str, artifacts: Optional[Dict[str, str]] = None, requested_by: Optional[str] = None
    ) -> str:
        """Runs every stage that's ready until the workflow completes or can't go on.

        artifacts defaults to the workspace's contents and is updated in place as
        stages finish. Raises UncommittedChanges if an artifact has uncommitted edits.
        requested_by names whoever wrote a new or changed request.md (for separation of duties).
        """
        if artifacts is None:
            artifacts = self.load_artifacts(run_id)
        self.store.create_run(run_id, list(self.stages.keys()))
        # No commits yet (with .git present, head() is this repo's, not an enclosing one's;
        # a GitHub workspace is git-init'ed by hand before its first run).
        fresh = not (self.workspace_dir / ".git").exists() or self.repo.head() is None
        if fresh and self.baseline:
            raise ValueError(
                f"This workflow changes an existing codebase (workflow.baseline), but {self.workspace_dir} "
                f"has no commits: clone the repository there first"
            )
        # Each orchestrator commit records the audit chain's head (Orchestrator-Audit).
        anchor = functools.partial(self.store.chain_head, run_id)
        for repo in {id(r): r for r in (self.repo, getattr(self.forge, "repo", None)) if r}.values():
            repo.audit_anchor = anchor
        self.repo.ensure(run_id)
        if fresh and (self.workspace_dir / REQUEST_FILENAME).exists():
            # The request was adopted by the workspace's first commit: record who wrote it.
            self.store.emit_event(run_id, "REQUEST_COMMITTED", metadata={"commit": self.repo.head(), "by": requested_by})
        if self.forge:  # pull before committing, so local work lands on top of the forge's
            self.forge.sync_base(self.repo.current_branch())
        self._record_baseline(run_id)  # before this run's own first commit
        if self._baseline(run_id):
            artifacts[BASELINE_ID] = self._baseline_text(self._baseline(run_id))
        self._commit_request(run_id, requested_by)
        self._publish_base()
        self._recover_interrupted(run_id)
        self._clear_usage_pause(run_id)
        self._sync_round(run_id, artifacts)
        self.propagate_upstream_drift(run_id, artifacts)

        while True:
            halted = self.store.halt_reason(run_id)
            if halted:
                self.store.emit_event(run_id, "SAFE_STOP_TRIGGERED", metadata={"reason": halted})
                return "USAGE_LIMIT" if self.store.usage_pause(run_id) else "HALTED"

            # A developer may have committed, or a reviewer acted, while the last round ran.
            if self._sync_round(run_id, artifacts):
                self.propagate_upstream_drift(run_id, artifacts)

            records = {nid: self.store.get_node(run_id, nid) for nid in self.stages}

            if all(r.status == NodeStatus.COMPLETED for r in records.values()):
                self.store.emit_event(run_id, "WORKFLOW_COMPLETED")
                return "COMPLETED"

            # Find all nodes whose dependencies are COMPLETED and are ready to run
            runnable: List[StageSpec] = []
            for nid, spec in self.stages.items():
                rec = records[nid]
                if rec.status in (NodeStatus.PENDING, NodeStatus.STALE):
                    deps_done = all(
                        records[d].status == NodeStatus.COMPLETED for d in spec.dependencies
                    )
                    if deps_done:
                        runnable.append(spec)

            # With the run's budget used up, agents can't start; people's stages,
            # reviews and merges carry on.
            over_budget = self._run_budget_left(run_id) == 0
            if over_budget and any(s.executor == "agent" for s in runnable):
                waiting = [s.node_id for s in runnable if s.executor == "agent"]
                runnable = [s for s in runnable if s.executor != "agent"]
                if not runnable:
                    self.store.emit_event(run_id, "RUN_BUDGET_EXCEEDED", metadata={
                        "spent_usd": round(self.store.agent_spend(run_id), 4),
                        "max_cost_usd": self.max_run_cost_usd, "waiting": waiting,
                    })
                    return "BUDGET_EXCEEDED"

            if not runnable:
                if any(r.status == NodeStatus.AWAITING_APPROVAL for r in records.values()):
                    return "AWAITING_APPROVAL"
                if any(r.status == NodeStatus.AWAITING_HUMAN for r in records.values()):
                    return "AWAITING_HUMAN"
                return "BLOCKED_OR_FAILED"

            # Execute independent stages concurrently (Parallelism + Sync Barrier)
            await asyncio.gather(*(self._execute_stage(run_id, spec, artifacts) for spec in runnable))
            if self._pending_rollbacks:
                self._process_rollbacks(run_id, artifacts)

    @staticmethod
    def _input_hash(upstream_text: Dict[str, str]) -> str:
        return hash_content(str({d: hash_content(txt) for d, txt in upstream_text.items()}))

    def _input_ids(self, spec: StageSpec, artifacts: Dict[str, str]) -> List[str]:
        """A stage's inputs: its dependencies, or the request for a stage with none; then the baseline if it asks."""
        ids = [REQUEST_ID] if not spec.dependencies and REQUEST_ID in artifacts else list(spec.dependencies)
        return ids + ([BASELINE_ID] if spec.baseline else [])

    def _snapshot_inputs(
        self, run_id: str, input_ids: List[str], artifacts: Dict[str, str], inputs_dir: Path
    ) -> Dict[str, UpstreamArtifact]:
        """Copies each input into a read-only folder the agent can Read from.

        A snapshot, not the live files, so a stage sees exactly what was hashed for
        lineage even if another stage promotes new output while it runs.
        """
        shutil.rmtree(inputs_dir, ignore_errors=True)
        upstream: Dict[str, UpstreamArtifact] = {}
        for dep_id in input_ids:
            root = inputs_dir / dep_id
            if dep_id == REQUEST_ID:
                root.mkdir(parents=True, exist_ok=True)
                (root / REQUEST_FILENAME).write_text(artifacts[REQUEST_ID], encoding="utf-8")
                make_read_only(root)
                upstream[dep_id] = UpstreamArtifact(dep_id, root, [REQUEST_FILENAME])
                continue
            if dep_id == BASELINE_ID:
                baseline = self._baseline(run_id)
                root.mkdir(parents=True, exist_ok=True)
                for path in baseline["paths"]:
                    self.repo.export(baseline["commit"], path, root)
                make_read_only(root)
                files = [p.relative_to(root).as_posix() for p in list_files(root, ["**/*"])]
                upstream[dep_id] = UpstreamArtifact(dep_id, root, files)
                continue
            dep = self.stages[dep_id]
            if dep.artifact_dir:
                copy_files(self._artifact_source(run_id, dep), root, dep.include)
            else:
                # Single-file outputs from this run may not be on disk yet, so write
                # them from the in-memory artifacts.
                root.mkdir(parents=True, exist_ok=True)
                if dep_id in artifacts:
                    path = root / dep.artifact_path
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(artifacts[dep_id], encoding="utf-8")
            make_read_only(root)
            files = [p.relative_to(root).as_posix() for p in list_files(root, ["**/*"])]
            upstream[dep_id] = UpstreamArtifact(dep_id, root, files)
        return upstream

    @staticmethod
    def _seed_upstream(
        spec: StageSpec, upstream: Dict[str, UpstreamArtifact], staging: Path
    ) -> Dict[str, str]:
        """Copies seed_from dependencies' files into staging, read-only.

        Runs before every attempt, so a retry always starts from pristine copies.
        Returns {relative path: sha256} for the integrity check after the attempt.
        """
        seeded: Dict[str, str] = {}
        for dep_id in spec.seed_from:
            dep = upstream[dep_id]
            for rel in dep.files:
                src, dst = dep.root / rel, staging / rel
                if dst.exists() or dst.is_symlink():
                    dst.chmod(0o644)
                    dst.unlink()
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(src, dst)
                dst.chmod(0o444)
                seeded[rel] = file_digest(dst)
        return seeded

    def _keep_blocked_files(
        self, spec: StageSpec, staging: Path, seeded: Dict[str, str]
    ) -> Optional[str]:
        """Copies a blocked stage's own working files out of staging before it's deleted.

        Seeded upstream copies are left out: the originals are in the workspace.
        Returns the kept folder relative to the workspace, or None if there was nothing.
        """
        kept_dir = self.workspace_dir / BLOCKED_DIRNAME / spec.node_id
        shutil.rmtree(kept_dir, ignore_errors=True)
        copy_files(staging, kept_dir, ["**/*"], exclude=seeded)
        if not any(kept_dir.rglob("*")):
            shutil.rmtree(kept_dir, ignore_errors=True)
            return None
        return kept_dir.relative_to(self.workspace_dir).as_posix() + "/"

    async def _execute_stage(self, run_id: str, spec: StageSpec, artifacts: Dict[str, str]):
        rec = self.store.get_node(run_id, spec.node_id)
        input_ids = self._input_ids(spec, artifacts)
        upstream_text = {d: artifacts.get(d, "") for d in input_ids}
        upstream_hashes = {d: hash_content(txt) for d, txt in upstream_text.items()}

        # 1. Entry Gate (checks the upstream text directly; the agent gets paths)
        if spec.entry_gate:
            ok, reason = spec.entry_gate(spec.node_id, upstream_text)
            if not ok:
                # Nothing to retry: the stage re-runs when an input changes (FAILED
                # stages are marked STALE then), and a person is asked to fix the input.
                rec.status = NodeStatus.FAILED
                rec.last_error = f"Entry gate failed: {reason}"
                self.store.upsert_node(rec)
                self.store.emit_event(run_id, "ENTRY_GATE_FAILED", spec.node_id, metadata={"reason": reason})
                self._report_block(
                    run_id, spec, f"Entry gate failed: {reason}", None, artifacts,
                    headline=f"Stage `{spec.node_id}` of run `{run_id}` did not start: its inputs failed its entry gate",
                )
                return

        if spec.executor == "human":
            self._assign_human(run_id, spec, rec, input_ids, upstream_text)
            return

        rec.status = NodeStatus.RUNNING
        rec.input_hash = self._input_hash(upstream_text)
        self.store.upsert_node(rec)
        attempts_allowed = (spec.max_retries + 1) + (
            0 if spec.fallback_retries is None else spec.fallback_retries + 1
        )
        self.store.emit_event(run_id, "NODE_STARTED", spec.node_id, metadata={"attempts_allowed": attempts_allowed})
        started = time.monotonic()

        # Private working folder for this stage. Folder stages start from the last
        # accepted version so the agent can edit rather than regenerate. Retries
        # reuse it, so a retry can fix the previous attempt's files in place.
        # Layout: .staging/<stage>/work is the agent's working folder,
        # .staging/<stage>/inputs/<dependency>/ holds read-only upstream copies.
        stage_root = self.workspace_dir / STAGING_DIRNAME / spec.node_id
        staging = stage_root / "work"
        target = self.workspace_dir / spec.artifact_dir if spec.artifact_dir else None
        # Promotion checks for commits to this stage's artifact made after this point.
        base_sha = self.repo.head()
        try:
            upstream = self._snapshot_inputs(run_id, input_ids, artifacts, stage_root / "inputs")
            # Starts from this stage's own last accepted output; seed_from files are
            # layered on top in each attempt (_seed_upstream) and are never promoted.
            # With an open PR, the latest revision on its branch (including any
            # reviewer commits) is the starting point instead.
            # A stage another stage extends starts from its own accepted version, not
            # the folder (which holds the later stage's work).
            seed_dir = self._seed_source(run_id, spec) if spec.artifact_dir else None
            review_feedback = None
            pr = self._open_pr(run_id, spec)
            if pr:
                seed_dir, review_feedback = self._prepare_revision(run_id, spec, pr, stage_root, seed_dir)
            reset_staging(staging, seed_from=seed_dir, include=spec.include)
            if pr and not spec.artifact_dir:
                review_feedback = self._stage_previous_file(spec, pr, staging, review_feedback)
            await self._attempt_stage(
                run_id, spec, artifacts, rec, upstream, upstream_hashes, staging, target, base_sha,
                review_feedback,
            )
        finally:
            shutil.rmtree(stage_root, ignore_errors=True)
            # One record per execution, for metrics: how it ended and after how many attempts.
            self.store.emit_event(
                run_id, "NODE_FINISHED", spec.node_id, duration_ms=(time.monotonic() - started) * 1000,
                metadata={"outcome": EXECUTION_OUTCOMES.get(rec.status, "aborted"),
                          "status": rec.status.value, "attempts": rec.attempt},
            )

    async def _attempt_stage(
        self,
        run_id: str,
        spec: StageSpec,
        artifacts: Dict[str, str],
        rec: NodeRecord,
        upstream_ctx: Dict[str, UpstreamArtifact],
        upstream_hashes: Dict[str, str],
        staging: Path,
        target: Optional[Path],
        base_sha: Optional[str],
        review_feedback: Optional[str] = None,
    ):
        feedback: Optional[str] = review_feedback
        stage_spent = 0.0  # this run of the stage: all its attempts
        # The agent's attempts (1 + max_retries), then, if configured, the fallback
        # agent's. Each is the same stage run with other agent settings.
        schedule = [spec] * (spec.max_retries + 1)
        if spec.fallback_retries is not None:
            schedule += [dataclasses.replace(spec, agent_variant="fallback")] * (spec.fallback_retries + 1)
        for attempt, agent_spec in enumerate(schedule, start=1):
            fallback = agent_spec.agent_variant == "fallback"
            if self.store.is_safe_stopped(run_id):
                # Don't leave the stage RUNNING: nothing would ever pick it up again.
                # STALE makes it re-run (from attempt 1) when the run resumes.
                self._mark_interrupted(
                    run_id, rec, f"Interrupted by SAFE_STOP before attempt {attempt}; re-runs on resume",
                    reason="safe_stop",
                )
                return

            if fallback and schedule[attempt - 2] is spec:
                self.store.emit_event(
                    run_id, "NODE_FALLBACK_STARTED", spec.node_id,
                    metadata={"attempt": attempt, "after_attempts": attempt - 1, "error": feedback},
                )
            if self._run_budget_left(run_id) == 0:
                # Not the stage's fault: it re-runs once the budget is raised.
                self._mark_interrupted(
                    run_id, rec, f"Run budget of ${self.max_run_cost_usd:.2f} used up before attempt {attempt}; "
                    f"raise workflow.limits.max_cost_usd to continue", reason="run_budget",
                )
                return
            stage_left = None if spec.max_cost_usd is None else spec.max_cost_usd - stage_spent
            if stage_left is not None and stage_left <= 0:
                feedback = (
                    f"Stage budget of ${spec.max_cost_usd:.2f} used up after {attempt - 1} attempts "
                    f"(${stage_spent:.2f}). Last error: {rec.last_error}"
                )
                rec.last_error = feedback
                self.store.emit_event(run_id, "STAGE_BUDGET_EXCEEDED", spec.node_id, metadata={
                    "spent_usd": round(stage_spent, 4), "max_cost_usd": spec.max_cost_usd, "attempts": attempt - 1,
                })
                break
            rec.attempt = attempt
            start_ts = time.time()
            try:
                seeded = self._seed_upstream(spec, upstream_ctx, staging)

                # 2. Invoke Claude Code Executor (with the fallback agent's settings, if
                # the agent's own attempts are used up). The feedback carries the last
                # failure, so the fallback starts from what went wrong.
                reply, rationale, cost = await self._call_agent(
                    run_id, spec, agent_spec, upstream_ctx, feedback, staging, attempt, stage_left,
                )
                stage_spent += cost
                if fallback:
                    rationale = f"[fallback agent] {rationale}"

                # Seeded upstream files must come back untouched: otherwise the gate
                # would test code that differs from what was actually accepted upstream.
                tampered = sorted(
                    rel for rel, digest in seeded.items()
                    if not (staging / rel).is_file() or file_digest(staging / rel) != digest
                )
                if tampered:
                    shown = ", ".join(tampered[:10]) + (" ..." if len(tampered) > 10 else "")
                    raise ValueError(
                        f"Modified or deleted read-only files from {spec.seed_from}: {shown}"
                    )
                blocked = BLOCKED_RE.search(reply)
                if blocked:
                    reason = blocked.group(1).strip()
                    kept = self._keep_blocked_files(spec, staging, seeded)
                    rec.status = NodeStatus.FAILED
                    rec.last_error = f"Stage blocked: {reason}"
                    if kept:
                        rec.last_error += f" [working files kept in {kept}]"
                    self.store.upsert_node(rec)
                    self.store.emit_event(
                        run_id, "NODE_BLOCKED", spec.node_id,
                        metadata={"reason": reason, "kept_files": kept},
                    )
                    self._report_block(run_id, spec, reason, kept, artifacts)
                    return
                if target is not None:
                    output = bundle_dir(staging, spec.include, exclude=seeded)
                    if not output:
                        raise ValueError(
                            f"No files matching {spec.include} were written to '{spec.artifact_ref}'"
                        )
                else:
                    output = reply

                # 3. Policy Guardrails (Security / Compliance / Change Control)
                policy_ok, policy_msg = self.policy_guard(spec.node_id, output)
                if not policy_ok:
                    raise PermissionError(f"Policy violation: {policy_msg}")

                # 4. Exit Gate (Tests, Linters, Schema Checks)
                if spec.exit_gate:
                    gate_ok, gate_msg = spec.exit_gate(spec.node_id, output, staging)
                    if not gate_ok:
                        raise ValueError(f"Exit gate failed: {gate_msg}")

                if spec.review == "pr":
                    self._deliver_as_pr(
                        run_id, spec, rec, artifacts, staging, seeded, output, attempt,
                        rationale, upstream_hashes, start_ts,
                    )
                    if fallback:
                        self.store.emit_event(run_id, "NODE_FALLBACK_SUCCEEDED", spec.node_id, metadata={"attempt": attempt})
                    return

                # Never overwrite a change someone made to this artifact while we ran.
                if self._promote_conflict(run_id, spec, rec, base_sha):
                    return

                # Success path: only now does the run's workspace change.
                if target is not None:
                    promote(staging, target, spec.include, exclude=seeded)
                else:
                    self._write_file_artifact(spec, output)
                commit_sha = self._commit_output(run_id, spec, f"{spec.node_id}: accept attempt {attempt}")
                # Files kept from an earlier block describe a problem that's now resolved.
                shutil.rmtree(self.workspace_dir / BLOCKED_DIRNAME / spec.node_id, ignore_errors=True)
                duration_ms = (time.time() - start_ts) * 1000
                artifacts[spec.node_id] = output
                rec.output_hash = hash_content(output)
                rec.checkpoint_ref = commit_sha
                rec.last_error = None
                rec.status = (
                    NodeStatus.AWAITING_APPROVAL if spec.requires_hitl else NodeStatus.COMPLETED
                )
                if rec.status == NodeStatus.COMPLETED:
                    self._accept(spec, rec)
                self.store.upsert_node(rec)
                self.store.log_lineage(
                    run_id=run_id,
                    node_id=spec.node_id,
                    attempt=attempt,
                    prompt_hash=rec.input_hash,
                    upstream_hashes=upstream_hashes,
                    artifact_path=spec.artifact_ref,
                    rationale=rationale,
                    commit_sha=commit_sha,
                    author=self.repo.author(),
                )
                event = "HITL_CHECKPOINT_PAUSED" if spec.requires_hitl else "NODE_COMPLETED"
                self.store.emit_event(
                    run_id, event, spec.node_id, duration_ms=duration_ms, metadata={"commit": commit_sha}
                )
                if fallback:
                    self.store.emit_event(run_id, "NODE_FALLBACK_SUCCEEDED", spec.node_id, metadata={"attempt": attempt})
                return

            except AgentStopped as stop:
                self._mark_interrupted(
                    run_id, rec, f"Interrupted during attempt {attempt} ({stop}); re-runs on resume",
                    reason="stopped",
                )
                return
            except UsageLimitReached as limit:
                # Retrying can't help until the limit resets: pause the whole run
                # (other running calls are cancelled) and don't count the attempt.
                self._pause_for_usage_limit(run_id, spec.node_id, limit)
                self._mark_interrupted(
                    run_id, rec, f"Paused during attempt {attempt}: {limit}; re-runs when the run resumes",
                    reason="usage_limit",
                )
                return
            except Exception as err:
                stage_spent += getattr(err, "cost_usd", 0) or 0
                self.store.emit_event(run_id, "ATTEMPT_FAILED", spec.node_id, metadata={
                    "attempt": attempt, "agent": agent_spec.agent_variant,
                    "cause": failure_cause(err), "error": str(err)[:500],
                })
                # Keep the review in front of the agent on every retry, not just the first.
                feedback = (
                    f"{review_feedback}\n\nYour last revision also failed validation: {err}"
                    if review_feedback else str(err)
                )
                rec.last_error = str(err)
                self.store.upsert_node(rec)
                # Another attempt by the same agent is a retry; a switch to the
                # fallback agent is announced when it starts.
                if attempt < len(schedule) and schedule[attempt] is agent_spec:
                    self.store.emit_event(
                        run_id, "NODE_RETRY", spec.node_id,
                        metadata={"attempt": attempt, "error": feedback, "agent": agent_spec.agent_variant},
                    )

        # 5. Every attempt failed (the fallback's too): the stage is rolled back.
        # Its failed attempts never reached the workspace; rollback settings may undo more.
        rec.status = NodeStatus.ROLLED_BACK
        self.store.upsert_node(rec)
        if spec.rollback_to == "last_good" or spec.rollback_command:
            # Restoring changes other stages' files: wait until no stage is running.
            self._pending_rollbacks.append((spec.node_id, feedback or rec.last_error or ""))
        else:
            self.store.emit_event(run_id, "NODE_ROLLBACK", spec.node_id, metadata={"error": feedback})

    def _write_file_artifact(self, spec: StageSpec, output: str):
        path = self.workspace_dir / spec.artifact_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(output, encoding="utf-8")

    def _commit_output(self, run_id: str, spec: StageSpec, message: str) -> Optional[str]:
        """Commits a stage's accepted output. Unchanged output keeps the current commit."""
        sha = self.repo.commit([spec.artifact_ref], message, run_id, spec.node_id)
        if sha:
            self._publish_base()
        return sha or self.repo.head()

    def _promote_conflict(
        self, run_id: str, spec: StageSpec, rec: NodeRecord, base_sha: Optional[str]
    ) -> bool:
        """True (and the stage is set to re-run) if its artifact changed since the stage started.

        A committed change is picked up as an external change on the next round and
        the stage re-runs on top of it. Uncommitted edits stop the run until committed.
        """
        ref = spec.artifact_ref
        uncommitted = self.repo.dirty([ref])
        commits = self.repo.external_commits(base_sha, [ref]) if base_sha else []
        if not uncommitted and not commits:
            return False
        rec.status = NodeStatus.STALE
        if commits:
            rec.last_error = (
                f"Not promoted: {ref} changed while the stage ran ({commits[-1].describe()}); "
                "re-running on top of that change"
            )
        else:
            rec.last_error = (
                f"Not promoted: uncommitted changes to {', '.join(uncommitted[:5])}; "
                "commit them to continue"
            )
        self.store.upsert_node(rec)
        self.store.emit_event(
            run_id, "PROMOTE_CONFLICT", spec.node_id,
            metadata={"commits": [c.to_dict() for c in commits], "uncommitted": uncommitted},
        )
        return True

    # -- agent calls: timeouts, budgets, stopping a run mid-call -----------------

    def _run_budget_left(self, run_id: str) -> Optional[float]:
        """Dollars the run may still spend on agents (never below 0), or None for no limit."""
        if self.max_run_cost_usd is None:
            return None
        return max(0.0, self.max_run_cost_usd - self.store.agent_spend(run_id))

    async def _call_agent(
        self, run_id: str, spec: StageSpec, agent_spec: StageSpec, upstream_ctx: Dict[str, UpstreamArtifact],
        feedback: Optional[str], staging: Path, attempt: int, stage_left: Optional[float],
    ) -> tuple[str, str, float]:
        """Calls the executor, cancelling it on timeout or when the run is stopped.

        Each call is recorded as AGENT_CALL with its duration, outcome and reported
        cost, which is what budgets are counted from. Returns (reply, rationale, cost).
        """
        limits = [x for x in (stage_left, self._run_budget_left(run_id)) if x is not None]
        call_spec = dataclasses.replace(agent_spec, call_budget_usd=min(limits) if limits else None)
        task = asyncio.ensure_future(self.executor(call_spec, upstream_ctx, feedback, staging))
        started = time.monotonic()
        deadline = started + spec.timeout if spec.timeout else None
        outcome, cost, error = "ok", None, None
        try:
            while True:
                wait = self.poll_interval if deadline is None else max(0.0, min(self.poll_interval, deadline - time.monotonic()))
                done, _ = await asyncio.wait({task}, timeout=wait)
                if done:
                    result = task.result()
                    break
                halted = self.store.halt_reason(run_id)
                if halted:
                    outcome = "stopped"
                    await self._cancel(task)
                    raise AgentStopped(halted)
                if deadline is not None and time.monotonic() >= deadline:
                    outcome = "timeout"
                    await self._cancel(task)
                    self.store.emit_event(run_id, "AGENT_TIMEOUT", spec.node_id, metadata={
                        "attempt": attempt, "timeout_s": spec.timeout,
                    })
                    raise AgentTimeout(
                        f"Agent call timed out after {spec.timeout:.0f}s and was stopped; "
                        f"do less per attempt, or the stage's timeout is too short"
                    )
        except (AgentStopped, AgentTimeout):
            raise
        except UsageLimitReached as err:
            outcome, cost, error = "usage_limit", err.cost_usd, str(err)[:500]
            raise
        except Exception as err:
            outcome, cost, error = "error", getattr(err, "cost_usd", None), str(err)[:500]
            raise
        finally:
            meta = {"attempt": attempt, "agent": agent_spec.agent_variant, "outcome": outcome,
                    "budget_usd": call_spec.call_budget_usd}
            if outcome == "ok":
                usage = result[2] if len(result) > 2 and isinstance(result[2], dict) else {}
                cost = usage.get("cost_usd")
            if cost is not None:
                meta["cost_usd"] = cost
            if error:
                meta["error"] = error
            self.store.emit_event(
                run_id, "AGENT_CALL", spec.node_id, duration_ms=(time.monotonic() - started) * 1000, metadata=meta,
            )
        return result[0], result[1], float(cost or 0)

    def _pause_for_usage_limit(self, run_id: str, node_id: str, limit: UsageLimitReached):
        reason = USAGE_LIMIT_PAUSE + (f"; resets {limit.resets}" if limit.resets else "")
        if not self.store.usage_pause(run_id):  # parallel stages may hit it together
            self.store.set_halted(run_id, True, reason)
            self.store.emit_event(run_id, "USAGE_LIMIT_REACHED", node_id, metadata={
                "resets": limit.resets, "detail": str(limit)[:500],
            })

    def _clear_usage_pause(self, run_id: str):
        """A run paused by a usage limit tries again whenever it's run.

        If the limit hasn't reset, the first agent call fails at once and pauses it
        again. A stop set by a person is never cleared here.
        """
        reason = self.store.usage_pause(run_id)
        if reason:
            self.store.set_halted(run_id, False)
            self.store.emit_event(run_id, "RUN_RESUMED", metadata={"by": ORCHESTRATOR_NAME, "after": reason})

    @staticmethod
    async def _cancel(task: asyncio.Future):
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    # -- accepted versions, and rollback to the last good one ------------------

    def _ancestors(self, node_id: str) -> Set[str]:
        seen: Set[str] = set()
        stack = list(self.stages[node_id].dependencies)
        while stack:
            dep = stack.pop()
            if dep not in seen:
                seen.add(dep)
                stack.extend(self.stages[dep].dependencies)
        return seen

    def _topo_order(self) -> List[str]:
        """Stage ids, each after all of its dependencies."""
        order: List[str] = []
        placed: Set[str] = set()
        while len(order) < len(self.stages):
            for nid, spec in self.stages.items():
                if nid not in placed and all(d in placed for d in spec.dependencies):
                    order.append(nid)
                    placed.add(nid)
        return order

    def _live_input_hash(self, spec: StageSpec, artifacts: Dict[str, str]) -> str:
        ids = self._input_ids(spec, artifacts)
        return self._input_hash({d: artifacts.get(d, "") for d in ids})

    def _accept(self, spec: StageSpec, rec: NodeRecord):
        """Records the version a stage just accepted (it's now COMPLETED). The caller saves rec.

        If the stage and everything upstream of it are accepted and consistent with
        each other, and committed, HEAD is remembered as the stage's good commit:
        the state `rollback: {to: last_good}` returns to.
        """
        rec.accepted_input_hash = rec.input_hash
        rec.accepted_output_hash = rec.output_hash
        cone = self._ancestors(spec.node_id)
        paths = [REQUEST_FILENAME] + [self.stages[n].artifact_ref for n in sorted(cone | {spec.node_id})]
        if self.repo.dirty(paths):
            return
        live = self.load_artifacts(rec.run_id, pending=rec)
        if hash_content(live.get(spec.node_id, "")) != rec.output_hash:
            return
        if self._live_input_hash(spec, live) != rec.input_hash:
            return
        for nid in cone:
            other = self.store.get_node(rec.run_id, nid)
            if (
                other.status != NodeStatus.COMPLETED
                or other.output_hash != hash_content(live.get(nid, ""))
                or other.input_hash != self._live_input_hash(self.stages[nid], live)
            ):
                return
        rec.good_commit = self.repo.head()

    def _process_rollbacks(self, run_id: str, artifacts: Dict[str, str]):
        pending, self._pending_rollbacks = self._pending_rollbacks, []
        for nid, error in pending:
            if self.store.is_safe_stopped(run_id):
                # A rollback acts on the workspace (and maybe beyond): not under SAFE_STOP.
                self.store.emit_event(
                    run_id, "NODE_ROLLBACK", nid, metadata={"error": error, "skipped": "SAFE_STOP is on"}
                )
                continue
            self._roll_back(run_id, self.stages[nid], error, artifacts)

    def _roll_back(self, run_id: str, spec: StageSpec, error: str, artifacts: Dict[str, str]):
        """Undoes what the stage's rollback settings say, after every attempt failed."""
        nid = spec.node_id
        rec = self.store.get_node(run_id, nid)
        meta: Dict[str, object] = {"error": error}
        if rec.status != NodeStatus.ROLLED_BACK:  # e.g. restored by another stage's rollback
            meta["skipped"] = f"stage is now {rec.status.value}"
            self.store.emit_event(run_id, "NODE_ROLLBACK", nid, metadata=meta)
            return
        if spec.rollback_command:
            ok, output = self._run_rollback_command(run_id, spec, rec)
            meta["command"] = {"ok": ok, "output": output[-2000:]}
            if not ok:
                # Effects outside the workspace may still be live: don't pretend otherwise.
                rec.last_error = f"Rollback command failed ({output[-300:]}); nothing was restored. Last error: {error}"
                self.store.upsert_node(rec)
                self.store.emit_event(run_id, "NODE_ROLLBACK", nid, metadata=meta)
                return
        if spec.rollback_to == "last_good":
            not_restored = self._restore_last_good(run_id, spec, rec, error, artifacts, meta)
            if not_restored:
                meta["not_restored"] = not_restored
                rec.last_error = f"Not rolled back to a good version: {not_restored}. Last error: {error}"
                self.store.upsert_node(rec)
        self.store.emit_event(run_id, "NODE_ROLLBACK", nid, metadata=meta)

    def _run_rollback_command(self, run_id: str, spec: StageSpec, rec: NodeRecord) -> tuple[bool, str]:
        cmd = spec.rollback_command
        for key, value in {
            "run_id": run_id, "stage": spec.node_id, "good_commit": rec.good_commit or "",
            "python": sys.executable,
        }.items():
            cmd = cmd.replace("{" + key + "}", shlex.quote(value))
        status, out, err = run_shell(cmd, self.workspace_dir, spec.rollback_timeout)
        output = f"{out}{err}".strip()
        if status is None:
            return False, f"timed out after {spec.rollback_timeout:.0f}s"
        if status != 0:
            return False, output or f"exit status {status}"
        return True, output

    def _restore_last_good(
        self, run_id: str, spec: StageSpec, rec: NodeRecord, error: str,
        artifacts: Dict[str, str], meta: Dict[str, object],
    ) -> Optional[str]:
        """Returns the stage and everything upstream of it to its good commit.

        At that commit they were all accepted and consistent, so each is COMPLETED
        again there, with no new agent run or approval. Stages elsewhere in the graph
        are re-checked against the restored files. Returns why it couldn't, or None.
        """
        nid = spec.node_id
        good = rec.good_commit
        if not good or not self.repo.has_commit(good):
            return "the stage has no earlier version that was accepted together with its inputs"
        cone = self._ancestors(nid)
        changing = sorted(n for n in cone if self.store.get_node(run_id, n).status != NodeStatus.COMPLETED)
        if changing:
            return f"upstream stages {changing} are not COMPLETED"
        members = cone | {nid}
        for n in sorted(members):
            later = self.extended_by.get(n)
            if later is None:
                continue
            if later not in members and self.store.get_node(run_id, later).checkpoint_ref:
                return (
                    f"'{later}' has built on '{n}' in the same folder; restoring the folder would "
                    f"undo its work too"
                )
            ref = self.store.get_node(run_id, n).checkpoint_ref
            if ref and not self.repo.is_ancestor(ref, good):
                return f"'{n}' (which '{later}' builds on) has changed since that version"
        paths = [REQUEST_FILENAME] + [self.stages[n].artifact_ref for n in sorted(members)]
        dirty = self.repo.dirty(paths)
        if dirty:
            return f"uncommitted changes to {', '.join(dirty[:5])}"

        before = self.load_artifacts(run_id)
        self.repo.restore(good, paths)
        sha = self.repo.commit(
            paths, f"Roll back {nid} and its inputs to {good[:10]}\n\n"
            f"Every attempt at {nid} failed. Last error: {error[:1000]}", run_id, nid,
        )
        if sha:
            self._publish_base()
        live = self.load_artifacts(run_id)
        artifacts.clear()
        artifacts.update(live)
        head = self.repo.head()
        reverted = [n for n in [REQUEST_ID] + self._topo_order() if (n in members or n == REQUEST_ID) and before.get(n) != live.get(n)]
        meta.update({"restored_to": good, "commit": sha, "reverted": reverted})

        for n in self._topo_order():
            if n not in members:
                continue
            r = self.store.get_node(run_id, n)
            r.status = NodeStatus.COMPLETED
            r.output_hash = hash_content(live.get(n, ""))
            r.input_hash = self._live_input_hash(self.stages[n], live)
            r.accepted_input_hash, r.accepted_output_hash = r.input_hash, r.output_hash
            r.good_commit = head
            if n in reverted:
                r.checkpoint_ref = head
                r.last_error = f"Rolled back to {good[:10]} after {nid} failed every attempt"
                self.store.log_lineage(
                    run_id=run_id, node_id=n, attempt=0, prompt_hash="rollback", upstream_hashes={},
                    artifact_path=self.stages[n].artifact_ref,
                    rationale=f"Rolled back to {good[:10]}: {nid} failed every attempt ({error[:300]})",
                    commit_sha=head, author=self.repo.author(),
                )
            if n == nid:
                r.last_error = f"Rolled back to its last good version ({good[:10]}) after every attempt failed: {error}"
            self.store.upsert_node(r)

        # Work in progress on the failed version goes too.
        pr = self._open_pr(run_id, spec)
        if pr:
            self.forge.close(pr.number, f"Closed: every attempt failed, and `{nid}` was rolled back to `{good[:10]}`.")
            pr.state = CLOSED
            self.store.upsert_stage_pr(pr)
        task = self.store.get_task(run_id, nid)
        if task and task.kind == "blocked" and task.state == "OPEN":
            self._finish_task(
                run_id, task, f"`{nid}` was rolled back to its last good version (`{good[:10]}`); "
                f"the change that blocked it was reverted.", "BLOCK_ROLLED_BACK",
            )
        self._recheck_after_rollback(run_id, nid, members, live)
        return None

    def _recheck_after_rollback(self, run_id: str, failed: str, members: Set[str], live: Dict[str, str]):
        """Brings stages outside the rolled-back ones in line with the restored files.

        A stage whose accepted version was built on exactly these inputs is COMPLETED
        again (e.g. stages after the failed one, set STALE by the change that was
        reverted). One whose inputs no longer match what it was built on is STALE.
        """
        for nid in self._topo_order():
            if nid in members:
                continue
            spec = self.stages[nid]
            rec = self.store.get_node(run_id, nid)
            live_in = self._live_input_hash(spec, live)
            live_out = hash_content(live[nid]) if nid in live else None
            task = self.store.get_task(run_id, nid)
            busy = self._open_pr(run_id, spec) or (task and task.kind == "assignment" and task.state == "OPEN")
            deps_done = all(self.store.get_node(run_id, d).status == NodeStatus.COMPLETED for d in spec.dependencies)
            if (
                rec.status in (NodeStatus.STALE, NodeStatus.FAILED, NodeStatus.ROLLED_BACK)
                and deps_done and not busy and rec.accepted_output_hash
                and rec.accepted_input_hash == live_in and rec.accepted_output_hash == live_out
            ):
                rec.status = NodeStatus.COMPLETED
                rec.input_hash, rec.output_hash = live_in, live_out
                rec.last_error = None
                self.store.upsert_node(rec)
                self.store.emit_event(run_id, "NODE_RESTORED", nid, metadata={"rolled_back": failed})
            elif rec.status in (
                NodeStatus.COMPLETED, NodeStatus.AWAITING_APPROVAL, NodeStatus.AWAITING_HUMAN,
                NodeStatus.FAILED, NodeStatus.ROLLED_BACK,
            ) and rec.input_hash != live_in:
                rec.status = NodeStatus.STALE
                self.store.upsert_node(rec)
                self.store.emit_event(run_id, "NODE_MARKED_STALE", nid, metadata={"rolled_back": failed})

    # -- stages delivered as pull requests (review: pr) -----------------------

    def _open_pr(self, run_id: str, spec: StageSpec) -> Optional[StagePR]:
        pr = self.store.get_stage_pr(run_id, spec.node_id)
        return pr if pr and pr.state == "OPEN" else None

    @staticmethod
    def _branch_name(run_id: str, node_id: str) -> str:
        return f"orchestrator/{run_id}/{node_id}"

    def _prepare_revision(
        self, run_id: str, spec: StageSpec, pr: StagePR, stage_root: Path, target: Optional[Path]
    ) -> tuple[Optional[Path], Optional[str]]:
        """For a stage with an open PR: where its files start from, and the review to address.

        The review text is consumed here, so it's given to exactly one revision.
        """
        feedback = pr.pending_feedback
        if feedback:
            pr.pending_feedback = None
            self.store.upsert_stage_pr(pr)
        if not spec.artifact_dir:
            return target, feedback
        self.forge.fetch_branch(pr.branch)  # reviewers may have pushed fixups
        exported = stage_root / "pr"
        try:
            self.repo.export(pr.branch, spec.artifact_dir, exported)
        except GitError:
            return target, feedback  # nothing under artifact_dir on the branch yet
        return exported / spec.artifact_dir, feedback

    def _stage_previous_file(
        self, spec: StageSpec, pr: StagePR, staging: Path, feedback: Optional[str]
    ) -> Optional[str]:
        """File stages regenerate their whole reply; show the agent its previous revision."""
        previous = staging / "previous"
        try:
            self.repo.export(pr.branch, spec.artifact_path, previous)
        except GitError:
            return feedback
        make_read_only(previous)
        note = (
            f"Your previous revision, as it stands on PR #{pr.number}, is at "
            f"previous/{spec.artifact_path} in your working folder. Revise it rather than starting over."
        )
        return f"{feedback}\n\n{note}" if feedback else note

    def _deliver_as_pr(
        self,
        run_id: str,
        spec: StageSpec,
        rec: NodeRecord,
        artifacts: Dict[str, str],
        staging: Path,
        seeded: Dict[str, str],
        output: str,
        attempt: int,
        rationale: str,
        upstream_hashes: Dict[str, str],
        start_ts: float,
    ):
        """Commits a passing attempt to the stage's branch and opens or updates its PR."""
        nid = spec.node_id
        pr = self._open_pr(run_id, spec)
        branch = pr.branch if pr else self._branch_name(run_id, nid)

        def write(root: Path):
            if spec.artifact_dir:
                promote(staging, root / spec.artifact_dir, spec.include, exclude=seeded)
            else:
                path = root / spec.artifact_path
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(output, encoding="utf-8")

        # A new PR starts from the base branch as it is now; a revision builds on the PR.
        head, changed = self.repo.commit_on_branch(
            branch, branch if pr else "HEAD", write, [spec.artifact_ref],
            f"{nid}: attempt {attempt}", run_id, nid,
        )
        duration_ms = (time.time() - start_ts) * 1000
        shutil.rmtree(self.workspace_dir / BLOCKED_DIRNAME / nid, ignore_errors=True)
        rec.output_hash = hash_content(output)
        rec.last_error = None

        if pr is None and not changed:
            # Same as what's already accepted on the base branch: nothing to review.
            artifacts[nid] = output
            rec.checkpoint_ref = self.repo.head()
            rec.status = NodeStatus.COMPLETED
            self._accept(spec, rec)
            self.store.upsert_node(rec)
            self.store.log_lineage(
                run_id=run_id, node_id=nid, attempt=attempt, prompt_hash=rec.input_hash,
                upstream_hashes=upstream_hashes, artifact_path=spec.artifact_ref, rationale=rationale,
                commit_sha=rec.checkpoint_ref, author=self.repo.author(),
            )
            self.store.emit_event(run_id, "PR_SKIPPED", nid, metadata={"reason": "no changes from base"})
            self.store.emit_event(
                run_id, "NODE_COMPLETED", nid, duration_ms=duration_ms, metadata={"commit": rec.checkpoint_ref}
            )
            return

        self.forge.push_branch(branch, new=pr is None)
        if pr is None:
            base = self.repo.current_branch()
            ref = self.forge.open_pr(
                branch, base, f"[{run_id}] {nid}: {spec.artifact_ref}",
                self._pr_body(run_id, spec, attempt, rationale, upstream_hashes),
            )
            pr = StagePR(run_id, nid, ref.number, ref.url, branch, base_sha=self.repo.head(), head_sha=head)
            event = "PR_OPENED"
        else:
            note = "" if changed else "\n\n(This revision made no changes.)"
            self.forge.comment(pr.number, f"Revision from attempt {attempt}:\n\n{fit_summary(rationale)}{note}")
            pr.head_sha = head
            event = "PR_UPDATED"
        self.forge.set_check(pr.number, head, True, f"Exit gate passed on attempt {attempt}")
        self.store.upsert_stage_pr(pr)

        rec.status = NodeStatus.AWAITING_APPROVAL
        self.store.upsert_node(rec)
        self.store.log_lineage(
            run_id=run_id, node_id=nid, attempt=attempt, prompt_hash=rec.input_hash,
            upstream_hashes=upstream_hashes, artifact_path=spec.artifact_ref, rationale=rationale,
            commit_sha=head, author=self.repo.author(),
        )
        meta = {"number": pr.number, "url": pr.url, "head": head, "changed": changed}
        self.store.emit_event(run_id, event, nid, metadata=meta)
        self._request_reviews(run_id, spec, pr)
        self.store.emit_event(run_id, "HITL_CHECKPOINT_PAUSED", nid, duration_ms=duration_ms, metadata=meta)

    def _request_reviews(self, run_id: str, spec: StageSpec, pr: StagePR):
        """Asks everyone whose approval of the PR's head would count to review it.

        Called for each new version, because a forge drops a request once it's answered.
        Someone who can't be asked is recorded, and doesn't stop the run.
        """
        if not spec.approval:
            return
        asked = []
        for person in self.people.people.values():
            logins = sorted(name for name in person.logins if not name.endswith("[bot]"))
            if not logins or self.approval_refusal(run_id, spec, person.id, pr.head_sha):
                continue
            for login in logins:
                try:
                    self.forge.request_review(pr.number, login)
                    asked.append(login)
                except RuntimeError as err:
                    self.store.emit_event(run_id, "REVIEW_REQUEST_FAILED", spec.node_id, metadata={
                        "number": pr.number, "reviewer": login, "error": str(err)[:500],
                    })
        if asked:
            self.store.emit_event(run_id, "REVIEW_REQUESTED", spec.node_id, metadata={
                "number": pr.number, "reviewers": asked, "head": pr.head_sha,
            })

    def _pr_body(
        self, run_id: str, spec: StageSpec, attempt: int, rationale: str, upstream_hashes: Dict[str, str]
    ) -> str:
        inputs = "\n".join(f"- `{dep}`: `{h}`" for dep, h in upstream_hashes.items()) or "- (none)"
        return (
            f"Stage `{spec.node_id}` of run `{run_id}`, attempt {attempt}. Artifact: `{spec.artifact_ref}`.\n\n"
            f"Built from these inputs (output hashes):\n{inputs}\n\n"
            f"## Agent summary\n\n{fit_summary(rationale)}\n\n"
            f"---\n"
            f"- **Approve** to merge. The orchestrator merges on its next round and continues the run.\n"
            f"- **Request changes** to send your review to the agent, which pushes a revision here "
            f"(up to {self.max_review_rounds} rounds).\n"
            f"- **Push commits** to this branch to fix it yourself; they're recorded under your name.\n"
            f"- **Close** the PR to fail the stage.\n"
        )

    @staticmethod
    def _latest_reviews(reviews: List[Review]) -> Dict[str, Review]:
        """Each reviewer's most recent decision (comment-only reviews don't count)."""
        latest: Dict[str, Review] = {}
        for r in sorted(reviews, key=lambda r: r.submitted_at):
            if r.state in (APPROVED, CHANGES_REQUESTED):
                latest[r.reviewer] = r
        return latest

    def _approvers(self, status: PRStatus) -> List[str]:
        """Reviewers approving the current head, if nobody is blocking it."""
        latest = self._latest_reviews(status.reviews).values()
        if any(r.state == CHANGES_REQUESTED and r.commit == status.head_sha for r in latest):
            return []
        return sorted(r.reviewer for r in latest if r.state == APPROVED and r.commit == status.head_sha)

    @staticmethod
    def _review_feedback(pr: StagePR, reviews: List[Review]) -> str:
        lines = [f"Changes were requested in review of pull request #{pr.number} ({pr.url}). "
                 "Address every point below."]
        for r in reviews:
            lines.append(f"\n{r.reviewer} ({r.state.lower().replace('_', ' ')}):")
            lines.append(r.body.strip() or "(no summary)")
            lines.extend(f"  - {c}" for c in r.comments)
        return "\n".join(lines)

    def _sync_reviews(self, run_id: str) -> bool:
        """Acts on what reviewers did since the last round. Returns True if a PR merged."""
        if not self.forge:
            return False
        merged_any = False
        for nid, spec in self.stages.items():
            if spec.review != "pr":
                continue
            pr = self._open_pr(run_id, spec)
            if pr is None:
                continue
            rec = self.store.get_node(run_id, nid)
            status = self.forge.status(pr.number)

            if status.state == MERGED:  # merged by a person on the forge
                self._complete_merge(run_id, spec, rec, pr, status)
                merged_any = True
                continue
            if status.state == CLOSED:
                pr.state = CLOSED
                self.store.upsert_stage_pr(pr)
                by = f" by {status.closed_by}" if status.closed_by else ""
                rec.status = NodeStatus.FAILED
                rec.last_error = f"PR #{pr.number} was closed without merging{by}; rerun --node {nid} to try again"
                self.store.upsert_node(rec)
                self.store.emit_event(run_id, "PR_CLOSED", nid, metadata={"number": pr.number, "by": status.closed_by})
                continue

            new = sorted((r for r in status.reviews if r.submitted_at > pr.reviews_seen), key=lambda r: r.submitted_at)
            if new:
                pr.reviews_seen = new[-1].submitted_at
            blocking = [r for r in self._latest_reviews(new).values() if r.state == CHANGES_REQUESTED]
            if blocking:
                pr.rounds += 1
                who = ", ".join(r.reviewer for r in blocking)
                meta = {"number": pr.number, "reviewers": [r.reviewer for r in blocking], "round": pr.rounds}
                # People revise their own work as often as reviewers ask; agents get a limit.
                if pr.rounds > self.max_review_rounds and spec.executor != "human":
                    rec.status = NodeStatus.FAILED
                    rec.last_error = (
                        f"Changes requested on PR #{pr.number} by {who} after {self.max_review_rounds} "
                        f"revisions. Push a fix to {pr.branch} and approve, or close the PR"
                    )
                    self.store.emit_event(run_id, "PR_REVIEW_ROUNDS_EXHAUSTED", nid, metadata=meta)
                else:
                    pr.pending_feedback = self._review_feedback(pr, [r for r in new if r.state != APPROVED])
                    rec.status = NodeStatus.STALE
                    rec.last_error = (
                        f"Changes requested on PR #{pr.number} by {who}; "
                        f"revising (round {pr.rounds} of {self.max_review_rounds})"
                    )
                    self.store.emit_event(run_id, "PR_CHANGES_REQUESTED", nid, metadata=meta)
                self.store.upsert_stage_pr(pr)
                self.store.upsert_node(rec)
                continue
            self.store.upsert_stage_pr(pr)

            # FAILED covers "review rounds ran out" when a person then fixes and approves it.
            mergeable = (NodeStatus.AWAITING_APPROVAL, NodeStatus.FAILED)
            if spec.executor == "human":
                # Only a delivery whose checks passed, and only the exact commit checked.
                task = self.store.get_task(run_id, nid)
                mergeable = (NodeStatus.AWAITING_APPROVAL,) if task and task.checked_head == status.head_sha else ()
            if rec.status not in mergeable:
                continue
            approved = self._qualified_approvers(run_id, spec, pr, status)
            if len(approved) < (spec.approval.min_approvers if spec.approval else 1):
                continue
            try:
                self.forge.merge(
                    pr.number, f"Merge PR #{pr.number}: {nid} for run {run_id}", nid, head=status.head_sha
                )
            except MergeBlocked as err:
                # Approved but not mergeable yet: leave the PR open and retry next round.
                error = f"PR #{pr.number} is approved but could not be merged yet: {err}"
                if rec.last_error != error:
                    rec.last_error = error
                    self.store.upsert_node(rec)
                    self.store.emit_event(run_id, "PR_MERGE_BLOCKED", nid, metadata={"number": pr.number, "error": str(err)})
                continue
            except MergeConflict as err:
                base = self.repo.current_branch()
                self.forge.close(pr.number, f"Superseded: {err}. The stage is re-running on the current {base}.")
                pr.state = "SUPERSEDED"
                self.store.upsert_stage_pr(pr)
                rec.status = NodeStatus.STALE
                rec.last_error = f"PR #{pr.number} could not be merged ({err}); re-running on the current {base}"
                self.store.upsert_node(rec)
                self.store.emit_event(run_id, "PR_MERGE_CONFLICT", nid, metadata={"number": pr.number, "error": str(err)})
                continue
            self._complete_merge(run_id, spec, rec, pr, self.forge.status(pr.number), approved)
            merged_any = True
        return merged_any

    def _complete_merge(
        self, run_id: str, spec: StageSpec, rec: NodeRecord, pr: StagePR, status: PRStatus,
        approved: Optional[List[str]] = None,
    ):
        """Accepts a merged PR. approved: the qualified approvers, when the orchestrator merged it."""
        nid = spec.node_id
        bypassed = None
        if spec.approval:
            if approved is None:  # merged by a person on the forge
                approved = self._qualified_approvers(run_id, spec, pr, status)
            if len(approved) < spec.approval.min_approvers:
                # The merge can't be undone from here; record that the rules were bypassed.
                bypassed = (
                    f"PR #{pr.number} was merged on the forge by {status.closed_by or 'someone'} without "
                    f"the approvals its rules need ({spec.approval.describe()}; qualified: "
                    f"{', '.join(approved) or 'none'})"
                )
                self.store.emit_event(run_id, "APPROVAL_BYPASSED", nid, metadata={
                    "number": pr.number, "merged_by": status.closed_by, "approvers": approved,
                    "needed": spec.approval.min_approvers,
                })
            for person in approved:
                self.store.add_approval(run_id, nid, status.head_sha, person, person, "pr")
        self.forge.sync_base(self.repo.current_branch())
        # Reviewers' commits on the branch are now on the base branch: credit them. A stage
        # with no accepted output yet counts from where its PR started, not all history.
        for commit in self.repo.external_commits(rec.checkpoint_ref or pr.base_sha, [spec.artifact_ref]):
            self._record_external_change(run_id, spec, commit)
        if approved is None:
            approved = self._approvers(status)
        approvers = approved or ([status.closed_by] if status.closed_by else [])
        approved_by = ", ".join(approvers) or "unknown"

        rec.status = NodeStatus.COMPLETED
        rec.checkpoint_ref = status.merge_sha or self.repo.head()
        rec.output_hash = hash_content(self.load_artifacts(run_id, pending=rec).get(nid, ""))
        rec.last_error = f"Approval bypassed: {bypassed}" if bypassed else None
        self._accept(spec, rec)
        self.store.upsert_node(rec)
        pr.state = MERGED
        self.store.upsert_stage_pr(pr)
        if pr.head_sha:
            self.store.set_lineage_approval(run_id, nid, pr.head_sha, approved_by)
        self.store.emit_event(
            run_id, "HITL_APPROVED", nid,
            metadata={"approver": approved_by, "commit": rec.checkpoint_ref, "pr": pr.number},
        )
        self.store.emit_event(
            run_id, "PR_MERGED", nid,
            metadata={"number": pr.number, "url": pr.url, "merge_sha": rec.checkpoint_ref, "approvers": approvers},
        )
        task = self.store.get_task(run_id, nid)
        if task and task.kind == "assignment" and task.state == "OPEN":
            self._finish_task(
                run_id, task, f"Delivered in PR #{pr.number}, merged as `{rec.checkpoint_ref[:10]}` "
                f"(approved by {approved_by}). The run continues.", "TASK_COMPLETED",
            )

    # -- approvals: roles and separation of duties ----------------------------------

    def approval_refusal(self, run_id: str, spec: StageSpec, identity: str, ref: Optional[str]) -> Optional[str]:
        """Why identity may not approve version ref of the stage, or None if they may.

        Fails closed: an approver who isn't listed, or a conflict that can't be
        checked (e.g. who wrote the request isn't recorded), refuses the approval.
        """
        policy = spec.approval
        if policy is None:
            return None
        person = self.people.resolve(identity)
        if person is None:
            return "not listed in workflow.people, so their roles and conflicts can't be checked"
        if policy.roles and not person.roles & set(policy.roles):
            held = ", ".join(sorted(person.roles)) or "none"
            return f"needs role {' or '.join(policy.roles)} (has: {held})"
        conflicts, unverifiable = self._conflicts(run_id, spec, ref)
        if person.id in conflicts:
            return f"separation of duties: {person.id} {conflicts[person.id]}"
        return unverifiable

    def _conflicts(self, run_id: str, spec: StageSpec, ref: Optional[str]) -> tuple[Dict[str, str], Optional[str]]:
        """People disqualified by the stage's separate_from, and why; plus any party that can't be checked."""
        conflicts: Dict[str, str] = {}
        unverifiable: Optional[str] = None
        # On an existing codebase, only this run's commits count: whoever wrote the
        # code it started from isn't an author of its output.
        baseline = self._baseline_commit(run_id)

        def add(identity: Optional[str], why: str):
            if identity:
                conflicts.setdefault(self.people.key(identity), why)

        def authors(stage: StageSpec, head: str, label: str):
            nonlocal unverifiable
            try:
                for c in self.repo.external_commits(baseline, [stage.artifact_ref], head=head):
                    add(c.author_email, f"committed {c.sha[:10]} to {label}")
            except GitError as err:
                unverifiable = unverifiable or f"can't check who committed to {label}: {err}"

        for party in spec.approval.separate_from:
            if party == "author":
                authors(spec, ref or "HEAD", f"'{spec.node_id}'")
            elif party == "requester":
                # Every version of request.md: the orchestrator commits what the CLI saved
                # (and records who for); anyone else's commit is its own author's.
                saved_by = {m.get("commit"): m.get("by") for m in self.store.events_of(run_id, "REQUEST_COMMITTED")}
                history = self.repo.log(f"{baseline}..HEAD" if baseline else "HEAD", [REQUEST_FILENAME])
                if not history:
                    unverifiable = unverifiable or "this run has no committed request.md, so the requester can't be ruled out"
                for commit, stage in history:
                    if not stage:  # no Orchestrator-Stage trailer: someone's own commit
                        add(commit.author_email, f"changed the run's request ({commit.sha[:10]})")
                    elif stage not in (REQUEST_ID, "workspace"):
                        continue  # e.g. a rollback: restores a version already accounted for
                    elif saved_by.get(commit.sha):
                        add(saved_by[commit.sha], "wrote or changed the run's request")
                    else:
                        unverifiable = unverifiable or (
                            f"who wrote request.md as of {commit.sha[:10]} isn't recorded, so the requester can't "
                            f"be ruled out; save the request again with cli.py run --request ... --requested-by"
                        )
            else:
                other = self.stages[party]
                authors(other, "HEAD", f"'{party}'")
                for row in self.store.approvals(run_id, party):
                    add(row["person"], f"approved '{party}'")
                for meta in self.store.events_of(run_id, "HITL_APPROVED", party):
                    for name in meta.get("approvers") or str(meta.get("approver", "")).split(", "):
                        add(name, f"approved '{party}'")
        return conflicts, unverifiable

    def _qualified_approvers(self, run_id: str, spec: StageSpec, pr: StagePR, status: PRStatus) -> List[str]:
        """PR approvals of the current head that the stage's rules accept (people's ids).

        A refused approval is recorded once as APPROVAL_REJECTED.
        """
        approvers = self._approvers(status)
        if not spec.approval:
            return approvers
        if status.head_sha and not self.repo.has_commit(status.head_sha):
            self.forge.fetch_branch(pr.branch)  # to see who committed to it
        seen = {(m.get("approver"), m.get("commit")) for m in self.store.events_of(run_id, "APPROVAL_REJECTED", spec.node_id)}
        qualified = set()
        for reviewer in approvers:
            refusal = self.approval_refusal(run_id, spec, reviewer, status.head_sha)
            if refusal is None:
                qualified.add(self.people.resolve(reviewer).id)
            elif (reviewer, status.head_sha) not in seen:
                self.store.emit_event(run_id, "APPROVAL_REJECTED", spec.node_id, metadata={
                    "approver": reviewer, "reason": refusal, "commit": status.head_sha, "pr": pr.number, "via": "pr",
                })
        return sorted(qualified)

    def approval_needs(self, run_id: str, node_id: str) -> Optional[str]:
        """For status: what a stage waiting at its gate still needs, if it has approval rules."""
        spec = self.stages[node_id]
        if not spec.approval:
            return None
        rec = self.store.get_node(run_id, node_id)
        ref = rec.checkpoint_ref
        if spec.review == "pr":
            pr = self._open_pr(run_id, spec)
            status = self.forge.status(pr.number) if pr else None
            have = self._qualified_approvers(run_id, spec, pr, status) if pr else []
            ref = status.head_sha if status and status.head_sha else ref  # the version under review
        else:
            have = sorted({a["person"] for a in self.store.approvals(run_id, node_id, rec.checkpoint_ref)})
        conflicts, _ = self._conflicts(run_id, spec, ref)
        line = f"{len(have)} of {spec.approval.min_approvers} approvals"
        if have:
            line += f" ({', '.join(have)})"
        line += f"; needs {spec.approval.describe()}"
        if conflicts:
            line += "; excluded: " + ", ".join(sorted(conflicts))
        return line

    # -- people: assigned stages (executor: human) and blocked-stage issues ---------

    def _inputs_list(self, spec: StageSpec, input_ids: List[str]) -> str:
        lines = []
        for dep_id in input_ids:
            if dep_id == BASELINE_ID:
                ref = "the existing code at the run's baseline commit"
            else:
                ref = REQUEST_FILENAME if dep_id == REQUEST_ID else self.stages[dep_id].artifact_ref
            lines.append(f"- `{dep_id}`: `{ref}`")
        return "\n".join(lines) or "- (none)"

    def _assign_human(
        self, run_id: str, spec: StageSpec, rec: NodeRecord, input_ids: List[str], upstream_text: Dict[str, str]
    ):
        """Hands a stage to a person: opens the assignment, or updates the open one."""
        nid = spec.node_id
        input_hash = self._input_hash(upstream_text)
        task = self.store.get_task(run_id, nid)
        if task and task.kind == "assignment" and task.state == "OPEN":
            self._update_assignment(run_id, spec, rec, task, input_hash)
            return

        base = self.repo.head()
        base_branch = self.repo.current_branch()
        branch = self._branch_name(run_id, nid)
        self.repo.set_branch(branch, base)
        self.forge.push_branch(branch, new=True)
        due_at = self.clock() + spec.due_in if spec.due_in else None
        who = ", ".join(f"@{a}" for a in spec.assignees) or "whoever picks this up"
        due = f" It's due by {_utc(due_at)}." if due_at else ""
        body = (
            f"Stage `{nid}` of run `{run_id}` is assigned to {who}.{due}\n\n"
            f"## Brief\n\n{spec.brief.strip() or '(The workflow gives no brief for this stage.)'}\n\n"
            f"## Inputs\n\nAs of commit `{base[:10]}` on `{base_branch}`:\n{self._inputs_list(spec, input_ids)}\n\n"
            f"## Deliverable\n\n"
            f"`{spec.artifact_ref}`, committed to the branch `{branch}` (it starts at `{base[:10]}`).\n\n"
            f"Each time the branch gets new commits, the orchestrator runs this stage's checks: "
            f"{spec.gate_summary or 'none are configured'}. The results are posted here and on the pull request. "
            f"When they pass, the pull request is ready for review; an approval merges it and the run continues. "
            f"Changes requested in review are posted here too.\n\n"
            f"Close this issue to hand the stage back: it fails, and `rerun --node {nid}` assigns it again."
        )
        ref = self.forge.open_issue(f"[{run_id}] {nid}: {spec.artifact_ref}", body, spec.assignees)
        self.store.upsert_task(StageTask(
            run_id, nid, "assignment", ref.number, ref.url, base, branch=branch, due_at=due_at,
        ))
        rec.status = NodeStatus.AWAITING_HUMAN
        rec.input_hash = input_hash
        rec.attempt = 0
        rec.last_error = None
        self.store.upsert_node(rec)
        self.store.emit_event(run_id, "TASK_ASSIGNED", nid, metadata={
            "number": ref.number, "url": ref.url, "branch": branch, "base": base,
            "assignees": spec.assignees, "due_at": due_at,
        })

    def _update_assignment(
        self, run_id: str, spec: StageSpec, rec: NodeRecord, task: StageTask, input_hash: str
    ):
        """The stage re-entered scheduling while a person has it: tell them why."""
        notes, recheck = [], False
        pr = self._open_pr(run_id, spec)
        if pr and pr.pending_feedback:
            notes.append(pr.pending_feedback + f"\n\nPush your changes to `{task.branch}`.")
            pr.pending_feedback = None
            self.store.upsert_stage_pr(pr)
        if rec.input_hash and rec.input_hash != input_hash:
            notes.append(
                f"The stage's inputs changed since it was assigned (now at `{self.repo.head()[:10]}` on "
                f"`{self.repo.current_branch()}`). Merge `{self.repo.current_branch()}` into `{task.branch}` "
                f"and update the deliverable if needed; the next push is checked against the new inputs."
            )
        if not notes:  # e.g. `rerun`: check the current delivery again
            recheck = True
            notes.append("A re-run was requested: the latest commit on the branch is checked again.")
        self.forge.comment_issue(task.number, "\n\n".join(notes))
        if recheck:
            task.checked_head = None
            self.store.upsert_task(task)
        rec.status = NodeStatus.AWAITING_HUMAN
        rec.input_hash = input_hash
        self.store.upsert_node(rec)
        self.store.emit_event(run_id, "TASK_UPDATED", spec.node_id, metadata={"number": task.number})

    def _sync_tasks(self, run_id: str):
        """Checks people's deliveries, deadlines, and issues closed on the forge."""
        if not self.forge:
            return
        for nid, spec in self.stages.items():
            task = self.store.get_task(run_id, nid)
            if task is None or task.state != "OPEN":
                continue
            rec = self.store.get_node(run_id, nid)
            if task.kind == "blocked":
                self._sync_blocked(run_id, spec, rec, task)
            else:
                self._sync_assignment(run_id, spec, rec, task)

    def _sync_assignment(self, run_id: str, spec: StageSpec, rec: NodeRecord, task: StageTask):
        nid = spec.node_id
        pr = self._open_pr(run_id, spec)
        if self.forge.issue_state(task.number) == CLOSED:
            if pr and self.forge.status(pr.number).state == MERGED:
                return  # delivered; _sync_reviews completes the stage this round
            task.state = CLOSED
            self.store.upsert_task(task)
            if pr:
                self.forge.close(pr.number, f"Assignment #{task.number} was closed, so this delivery is withdrawn.")
                pr.state = CLOSED
                self.store.upsert_stage_pr(pr)
            rec.status = NodeStatus.FAILED
            rec.last_error = (
                f"Assignment #{task.number} was closed without a delivery; rerun --node {nid} to assign it again"
            )
            self.store.upsert_node(rec)
            self.store.emit_event(run_id, "TASK_CLOSED", nid, metadata={"number": task.number})
            return
        if rec.status not in (NodeStatus.AWAITING_HUMAN, NodeStatus.AWAITING_APPROVAL):
            return

        self.forge.fetch_branch(task.branch)
        head = self.repo.rev(task.branch)
        if head and head not in (task.checked_head, task.base_sha):
            self._check_delivery(run_id, spec, rec, task, pr, head)

        if (
            rec.status == NodeStatus.AWAITING_HUMAN and task.due_at and not task.escalated
            and self.clock() > task.due_at
        ):
            who = " ".join(f"@{p}" for p in (spec.escalate_to or spec.assignees))
            self.forge.comment_issue(task.number, (
                f"{who} This assignment was due by {_utc(task.due_at)} and has no delivery that passes "
                f"its checks yet. Please follow up, or reassign it."
            ).strip())
            task.escalated = 1
            self.store.upsert_task(task)
            self.store.emit_event(run_id, "TASK_OVERDUE", nid, metadata={
                "number": task.number, "due_at": task.due_at, "escalated_to": spec.escalate_to or spec.assignees,
            })

    def _check_delivery(
        self, run_id: str, spec: StageSpec, rec: NodeRecord, task: StageTask, pr: Optional[StagePR], head: str
    ):
        """Runs the stage's checks on a person's latest commit and posts the result."""
        nid = spec.node_id
        ok, message, output = self._run_delivery_checks(run_id, spec, head)
        commit = self.repo.head_commit(head)
        task.checked_head = head
        self.store.upsert_task(task)
        rec.attempt += 1  # deliveries checked

        if pr is None:
            ref = self.forge.find_pr(task.branch) or self.forge.open_pr(
                task.branch, self.repo.current_branch(), f"[{run_id}] {nid}: {spec.artifact_ref}",
                f"Delivers assignment #{task.number} ({task.url}): stage `{nid}` of run `{run_id}`.\n\n"
                f"The orchestrator checks each new commit on this branch and posts the result as the "
                f"`orchestrator/exit-gate` status. Approve to merge once it passes; request changes to "
                f"send the author back to work.",
            )
            pr = StagePR(run_id, nid, ref.number, ref.url, task.branch, base_sha=task.base_sha, head_sha=head)
            self.store.emit_event(run_id, "PR_OPENED", nid, metadata={"number": ref.number, "url": ref.url, "head": head})
        pr.head_sha = head
        self.store.upsert_stage_pr(pr)
        self.forge.set_check(pr.number, head, ok, ("Checks passed" if ok else f"Checks failed: {message}")[:140])

        meta = {"number": pr.number, "head": head, "author": commit.author, "ok": ok, "message": message}
        if ok:
            rec.status = NodeStatus.AWAITING_APPROVAL
            rec.output_hash = hash_content(output)
            rec.last_error = None
            self.forge.comment_issue(
                task.number, f"Checks passed on `{head[:10]}` ({commit.author}). PR #{pr.number} is ready for review."
            )
            self.store.emit_event(run_id, "DELIVERY_CHECKS_PASSED", nid, metadata=meta)
            self._request_reviews(run_id, spec, pr)
            self.store.emit_event(run_id, "HITL_CHECKPOINT_PAUSED", nid, metadata=meta)
        else:
            rec.status = NodeStatus.AWAITING_HUMAN
            rec.last_error = f"Checks failed on {head[:10]}: {message}"
            text = f"Checks failed on `{head[:10]}` ({commit.author}):\n\n{message}\n\nPush a fix to `{task.branch}`."
            self.forge.comment_issue(task.number, text)
            self.forge.comment(pr.number, text)
            self.store.emit_event(run_id, "DELIVERY_CHECKS_FAILED", nid, metadata=meta)
        self.store.upsert_node(rec)

    def _run_delivery_checks(self, run_id: str, spec: StageSpec, head: str) -> tuple[bool, str, str]:
        """The checks an agent's attempt gets (policy guard, exit gate), on a commit.

        The commit's files are laid out as the agent's working folder would be:
        the stage's own files, plus seed_from dependencies' files beside them, and
        read-only copies of the stage's current inputs for the gate ({inputs_dir}).
        Returns (ok, message, output).
        """
        root = self.workspace_dir / STAGING_DIRNAME / spec.node_id
        shutil.rmtree(root, ignore_errors=True)
        export, work = root / "export", root / "work"
        work.mkdir(parents=True)
        try:
            if spec.artifact_dir:
                try:
                    self.repo.export(head, spec.artifact_dir, export)
                except GitError:
                    return False, f"No files under {spec.artifact_ref} on the branch", ""
                copy_files(export / spec.artifact_dir, work, spec.include)
                output = bundle_dir(work, spec.include)
                seeded: Dict[str, str] = {}
                for dep_id in spec.seed_from:
                    dep = self.stages[dep_id]
                    try:
                        self.repo.export(head, dep.artifact_dir, export)
                    except GitError:
                        continue
                    for path in list_files(export / dep.artifact_dir, dep.include):
                        rel = path.relative_to(export / dep.artifact_dir)
                        (work / rel).parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(path, work / rel)
                        seeded[rel.as_posix()] = file_digest(work / rel)
                if not output:
                    return False, f"No files matching {spec.include} under {spec.artifact_ref}", ""
            else:
                try:
                    self.repo.export(head, spec.artifact_path, export)
                except GitError:
                    return False, f"{spec.artifact_path} is not on the branch", ""
                output = (export / spec.artifact_path).read_text(encoding="utf-8")
            ok, msg = self.policy_guard(spec.node_id, output)
            if not ok:
                return False, f"Policy violation: {msg}", output
            if spec.exit_gate:
                artifacts = self.load_artifacts(run_id)
                self._snapshot_inputs(run_id, self._input_ids(spec, artifacts), artifacts, root / "inputs")
                ok, msg = spec.exit_gate(spec.node_id, output, work)
                if not ok:
                    return False, f"Exit gate failed: {msg}", output
            return True, "Passed", output
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def _finish_task(self, run_id: str, task: StageTask, comment: str, event: str, metadata: Optional[dict] = None):
        if self.forge.issue_state(task.number) == CLOSED:
            self.forge.comment_issue(task.number, comment)
        else:
            self.forge.close_issue(task.number, comment)
        task.state = "DONE"
        self.store.upsert_task(task)
        self.store.emit_event(run_id, event, task.node_id, metadata={"number": task.number, **(metadata or {})})

    def _report_block(
        self, run_id: str, spec: StageSpec, reason: str, kept: Optional[str], artifacts: Dict[str, str],
        headline: Optional[str] = None,
    ):
        """Asks a person for help with a blocked stage, on a new or the existing issue."""
        if not (self.forge and self.blocked_issues):
            return
        nid = spec.node_id
        headline = headline or f"The agent for stage `{nid}` of run `{run_id}` stopped and asked for help"
        files = f"Working files from the attempt are kept in `{kept}` in the run workspace.\n\n" if kept else ""
        task = self.store.get_task(run_id, nid)
        if task and task.kind == "blocked" and task.state == "OPEN":
            self.forge.comment_issue(task.number, f"Re-ran, and blocked again:\n\n> {reason}\n\n{files}".strip())
            task.reason = reason
            self.store.upsert_task(task)
            self.store.emit_event(run_id, "BLOCKED_ISSUE_UPDATED", nid, metadata={"number": task.number, "reason": reason})
            return
        base = self.repo.head()
        body = (
            f"{headline}:\n\n> {reason}\n\n"
            f"{files}"
            f"Its inputs, as of commit `{base[:10]}` on `{self.repo.current_branch()}`:\n"
            f"{self._inputs_list(spec, self._input_ids(spec, artifacts))}\n\n"
            f"## How this gets resolved\n\n"
            f"Fix whatever is wrong in the inputs and commit it, directly or through a pull request. "
            f"The orchestrator records your commit under your name, re-runs `{nid}`, and closes this issue "
            f"once the stage gets past the block. If it blocks again, the new reason is posted here."
        )
        ref = self.forge.open_issue(f"[{run_id}] {nid} is blocked: {reason[:80]}", body, [])
        self.store.upsert_task(StageTask(run_id, nid, "blocked", ref.number, ref.url, base, reason=reason))
        self.store.emit_event(run_id, "BLOCKED_ISSUE_OPENED", nid, metadata={
            "number": ref.number, "url": ref.url, "reason": reason,
        })

    def _sync_blocked(self, run_id: str, spec: StageSpec, rec: NodeRecord, task: StageTask):
        nid = spec.node_id
        if rec.status in (NodeStatus.COMPLETED, NodeStatus.AWAITING_APPROVAL):
            # Got past the block: name the commits that did it.
            paths = [REQUEST_FILENAME] + [s.artifact_ref for s in self.stages.values()]
            fixes = self.repo.external_commits(task.base_sha, paths) if task.base_sha else []
            listed = "\n".join(f"- `{c.sha[:10]}` {c.author}: {c.subject}" for c in fixes) or (
                "- (no commits by people; it passed on a re-run)"
            )
            state = "passed its checks and awaits approval" if rec.status == NodeStatus.AWAITING_APPROVAL else "completed"
            self._finish_task(
                run_id, task,
                f"Resolved: `{nid}` re-ran and {state} (at `{(rec.checkpoint_ref or self.repo.head())[:10]}`).\n\n"
                f"Changes since it blocked:\n{listed}",
                "BLOCK_RESOLVED", {"fixes": [c.to_dict() for c in fixes]},
            )
            return
        if self.forge.issue_state(task.number) == CLOSED:
            # Closed by a person while still blocked: they've dismissed it. The stage stays failed.
            task.state = CLOSED
            self.store.upsert_task(task)
            self.store.emit_event(run_id, "BLOCKED_ISSUE_CLOSED", nid, metadata={"number": task.number})


def _utc(epoch: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(epoch))
