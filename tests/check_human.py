"""Checks case 3: stages done by people (executor: human) and blocked-stage issues."""
import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from orchestrator.engine import OrchestrationEngine
from orchestrator.forge import APPROVED, CHANGES_REQUESTED, LocalForge
from orchestrator.gitrepo import RunRepo
from orchestrator.loader import load_people, load_workflow_from_yaml
from orchestrator.state import NodeStatus, StateStore

failures = []


def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(label)


def events(store, kind, node=None):
    rows = store.conn.execute("SELECT * FROM audit_events WHERE event_type=? ORDER BY id", (kind,)).fetchall()
    return [json.loads(r["metadata"]) for r in rows if node is None or r["node_id"] == node]


def git(cwd, *args, author=("Dana Dev", "dana@example.com")):
    return subprocess.run(
        ["git", "-C", str(cwd), "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null",
         "-c", f"user.name={author[0]}", "-c", f"user.email={author[1]}", *args],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def comments(forge, number):
    return [a["body"] for a in forge.activity(number, kind="comment")]


def setup(yaml_text, executor, blocked_issues=True):
    tmp = Path(tempfile.mkdtemp())
    (tmp / "wf.yaml").write_text(yaml_text)
    ws = tmp / "ws"
    ws.mkdir()
    (ws / "request.md").write_text("build it\n")
    stages, _, guard = load_workflow_from_yaml(str(tmp / "wf.yaml"), ws)
    store = StateStore(str(tmp / "s.db"))
    forge = LocalForge(store.conn, RunRepo(ws), "r")
    now = [1_000_000.0]
    eng = OrchestrationEngine(store, stages, executor, guard, workspace_dir=ws, forge=forge,
                              blocked_issues=blocked_issues, clock=lambda: now[0], people=load_people(str(tmp / "wf.yaml")))
    run = lambda: asyncio.run(eng.run("r"))
    return tmp, ws, store, forge, eng, run, now


# ---------------------------------------------------------------------------
# A. executor: human
# ---------------------------------------------------------------------------
HUMAN_YAML = """
stages:
  - id: spec
    artifact: SPEC.md
  - id: design
    dependencies: [spec]
    artifact: DESIGN.md
    executor: human
    assignees: [dana]
    due_in: 1d
    escalate_to: [lead]
    brief: Write the design, with a Risks section.
    exit_gate:
      must_match: ['^## Risks']
  - id: impl
    dependencies: [design]
    artifact_dir: src
"""


class AgentExec:
    def __init__(self):
        self.calls = []

    async def __call__(self, spec, ctx, feedback, staging):
        self.calls.append(spec.node_id)
        if spec.node_id == "spec":
            return f"the spec v{self.calls.count('spec')}", "r"
        (staging / "a.py").write_text("x = 1\n")
        return "s", "impl"


ex = AgentExec()
tmp, ws, store, forge, eng, run, now = setup(HUMAN_YAML, ex)
branch = "orchestrator/r/design"

# 1. Assignment opened.
check("A1 waits for a person", run() == "AWAITING_HUMAN", store.get_node("r", "design"))
task = store.get_task("r", "design")
issue = forge.get_issue(task.number)
check("A1 issue assigned to dana", issue["assignees"] == "dana" and issue["state"] == "OPEN", dict(issue))
check("A1 issue has brief, gate and branch",
      all(t in issue["body"] for t in ("with a Risks section", "a line matches `^## Risks`", branch, "`spec`: `SPEC.md`")),
      issue["body"])
check("A1 branch created at base", RunRepo(ws).rev(branch) == RunRepo(ws).head() == task.base_sha)
check("A1 agent never called for design", "design" not in ex.calls, ex.calls)
try:
    eng.approve_node("r", "design", "x")
    check("A1 approve refused", False)
except RuntimeError as err:
    check("A1 approve refused", "done by a person" in str(err), err)

# 2. Overdue: escalated once.
now[0] += 2 * 86400
run()
run()
over = events(store, "TASK_OVERDUE", "design")
check("A2 overdue escalated once", len(over) == 1 and over[0]["escalated_to"] == ["lead"], over)
check("A2 escalation mentions @lead", any("@lead" in c for c in comments(forge, task.number)))

# 3. Upstream change while assigned: the person is told.
(ws / "SPEC.md").write_text("the spec, amended\n")
git(ws, "commit", "-qam", "Amend spec", author=("Sam Spec", "sam@example.com"))
check("A3 still waiting after input change", run() == "AWAITING_HUMAN")
check("A3 inputs-changed note on issue", any("inputs changed" in c for c in comments(forge, task.number)),
      comments(forge, task.number))
check("A3 same assignment kept", store.get_task("r", "design").number == task.number)

# 4. Dana delivers without a Risks section: checks fail, PR opened.
wt = tmp / "dana"
git(ws, "worktree", "add", "-q", str(wt), branch)
git(wt, "merge", "-q", "--no-edit", "main")
(wt / "DESIGN.md").write_text("# Design\nJust do it.\n")
git(wt, "add", "DESIGN.md")
git(wt, "commit", "-qm", "First design draft")
check("A4 failing delivery keeps it with the person", run() == "AWAITING_HUMAN")
pr = store.get_stage_pr("r", "design")
check("A4 PR opened for the branch", pr is not None and pr.branch == branch)
checks = forge.activity(pr.number, kind="check")
check("A4 failing check posted", checks and checks[-1]["state"] == "failure", [dict(c) for c in checks])
check("A4 failure explained on issue", any("Checks failed" in c and "Risks" in c for c in comments(forge, task.number)))
check("A4 last_error says why", "Checks failed" in (store.get_node("r", "design").last_error or ""))

# 5. Fixed: passes, ready for review.
(wt / "DESIGN.md").write_text("# Design\n\n## Risks\n- none\n")
git(wt, "commit", "-qam", "Add risks")
check("A5 passing delivery awaits review", run() == "AWAITING_APPROVAL")
check("A5 passing check posted", forge.activity(pr.number, kind="check")[-1]["state"] == "success")
check("A5 still one PR", store.get_stage_pr("r", "design").number == pr.number)

# 6. Changes requested: back to Dana, never to the agent; no round limit applies.
forge.submit_review(pr.number, "rita", CHANGES_REQUESTED, "Name the rollback plan.")
check("A6 back with the person", run() == "AWAITING_HUMAN")
check("A6 review posted on issue", any("Name the rollback plan." in c for c in comments(forge, task.number)))
check("A6 agent still never called for design", "design" not in ex.calls, ex.calls)

# 7. Dana pushes; approval of an older head doesn't merge a newer, unreviewed commit.
(wt / "DESIGN.md").write_text("# Design\n\n## Risks\n- none\n\n## Rollback\nRevert.\n")
git(wt, "commit", "-qam", "Add rollback plan")
check("A7 revision passes", run() == "AWAITING_APPROVAL")
forge.submit_review(pr.number, "rita", APPROVED, "LGTM")
(wt / "DESIGN.md").write_text("# Design\n\n## Risks\n- none\n\n## Rollback\nRevert. Sneaky.\n")
git(wt, "commit", "-qam", "Late tweak")
check("A7 approval of old head doesn't merge the new one", run() == "AWAITING_APPROVAL"
      and store.get_stage_pr("r", "design").state == "OPEN")

# 8. Approve the checked head: merged, assignment closed, run continues.
forge.submit_review(pr.number, "rita", APPROVED, "LGTM again")
check("A8 completes", run() == "COMPLETED", {n: store.get_node("r", n).status for n in ("spec", "design", "impl")})
check("A8 assignment closed as done", forge.get_issue(task.number)["state"] == "CLOSED"
      and store.get_task("r", "design").state == "DONE")
check("A8 workspace has Dana's design", "Sneaky" in (ws / "DESIGN.md").read_text())
rows = store.conn.execute(
    "SELECT author, approved_by, commit_sha FROM decision_lineage WHERE node_id='design' ORDER BY id").fetchall()
authors = {r["author"] for r in rows}
check("A8 Dana's commits credited", authors == {"Dana Dev <dana@example.com>"}, [dict(r) for r in rows])
check("A8 approver on the merged head's row", rows[-1]["approved_by"] == "rita", [dict(r) for r in rows])
check("A8 impl ran after design", "impl" in ex.calls)

# 8b. A person's gate can read the stage's inputs, like an agent's.
tmp3, ws3, store3, forge3, eng3, run3, _ = setup(HUMAN_YAML.replace(
    "      must_match: ['^## Risks']\n",
    "      shell_check: 'grep -q \"the spec\" {inputs_dir}/spec/SPEC.md && grep -q Risks {artifact_full_path}'\n"), AgentExec())
run3()
wt3 = tmp3 / "dana"
git(ws3, "worktree", "add", "-q", str(wt3), branch)
(wt3 / "DESIGN.md").write_text("# Design\n\n## Risks\n- none\n")
git(wt3, "add", "DESIGN.md")
git(wt3, "commit", "-qm", "Design")
check("A8b a delivery's gate sees the stage's inputs", run3() == "AWAITING_APPROVAL", store3.get_node("r", "design").last_error)

# 9. Closing an assignment fails the stage; rerun assigns it again.
ex2 = AgentExec()
tmp2, ws2, store2, forge2, eng2, run2, _ = setup(HUMAN_YAML, ex2)
run2()
t2 = store2.get_task("r", "design")
forge2.close_issue(t2.number, "Not doing this", actor="dana")
check("A9 closed assignment fails the stage", run2() == "BLOCKED_OR_FAILED"
      and store2.get_node("r", "design").status == NodeStatus.FAILED)
check("A9 TASK_CLOSED recorded", len(events(store2, "TASK_CLOSED", "design")) == 1)
eng2.invalidate("r", "design")
check("A9 rerun reassigns", run2() == "AWAITING_HUMAN" and store2.get_task("r", "design").number != t2.number)

# ---------------------------------------------------------------------------
# B. STAGE-BLOCKED -> issue
# ---------------------------------------------------------------------------
BLOCK_YAML = """
stages:
  - id: impl
    artifact_dir: src
  - id: test
    dependencies: [impl]
    artifact_dir: qa
    seed_from: [impl]
"""


class BlockingExec:
    async def __call__(self, spec, ctx, feedback, staging):
        if spec.node_id == "impl":
            if not (staging / "handler.py").exists():
                (staging / "handler.py").write_text("def handle(e):\n    return e\n")
            return "s", "impl"
        code = (staging / "handler.py").read_text()
        if "verify" not in code:
            (staging / "notes.txt").write_text("draft test notes\n")
            return "STAGE-BLOCKED: handler.py has no signature verification to test", "r"
        if "hmac" not in code:
            return "STAGE-BLOCKED: verify() doesn't use hmac", "r"
        (staging / "test_handler.py").write_text("def test_ok():\n    assert True\n")
        return "s", "tests"


tmp3, ws3, store3, forge3, eng3, run3, _ = setup(BLOCK_YAML, BlockingExec())
check("B1 test blocks", run3() == "BLOCKED_OR_FAILED")
bt = store3.get_task("r", "test")
bi = forge3.get_issue(bt.number)
check("B1 blocked issue opened", bt.kind == "blocked" and bi["state"] == "OPEN"
      and "no signature verification" in bi["body"] and ".blocked/test/" in bi["body"], dict(bi))
run3()
check("B2 no duplicate issue on a quiet re-run", len(forge3.conn.execute(
    "SELECT * FROM local_issues WHERE run_id='r'").fetchall()) == 1)

(ws3 / "src" / "handler.py").write_text("def verify(sig):\n    return True\n\ndef handle(e):\n    return e\n")
git(ws3, "commit", "-qam", "Add verify() (#7)")
run3()
check("B3 blocked again -> same issue updated", store3.get_task("r", "test").number == bt.number
      and any("blocked again" in c and "hmac" in c for c in comments(forge3, bt.number)), comments(forge3, bt.number))

(ws3 / "src" / "handler.py").write_text("import hmac\n\ndef verify(sig):\n    return hmac.compare_digest(sig, sig)\n\ndef handle(e):\n    return e\n")
git(ws3, "commit", "-qam", "Use hmac in verify() (#8)", author=("Kim Dev", "kim@example.com"))
check("B4 fix re-runs the blocked stage to completion", run3() == "COMPLETED")
check("B4 issue closed as resolved", forge3.get_issue(bt.number)["state"] == "CLOSED"
      and store3.get_task("r", "test").state == "DONE")
resolved = comments(forge3, bt.number)[-1]
check("B4 resolution names the fixes and authors", "Resolved" in resolved and "Kim Dev" in resolved
      and "Dana Dev" in resolved and "(#8)" in resolved and "(PR #8)" not in resolved, resolved)
check("B4 BLOCK_RESOLVED lists both fixes", len(events(store3, "BLOCK_RESOLVED", "test")[0]["fixes"]) == 2)

# 5. A person closes a blocked issue: dismissed, stage stays failed.
tmp4, ws4, store4, forge4, eng4, run4, _ = setup(BLOCK_YAML, BlockingExec())
run4()
t4 = store4.get_task("r", "test")
forge4.close_issue(t4.number, "", actor="dana")
run4()
check("B5 dismissed issue recorded, stage still failed",
      store4.get_task("r", "test").state == "CLOSED" and store4.get_node("r", "test").status == NodeStatus.FAILED
      and len(events(store4, "BLOCKED_ISSUE_CLOSED")) == 1)

# 6. blocked_issues: false -> no issue.
tmp5, ws5, store5, forge5, eng5, run5, _ = setup(BLOCK_YAML, BlockingExec(), blocked_issues=False)
run5()
check("B6 no issue when disabled", store5.get_task("r", "test") is None)

# ---------------------------------------------------------------------------
# V. A person's delivery: reviews are requested once its checks pass, and not from its author
TEAM_YAML = """
workflow:
  people:
    dana: {roles: [engineer], emails: [dana@example.com], github: dana-gh}
    rita: {roles: [engineer], github: rita-gh}
stages:
  - id: design
    artifact: DESIGN.md
    executor: human
    assignees: [dana-gh]
    exit_gate:
      must_match: ['^## Risks']
    approval: {roles: [engineer], separate_from: [author]}
"""
tmp, ws, store, forge, eng, run, now = setup(TEAM_YAML, AgentExec())
run()
wt = tmp / "dana"
git(ws, "worktree", "add", "-q", str(wt), "orchestrator/r/design")
(wt / "DESIGN.md").write_text("# Design\n")
git(wt, "add", "DESIGN.md")
git(wt, "commit", "-qm", "Draft")
check("V1 a delivery that fails its checks asks nobody", run() == "AWAITING_HUMAN" and store.get_stage_pr("r", "design")
      and not events(store, "REVIEW_REQUESTED"), events(store, "REVIEW_REQUESTED"))
(wt / "DESIGN.md").write_text("# Design\n\n## Risks\n- none\n")
git(wt, "commit", "-qam", "Add risks")
check("V2 once it passes, the other engineer is asked, not the author", run() == "AWAITING_APPROVAL"
      and [e["reviewers"] for e in events(store, "REVIEW_REQUESTED")] == [["rita-gh"]], events(store, "REVIEW_REQUESTED"))

print("\nALL PASS" if not failures else f"\n{len(failures)} FAILED: {failures}")
