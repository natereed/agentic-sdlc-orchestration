"""Checks timeouts, budgets and stopping a single run."""
import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from orchestrator.engine import OrchestrationEngine, StageSpec
from orchestrator.loader import load_limits, load_workflow_from_yaml
from orchestrator.state import NodeStatus, StateStore
import cli

failures = []


def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(label)


def events(store, kind, node=None, run="r"):
    rows = store.conn.execute(
        "SELECT * FROM audit_events WHERE run_id=? AND event_type=? ORDER BY id", (run, kind)).fetchall()
    return [json.loads(r["metadata"] or "{}") for r in rows if node is None or r["node_id"] == node]


class Costly(Exception):
    def __init__(self, msg, cost):
        super().__init__(msg)
        self.cost_usd = cost


class Exec:
    """Per-stage behaviour: an async function (spec, attempt, staging) -> result tuple."""

    def __init__(self, behave):
        self.behave = behave
        self.calls = []
        self.cancelled = []

    async def __call__(self, spec, ctx, feedback, staging):
        n = sum(1 for c in self.calls if c[0] == spec.node_id) + 1
        self.calls.append((spec.node_id, n, feedback, spec.call_budget_usd))
        try:
            return await self.behave[spec.node_id](spec, n, staging)
        except asyncio.CancelledError:
            self.cancelled.append((spec.node_id, n))
            raise


def setup(yaml_text, behave, run_budget=None, db=None):
    tmp = Path(tempfile.mkdtemp())
    (tmp / "wf.yaml").write_text(yaml_text)
    ws = tmp / "ws"
    ws.mkdir()
    (ws / "request.md").write_text("go\n")
    stages, _, guard = load_workflow_from_yaml(str(tmp / "wf.yaml"), ws)
    store = StateStore(db or str(tmp / "s.db"))
    ex = Exec(behave)
    eng = OrchestrationEngine(store, stages, ex, guard, workspace_dir=ws, blocked_issues=False,
                              max_run_cost_usd=run_budget, poll_interval=0.05)
    return tmp, ws, store, ex, eng


def run(eng, run_id="r"):
    return asyncio.run(eng.run(run_id))


async def ok(text, cost=None):
    return (text, "r", {"cost_usd": cost}) if cost is not None else (text, "r")


# ---------------------------------------------------------------------------
# L. Loading
def load_err(text):
    tmp = Path(tempfile.mkdtemp())
    (tmp / "wf.yaml").write_text(text)
    try:
        load_workflow_from_yaml(str(tmp / "wf.yaml"), tmp / "ws")
    except ValueError as err:
        return str(err)


check("L1 default limits: 30m per attempt, 10m per check, no cost limit",
      load_limits({}) == {"max_cost_usd": None, "stage_timeout": 1800.0, "check_timeout": 600.0})
check("L2 limits parse", load_limits({"workflow": {"limits": {"max_cost_usd": 25, "stage_timeout": "45s"}}})
      == {"max_cost_usd": 25.0, "stage_timeout": 45.0, "check_timeout": 600.0})
e = load_err("workflow: {limits: {max_spend: 3}}\nstages: [{id: a, artifact: a.md}]\n")
check("L3 unknown limit refused", e and "max_spend" in e, e)
e = load_err("stages: [{id: a, artifact: a.md, max_cost_usd: -1}]\n")
check("L4 negative budget refused", e and "positive" in e, e)
e = load_err("stages: [{id: a, artifact: a.md, executor: human, assignees: [x], timeout: 1h}]\n")
check("L5 timeout on a human stage refused", e and "due_in" in e, e)
tmp = Path(tempfile.mkdtemp())
(tmp / "wf.yaml").write_text("workflow: {limits: {stage_timeout: 20m}}\nstages:\n"
                             "  - {id: a, artifact: a.md}\n  - {id: b, artifact: b.md, timeout: 90s, max_cost_usd: 2.5}\n")
st, _, _ = load_workflow_from_yaml(str(tmp / "wf.yaml"), tmp / "ws")
check("L6 stage timeout defaults to the workflow's; a stage can override it",
      (st[0].timeout, st[1].timeout, st[1].max_cost_usd) == (1200.0, 90.0, 2.5), [(s.timeout, s.max_cost_usd) for s in st])

# ---------------------------------------------------------------------------
# T. An agent call that hangs is cancelled at the timeout and retried
async def hang_once(spec, n, staging):
    if n == 1:
        await asyncio.sleep(30)
    return await ok("done")

tmp, ws, store, ex, eng = setup("stages: [{id: a, artifact: a.md, timeout: 1s, max_retries: 1}]\n", {"a": hang_once})
t0 = time.monotonic()
state = run(eng)
took = time.monotonic() - t0
check("T1 hung attempt cancelled after ~1s, retry completes", state == "COMPLETED" and took < 5, (state, took))
check("T1 the executor saw the cancellation", ex.cancelled == [("a", 1)], ex.cancelled)
check("T1 retry is told it timed out", "timed out after 1s" in (ex.calls[1][2] or ""), ex.calls[1][2])
calls = events(store, "AGENT_CALL", "a")
check("T1 AGENT_TIMEOUT and AGENT_CALL outcomes recorded", len(events(store, "AGENT_TIMEOUT", "a")) == 1
      and [c["outcome"] for c in calls] == ["timeout", "ok"], calls)
check("T1 metrics count calls and timeouts", store.compute_metrics("r")["agents"]["calls"] == 2
      and store.compute_metrics("r")["agents"]["timeouts"] == 1)

# T2. A shell check that hangs is killed, with what it started.
marker = Path(tempfile.mkdtemp()) / "survived"
tmp, ws, store, ex, eng = setup(
    "stages:\n  - id: a\n    artifact: a.md\n    max_retries: 0\n    exit_gate:\n      timeout: 1s\n"
    f"      shell_check: \"sh -c 'sleep 3; touch {marker}' & wait\"\n", {"a": lambda s, n, st: ok("x")})
t0 = time.monotonic()
state = run(eng)
took = time.monotonic() - t0
check("T2 hung shell check fails the attempt after ~1s", state == "BLOCKED_OR_FAILED" and took < 3
      and "Shell check timed out after 1s" in store.get_node("r", "a").last_error, (state, took, store.get_node("r", "a").last_error))
time.sleep(3)
check("T2 the check's child processes were killed too", not marker.exists())

# ---------------------------------------------------------------------------
# B. Stage budget: stop attempting once the stage has spent its budget
async def costly_fail(spec, n, staging):
    raise Costly("bad output", 0.6)

tmp, ws, store, ex, eng = setup(
    "stages: [{id: a, artifact: a.md, max_retries: 5, max_cost_usd: 1.0}]\n", {"a": costly_fail})
state = run(eng)
check("B1 stage stops after spending its budget (2 of 6 attempts)", len(ex.calls) == 2
      and store.get_node("r", "a").status == NodeStatus.ROLLED_BACK, (len(ex.calls), store.get_node("r", "a")))
check("B1 each call is offered what's left", [round(c[3], 2) for c in ex.calls] == [1.0, 0.4], [c[3] for c in ex.calls])
check("B1 failed calls' cost counts; STAGE_BUDGET_EXCEEDED recorded",
      abs(store.agent_spend("r") - 1.2) < 1e-9 and events(store, "STAGE_BUDGET_EXCEEDED", "a")[0]["attempts"] == 2)
check("B1 last error explains", "Stage budget of $1.00 used up after 2 attempts" in store.get_node("r", "a").last_error)

# B2. Run budget: no agent starts once the run has spent it; raising it resumes.
async def a_cost(spec, n, staging):
    return await ok("a", 0.7)

async def b_cost(spec, n, staging):
    return await ok("b", 0.5)

async def c_cost(spec, n, staging):
    return await ok("c", 0.1)

YAML = ("stages:\n  - {id: a, artifact: a.md}\n  - {id: b, artifact: b.md, dependencies: [a]}\n"
        "  - {id: c, artifact: c.md, dependencies: [b]}\n")
tmp, ws, store, ex, eng = setup(YAML, {"a": a_cost, "b": b_cost, "c": c_cost}, run_budget=1.0)
state = run(eng)
check("B2 run stops with BUDGET_EXCEEDED; c never started", state == "BUDGET_EXCEEDED"
      and store.get_node("r", "c").status == NodeStatus.PENDING and [c[0] for c in ex.calls] == ["a", "b"], state)
check("B2 b was offered only the run's remaining $0.30", round(ex.calls[1][3], 2) == 0.3, ex.calls[1][3])
ev = events(store, "RUN_BUDGET_EXCEEDED")
check("B2 RUN_BUDGET_EXCEEDED names the waiting stage", ev and ev[-1]["waiting"] == ["c"] and ev[-1]["spent_usd"] == 1.2, ev)
eng.max_run_cost_usd = 5.0
check("B2 a higher budget lets the run finish", run(eng) == "COMPLETED")

# B3. Run budget runs out between retries: the stage is interrupted (STALE), not failed.
async def fail_cheap(spec, n, staging):
    raise Costly("bad", 0.6)

tmp, ws, store, ex, eng = setup("stages: [{id: a, artifact: a.md, max_retries: 3}]\n", {"a": fail_cheap}, run_budget=1.0)
state = run(eng)
rec = store.get_node("r", "a")
check("B3 out of run budget mid-retries: stage STALE, run BUDGET_EXCEEDED", state == "BUDGET_EXCEEDED"
      and rec.status == NodeStatus.STALE and "Run budget of $1.00 used up before attempt 3" in rec.last_error, (state, rec))

# ---------------------------------------------------------------------------
# S. Stopping one run cancels its agent call; other runs carry on
async def slow(spec, n, staging):
    await asyncio.sleep(30 if n == 1 else 0)
    return await ok("done")

tmp, ws, store, ex, eng = setup("stages: [{id: a, artifact: a.md}]\n", {"a": slow})
other = StateStore(str(tmp / "s.db"))  # another process's connection (the CLI's `stop`)


async def stop_soon():
    await asyncio.sleep(0.5)
    other.set_halted("r", True, "wrong request (by ana)")


async def both():
    return (await asyncio.gather(eng.run("r"), stop_soon()))[0]

t0 = time.monotonic()
state = asyncio.run(both())
took = time.monotonic() - t0
rec = store.get_node("r", "a")
check("S1 the run halts within a second of the stop", state == "HALTED" and took < 2, (state, took))
check("S1 the agent call was cancelled; the stage re-runs on resume", ex.cancelled == [("a", 1)]
      and rec.status == NodeStatus.STALE and "Interrupted during attempt 1 (run stopped: wrong request (by ana))" in rec.last_error, rec)
check("S1 AGENT_CALL outcome stopped", [c["outcome"] for c in events(store, "AGENT_CALL")] == ["stopped"])
check("S1 still halted on the next run", run(eng) == "HALTED" and len(ex.calls) == 1)

tmp2, ws2, store2, ex2, eng2 = setup("stages: [{id: a, artifact: a.md}]\n", {"a": lambda s, n, st: ok("x")}, db=str(tmp / "s.db"))
check("S2 another run in the same state DB is unaffected", run(eng2, "r2") == "COMPLETED")
other.set_halted("r", False)
check("S3 cleared: the run resumes and completes", run(eng) == "COMPLETED" and len(ex.calls) == 2)

# ---------------------------------------------------------------------------
# X. The live executor: budget flag, cost reported, Claude killed on cancel
bindir = Path(tempfile.mkdtemp())
argfile, pidfile = bindir / "args", bindir / "pid"
(bindir / "claude").write_text(f"""#!/bin/sh
echo "$@" > {argfile}
cat > /dev/null
if [ -n "$HANG" ]; then sleep 60 & echo $! > {pidfile}; wait; fi
echo '{{"result": "hello", "total_cost_usd": 0.12}}'
""")
(bindir / "claude").chmod(0o755)
os.environ["PATH"] = f"{bindir}:{os.environ['PATH']}"
spec = StageSpec("a", artifact_path="a.md", call_budget_usd=0.42)
staging = Path(tempfile.mkdtemp())
reply, rationale, usage = asyncio.run(cli.live_claude_executor(spec, {}, None, staging, agent_configs={"a": {}}))
check("X1 passes --max-budget-usd and reports cost", "--max-budget-usd 0.42" in argfile.read_text()
      and reply == "hello" and usage == {"cost_usd": 0.12}, (argfile.read_text(), usage))
os.environ["HANG"] = "1"


async def cancel_live():
    task = asyncio.ensure_future(cli.live_claude_executor(spec, {}, None, staging, agent_configs={"a": {}}))
    await asyncio.sleep(1)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        return True

check("X2 cancelling the call raises CancelledError", asyncio.run(cancel_live()))
pid = int(pidfile.read_text())
time.sleep(0.2)
try:
    os.kill(pid, 0)
    alive = True
except ProcessLookupError:
    alive = False
check("X2 Claude's child processes were killed", not alive)

print("\nALL PASS" if not failures else f"\n{len(failures)} FAILED: {failures}")
