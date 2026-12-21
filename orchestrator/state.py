import hashlib
import json
import sqlite3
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
                    timestamp REAL NOT NULL
                );
            """)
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
        with self.conn:
            self.conn.execute(
                """INSERT INTO audit_events (run_id, node_id, event_type, duration_ms, metadata, timestamp)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (
                    run_id,
                    node_id,
                    event_type,
                    duration_ms,
                    json.dumps(metadata or {}),
                    time.time(),
                ),
            )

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
        events = self.conn.execute(
            "SELECT * FROM audit_events WHERE run_id = ? ORDER BY timestamp ASC",
            (run_id,),
        ).fetchall()
        nodes = self.conn.execute(
            "SELECT * FROM node_states WHERE run_id = ?", (run_id,)
        ).fetchall()

        retries = sum(1 for e in events if e["event_type"] == "NODE_RETRY")
        rollbacks = sum(1 for e in events if e["event_type"] == "NODE_ROLLBACK")
        completed = sum(1 for n in nodes if n["status"] == NodeStatus.COMPLETED.value)

        # Calculate MTTR from FAILED/STALE timestamps to next COMPLETED timestamp per node
        failure_times: Dict[str, float] = {}
        recovery_durations: List[float] = []
        for e in events:
            nid = e["node_id"]
            if e["event_type"] in ("NODE_FAILED", "NODE_MARKED_STALE") and nid not in failure_times:
                failure_times[nid] = e["timestamp"]
            elif e["event_type"] == "NODE_COMPLETED" and nid in failure_times:
                recovery_durations.append(e["timestamp"] - failure_times.pop(nid))

        e2e_latency = (events[-1]["timestamp"] - events[0]["timestamp"]) if len(events) >= 2 else 0.0
        return {
            "run_id": run_id,
            "stage_success_rate": round(completed / len(nodes), 3) if nodes else 0.0,
            "retry_count": retries,
            "rollback_count": rollbacks,
            "mttr_seconds": round(sum(recovery_durations) / len(recovery_durations), 2)
            if recovery_durations
            else 0.0,
            "end_to_end_latency_seconds": round(e2e_latency, 2),
            "agent_calls": sum(1 for e in events if e["event_type"] == "AGENT_CALL"),
            "agent_timeouts": sum(1 for e in events if e["event_type"] == "AGENT_TIMEOUT"),
            "approvals_rejected": sum(1 for e in events if e["event_type"] == "APPROVAL_REJECTED"),
            "approvals_bypassed": sum(1 for e in events if e["event_type"] == "APPROVAL_BYPASSED"),
            "usage_limit_pauses": sum(1 for e in events if e["event_type"] == "USAGE_LIMIT_REACHED"),
            # API-equivalent estimate from Claude Code, not a bill on a subscription plan.
            "agent_cost_usd_est": round(self.agent_spend(run_id), 4),
        }


def hash_content(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]
