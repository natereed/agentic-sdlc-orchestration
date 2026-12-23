"""Checks the hash-chained audit log (and its git anchors) and the metrics built from it."""
import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO = str(Path(__file__).resolve().parent.parent)
sys.path.insert(0, REPO)
from orchestrator.engine import OrchestrationEngine
from orchestrator.gitrepo import RunRepo
from orchestrator.loader import load_workflow_from_yaml
from orchestrator.state import NodeStatus, StateStore, chain_hash, genesis_hash

failures = []


def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(label)


WF = """
stages:
  - id: a
    artifact: a.md
    max_retries: 1
    exit_gate: {must_match: ['^OK']}
  - id: b
    dependencies: [a]
    artifact: b.md
    requires_hitl: true
    max_retries: 1
    exit_gate: {must_match: ['^OK']}
"""


class Exec:
    """replies[node] is a list of replies, one per call (the last one repeats)."""

    def __init__(self, replies):
        self.replies = replies
        self.calls = {}

    async def __call__(self, spec, ctx, feedback, staging):
        n = self.calls.get(spec.node_id, 0)
        self.calls[spec.node_id] = n + 1
        options = self.replies[spec.node_id]
        reply = options[min(n, len(options) - 1)]
        if reply == "SLOW":
            await asyncio.sleep(30)
        return reply, "r"


def setup(replies, wf=WF, db=None, policy=None):
    tmp = Path(tempfile.mkdtemp())
    (tmp / "wf.yaml").write_text(wf)
    ws = tmp / "ws"
    ws.mkdir()
    (ws / "request.md").write_text("go\n")
    stages, _, guard = load_workflow_from_yaml(str(tmp / "wf.yaml"), ws)
    store = StateStore(db or str(tmp / "s.db"))
    eng = OrchestrationEngine(store, stages, Exec(replies), policy or guard, workspace_dir=ws,
                              blocked_issues=False, poll_interval=0.05)
    return tmp, ws, store, eng


def run(eng, run_id="r"):
    return asyncio.run(eng.run(run_id))


def verify(store, ws, run_id="r"):
    return store.verify_audit(run_id, RunRepo(ws).audit_anchors(run_id))


# ---------------------------------------------------------------------------
# C. The chain
tmp, ws, store, eng = setup({"a": ["bad", "OK a"], "b": ["OK b"]})
run(eng)
eng.approve_node("r", "b", "someone")
check("C0 run completes", run(eng) == "COMPLETED")
res = verify(store, ws)
check("C1 every event is chained and verifies", res["problems"] == [] and res["chained"] == res["events"] > 10, res)
anchors = RunRepo(ws).audit_anchors("r")
check("C1 orchestrator commits carry Orchestrator-Audit anchors", len(anchors) >= 2 and res["anchors_checked"] == len(anchors), anchors)
head_seq = int(res["head"].split(":")[0])
check("C1 seq runs 1..N", [r["seq"] for r in store.audit_rows("r")] == list(range(1, head_seq + 1)))

db = sqlite3.connect(tmp / "s.db")


def fresh_copy():
    """A copy of the database to tamper with."""
    path = Path(tempfile.mkdtemp()) / "t.db"
    dst = sqlite3.connect(path)
    db.backup(dst)
    dst.close()
    return StateStore(str(path)), sqlite3.connect(path)


s2, c2 = fresh_copy()
c2.execute("UPDATE audit_events SET metadata = '{\"approver\": \"mallory\"}' WHERE event_type = 'HITL_APPROVED'")
c2.commit()
probs = s2.verify_audit("r")["problems"]
check("C2 an edited event is detected", any("HITL_APPROVED) was changed" in p for p in probs), probs)

s2, c2 = fresh_copy()
c2.execute("DELETE FROM audit_events WHERE seq = 5")
c2.commit()
probs = s2.verify_audit("r")["problems"]
check("C3 a removed event is detected", any("events 5..5 are missing" in p for p in probs), probs)

s2, c2 = fresh_copy()
c2.execute("INSERT INTO audit_events (run_id, event_type, metadata, timestamp) VALUES ('r', 'HITL_APPROVED', '{}', 1)")
c2.commit()
probs = s2.verify_audit("r")["problems"]
check("C4 an event added outside the chain is detected", any("outside the chain" in p for p in probs), probs)

s2, c2 = fresh_copy()
fake = chain_hash("0" * 64, "r", head_seq + 1, "b", "HITL_APPROVED", None, "{}", time.time())
c2.execute("INSERT INTO audit_events (run_id, node_id, event_type, metadata, timestamp, seq, prev_hash, hash) "
           "VALUES ('r', 'b', 'HITL_APPROVED', '{}', ?, ?, ?, ?)", (time.time(), head_seq + 1, "0" * 64, fake))
c2.commit()
probs = s2.verify_audit("r")["problems"]
check("C5 an appended event that doesn't link to the head is detected", any("doesn't follow" in p for p in probs), probs)

# Truncating the tail keeps the chain consistent; the git anchors catch it.
last_anchor = max(seq for _, seq, _ in anchors)
s2, c2 = fresh_copy()
c2.execute("DELETE FROM audit_events WHERE seq >= ?", (last_anchor,))
c2.commit()
check("C6 a truncated tail passes the chain check alone", s2.verify_audit("r")["problems"] == [])
probs = s2.verify_audit("r", anchors)["problems"]
check("C6 ...but not against the git anchors", any("no longer in the log" in p for p in probs), probs)

# Rewriting the whole chain consistently: only the anchors can tell, for events
# up to the last anchored commit (here: hiding a's failed first attempt).
s2, c2 = fresh_copy()
c2.row_factory = sqlite3.Row
rows = c2.execute("SELECT * FROM audit_events WHERE run_id = 'r' ORDER BY seq").fetchall()
prev = genesis_hash("r")
for r in rows:
    meta = '{"attempt": 1}' if r["event_type"] == "ATTEMPT_FAILED" else r["metadata"]
    digest = chain_hash(prev, "r", r["seq"], r["node_id"], r["event_type"], r["duration_ms"], meta, r["timestamp"])
    c2.execute("UPDATE audit_events SET metadata = ?, prev_hash = ?, hash = ? WHERE id = ?", (meta, prev, digest, r["id"]))
    prev = digest
c2.commit()
check("C7 a consistently rewritten chain passes the chain check alone", s2.verify_audit("r")["problems"] == [])
probs = s2.verify_audit("r", anchors)["problems"]
check("C7 ...but not against the git anchors", any("the log was rewritten" in p for p in probs), probs)
check("C7 events after the last anchor are covered by the chain only",
      all(seq < next(r["seq"] for r in s2.audit_rows("r") if r["event_type"] == "HITL_APPROVED") for _, seq, _ in anchors))

# Databases from before the chain: earlier events are reported, not failed.
old = Path(tempfile.mkdtemp()) / "old.db"
c = sqlite3.connect(old)
c.execute("CREATE TABLE audit_events (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, node_id TEXT, "
          "event_type TEXT NOT NULL, duration_ms REAL, metadata TEXT, timestamp REAL NOT NULL)")
c.execute("INSERT INTO audit_events (run_id, event_type, metadata, timestamp) VALUES ('r', 'OLD', '{}', 1)")
c.commit()
c.close()
s3 = StateStore(str(old))
s3.emit_event("r", "NEW", metadata={"x": 1})
res = s3.verify_audit("r")
check("C8 an old database is migrated; earlier events are reported as unprotected",
      res["problems"] == [] and res["unchained_before_chain"] == 1 and res["chained"] == 1, res)

# Two processes appending to the same run's chain.
path = Path(tempfile.mkdtemp()) / "c.db"
StateStore(str(path))


def writer(tag):
    st = StateStore(str(path))
    for i in range(40):
        st.emit_event("r", f"E_{tag}", metadata={"i": i})

threads = [threading.Thread(target=writer, args=(t,)) for t in "ab"]
[t.start() for t in threads]
[t.join() for t in threads]
res = StateStore(str(path)).verify_audit("r")
check("C9 concurrent writers keep one valid chain", res["problems"] == [] and res["chained"] == 80, res)

# ---------------------------------------------------------------------------
# M. Metrics
m = store.compute_metrics("r")
rel = m["reliability"]
check("M1 executions and outcomes", rel["executions"] == 2 and rel["outcomes"]["passed"] == 2, rel)
check("M1 first-pass rate: a needed a retry, b didn't", rel["first_pass_rate"] == 0.5 and rel["success_rate"] == 1.0, rel)
check("M1 retry and its cause", rel["retries"] == 1 and rel["failed_attempt_causes"] == {"exit_gate": 1}, rel)
check("M1 end to end set once the workflow completed", m["latency"]["end_to_end_seconds"] is not None)
check("M1 per-stage attempts", m["stages"]["a"]["attempts"] == 2 and m["stages"]["b"]["attempts"] == 1, m["stages"])

# A stage that fails every attempt, then recovers after its input is fixed: an incident and its MTTR.
tmp, ws, store, eng = setup({"a": ["bad"], "b": ["OK b"]})
run(eng)
m = store.compute_metrics("r")
check("M2 a stage that runs out of attempts: failed, an open incident", m["reliability"]["outcomes"]["failed"] == 1
      and m["reliability"]["incidents"] == 1 and m["reliability"]["incidents_open"] == 1
      and m["reliability"]["rollbacks"] == 1, m["reliability"])
check("M2 no end-to-end latency for an unfinished run", m["latency"]["end_to_end_seconds"] is None)
eng.executor.replies["a"] = ["OK a"]
time.sleep(0.3)
eng.invalidate("r", "a")
run(eng)
m = store.compute_metrics("r")
check("M3 recovery closes the incident and gives an MTTR", m["reliability"]["incidents_open"] == 0
      and m["reliability"]["mttr_seconds"] is not None and m["reliability"]["mttr_seconds"] >= 0.3, m["reliability"])
check("M3 success rate counts the failure", m["reliability"]["success_rate"] == round(2 / 3, 3), m["reliability"])

# Approval wait.
time.sleep(0.4)
eng.approve_node("r", "b", "someone")
run(eng)
m = store.compute_metrics("r")
check("M4 time waiting for approval is measured", m["latency"]["approval_wait_seconds"] >= 0.4, m["latency"])

# Policy violations, and interrupted executions excluded from the success rate.
tmp, ws, store, eng = setup({"a": ["OK AKIA"], "b": ["OK b"]},
                            policy=lambda nid, out: (False, "secret") if "AKIA" in out else (True, "OK"))
run(eng)
m = store.compute_metrics("r")
check("M5 policy violations counted", m["governance"]["policy_violations"] == 2
      and m["reliability"]["failed_attempt_causes"] == {"policy": 2}, m)
tmp, ws, store, eng = setup({"a": ["SLOW"], "b": ["OK b"]})


async def stop_soon():
    await asyncio.sleep(0.3)
    store.set_halted("r", True, "test")


async def both():
    await asyncio.gather(eng.run("r"), stop_soon())

asyncio.run(both())
m = store.compute_metrics("r")
check("M6 a stopped execution is interrupted, not a failure", m["reliability"]["outcomes"]["interrupted"] == 1
      and m["reliability"]["success_rate"] is None, m["reliability"])

# Across runs.
shared = str(Path(tempfile.mkdtemp()) / "all.db")
for rid, replies in (("x", {"a": ["OK a"], "b": ["OK b"]}), ("y", {"a": ["bad"], "b": ["OK b"]})):
    _, _, st, e = setup(replies, db=shared)
    asyncio.run(e.run(rid))
allm = StateStore(shared).compute_metrics_all()
check("M7 metrics across runs", allm["runs"] == 2 and allm["executions"] == 3 and allm["outcomes"]["failed"] == 1
      and set(allm["per_run"]) == {"x", "y"}, allm)

# ---------------------------------------------------------------------------
# X. The CLI
cwd = Path(tempfile.mkdtemp())


def cli(*args):
    p = subprocess.run(["uv", "run", "--project", REPO, "python", f"{REPO}/cli.py", *args],
                       cwd=cwd, capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr

wf = cwd / "wf.yaml"
wf.write_text("stages:\n  - {id: requirements, artifact: requirements.md, exit_gate: {min_length: 5}}\n")
cli("run", "--workflow", str(wf), "--run-id", "k1", "--request", "do it", "--requested-by", "me@example.com")
code, out = cli("audit", "verify", "--run-id", "k1")
check("X1 audit verify: OK, exit 0", code == 0 and "k1: OK" in out and "anchors in git checked" in out, out)
code, out = cli("audit", "export", "--run-id", "k1", "--out", str(cwd / "k1.jsonl"))
lines = (cwd / "k1.jsonl").read_text().splitlines()
check("X2 audit export writes JSON lines with hashes", code == 0 and lines and all("hash" in json.loads(l) for l in lines), out)
c = sqlite3.connect(cwd / ".orchestrator" / "state.db")
c.execute("UPDATE audit_events SET event_type = 'X' WHERE seq = 2")
c.commit()
code, out = cli("audit", "verify", "--run-id", "k1")
check("X3 audit verify after tampering: exit 1 with the reason", code == 1 and "TAMPERING DETECTED" in out
      and "event 2 (X) was changed" in out, out)
code, out = cli("metrics", "--run-id", "k1")
check("X4 metrics prints a summary", code == 0 and "success rate" in out and "MTTR" in out, out)
code, out = cli("metrics", "--all", "--json")
check("X5 metrics --all --json", code == 0 and json.loads(out)["runs"] == 1, out[-300:])

print("\nALL PASS" if not failures else f"\n{len(failures)} FAILED: {failures}")
