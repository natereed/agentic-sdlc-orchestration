"""Checks pausing a run on a usage limit, and the API-equivalent cost labels."""
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from orchestrator.engine import OrchestrationEngine, StageSpec, UsageLimitReached
from orchestrator.loader import load_workflow_from_yaml
from orchestrator.state import NodeStatus, StateStore
import cli

failures = []


def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(label)


def events(store, kind, run="r"):
    rows = store.conn.execute(
        "SELECT * FROM audit_events WHERE run_id=? AND event_type=? ORDER BY id", (run, kind)).fetchall()
    return [json.loads(r["metadata"] or "{}") for r in rows]


# U1. Recognising the messages
ul = cli.usage_limit
check("U1 'You've hit your limit' with reset time",
      ul("You've hit your limit · resets 3pm (Europe/London)") == {"resets": "3pm (Europe/London)"},
      ul("You've hit your limit · resets 3pm (Europe/London)"))
check("U1 '5-hour limit reached'", ul("5-hour limit reached ∙ resets 2am") == {"resets": "2am"})
check("U1 'Weekly limit reached'", ul("Weekly limit reached ∙ resets Mon 9am") == {"resets": "Mon 9am"})
r = ul("Claude AI usage limit reached|1767225600")
check("U1 old 'usage limit reached|epoch' form gives a time", r and r["resets"] and r["resets"].startswith("20"), r)
check("U1 no reset time", ul("Claude usage limit reached.") == {"resets": None})
check("U1 not an API rate limit or other error",
      ul("API Error: 429 rate_limit_error") is None and ul("Tool Bash denied") is None and ul("") is None)

# U2-U5. The engine
WF = "stages:\n  - {id: a, artifact: a.md, max_retries: 2}\n  - {id: b, artifact: b.md, max_retries: 2}\n"


class Exec:
    def __init__(self, limited_calls):
        self.limited = limited_calls  # how many of a's calls hit the limit
        self.calls, self.cancelled = [], []

    async def __call__(self, spec, ctx, feedback, staging):
        self.calls.append(spec.node_id)
        if spec.node_id == "a" and self.calls.count("a") <= self.limited:
            await asyncio.sleep(0.1)
            raise UsageLimitReached("Claude usage limit: You've hit your limit", "3pm", 0.0)
        if spec.node_id == "b" and self.calls.count("b") == 1:
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                self.cancelled.append("b")
                raise
        return f"{spec.node_id} ok", "r", {"cost_usd": 0.5}


tmp = Path(tempfile.mkdtemp())
(tmp / "wf.yaml").write_text(WF)
ws = tmp / "ws"
ws.mkdir()
(ws / "request.md").write_text("go\n")
stages, _, guard = load_workflow_from_yaml(str(tmp / "wf.yaml"), ws)
store = StateStore(str(tmp / "s.db"))
ex = Exec(limited_calls=2)
eng = OrchestrationEngine(store, stages, ex, guard, workspace_dir=ws, blocked_issues=False, poll_interval=0.05)

state = asyncio.run(eng.run("r"))
a, b = store.get_node("r", "a"), store.get_node("r", "b")
check("U2 run pauses with USAGE_LIMIT", state == "USAGE_LIMIT", state)
check("U2 no retry was spent on the limit", ex.calls.count("a") == 1 and not events(store, "NODE_RETRY"), ex.calls)
check("U2 the parallel stage's call was cancelled", ex.cancelled == ["b"], ex.cancelled)
check("U2 both stages re-run later (STALE), neither failed",
      a.status == b.status == NodeStatus.STALE and "Paused during attempt 1" in a.last_error, (a, b))
check("U2 USAGE_LIMIT_REACHED recorded once with the reset time",
      [e["resets"] for e in events(store, "USAGE_LIMIT_REACHED")] == ["3pm"])
check("U2 status shows the pause", store.halt_reason("r") == "paused: usage limit reached; resets 3pm",
      store.halt_reason("r"))
outcomes = sorted(e["outcome"] for e in events(store, "AGENT_CALL"))
check("U2 AGENT_CALL outcomes", outcomes == ["stopped", "usage_limit"], outcomes)

state = asyncio.run(eng.run("r"))
check("U3 still limited: the next run tries once and pauses again",
      state == "USAGE_LIMIT" and ex.calls.count("a") == 2 and len(events(store, "USAGE_LIMIT_REACHED")) == 2, (state, ex.calls))
check("U3 the pause was cleared by the orchestrator first",
      any(e.get("by") == "SDLC Orchestrator" for e in events(store, "RUN_RESUMED")), events(store, "RUN_RESUMED"))

state = asyncio.run(eng.run("r"))
check("U4 after the reset the run completes", state == "COMPLETED", state)
m = store.compute_metrics("r")
check("U4 metrics: pauses and estimated spend", m["agents"]["usage_limit_pauses"] == 2 and m["agents"]["cost_usd_est"] == 1.0, m)

store.set_halted("r", True, "wrong request (by ana)")
check("U5 a person's stop is not cleared by running", asyncio.run(eng.run("r")) == "HALTED"
      and store.halt_reason("r").startswith("run stopped"))

# U6. The live executor
bindir = Path(tempfile.mkdtemp())
(bindir / "claude").write_text('#!/bin/sh\ncat > /dev/null\nprintf "%s\\n" "$OUT"\nexit ${CODE:-0}\n')
(bindir / "claude").chmod(0o755)
os.environ["PATH"] = f"{bindir}:{os.environ['PATH']}"
spec = StageSpec("a", artifact_path="a.md")
staging = Path(tempfile.mkdtemp())


def live(out, code=0):
    os.environ["OUT"], os.environ["CODE"] = json.dumps(out), str(code)
    try:
        return asyncio.run(cli.live_claude_executor(spec, {}, None, staging, agent_configs={"a": {}}))
    except Exception as err:
        return err

r = live({"is_error": True, "result": "You've hit your limit · resets 3pm (Europe/London)", "total_cost_usd": 0}, 1)
check("U6 error reply -> UsageLimitReached with reset", isinstance(r, UsageLimitReached) and r.resets == "3pm (Europe/London)", r)
r = live({"is_error": False, "result": "Claude AI usage limit reached|1767225600"})
check("U6 limit given as a short 'result' -> UsageLimitReached", isinstance(r, UsageLimitReached), r)
r = live({"is_error": True, "result": "API Error: 500"}, 1)
check("U6 other errors stay AgentError", type(r).__name__ == "AgentError", r)
long_doc = "# Runbook\n\nIf the job logs 'usage limit reached', back off.\n" + "x" * 400
r = live({"is_error": False, "result": long_doc, "total_cost_usd": 0.2})
check("U6 a deliverable that mentions the phrase is not a limit",
      isinstance(r, tuple) and r[0] == long_doc and "est_cost_usd=0.2" in r[1], r if not isinstance(r, tuple) else r[1])

# U7. A folder stage's reply is its change summary: reviewers get all of it.
spec = StageSpec("a", artifact_dir="src")
summary = "Built it.\n\n" + "- detail\n" * 600 + "\n**Choices to review:** the last line"
r = live({"is_error": False, "result": summary, "total_cost_usd": 0.2})
check("U7 a folder stage's summary is kept whole", isinstance(r, tuple) and r[1].endswith(summary),
      r if not isinstance(r, tuple) else (len(r[1]), r[1][-80:]))

print("\nALL PASS" if not failures else f"\n{len(failures)} FAILED: {failures}")
