import asyncio
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Awaitable, Callable, Dict, List, Optional, Set
from .gitrepo import ORCHESTRATOR_EMAIL, ORCHESTRATOR_NAME, Commit, RunRepo
from .state import NodeRecord, NodeStatus, StateStore, hash_content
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
    requires_hitl: bool = False
    max_retries: int = 2
    entry_gate: Optional[Callable[[str, Dict[str, str]], tuple[bool, str]]] = None
    # (node_id, output, staging_dir) -> (ok, message)
    exit_gate: Optional[Callable[[str, str, Path], tuple[bool, str]]] = None
    fallback_fn: Optional[Callable[[str, str], Awaitable[str]]] = None
    rollback_fn: Optional[Callable[[str, Optional[str]], Awaitable[None]]] = None

    @property
    def artifact_ref(self) -> str:
        return f"{self.artifact_dir}/" if self.artifact_dir else self.artifact_path


# The run's request is an input, not a stage: stages with no dependencies receive
# it as their upstream artifact, under this id, as the file request.md.
REQUEST_ID = "request"
REQUEST_FILENAME = "request.md"

# An agent that can't do its stage replies with this line instead of a deliverable.
# A blocked stage fails at once: retrying won't supply a missing input.
BLOCKED_RE = re.compile(r"^STAGE-BLOCKED:\s*(.+)$", re.MULTILINE)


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
# (spec, upstream, feedback, staging_dir) -> (reply, rationale).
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
    ):
        self.store = store
        self.stages: Dict[str, StageSpec] = {s.node_id: s for s in stages}
        self.executor = executor
        self.policy_guard = policy_guard
        self.workspace_dir = Path(workspace_dir)
        # Every accepted output is a commit; other commits are developers' changes.
        self.repo = RunRepo(self.workspace_dir)
        self._validate_dag()

    def _validate_dag(self):
        if REQUEST_ID in self.stages:
            raise ValueError(f"'{REQUEST_ID}' is reserved for the run's request; rename that stage")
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

    def load_artifacts(self) -> Dict[str, str]:
        """The run's request and each stage's current output, read from the workspace.

        Folder outputs are bundled into one text, the form used for hashing and gates.
        """
        artifacts: Dict[str, str] = {}
        request_path = self.workspace_dir / REQUEST_FILENAME
        if request_path.exists():
            artifacts[REQUEST_ID] = request_path.read_text(encoding="utf-8")
        for nid, spec in self.stages.items():
            if spec.artifact_dir:
                bundle = bundle_dir(self.workspace_dir / spec.artifact_dir, spec.include)
                if bundle:
                    artifacts[nid] = bundle
                continue
            path = self.workspace_dir / spec.artifact_path
            if path.exists():
                artifacts[nid] = path.read_text(encoding="utf-8")
        return artifacts

    def _sync_external_changes(self, run_id: str, artifacts: Dict[str, str]) -> bool:
        """Records developers' commits to artifacts since the orchestrator last saw them.

        Raises UncommittedChanges if an artifact has edits nobody committed: they
        can't be attributed. Returns True if commits were found, after reloading
        artifacts (in place) so drift detection sees the new versions.
        """
        uncommitted = self.repo.dirty(spec.artifact_ref for spec in self.stages.values())
        if uncommitted:
            self.store.emit_event(run_id, "UNCOMMITTED_CHANGES", metadata={"paths": uncommitted})
            raise UncommittedChanges(self.workspace_dir, uncommitted)

        found = False
        for nid, spec in self.stages.items():
            rec = self.store.get_node(run_id, nid)
            commits = self.repo.external_commits(rec.checkpoint_ref, [spec.artifact_ref])
            if not commits:
                continue
            found = True
            for commit in commits:
                self._record_external_change(run_id, spec, commit)
            # Report each commit once: the stage's accepted version is now the developer's.
            rec.checkpoint_ref = commits[-1].sha
            self.store.upsert_node(rec)
        if found:
            fresh = self.load_artifacts()
            artifacts.clear()
            artifacts.update(fresh)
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

    def _commit_request(self, run_id: str):
        """The CLI writes request.md; commit it so the request's history is in the repo too."""
        if self.repo.dirty([REQUEST_FILENAME]):
            sha = self.repo.commit([REQUEST_FILENAME], "Update the run's request", run_id, REQUEST_ID)
            self.store.emit_event(run_id, "REQUEST_COMMITTED", metadata={"commit": sha})

    def propagate_upstream_drift(self, run_id: str, current_artifacts: Dict[str, str]):
        """Dynamic re-planning: marks downstream nodes STALE if upstream artifact hashes changed."""
        changed_nodes: Set[str] = set()
        for nid, spec in self.stages.items():
            rec = self.store.get_node(run_id, nid)
            if rec.status == NodeStatus.COMPLETED and nid in current_artifacts:
                live_hash = hash_content(current_artifacts[nid])
                if rec.output_hash and live_hash != rec.output_hash:
                    rec.output_hash = live_hash
                    self.store.upsert_node(rec)
                    changed_nodes.add(nid)
                    self.store.emit_event(run_id, "UPSTREAM_DRIFT_DETECTED", nid)

        # A changed request invalidates the stages that consumed it, and so everything after them.
        if REQUEST_ID in current_artifacts:
            expected = self._input_hash({REQUEST_ID: current_artifacts[REQUEST_ID]})
            for nid, spec in self.stages.items():
                if spec.dependencies:
                    continue
                rec = self.store.get_node(run_id, nid)
                if rec.status in (NodeStatus.COMPLETED, NodeStatus.AWAITING_APPROVAL) and rec.input_hash != expected:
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
                    if rec.status in (
                        NodeStatus.COMPLETED,
                        NodeStatus.AWAITING_APPROVAL,
                        NodeStatus.FAILED,
                        NodeStatus.ROLLED_BACK,
                    ):
                        rec.status = NodeStatus.STALE
                        self.store.upsert_node(rec)
                        self.store.emit_event(run_id, "NODE_MARKED_STALE", nid)
                        queue.append(nid)

    def approve_node(self, run_id: str, node_id: str, approver: str):
        rec = self.store.get_node(run_id, node_id)
        if rec.status != NodeStatus.AWAITING_APPROVAL:
            raise RuntimeError(f"Node '{node_id}' is in state {rec.status}, not AWAITING_APPROVAL")
        rec.status = NodeStatus.COMPLETED
        self.store.upsert_node(rec)
        # Name the exact version approved: a developer may have committed to it since.
        self.store.emit_event(
            run_id, "HITL_APPROVED", node_id,
            metadata={"approver": approver, "commit": rec.checkpoint_ref},
        )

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

    async def run(self, run_id: str, artifacts: Optional[Dict[str, str]] = None) -> str:
        """Runs every stage that's ready until the workflow completes or can't go on.

        artifacts defaults to the workspace's contents and is updated in place as
        stages finish. Raises UncommittedChanges if an artifact has uncommitted edits.
        """
        if artifacts is None:
            artifacts = self.load_artifacts()
        self.store.create_run(run_id, list(self.stages.keys()))
        self.repo.ensure(run_id)
        self._commit_request(run_id)
        self._recover_interrupted(run_id)
        self._sync_external_changes(run_id, artifacts)
        self.propagate_upstream_drift(run_id, artifacts)

        while True:
            if self.store.is_safe_stopped(run_id):
                self.store.emit_event(run_id, "SAFE_STOP_TRIGGERED")
                return "HALTED"

            # A developer may have committed while the last round ran.
            if self._sync_external_changes(run_id, artifacts):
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

            if not runnable:
                if any(r.status == NodeStatus.AWAITING_APPROVAL for r in records.values()):
                    return "AWAITING_APPROVAL"
                return "BLOCKED_OR_FAILED"

            # Execute independent stages concurrently (Parallelism + Sync Barrier)
            await asyncio.gather(*(self._execute_stage(run_id, spec, artifacts) for spec in runnable))

    @staticmethod
    def _input_hash(upstream_text: Dict[str, str]) -> str:
        return hash_content(str({d: hash_content(txt) for d, txt in upstream_text.items()}))

    def _input_ids(self, spec: StageSpec, artifacts: Dict[str, str]) -> List[str]:
        """A stage's inputs: its dependencies, or the request for a stage with none."""
        if not spec.dependencies and REQUEST_ID in artifacts:
            return [REQUEST_ID]
        return list(spec.dependencies)

    def _snapshot_inputs(
        self, input_ids: List[str], artifacts: Dict[str, str], inputs_dir: Path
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
            dep = self.stages[dep_id]
            if dep.artifact_dir:
                copy_files(self.workspace_dir / dep.artifact_dir, root, dep.include)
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
                rec.status = NodeStatus.FAILED
                rec.last_error = f"Entry gate failed: {reason}"
                self.store.upsert_node(rec)
                self.store.emit_event(run_id, "ENTRY_GATE_FAILED", spec.node_id, metadata={"reason": reason})
                return

        rec.status = NodeStatus.RUNNING
        rec.input_hash = self._input_hash(upstream_text)
        self.store.upsert_node(rec)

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
            upstream = self._snapshot_inputs(input_ids, artifacts, stage_root / "inputs")
            # Starts from this stage's own last accepted output; seed_from files are
            # layered on top in each attempt (_seed_upstream) and are never promoted.
            reset_staging(staging, seed_from=target, include=spec.include)
            await self._attempt_stage(
                run_id, spec, artifacts, rec, upstream, upstream_hashes, staging, target, base_sha
            )
        finally:
            shutil.rmtree(stage_root, ignore_errors=True)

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
    ):
        feedback: Optional[str] = None
        for attempt in range(1, spec.max_retries + 2):
            if self.store.is_safe_stopped(run_id):
                # Don't leave the stage RUNNING: nothing would ever pick it up again.
                # STALE makes it re-run (from attempt 1) when the run resumes.
                self._mark_interrupted(
                    run_id, rec, f"Interrupted by SAFE_STOP before attempt {attempt}; re-runs on resume",
                    reason="safe_stop",
                )
                return

            rec.attempt = attempt
            start_ts = time.time()
            try:
                seeded = self._seed_upstream(spec, upstream_ctx, staging)

                # 2. Invoke Claude Code Executor
                reply, rationale = await self.executor(spec, upstream_ctx, feedback, staging)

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
                    author=f"{ORCHESTRATOR_NAME} <{ORCHESTRATOR_EMAIL}>",
                )
                event = "HITL_CHECKPOINT_PAUSED" if spec.requires_hitl else "NODE_COMPLETED"
                self.store.emit_event(
                    run_id, event, spec.node_id, duration_ms=duration_ms, metadata={"commit": commit_sha}
                )
                return

            except Exception as err:
                feedback = str(err)
                rec.last_error = feedback
                self.store.upsert_node(rec)
                if attempt <= spec.max_retries:
                    self.store.emit_event(
                        run_id, "NODE_RETRY", spec.node_id, metadata={"attempt": attempt, "error": feedback}
                    )
                else:
                    # 5. Bounded Retries Exhausted -> Try Fallback, else Rollback
                    if spec.fallback_fn:
                        fallback_out = await spec.fallback_fn(spec.node_id, feedback)
                        artifacts[spec.node_id] = fallback_out
                        if target is None:
                            self._write_file_artifact(spec, fallback_out)
                        rec.checkpoint_ref = self._commit_output(
                            run_id, spec, f"{spec.node_id}: fallback output"
                        )
                        rec.output_hash = hash_content(fallback_out)
                        rec.status = NodeStatus.COMPLETED
                        self.store.upsert_node(rec)
                        self.store.emit_event(
                            run_id, "NODE_FALLBACK_SUCCEEDED", spec.node_id,
                            metadata={"commit": rec.checkpoint_ref},
                        )
                        return

                    if spec.rollback_fn:
                        await spec.rollback_fn(spec.node_id, rec.checkpoint_ref)
                    rec.status = NodeStatus.ROLLED_BACK
                    self.store.upsert_node(rec)
                    self.store.emit_event(
                        run_id, "NODE_ROLLBACK", spec.node_id, metadata={"error": feedback}
                    )

    def _write_file_artifact(self, spec: StageSpec, output: str):
        path = self.workspace_dir / spec.artifact_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(output, encoding="utf-8")

    def _commit_output(self, run_id: str, spec: StageSpec, message: str) -> Optional[str]:
        """Commits a stage's accepted output. Unchanged output keeps the current commit."""
        return self.repo.commit([spec.artifact_ref], message, run_id, spec.node_id) or self.repo.head()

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
