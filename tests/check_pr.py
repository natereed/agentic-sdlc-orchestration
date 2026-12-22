"""Checks case 2: stages delivered as pull requests on the local forge."""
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
from orchestrator.loader import load_workflow_from_yaml
from orchestrator.state import NodeStatus, StateStore

YAML = """
stages:
  - id: impl
    artifact_dir: src
    include: ["**/*.py"]
    review: pr
    max_retries: 1
    exit_gate:
      shell_check: "{python} -m compileall -q {artifact_dir}"
  - id: notes
    dependencies: [impl]
    artifact: NOTES.md
    review: pr
"""
failures = []


def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(label)


def events(store, kind, node=None):
    rows = store.conn.execute("SELECT * FROM audit_events WHERE event_type=? ORDER BY id", (kind,)).fetchall()
    return [json.loads(r["metadata"]) for r in rows if node is None or r["node_id"] == node]


def git(ws, *args, author=("Rita Reviewer", "rita@example.com")):
    return subprocess.run(
        ["git", "-C", str(ws), "-c", "commit.gpgsign=false",
         "-c", f"user.name={author[0]}", "-c", f"user.email={author[1]}", *args],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


class Exec:
    """impl writes src/a.py = 'x = <version>'; a review bumps the version; 'BREAK' in a review
    makes the first revision fail its gate. notes echoes its feedback."""

    def __init__(self):
        self.version = 1
        self.feedback = {"impl": [], "notes": []}
        self.break_next = False
        self.notes_saw_previous = None

    async def __call__(self, spec, ctx, feedback, staging):
        self.feedback[spec.node_id].append(feedback)
        if spec.node_id == "notes":
            prev = staging / "previous" / "NOTES.md"
            self.notes_saw_previous = prev.read_text() if prev.exists() else None
            return f"notes v{len(self.feedback['notes'])}", "r"
        if feedback and "Changes were requested" in feedback and "failed validation" not in feedback:
            self.version += 1
            if "BREAK" in feedback:
                (staging / "a.py").write_text("def broken(:\n")
                return "s", "r"
        (staging / "a.py").write_text(f"x = {self.version}\n")
        return "s", f"impl v{self.version}"


def setup(max_rounds=3):
    tmp = Path(tempfile.mkdtemp())
    (tmp / "wf.yaml").write_text(YAML)
    ws = tmp / "ws"
    stages, _, guard = load_workflow_from_yaml(str(tmp / "wf.yaml"), ws)
    store = StateStore(str(tmp / "s.db"))
    forge = LocalForge(store.conn, RunRepo(ws), "r")
    ex = Exec()
    eng = OrchestrationEngine(store, stages, ex, guard, workspace_dir=ws, forge=forge, max_review_rounds=max_rounds)
    return ws, store, forge, ex, eng


def run(eng):
    return asyncio.run(eng.run("r"))


def node(store, nid):
    return store.get_node("r", nid)


def pr_of(store, nid):
    return store.get_stage_pr("r", nid)


# A. Reviewer pushes a fixup to the PR branch, then approves: merged, fixup credited.
ws, store, forge, ex, eng = setup()
check("A0 impl waits on a PR", run(eng) == "AWAITING_APPROVAL" and pr_of(store, "impl").number == 1)
check("A0 main untouched until merge", not (ws / "src" / "a.py").exists())
try:
    eng.approve_node("r", "impl", "someone")
    check("A0 approve_node refuses a PR stage", False)
except RuntimeError as err:
    check("A0 approve_node refuses a PR stage", "PR #1" in str(err), err)
wt = Path(tempfile.mkdtemp()) / "wt"
git(ws, "worktree", "add", "-q", str(wt), pr_of(store, "impl").branch)
(wt / "src" / "b.py").write_text("y = 2\n")
git(wt, "add", "src/b.py")
git(wt, "commit", "-q", "-m", "Add b (review fixup)")
fixup = git(wt, "rev-parse", "HEAD")
git(ws, "worktree", "remove", str(wt))
forge.submit_review(1, "rita@example.com", APPROVED, "ok with my fixup")
state = run(eng)
check("A1 merged and notes PR opened", node(store, "impl").status == NodeStatus.COMPLETED
      and pr_of(store, "notes") and pr_of(store, "notes").number == 2, (state, node(store, "impl")))
check("A1 fixup and agent file on main", (ws / "src" / "b.py").exists() and (ws / "src" / "a.py").read_text() == "x = 1\n")
ext = events(store, "EXTERNAL_CHANGE", "impl")
check("A1 fixup credited to reviewer", [e["sha"] for e in ext] == [fixup] and ext[0]["author_email"] == "rita@example.com", ext)
lin = store.conn.execute("SELECT approved_by FROM decision_lineage WHERE node_id='impl' AND attempt=1").fetchall()
check("A1 approver on the agent's lineage row", [r[0] for r in lin] == ["rita@example.com"], [r[0] for r in lin])
check("A1 merge commit by orchestrator is not reported as external",
      len(events(store, "EXTERNAL_CHANGE")) == 1)
check("A1 notes (file stage) not on main yet", not (ws / "NOTES.md").exists())
forge.submit_review(2, "rita@example.com", CHANGES_REQUESTED, "Expand the notes")
run(eng)
check("F1 file-stage revision sees its previous version", ex.notes_saw_previous == "notes v1", ex.notes_saw_previous)
check("F1 file-stage review feedback delivered", "Expand the notes" in (ex.feedback["notes"][-1] or ""))
forge.submit_review(2, "rita@example.com", APPROVED, "")
check("F2 completes after notes merge", run(eng) == "COMPLETED" and (ws / "NOTES.md").read_text() == "notes v2")


# B. An approval of an older revision doesn't merge a newer one.
ws, store, forge, ex, eng = setup()
run(eng)
forge.submit_review(1, "rita@example.com", CHANGES_REQUESTED, "bump it")
forge.submit_review(1, "sam@example.com", APPROVED, "fine by me")  # same (old) head
run(eng)
st = forge.status(1)
check("B1 revision pushed after changes requested", node(store, "impl").status == NodeStatus.AWAITING_APPROVAL
      and forge.get(1)["state"] == "OPEN" and pr_of(store, "impl").rounds == 1)
check("B1 stale approval didn't merge", not (ws / "src" / "a.py").exists())
forge.submit_review(1, "rita@example.com", APPROVED, "")
run(eng)
check("B2 approval of current head merges", forge.get(1)["state"] == "MERGED" and (ws / "src" / "a.py").read_text() == "x = 2\n")


# C. Review rounds run out -> FAILED; a person fixes it on the branch and approves -> merged.
ws, store, forge, ex, eng = setup(max_rounds=1)
run(eng)
forge.submit_review(1, "rita@example.com", CHANGES_REQUESTED, "round one")
run(eng)
forge.submit_review(1, "rita@example.com", CHANGES_REQUESTED, "round two")
run(eng)
check("C1 rounds exhausted -> FAILED", node(store, "impl").status == NodeStatus.FAILED
      and len(events(store, "PR_REVIEW_ROUNDS_EXHAUSTED")) == 1, node(store, "impl"))
forge.submit_review(1, "rita@example.com", APPROVED, "I'll take it as is")
run(eng)
check("C2 approval after exhaustion still merges", node(store, "impl").status == NodeStatus.COMPLETED)


# D. Closing the PR fails the stage; rerun opens a fresh PR.
ws, store, forge, ex, eng = setup()
run(eng)
forge.close(1, "not this approach", actor="rita@example.com")
check("D1 closed PR -> FAILED", run(eng) == "BLOCKED_OR_FAILED" and node(store, "impl").status == NodeStatus.FAILED
      and "rita@example.com" in node(store, "impl").last_error, node(store, "impl").last_error)
eng.invalidate("r", "impl")
run(eng)
check("D2 rerun opens PR #2", pr_of(store, "impl").number == 2 and pr_of(store, "impl").state == "OPEN")


# E. Main changes under the PR in a conflicting way -> superseded, re-run on current main.
ws, store, forge, ex, eng = setup()
run(eng)
(ws / "src").mkdir()
(ws / "src" / "a.py").write_text("x = 100  # hotfix\n")
git(ws, "add", "src/a.py")
git(ws, "commit", "-q", "-m", "Hotfix a (#5)", author=("Dana Dev", "dana@example.com"))
forge.submit_review(1, "rita@example.com", APPROVED, "")
run(eng)
check("E1 conflict recorded and PR closed as superseded",
      len(events(store, "PR_MERGE_CONFLICT")) == 1 and forge.get(1)["state"] == "CLOSED")
check("E1 hotfix kept on main", "hotfix" in (ws / "src" / "a.py").read_text())
check("E1 developer hotfix credited", [e["author_email"] for e in events(store, "EXTERNAL_CHANGE")] == ["dana@example.com"])
check("E1 stage re-ran into a new PR from current main",
      pr_of(store, "impl").number == 2 and node(store, "impl").status == NodeStatus.AWAITING_APPROVAL)
forge.submit_review(2, "rita@example.com", APPROVED, "")
run(eng)
check("E2 new PR merges cleanly", forge.get(2)["state"] == "MERGED")


# H. A revision that fails its gate retries with the review still in the feedback.
ws, store, forge, ex, eng = setup()
run(eng)
forge.submit_review(1, "rita@example.com", CHANGES_REQUESTED, "BREAK it please")
run(eng)
fb = ex.feedback["impl"]
check("H1 retry feedback keeps the review and adds the gate error",
      len(fb) == 3 and "BREAK it please" in fb[2] and "failed validation" in fb[2], fb)
check("H1 PR updated with the passing retry", node(store, "impl").status == NodeStatus.AWAITING_APPROVAL
      and len(events(store, "PR_UPDATED")) == 1)


# K. The agent's summary reaches reviewers whole; one too long for GitHub says that it was cut.
class LongExec(Exec):
    size = 9_000

    async def __call__(self, spec, ctx, feedback, staging):
        reply, _ = await super().__call__(spec, ctx, feedback, staging)
        return reply, "s" * self.size + " END-OF-SUMMARY"


for size, whole in ((9_000, True), (200_000, False)):
    ws, store, forge, ex, eng = setup()
    eng.executor = LongExec()
    eng.executor.size = size
    run(eng)
    forge.submit_review(1, "rita@example.com", CHANGES_REQUESTED, "bump it")
    run(eng)
    posts = {"PR body": forge.get(1)["body"],
             "revision comment": [a["body"] for a in forge.activity(1) if "Revision from attempt" in (a["body"] or "")][-1]}
    for name, text in posts.items():
        if whole:
            check(f"K1 {name} has the whole summary", "END-OF-SUMMARY" in text, len(text))
        else:
            check(f"K2 {name} fits GitHub's limit and says it was cut",
                  len(text) <= 65_536 and "Cut to fit" in text, (len(text), text[-200:]))
    check(f"K the PR body keeps its instructions ({size})", "**Close** the PR" in posts["PR body"])


# J. A merge commit made by a person (as GitHub would) isn't reported as an external change.
ws, store, forge, ex, eng = setup()
run(eng)
branch = pr_of(store, "impl").branch
git(ws, "merge", "--no-ff", "-q", "-m", "Merge pull request #1 from x", branch, author=("Gina Hub", "gina@example.com"))
forge._set_state(1, "MERGED", "gina@example.com", merge_sha=git(ws, "rev-parse", "HEAD"))
run(eng)
check("J1 externally merged PR completes the stage", node(store, "impl").status == NodeStatus.COMPLETED)
check("J1 merger recorded as approver", events(store, "HITL_APPROVED", "impl")[0]["approver"] == "gina@example.com")
check("J1 merge commit not an external change", events(store, "EXTERNAL_CHANGE", "impl") == [])

print("\nALL PASS" if not failures else f"\n{len(failures)} FAILED: {failures}")
