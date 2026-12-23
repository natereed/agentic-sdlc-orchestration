import hashlib
import json
import sqlite3
import threading
import time
from dataclasses import dataclass, field, asdict
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional


class NodeStatus(str, Enum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    AWAITING_APPROVAL = "AWAITING_APPROVAL"
    AWAITING_HUMAN = "AWAITING_HUMAN"  # assigned to a person (executor: human)
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    STALE = "STALE"
    ROLLED_BACK = "ROLLED_BACK"


@dataclass
class NodeRecord:
    run_id: str
    node_id: str
    status: NodeStatus = NodeStatus.PENDING
    attempt: int = 0
    input_hash: Optional[str] = None
    output_hash: Optional[str] = None
    checkpoint_ref: Optional[str] = None  # e.g., git commit SHA
    last_error: Optional[str] = None
    updated_at: float = field(default_factory=time.time)
    # The inputs and output of the version last accepted (COMPLETED), and the last
    # commit at which that version and everything upstream of it were accepted and
    # consistent: what `rollback: {to: last_good}` restores.
    accepted_input_hash: Optional[str] = None
    accepted_output_hash: Optional[str] = None
    good_commit: Optional[str] = None


@dataclass
class StagePR:
    """The pull request carrying a `review: pr` stage's latest output."""

    run_id: str
    node_id: str
    number: int
    url: str
    branch: str
    base_sha: str  # base branch HEAD when the PR was opened
    head_sha: Optional[str] = None  # the revision the orchestrator last pushed
    state: str = "OPEN"  # OPEN | MERGED | CLOSED | SUPERSEDED
    rounds: int = 0  # times changes were requested
    reviews_seen: str = ""  # submitted_at of the newest review already handled
    pending_feedback: Optional[str] = None  # review text for the next revision


@dataclass
class StageTask:
    """An issue asking a person to act on a stage.

    kind "assignment": the stage's executor is a person, who delivers on `branch`.
    kind "blocked": the agent replied STAGE-BLOCKED; the issue closes itself once
    the stage gets past the block.
    """

    run_id: str
    node_id: str
    kind: str  # assignment | blocked
    number: int
    url: str
    base_sha: Optional[str]  # base branch HEAD when the issue was opened
    branch: Optional[str] = None  # assignment only
    state: str = "OPEN"  # OPEN | DONE (stage delivered / unblocked) | CLOSED (closed by a person)
    checked_head: Optional[str] = None  # branch head whose checks were last run
    due_at: Optional[float] = None  # epoch seconds
    escalated: int = 0
    reason: Optional[str] = None  # blocked only: the agent's STAGE-BLOCKED reason


class StateStore:
    def __init__(self, db_path: str = ".orchestrator/state.db"):
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._chain_lock = threading.Lock()
        self._init_schema()

    def _init_schema(self):
        with self.conn:
            self.conn.executescript("""
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    halted INTEGER DEFAULT 0,
                    created_at REAL NOT NULL,
                    halt_reason TEXT
                );
                CREATE TABLE IF NOT EXISTS node_states (
                    run_id TEXT,
                    node_id TEXT,
                    status TEXT NOT NULL,
                    attempt INTEGER DEFAULT 0,
                    input_hash TEXT,
                    output_hash TEXT,
                    checkpoint_ref TEXT,
                    last_error TEXT,
                    updated_at REAL,
                    accepted_input_hash TEXT,
                    accepted_output_hash TEXT,
                    good_commit TEXT,
                    PRIMARY KEY (run_id, node_id)
                );
                CREATE TABLE IF NOT EXISTS decision_lineage (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    node_id TEXT NOT NULL,
                    attempt INTEGER NOT NULL,
                    prompt_hash TEXT NOT NULL,
                    upstream_hashes TEXT NOT NULL,
                    artifact_path TEXT,
                    rationale TEXT,
                    approved_by TEXT,
                    timestamp REAL NOT NULL,
                    commit_sha TEXT,
                    author TEXT
                );
                CREATE TABLE IF NOT EXISTS approvals (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    node_id TEXT NOT NULL,
                    commit_sha TEXT,
                    identity TEXT NOT NULL,
                    person TEXT NOT NULL,
                    via TEXT NOT NULL,
                    timestamp REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS stage_prs (
                    run_id TEXT NOT NULL,
                    node_id TEXT NOT NULL,
                    number INTEGER NOT NULL,
                    url TEXT NOT NULL,
                    branch TEXT NOT NULL,
                    base_sha TEXT NOT NULL,
                    head_sha TEXT,
                    state TEXT NOT NULL,
                    rounds INTEGER DEFAULT 0,
                    reviews_seen TEXT DEFAULT '',
                    pending_feedback TEXT,
                    updated_at REAL,
                    PRIMARY KEY (run_id, node_id)
                );
                CREATE TABLE IF NOT EXISTS stage_tasks (
                    run_id TEXT NOT NULL,
                    node_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    number INTEGER NOT NULL,
                    url TEXT NOT NULL,
                    base_sha TEXT,
                    branch TEXT,
                    state TEXT NOT NULL,
                    checked_head TEXT,
                    due_at REAL,
                    escalated INTEGER DEFAULT 0,
                    reason TEXT,
                    updated_at REAL,
                    PRIMARY KEY (run_id, node_id)
                );
                CREATE TABLE IF NOT EXISTS audit_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    node_id TEXT,
                    event_type TEXT NOT NULL,
                    duration_ms REAL,
                    metadata TEXT,
                    timestamp REAL NOT NULL,
                    seq INTEGER,
                    prev_hash TEXT,
                    hash TEXT
                );
            """)
            # Databases created before the audit log was hash-chained: their earlier
            # events stay unchained (verify_audit reports them).
            have = {r["name"] for r in self.conn.execute("PRAGMA table_info(audit_events)")}
            for column, kind in (("seq", "INTEGER"), ("prev_hash", "TEXT"), ("hash", "TEXT")):
                if column not in have:
                    self.conn.execute(f"ALTER TABLE audit_events ADD COLUMN {column} {kind}")
            self.conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS audit_chain ON audit_events (run_id, seq)"
            )
            # Databases created before lineage recorded commits.
            have = {r["name"] for r in self.conn.execute("PRAGMA table_info(decision_lineage)")}
            for column in ("commit_sha", "author"):
                if column not in have:
                    self.conn.execute(f"ALTER TABLE decision_lineage ADD COLUMN {column} TEXT")
            # Databases created before a single run could be stopped.
            have = {r["name"] for r in self.conn.execute("PRAGMA table_info(runs)")}
            if "halt_reason" not in have:
                self.conn.execute("ALTER TABLE runs ADD COLUMN halt_reason TEXT")
            # Databases created before rollback to the last good version.
            have = {r["name"] for r in self.conn.execute("PRAGMA table_info(node_states)")}
            for column in ("accepted_input_hash", "accepted_output_hash", "good_commit"):
                if column not in have:
                    self.conn.execute(f"ALTER TABLE node_states ADD COLUMN {column} TEXT")

    def create_run(self, run_id: str, node_ids: List[str]):
        now = time.time()
        with self.conn:
            self.conn.execute(
                "INSERT OR IGNORE INTO runs (run_id, status, created_at) VALUES (?, ?, ?)",
                (run_id, "RUNNING", now),
            )
            for nid in node_ids:
                self.conn.execute(
                    """INSERT OR IGNORE INTO node_states (run_id, node_id, status, updated_at)
                       VALUES (?, ?, ?, ?)""",
                    (run_id, nid, NodeStatus.PENDING.value, now),
                )

    def node_ids(self, run_id: str) -> List[str]:
        """The stages recorded for a run, which can differ from those now in its workflow."""
        rows = self.conn.execute("SELECT node_id FROM node_states WHERE run_id = ? ORDER BY rowid", (run_id,))
        return [r["node_id"] for r in rows]

    def get_node(self, run_id: str, node_id: str) -> NodeRecord:
        row = self.conn.execute(
            "SELECT * FROM node_states WHERE run_id = ? AND node_id = ?",
            (run_id, node_id),
        ).fetchone()
        return NodeRecord(
            run_id=row["run_id"],
            node_id=row["node_id"],
            status=NodeStatus(row["status"]),
            attempt=row["attempt"],
            input_hash=row["input_hash"],
            output_hash=row["output_hash"],
            checkpoint_ref=row["checkpoint_ref"],
            last_error=row["last_error"],
            updated_at=row["updated_at"],
            accepted_input_hash=row["accepted_input_hash"],
            accepted_output_hash=row["accepted_output_hash"],
            good_commit=row["good_commit"],
        )

    def upsert_node(self, record: NodeRecord):
        record.updated_at = time.time()
        with self.conn:
            self.conn.execute(
                """INSERT INTO node_states
                   (run_id, node_id, status, attempt, input_hash, output_hash, checkpoint_ref, last_error,
                    updated_at, accepted_input_hash, accepted_output_hash, good_commit)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(run_id, node_id) DO UPDATE SET
                   status=excluded.status, attempt=excluded.attempt, input_hash=excluded.input_hash,
                   output_hash=excluded.output_hash, checkpoint_ref=excluded.checkpoint_ref,
                   last_error=excluded.last_error, updated_at=excluded.updated_at,
                   accepted_input_hash=excluded.accepted_input_hash,
                   accepted_output_hash=excluded.accepted_output_hash, good_commit=excluded.good_commit""",
                (
                    record.run_id,
                    record.node_id,
                    record.status.value,
                    record.attempt,
                    record.input_hash,
                    record.output_hash,
                    record.checkpoint_ref,
                    record.last_error,
                    record.updated_at,
                    record.accepted_input_hash,
                    record.accepted_output_hash,
                    record.good_commit,
                ),
            )

    def log_lineage(
        self,
        run_id: str,
        node_id: str,
        attempt: int,
        prompt_hash: str,
        upstream_hashes: Dict[str, str],
        artifact_path: str,
        rationale: str,
        approved_by: Optional[str] = None,
        commit_sha: Optional[str] = None,
        author: Optional[str] = None,
    ):
        with self.conn:
            self.conn.execute(
                """INSERT INTO decision_lineage
                   (run_id, node_id, attempt, prompt_hash, upstream_hashes, artifact_path, rationale,
                    approved_by, timestamp, commit_sha, author)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    node_id,
                    attempt,
                    prompt_hash,
                    json.dumps(upstream_hashes),
                    artifact_path,
                    rationale,
                    approved_by,
                    time.time(),
                    commit_sha,
                    author,
                ),
            )

    def get_stage_pr(self, run_id: str, node_id: str) -> Optional[StagePR]:
        row = self.conn.execute(
            "SELECT * FROM stage_prs WHERE run_id = ? AND node_id = ?", (run_id, node_id)
        ).fetchone()
        if row is None:
            return None
        return StagePR(**{k: row[k] for k in StagePR.__dataclass_fields__})

    def upsert_stage_pr(self, pr: StagePR):
        fields = list(StagePR.__dataclass_fields__)
        with self.conn:
            self.conn.execute(
                f"""INSERT OR REPLACE INTO stage_prs ({', '.join(fields)}, updated_at)
                    VALUES ({', '.join('?' for _ in fields)}, ?)""",
                [getattr(pr, f) for f in fields] + [time.time()],
            )

    def get_task(self, run_id: str, node_id: str) -> Optional[StageTask]:
        row = self.conn.execute(
            "SELECT * FROM stage_tasks WHERE run_id = ? AND node_id = ?", (run_id, node_id)
        ).fetchone()
        if row is None:
            return None
        return StageTask(**{k: row[k] for k in StageTask.__dataclass_fields__})

    def list_tasks(self, run_id: str) -> List[StageTask]:
        rows = self.conn.execute(
            "SELECT * FROM stage_tasks WHERE run_id = ? ORDER BY number", (run_id,)
        ).fetchall()
        return [StageTask(**{k: r[k] for k in StageTask.__dataclass_fields__}) for r in rows]

    def upsert_task(self, task: StageTask):
        fields = list(StageTask.__dataclass_fields__)
        with self.conn:
            self.conn.execute(
                f"""INSERT OR REPLACE INTO stage_tasks ({', '.join(fields)}, updated_at)
                    VALUES ({', '.join('?' for _ in fields)}, ?)""",
                [getattr(task, f) for f in fields] + [time.time()],
            )

    def add_approval(self, run_id: str, node_id: str, commit_sha: Optional[str], identity: str, person: str, via: str):
        """One person's approval of one version of a stage (a gate may need several)."""
        with self.conn:
            self.conn.execute(
                """INSERT INTO approvals (run_id, node_id, commit_sha, identity, person, via, timestamp)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (run_id, node_id, commit_sha, identity, person, via, time.time()),
            )

    def approvals(self, run_id: str, node_id: str, commit_sha: Optional[str] = None) -> List[sqlite3.Row]:
        """Recorded approvals of a stage: of one version, or (commit_sha None) of any."""
        query, params = "SELECT * FROM approvals WHERE run_id = ? AND node_id = ?", [run_id, node_id]
        if commit_sha is not None:
            query += " AND commit_sha IS ?"
            params.append(commit_sha)
        return self.conn.execute(query + " ORDER BY id", params).fetchall()

    def events_of(self, run_id: str, event_type: str, node_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """Metadata of every event of one type in the run (or one stage of it), oldest first."""
        query, params = "SELECT metadata FROM audit_events WHERE run_id = ? AND event_type = ?", [run_id, event_type]
        if node_id is not None:
            query += " AND node_id = ?"
            params.append(node_id)
        return [json.loads(r["metadata"] or "{}") for r in self.conn.execute(query + " ORDER BY id", params)]

    def set_lineage_approval(self, run_id: str, node_id: str, commit_sha: str, approved_by: str):
        """Records who approved the lineage row for a reviewed commit."""
        with self.conn:
            self.conn.execute(
                """UPDATE decision_lineage SET approved_by = ?
                   WHERE id = (SELECT MAX(id) FROM decision_lineage
                               WHERE run_id = ? AND node_id = ? AND commit_sha = ?)""",
                (approved_by, run_id, node_id, commit_sha),
            )

    def emit_event(
        self,
        run_id: str,
        event_type: str,
        node_id: Optional[str] = None,
        duration_ms: Optional[float] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ):
        """Appends an event to the run's hash chain: each event's hash covers its
        contents and the previous event's hash, so a changed, removed or inserted
        event breaks every link after it (see verify_audit)."""
        duration = None if duration_ms is None else float(duration_ms)
        meta = json.dumps(metadata or {}, sort_keys=True)
        with self._chain_lock:
            # IMMEDIATE: another process appending to the same run waits, so seq stays unique.
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                last = self.conn.execute(
                    "SELECT seq, hash FROM audit_events WHERE run_id = ? AND seq IS NOT NULL "
                    "ORDER BY seq DESC LIMIT 1", (run_id,),
                ).fetchone()
                seq = last["seq"] + 1 if last else 1
                prev = last["hash"] if last else genesis_hash(run_id)
                ts = time.time()
                digest = chain_hash(prev, run_id, seq, node_id, event_type, duration, meta, ts)
                self.conn.execute(
                    """INSERT INTO audit_events
                       (run_id, node_id, event_type, duration_ms, metadata, timestamp, seq, prev_hash, hash)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (run_id, node_id, event_type, duration, meta, ts, seq, prev, digest),
                )
                self.conn.commit()
            except BaseException:
                self.conn.rollback()
                raise

    def chain_head(self, run_id: str) -> Optional[str]:
        """'<seq>:<hash>' of the run's newest chained event (written into commits as an anchor)."""
        row = self.conn.execute(
            "SELECT seq, hash FROM audit_events WHERE run_id = ? AND seq IS NOT NULL ORDER BY seq DESC LIMIT 1",
            (run_id,),
        ).fetchone()
        return f"{row['seq']}:{row['hash']}" if row else None

    def audit_rows(self, run_id: str) -> List[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM audit_events WHERE run_id = ? ORDER BY id", (run_id,)).fetchall()

    def verify_audit(self, run_id: str, anchors: Optional[List[tuple]] = None) -> Dict[str, Any]:
        """Checks the run's hash chain, and that it agrees with anchors.

        anchors: (commit sha, seq, hash) from Orchestrator-Audit commit trailers.
        Returns {events, chained, unchained_before_chain, head, anchors_checked, problems}.
        """
        rows = self.audit_rows(run_id)
        problems: List[str] = []
        legacy = 0
        chained = [r for r in rows if r["seq"] is not None]
        first_chained_id = chained[0]["id"] if chained else None
        for r in rows:
            if r["seq"] is None:
                if first_chained_id is not None and r["id"] > first_chained_id:
                    problems.append(f"event id {r['id']} ({r['event_type']}) is outside the chain: added afterwards?")
                else:
                    legacy += 1
        prev, expected = genesis_hash(run_id), 1
        by_seq: Dict[int, str] = {}
        for r in sorted(chained, key=lambda r: r["seq"]):
            if r["seq"] != expected:
                problems.append(f"events {expected}..{r['seq'] - 1} are missing (removed?)")
            if r["prev_hash"] != prev:
                problems.append(f"event {r['seq']} ({r['event_type']}) doesn't follow event {r['seq'] - 1}: the chain was broken")
            digest = chain_hash(r["prev_hash"], run_id, r["seq"], r["node_id"], r["event_type"],
                                r["duration_ms"], r["metadata"], r["timestamp"])
            if digest != r["hash"]:
                problems.append(f"event {r['seq']} ({r['event_type']}) was changed after it was recorded")
            by_seq[r["seq"]] = r["hash"]
            prev, expected = r["hash"], r["seq"] + 1
        ids = [r["seq"] for r in sorted(chained, key=lambda r: r["id"])]
        if ids != sorted(ids):
            problems.append("events were reordered")
        checked = 0
        for sha, seq, digest in anchors or []:
            checked += 1
            if seq not in by_seq:
                problems.append(f"commit {sha[:10]} records event {seq}, which is no longer in the log (truncated?)")
            elif by_seq[seq] != digest:
                problems.append(f"commit {sha[:10]} records a different event {seq} than the log has: the log was rewritten")
        head = chained[-1] if chained else None
        return {
            "events": len(rows),
            "chained": len(chained),
            "unchained_before_chain": legacy,
            "head": f"{head['seq']}:{head['hash']}" if head else None,
            "anchors_checked": checked,
            "problems": problems,
        }

    def run_exists(self, run_id: str) -> bool:
        return self.conn.execute("SELECT 1 FROM runs WHERE run_id = ?", (run_id,)).fetchone() is not None

    def set_halted(self, run_id: str, halted: bool, reason: Optional[str] = None):
        """Stops (or resumes) one run. A running engine sees it within seconds."""
        with self.conn:
            self.conn.execute(
                "UPDATE runs SET halted = ?, halt_reason = ? WHERE run_id = ?",
                (1 if halted else 0, reason if halted else None, run_id),
            )

    def halt_reason(self, run_id: str) -> Optional[str]:
        """Why the run is stopped: the run's own stop, a usage-limit pause, or the global SAFE_STOP file."""
        row = self.conn.execute("SELECT halted, halt_reason FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        if self.usage_pause(run_id):
            return f"paused: {row['halt_reason']}"
        if row and row["halted"]:
            return f"run stopped: {row['halt_reason'] or 'no reason given'}"
        if Path(".orchestrator/SAFE_STOP").exists():
            return "global SAFE_STOP is on"
        return None

    def usage_pause(self, run_id: str) -> Optional[str]:
        """The halt reason if the engine paused the run for a usage limit (not a person's stop)."""
        row = self.conn.execute("SELECT halted, halt_reason FROM runs WHERE run_id = ?", (run_id,)).fetchone()
        reason = row and row["halted"] and row["halt_reason"]
        return reason if reason and reason.startswith("usage limit reached") else None

    def agent_spend(self, run_id: str, node_id: Optional[str] = None) -> float:
        """Estimated dollars reported by agent calls in the run (or one stage of it).

        This is Claude Code's API-equivalent figure (tokens x list price). On a
        subscription plan it isn't billed: it measures how much work the agents did.
        """
        query = "SELECT metadata FROM audit_events WHERE run_id = ? AND event_type = 'AGENT_CALL'"
        params: list = [run_id]
        if node_id:
            query += " AND node_id = ?"
            params.append(node_id)
        total = 0.0
        for row in self.conn.execute(query, params):
            cost = json.loads(row["metadata"] or "{}").get("cost_usd")
            if isinstance(cost, (int, float)):
                total += cost
        return total

    def is_safe_stopped(self, run_id: str) -> bool:
        if Path(".orchestrator/SAFE_STOP").exists():
            return True
        row = self.conn.execute(
            "SELECT halted FROM runs WHERE run_id = ?", (run_id,)
        ).fetchone()
        return bool(row and row["halted"])

    def compute_metrics(self, run_id: str) -> Dict[str, Any]:
        """Reliability, latency, agent and governance metrics for one run, from its audit events.

        A stage *execution* runs from NODE_STARTED to NODE_FINISHED: all its attempts,
        retries and fallback. Runs from before these events were recorded report no
        executions (their other counts still hold).
        """
        events = [dict(e, meta=json.loads(e["metadata"] or "{}")) for e in self.audit_rows(run_id)]
        nodes = self.conn.execute("SELECT node_id, status FROM node_states WHERE run_id = ?", (run_id,)).fetchall()
        of = lambda kind: [e for e in events if e["event_type"] == kind]  # noqa: E731

        # -- executions and their outcomes
        stages: Dict[str, Dict[str, Any]] = {}

        def stage(nid: str) -> Dict[str, Any]:
            return stages.setdefault(nid, {
                "executions": 0, "passed": 0, "failed": 0, "blocked": 0, "interrupted": 0,
                "first_pass": 0, "attempts": 0, "retries": 0, "fallbacks": 0, "entry_gate_failures": 0,
                "agent_seconds": 0.0, "approval_wait_seconds": 0.0, "human_work_seconds": 0.0,
                "cost_usd_est": 0.0,
            })

        for e in of("NODE_FINISHED"):
            st, outcome = stage(e["node_id"]), e["meta"].get("outcome", "aborted")
            st["executions"] += 1
            st["attempts"] += e["meta"].get("attempts") or 0
            if outcome in ("passed", "failed", "blocked", "interrupted"):
                st[outcome] += 1
            if outcome == "passed" and e["meta"].get("attempts") == 1:
                st["first_pass"] += 1
        for e in of("NODE_RETRY"):
            stage(e["node_id"])["retries"] += 1
        for e in of("NODE_FALLBACK_STARTED"):
            stage(e["node_id"])["fallbacks"] += 1
        for e in of("ENTRY_GATE_FAILED"):
            stage(e["node_id"])["entry_gate_failures"] += 1
        for e in of("AGENT_CALL"):
            st = stage(e["node_id"])
            st["agent_seconds"] += (e["duration_ms"] or 0) / 1000
            cost = e["meta"].get("cost_usd")
            st["cost_usd_est"] += cost if isinstance(cost, (int, float)) else 0

        # -- time spent waiting on people: at a gate, and doing assigned work
        waiting: Dict[str, float] = {}
        assigned: Dict[str, float] = {}
        for e in events:
            nid, kind = e["node_id"], e["event_type"]
            if kind == "NODE_FINISHED" and e["meta"].get("status") == "AWAITING_APPROVAL":
                waiting.setdefault(nid, e["timestamp"])
            elif kind == "DELIVERY_CHECKS_PASSED":
                waiting.setdefault(nid, e["timestamp"])
            elif kind in ("HITL_APPROVED", "NODE_MARKED_STALE", "NODE_INVALIDATED", "PR_CLOSED") and nid in waiting:
                stage(nid)["approval_wait_seconds"] += e["timestamp"] - waiting.pop(nid)
            if kind == "TASK_ASSIGNED":
                assigned.setdefault(nid, e["timestamp"])
            elif kind in ("DELIVERY_CHECKS_PASSED", "TASK_CLOSED") and nid in assigned:
                stage(nid)["human_work_seconds"] += e["timestamp"] - assigned.pop(nid)

        # -- incidents and recovery: a stage that failed, blocked or couldn't start,
        # until it next passes its gates (an agent's execution, or a person's delivery)
        open_incidents: Dict[str, float] = {}
        recoveries: List[float] = []
        incidents = 0
        for e in events:
            nid, kind = e["node_id"], e["event_type"]
            failed = (kind == "NODE_FINISHED" and e["meta"].get("outcome") in ("failed", "blocked")) or kind in (
                "ENTRY_GATE_FAILED", "DELIVERY_CHECKS_FAILED")
            recovered = (kind == "NODE_FINISHED" and e["meta"].get("outcome") == "passed") or kind in (
                "DELIVERY_CHECKS_PASSED", "NODE_RESTORED")
            if failed and nid not in open_incidents:
                incidents += 1
                open_incidents[nid] = e["timestamp"]
            elif recovered and nid in open_incidents:
                recoveries.append(e["timestamp"] - open_incidents.pop(nid))

        totals = {k: sum(st[k] for st in stages.values()) for k in (
            "executions", "passed", "failed", "blocked", "interrupted", "first_pass", "attempts", "retries", "fallbacks")}
        decided = totals["passed"] + totals["failed"] + totals["blocked"]
        causes: Dict[str, int] = {}
        for e in of("ATTEMPT_FAILED"):
            causes[e["meta"].get("cause", "other")] = causes.get(e["meta"].get("cause", "other"), 0) + 1
        policy = causes.get("policy", 0) + sum(
            1 for e in of("DELIVERY_CHECKS_FAILED") if str(e["meta"].get("message", "")).startswith("Policy violation"))
        rollbacks = of("NODE_ROLLBACK")

        started = events[0]["timestamp"] if events else None
        done = of("WORKFLOW_COMPLETED")
        last = events[-1]["timestamp"] if events else None
        ratio = lambda a, b: round(a / b, 3) if b else None  # noqa: E731
        for st in stages.values():
            for k in ("agent_seconds", "approval_wait_seconds", "human_work_seconds"):
                st[k] = round(st[k], 1)
            st["cost_usd_est"] = round(st["cost_usd_est"], 4)

        return {
            "run_id": run_id,
            "stages_completed": f"{sum(1 for n in nodes if n['status'] == NodeStatus.COMPLETED.value)}/{len(nodes)}",
            "reliability": {
                "executions": totals["executions"],
                "outcomes": {k: totals[k] for k in ("passed", "failed", "blocked", "interrupted")},
                # Of executions that ran to a verdict (interrupted ones excluded).
                "success_rate": ratio(totals["passed"], decided),
                "first_pass_rate": ratio(totals["first_pass"], decided),
                "attempts_per_execution": ratio(totals["attempts"], totals["executions"]),
                "retries": totals["retries"],
                "retry_rate": ratio(totals["retries"], totals["executions"]),
                "fallbacks": totals["fallbacks"],
                "fallback_successes": len(of("NODE_FALLBACK_SUCCEEDED")),
                "rollbacks": len(rollbacks),
                "rollback_rate": ratio(len(rollbacks), totals["executions"]),
                "rollbacks_restored": sum(1 for e in rollbacks if e["meta"].get("restored_to")),
                "failed_attempt_causes": dict(sorted(causes.items())),
                "incidents": incidents,
                "incidents_open": len(open_incidents),
                "mttr_seconds": round(sum(recoveries) / len(recoveries), 1) if recoveries else None,
            },
            "latency": {
                "end_to_end_seconds": round(done[-1]["timestamp"] - started, 1) if done else None,
                "elapsed_seconds": round(last - started, 1) if events else 0.0,
                "agent_seconds": round(sum(st["agent_seconds"] for st in stages.values()), 1),
                "approval_wait_seconds": round(sum(st["approval_wait_seconds"] for st in stages.values()), 1),
                "human_work_seconds": round(sum(st["human_work_seconds"] for st in stages.values()), 1),
            },
            "agents": {
                "calls": len(of("AGENT_CALL")),
                "timeouts": len(of("AGENT_TIMEOUT")),
                "usage_limit_pauses": len(of("USAGE_LIMIT_REACHED")),
                "stage_budget_exceeded": len(of("STAGE_BUDGET_EXCEEDED")),
                "run_budget_exceeded": len(of("RUN_BUDGET_EXCEEDED")),
                # API-equivalent estimate from Claude Code, not a bill on a subscription plan.
                "cost_usd_est": round(self.agent_spend(run_id), 4),
            },
            "governance": {
                "approvals": len(of("HITL_APPROVED")),
                "approvals_rejected": len(of("APPROVAL_REJECTED")),
                "approvals_bypassed": len(of("APPROVAL_BYPASSED")),
                "policy_violations": policy,
                "external_changes": len(of("EXTERNAL_CHANGE")),
                "upstream_changes": len(of("UPSTREAM_DRIFT_DETECTED")) + len(of("REQUEST_CHANGED")),
                "stops": len(of("RUN_STOPPED")),
            },
            "stages": stages,
        }

    def run_ids(self) -> List[str]:
        return [r["run_id"] for r in self.conn.execute("SELECT run_id FROM runs ORDER BY created_at")]

    def compute_metrics_all(self) -> Dict[str, Any]:
        """The same reliability figures across every run in this state database."""
        per_run = [self.compute_metrics(r) for r in self.run_ids()]
        rel = [m["reliability"] for m in per_run]
        add = lambda key: sum(r[key] for r in rel)  # noqa: E731
        outcomes = {k: sum(r["outcomes"][k] for r in rel) for k in ("passed", "failed", "blocked", "interrupted")}
        decided = outcomes["passed"] + outcomes["failed"] + outcomes["blocked"]
        executions = add("executions")
        mttrs = [(r["mttr_seconds"], r["incidents"] - r["incidents_open"]) for r in rel if r["mttr_seconds"] is not None]
        recovered = sum(n for _, n in mttrs)
        e2e = [m["latency"]["end_to_end_seconds"] for m in per_run if m["latency"]["end_to_end_seconds"] is not None]
        ratio = lambda a, b: round(a / b, 3) if b else None  # noqa: E731
        return {
            "runs": len(per_run),
            "runs_completed": len(e2e),
            "executions": executions,
            "outcomes": outcomes,
            "success_rate": ratio(outcomes["passed"], decided),
            "first_pass_rate": ratio(sum(sum(st["first_pass"] for st in m["stages"].values()) for m in per_run), decided),
            "retry_rate": ratio(add("retries"), executions),
            "rollback_rate": ratio(add("rollbacks"), executions),
            "incidents": add("incidents"),
            # Weighted by recovered incidents per run.
            "mttr_seconds": round(sum(m * n for m, n in mttrs) / recovered, 1) if recovered else None,
            "mean_end_to_end_seconds": round(sum(e2e) / len(e2e), 1) if e2e else None,
            "cost_usd_est": round(sum(m["agents"]["cost_usd_est"] for m in per_run), 4),
            "per_run": {m["run_id"]: {"success_rate": m["reliability"]["success_rate"],
                                      "executions": m["reliability"]["executions"],
                                      "end_to_end_seconds": m["latency"]["end_to_end_seconds"]} for m in per_run},
        }

def genesis_hash(run_id: str) -> str:
    """The 'previous hash' of a run's first event."""
    return hashlib.sha256(f"orchestrator-audit-genesis:{run_id}".encode("utf-8")).hexdigest()


def chain_hash(prev: str, run_id: str, seq: int, node_id: Optional[str], event_type: str,
               duration_ms: Optional[float], metadata: str, timestamp: float) -> str:
    """SHA-256 over the previous hash and the event exactly as stored."""
    body = json.dumps([prev, run_id, seq, node_id, event_type, duration_ms, metadata, timestamp],
                      separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def hash_content(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
