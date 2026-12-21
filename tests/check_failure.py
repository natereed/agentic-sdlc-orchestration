"""Checks entry gates, fallback agents and rollback, as configured in workflow YAML."""
import asyncio
import json
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from orchestrator.engine import OrchestrationEngine
from orchestrator.forge import APPROVED, CHANGES_REQUESTED, LocalForge
from orchestrator.gitrepo import RunRepo
from orchestrator.loader import load_workflow_from_yaml
from orchestrator.state import NodeStatus, StateStore

failures = []


def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(label)


def events(store, kind, node=None):
    rows = store.conn.execute("SELECT * FROM audit_events WHERE event_type=? ORDER BY id", (kind,)).fetchall()
    return [json.loads(r["metadata"] or "{}") for r in rows if node is None or r["node_id"] == node]


def git(ws, *args, author=("Dana Dev", "dana@example.com")):
    return subprocess.run(
        ["git", "-C", str(ws), "-c", "commit.gpgsign=false",
         "-c", f"user.name={author[0]}", "-c", f"user.email={author[1]}", *args],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def read_input(ctx, dep):
    up = ctx[dep]
    return "\n".join((up.root / f).read_text() for f in up.files)


class Exec:
    """Default behaviour per stage; tests override entries in .behave."""

    def __init__(self):
        self.calls = []
        self.behave = {
            "req": lambda s, c, f, st: ("FR-1: " + read_input(c, "request").strip(), "r"),
            "arch": lambda s, c, f, st: ("arch for " + read_input(c, "req").splitlines()[0], "r"),
            "impl": self.good_impl,
            "docs": lambda s, c, f, st: ("docs of " + read_input(c, "arch"), "r"),
            "tests": lambda s, c, f, st: ("tests of " + read_input(c, "impl")[:40], "r"),
        }

    @staticmethod
    def good_impl(spec, ctx, feedback, staging):
        (staging / "a.py").write_text(f"ARCH = {read_input(ctx, 'arch')!r}\n")
        return "wrote a.py", "impl"

    async def __call__(self, spec, ctx, feedback, staging):
        self.calls.append((spec.node_id, spec.agent_variant, feedback))
        return self.behave[spec.node_id](spec, ctx, feedback, staging)

    def count(self, nid, variant=None):
        return sum(1 for n, v, _ in self.calls if n == nid and (variant is None or v == variant))


BASE = """
workflow:
  global_policies:
    block_patterns:
      - pattern: 'SECRET-[0-9]+'
        reason: "Secret in output"
stages:
  - id: req
    artifact: req.md
    exit_gate: {must_match: ['^FR-1']}
  - id: arch
    dependencies: [req]
    artifact: arch.md
    requires_hitl: true
    entry_gate:
      req: {must_match: ['^FR-1'], must_not_match: ['TBD']}
  - id: impl
    dependencies: [arch]
    artifact_dir: src
    include: ["**/*.py"]
    max_retries: 1
    %(impl_extra)s
    exit_gate:
      shell_check: "{python} -m compileall -q {artifact_dir}"
  - id: docs
    dependencies: [arch]
    artifact: docs.md
  - id: tests
    dependencies: [impl]
    artifact: tests.md
"""

IMPL_EXTRA = """fallback: {max_retries: 1, agent: {model: opus, role: Staff Engineer}}
    rollback: {to: last_good}"""


def setup(yaml_text=None, impl_extra=IMPL_EXTRA, request="v1"):
    tmp = Path(tempfile.mkdtemp())
    text = yaml_text or (BASE % {"impl_extra": textwrap.indent(impl_extra, "").replace("\n", "\n") if impl_extra else ""})
    (tmp / "wf.yaml").write_text(text)
    ws = tmp / "ws"
    ws.mkdir()
    (ws / "request.md").write_text(request + "\n")
    stages, configs, guard = load_workflow_from_yaml(str(tmp / "wf.yaml"), ws)
    store = StateStore(str(tmp / "s.db"))
    forge = LocalForge(store.conn, RunRepo(ws), "r")
    ex = Exec()
    eng = OrchestrationEngine(store, stages, ex, guard, workspace_dir=ws, forge=forge)
    return tmp, ws, store, forge, ex, eng, configs


def run(eng):
    return asyncio.run(eng.run("r"))


def node(store, nid):
    return store.get_node("r", nid)


def finish(eng, store):
    """Runs, approving arch whenever it waits, until the run stops for another reason."""
    for _ in range(6):
        state = run(eng)
        if node(store, "arch").status == NodeStatus.AWAITING_APPROVAL:
            eng.approve_node("r", "arch", "ana@example.com")
            continue
        return state
    return state


def broken_impl(spec, ctx, feedback, staging):
    (staging / "a.py").write_text("def broken(:\n")
    return "wrote a.py", "impl"


# ---------------------------------------------------------------------------
# L. Loader validation
def loader_error(yaml_text):
    tmp = Path(tempfile.mkdtemp())
    (tmp / "wf.yaml").write_text(yaml_text)
    try:
        load_workflow_from_yaml(str(tmp / "wf.yaml"), tmp / "ws")
        return None
    except ValueError as err:
        return str(err)


def one(stage_yaml):
    return "stages:\n  - id: a\n    artifact: a.md\n  - id: b\n    dependencies: [a]\n    artifact: b.md\n" + textwrap.indent(stage_yaml, "    ")


err = loader_error(one("entry_gate: {zzz: {min_length: 1}}\n"))
check("L1 entry_gate on a non-input is refused", err and "isn't one of its inputs" in err, err)
err = loader_error(one("entry_gate: {a: {shell_check: 'true'}}\n"))
check("L2 entry_gate check that isn't a text check is refused", err and "unknown entry_gate.a checks" in err, err)
err = loader_error(one("entry_gate: {a: {required_files: [x]}}\n"))
check("L3 required_files on a file input is refused", err and "folder" in err, err)
err = loader_error(one("fallback: {max_retries: 2}\n"))
check("L4 fallback without agent changes is refused", err and "fallback.agent" in err, err)
err = loader_error(one("fallback: {agent: {temperature: 1}}\n"))
check("L5 unknown fallback.agent key is refused", err and "temperature" in err, err)
err = loader_error(one("rollback: {to: yesterday}\n"))
check("L6 bad rollback.to is refused", err and "last_good" in err, err)
err = loader_error(one("exit_gate: {must_mach: ['x']}\n"))
check("L7 misspelled exit_gate check is refused", err and "must_mach" in err, err)
err = loader_error(one("executor: human\nassignees: [x]\nrollback: {to: last_good}\n"))
check("L8 rollback on a human stage is refused", err and "agent stages" in err, err)
err = loader_error(one("agent: {allowed_tools: [Read, Write]}\nfallback: {agent: {allowed_tools: [Write]}}\n"))
check("L9 fallback agent without Read on a stage with inputs is refused", err and "Read" in err, err)
err = loader_error(one("entry_gate: {a: {must_match: ['^x']}}\nfallback: {agent: {model: opus}}\nrollback: {to: last_good, command: 'true', timeout: 2m}\n"))
check("L10 a valid stage loads", err is None, err)

# ---------------------------------------------------------------------------
# E. Entry gate: a person's commit to an input that the stage refuses
tmp, ws, store, forge, ex, eng, _ = setup(impl_extra="")
state = finish(eng, store)
check("E0 baseline run completes", state == "COMPLETED", state)
arch_calls = ex.count("arch")
(ws / "req.md").write_text("FR-1: v1\nFR-2: TBD\n")
git(ws, "commit", "-qam", "Add FR-2 (details TBD)")
state = run(eng)
check("E1 stage with a failing entry gate is FAILED", node(store, "arch").status == NodeStatus.FAILED
      and "Entry gate failed: input 'req': forbidden pattern TBD" in (node(store, "arch").last_error or ""),
      node(store, "arch"))
check("E1 the agent was not called", ex.count("arch") == arch_calls)
check("E1 ENTRY_GATE_FAILED recorded", len(events(store, "ENTRY_GATE_FAILED", "arch")) == 1)
task = store.get_task("r", "arch")
issue = forge.get_issue(task.number) if task else None
check("E1 blocked issue opened for the entry gate", task and task.kind == "blocked"
      and "did not start: its inputs failed its entry gate" in issue["body"], issue and issue["body"][:200])
(ws / "req.md").write_text("FR-1: v1\nFR-2: retries with backoff\n")
git(ws, "commit", "-qam", "Spell out FR-2")
state = finish(eng, store)
check("E2 fixed input: the stage re-runs and the run completes", state == "COMPLETED", state)
check("E2 the issue is resolved, naming the fix",
      store.get_task("r", "arch").state == "DONE" and len(events(store, "BLOCK_RESOLVED", "arch")) == 1)

# ---------------------------------------------------------------------------
# F. Fallback agent
tmp, ws, store, forge, ex, eng, configs = setup()
check("F0 fallback agent settings are merged over the stage's",
      configs["impl"]["fallback"] == {"model": "opus", "role": "Staff Engineer"}, configs["impl"])
ex.behave["impl"] = lambda s, c, f, st: (
    Exec.good_impl(s, c, f, st) if s.agent_variant == "fallback" else broken_impl(s, c, f, st))
state = finish(eng, store)
check("F1 primary fails twice, fallback succeeds: run completes", state == "COMPLETED", state)
check("F1 two primary attempts, then one fallback", [(v) for n, v, _ in ex.calls if n == "impl"] == ["primary", "primary", "fallback"],
      [(v) for n, v, _ in ex.calls if n == "impl"])
fb_feedback = [f for n, v, f in ex.calls if n == "impl" and v == "fallback"][0]
check("F1 the fallback is told why the last attempt failed", fb_feedback and "Shell check failed" in fb_feedback, fb_feedback)
check("F1 events: one retry, fallback started and succeeded",
      len(events(store, "NODE_RETRY", "impl")) == 1 and len(events(store, "NODE_FALLBACK_STARTED", "impl")) == 1
      and len(events(store, "NODE_FALLBACK_SUCCEEDED", "impl")) == 1)
lin = store.conn.execute("SELECT attempt, rationale FROM decision_lineage WHERE node_id='impl'").fetchall()
check("F1 lineage marks the fallback's version", [(r[0], r[1].startswith("[fallback agent]")) for r in lin] == [(3, True)], [tuple(r) for r in lin])

# F2/R4: the fallback's output breaks policy -> rejected like any other; no good version to roll back to.
tmp, ws, store, forge, ex, eng, _ = setup()


def secret_fallback(s, c, f, st):
    if s.agent_variant == "fallback":
        (st / "a.py").write_text("KEY = 'SECRET-1234'\n")
        return "wrote a.py", "impl"
    return broken_impl(s, c, f, st)


ex.behave["impl"] = secret_fallback
state = finish(eng, store)
check("F2 fallback output goes through the policy guard", node(store, "impl").status == NodeStatus.ROLLED_BACK
      and "Policy violation" in (node(store, "impl").last_error or ""), node(store, "impl"))
check("F2 all four attempts ran (2 primary + 2 fallback)", ex.count("impl") == 4 and ex.count("impl", "fallback") == 2)
check("F2 nothing promoted", not (ws / "src").exists())
rb = events(store, "NODE_ROLLBACK", "impl")
check("R4 no earlier good version: not restored, reason recorded",
      len(rb) == 1 and "no earlier version" in rb[0].get("not_restored", ""), rb)

# ---------------------------------------------------------------------------
# R. Rollback to the last good version
tmp, ws, store, forge, ex, eng, _ = setup()
state = finish(eng, store)
check("R0 baseline run completes", state == "COMPLETED", state)
good = node(store, "impl").good_commit
check("R0 impl has a good commit", good is not None)
v1 = {p: (ws / p).read_text() for p in ("request.md", "req.md", "arch.md", "docs.md", "tests.md", "src/a.py")}
calls_before = {n: ex.count(n) for n in ("req", "arch", "impl", "docs", "tests")}

# The request changes; the new architecture can't be implemented, even by the fallback.
(ws / "request.md").write_text("v2\n")
ex.behave["impl"] = lambda s, c, f, st: (
    broken_impl(s, c, f, st) if "v2" in read_input(c, "arch") else Exec.good_impl(s, c, f, st))
approvals = 0
for _ in range(6):
    state = run(eng)
    if node(store, "arch").status == NodeStatus.AWAITING_APPROVAL:
        eng.approve_node("r", "arch", "ana@example.com")
        approvals += 1
        continue
    break
check("R1 run completes after the rollback", state == "COMPLETED", state)
check("R1 the new architecture was approved once (before the rollback), not again after", approvals == 1, approvals)
now = {p: (ws / p).read_text() for p in v1}
check("R1 request, req, arch and impl are back at their last good versions",
      all(now[p] == v1[p] for p in ("request.md", "req.md", "arch.md", "src/a.py")), now)
check("R1 docs (a sibling that ran on the new arch) re-ran on the restored one", now["docs.md"] == v1["docs.md"]
      and ex.count("docs") == calls_before["docs"] + 2, (now["docs.md"], ex.count("docs"), calls_before["docs"]))
check("R1 tests (after impl) restored without re-running", ex.count("tests") == calls_before["tests"]
      and [e["rolled_back"] for e in events(store, "NODE_RESTORED", "tests")] == ["impl"],
      (ex.count("tests"), events(store, "NODE_RESTORED")))
rb = events(store, "NODE_ROLLBACK", "impl")
check("R1 NODE_ROLLBACK names what was reverted", len(rb) == 1 and rb[0]["restored_to"] == good
      and rb[0]["reverted"] == ["request", "req", "arch"], rb)
log = git(ws, "log", "--format=%s%n%b", "-1", "--", "request.md")
check("R1 the rollback is a commit by the orchestrator, with trailers",
      log.startswith(f"Roll back impl and its inputs to {good[:10]}") and "Orchestrator-Stage: impl" in log, log)
rows = store.conn.execute("SELECT node_id FROM decision_lineage WHERE prompt_hash='rollback' ORDER BY id").fetchall()
check("R1 lineage rows for each reverted stage", [r[0] for r in rows] == ["req", "arch"], [r[0] for r in rows])
check("R1 impl says it was rolled back", node(store, "impl").status == NodeStatus.COMPLETED
      and node(store, "impl").last_error.startswith("Rolled back to its last good version"))
check("R1 metrics count the rollback", store.compute_metrics("r")["reliability"]["rollbacks"] == 1)
state = run(eng)
check("R2 a later run has nothing to do (consistent state, no drift)", state == "COMPLETED"
      and ex.count("req") == calls_before["req"] + 1 and len(events(store, "UPSTREAM_DRIFT_DETECTED")) == 0, state)

# R3. rollback.command runs first; when it fails, nothing is restored.
undo_log = Path(tempfile.mkdtemp()) / "undo.txt"
for command, ok in ((f"echo {{stage}} {{good_commit}} >> {undo_log}", True), ("echo boom; exit 3", False)):
    tmp, ws, store, forge, ex, eng, _ = setup(impl_extra=f"rollback: {{to: last_good, command: '{command}'}}")
    finish(eng, store)
    good = node(store, "impl").good_commit
    (ws / "request.md").write_text("v2\n")
    ex.behave["impl"] = lambda s, c, f, st: (
        broken_impl(s, c, f, st) if "v2" in read_input(c, "arch") else Exec.good_impl(s, c, f, st))
    state = finish(eng, store)
    rb = events(store, "NODE_ROLLBACK", "impl")[-1]
    if ok:
        check("R3 command ran with placeholders filled in, then the restore",
              undo_log.read_text().split() == ["impl", good] and rb["command"]["ok"] and state == "COMPLETED",
              (undo_log.read_text(), rb))
    else:
        check("R3 failing command: nothing restored, stage stays ROLLED_BACK",
              node(store, "impl").status == NodeStatus.ROLLED_BACK and (ws / "request.md").read_text() == "v2\n"
              and "Rollback command failed (boom)" in node(store, "impl").last_error and "restored_to" not in rb,
              (node(store, "impl"), rb))

# R5. A PR stage: the open PR for the failed revision is closed by the rollback.
PR_YAML = """
stages:
  - id: req
    artifact: req.md
  - id: impl
    dependencies: [req]
    artifact_dir: src
    include: ["**/*.py"]
    review: pr
    max_retries: 0
    rollback: {to: last_good}
    exit_gate:
      shell_check: "{python} -m compileall -q {artifact_dir}"
"""
tmp, ws, store, forge, ex, eng, _ = setup(yaml_text=PR_YAML)


def pr_impl(s, c, f, st):
    if f and "BREAK" in f:
        return broken_impl(s, c, f, st)
    (st / "a.py").write_text(f"REQ = {read_input(c, 'req')!r}\n")
    return "wrote a.py", "impl"


ex.behave["impl"] = pr_impl
run(eng)
forge.submit_review(1, "rita@example.com", APPROVED, "ok")
check("R5 first version merged", run(eng) == "COMPLETED")
(ws / "request.md").write_text("v2\n")
run(eng)
pr2 = store.get_stage_pr("r", "impl")
check("R5 the new request produced PR #2", pr2.number == 2 and pr2.state == "OPEN", pr2)
forge.submit_review(2, "rita@example.com", CHANGES_REQUESTED, "BREAK it")
state = run(eng)
check("R5 failed revision rolls back: run COMPLETED on the old request", state == "COMPLETED"
      and (ws / "request.md").read_text() == "v1\n", state)
check("R5 PR #2 closed with an explanation", forge.status(2).state == "CLOSED"
      and store.get_stage_pr("r", "impl").state == "CLOSED")

print("\nALL PASS" if not failures else f"\n{len(failures)} FAILED: {failures}")
