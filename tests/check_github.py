"""Checks GitHubForge's git plumbing against a real (local, bare) remote.

`gh` is replaced by FakeGh, which answers the handful of gh commands the forge uses
with GitHub-shaped JSON. The git side (push, fetch, fixups, merge on the remote,
pulling the base) is real.
"""
import asyncio
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from orchestrator.engine import OrchestrationEngine
from orchestrator.forge import GitHubForge
from orchestrator.gitrepo import RunRepo
from orchestrator.loader import load_people, load_workflow_from_yaml
from orchestrator.state import NodeStatus, StateStore

YAML = """
stages:
  - id: spec
    artifact: SPEC.md
  - id: impl
    dependencies: [spec]
    artifact_dir: src
    include: ["**/*.py"]
    review: pr
"""
failures = []


def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(label)


def git(cwd, *args, author=("Rita Reviewer", "rita@example.com")):
    return subprocess.run(
        ["git", "-C", str(cwd), "-c", "commit.gpgsign=false",
         "-c", f"user.name={author[0]}", "-c", f"user.email={author[1]}", *args],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


class FakeGh(GitHubForge):
    def __init__(self, repo, origin: Path):
        super().__init__(repo)
        self.origin = origin
        self.prs = {}
        self.reviews = {}
        self.comments = {}
        self.statuses = []
        self.calls = []
        self.requested = []
        self.no_access = set()
        self.refuse_merges = 0      # next N `pr merge` calls fail
        self.mergeable = "MERGEABLE"

    def ls_remote(self, branch):
        out = git(self.origin, "rev-parse", "--verify", "-q", branch) if branch else ""
        return out or None

    def _gh(self, *args, input_text=None):
        self.calls.append(args)
        a = list(args)
        if a[:2] == ["pr", "create"]:
            n = len(self.prs) + 1
            self.prs[n] = {"base": a[a.index("--base") + 1], "head": a[a.index("--head") + 1],
                           "state": "OPEN", "merge": None, "mergedBy": None}
            return f"https://github.com/acme/ws/pull/{n}\n"
        if a[:2] == ["pr", "comment"]:
            self.comments.setdefault(int(a[2]), []).append(input_text)
            return ""
        if a[0] == "api" and "/requested_reviewers" in " ".join(a):
            assert a[1:3] == ["-X", "POST"] and a[4] == "-f" and len(a) == 6, a
            login = a[5].removeprefix("reviewers[]=")
            if login in self.no_access:
                raise RuntimeError("gh api -X POST failed: Reviews may only be requested from collaborators.")
            self.requested.append((a[3], login))
            return "{}"
        if a[0] == "api" and "statuses" in " ".join(a):
            self.statuses.append(a)
            return "{}"
        if a[:2] == ["pr", "view"] and a[-1] == "mergeable":
            return json.dumps({"mergeable": self.mergeable})
        if a[:2] == ["pr", "view"]:
            pr = self.prs[int(a[2])]
            return json.dumps({
                "state": pr["state"], "headRefOid": self.ls_remote(pr["head"]),
                "mergeCommit": {"oid": pr["merge"]} if pr["merge"] else None,
                "mergedBy": {"login": pr["mergedBy"]} if pr["mergedBy"] else None,
            })
        m = re.match(r"repos/\{owner\}/\{repo\}/pulls/(\d+)/(reviews|comments)", a[1]) if a[0] == "api" else None
        if m:
            n, kind = int(m.group(1)), m.group(2)
            if kind == "reviews":
                return json.dumps(self.reviews.get(n, []))
            return json.dumps([c for r in self.reviews.get(n, []) for c in r.get("_inline", [])])
        if a[:2] == ["pr", "merge"] and self.refuse_merges:
            self.refuse_merges -= 1
            raise RuntimeError("gh pr merge 2 failed: GraphQL: Base branch was modified. Review and try the merge again.")
        if a[:2] == ["pr", "merge"]:
            n = int(a[2])
            pr = self.prs[n]
            clone = Path(tempfile.mkdtemp()) / "c"
            git(clone.parent, "clone", "-q", str(self.origin), str(clone))
            git(clone, "checkout", "-q", pr["base"])
            git(clone, "merge", "--no-ff", "-q", "-m", f"Merge pull request #{n} from acme/{pr['head']}",
                f"origin/{pr['head']}", author=("GitHub", "noreply@github.com"))
            git(clone, "push", "-q", "origin", pr["base"])
            pr.update(state="MERGED", merge=git(clone, "rev-parse", "HEAD"), mergedBy="rita")
            return ""
        raise AssertionError(f"unexpected gh call {a}")

    def review(self, n, login, state, body, inline=()):
        rid = sum(len(v) for v in self.reviews.values()) + 1
        head = self.ls_remote(self.prs[n]["head"])
        self.reviews.setdefault(n, []).append({
            "id": rid, "user": {"login": login}, "state": state, "body": body, "commit_id": head,
            "submitted_at": f"2026-12-20T10:00:{rid:02d}Z",
            "_inline": [{"pull_request_review_id": rid, "path": p, "line": l, "body": b} for p, l, b in inline],
        })


class Exec:
    def __init__(self):
        self.feedback = []
        self.seen_files = []

    async def __call__(self, spec, ctx, feedback, staging):
        if spec.node_id == "spec":
            return "the spec", "r"
        self.feedback.append(feedback)
        self.seen_files.append(sorted(p.name for p in staging.glob("*.py")))
        n = len(self.feedback)
        (staging / "a.py").write_text(f"x = {n}\n")
        return "s", f"impl revision {n}"


tmp = Path(tempfile.mkdtemp())
origin = tmp / "origin.git"
subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
ws = tmp / "ws"
ws.mkdir()
git(ws, "init", "-q", "-b", "main")
git(ws, "remote", "add", "origin", str(origin))
(tmp / "wf.yaml").write_text(YAML)
stages, _, guard = load_workflow_from_yaml(str(tmp / "wf.yaml"), ws)
store = StateStore(str(tmp / "s.db"))
gh = FakeGh(RunRepo(ws), origin)
ex = Exec()
eng = OrchestrationEngine(store, stages, ex, guard, workspace_dir=ws, forge=gh)
run = lambda: asyncio.run(eng.run("r"))

# 1. Direct commits are pushed to origin; the PR branch is pushed and the PR opened.
check("1 waits for review", run() == "AWAITING_APPROVAL")
check("1 spec commit pushed to origin/main", "SPEC.md" in git(origin, "ls-tree", "--name-only", "main"))
check("1 PR branch on origin", gh.ls_remote("orchestrator/r/impl") is not None)
check("1 exit-gate status posted on the head", gh.statuses and gh.ls_remote("orchestrator/r/impl") in " ".join(gh.statuses[0]))

# 2. A reviewer pushes a fixup to the PR branch, then requests changes with an inline comment.
clone = tmp / "rita"
git(tmp, "clone", "-q", str(origin), str(clone))
git(clone, "checkout", "-q", "orchestrator/r/impl")
(clone / "src" / "fix.py").write_text("fixed = True\n")
git(clone, "add", "src/fix.py")
git(clone, "commit", "-q", "-m", "Reviewer fixup")
fixup = git(clone, "rev-parse", "HEAD")
git(clone, "push", "-q", "origin", "orchestrator/r/impl")
gh.review(1, "rita", "CHANGES_REQUESTED", "Please tidy up", inline=[("src/a.py", 1, "rename x")])
run()
check("2 revision started from the branch incl. the fixup", "fix.py" in ex.seen_files[-1], ex.seen_files)
check("2 inline comment reached the agent", "src/a.py:1: rename x" in (ex.feedback[-1] or ""), ex.feedback[-1])
log = git(origin, "log", "--format=%an %s", "orchestrator/r/impl")
check("2 revision pushed on top of the fixup (no force)", fixup in git(origin, "rev-list", "orchestrator/r/impl")
      and log.splitlines()[0].startswith("SDLC Orchestrator"), log)

# 3. Approve the current head -> merged on "GitHub", pulled into the workspace.
gh.review(1, "rita", "APPROVED", "")
check("3 completes after merge", run() == "COMPLETED", store.get_node("r", "impl"))
check("3 workspace has the merge", (ws / "src" / "fix.py").exists() and (ws / "src" / "a.py").read_text() == "x = 2\n")
ext = store.conn.execute("SELECT metadata FROM audit_events WHERE event_type='EXTERNAL_CHANGE'").fetchall()
shas = [json.loads(r[0])["sha"] for r in ext]
check("3 only the reviewer's fixup is external (not GitHub's merge commit)", shas == [fixup], shas)
appr = [json.loads(r[0]) for r in store.conn.execute("SELECT metadata FROM audit_events WHERE event_type='HITL_APPROVED'")]
check("3 approver is the GitHub reviewer", appr and appr[-1]["approver"] == "rita", appr)

# 4. A developer pushes to origin/main directly: pulled and credited on the next run.
git(clone, "checkout", "-q", "main")
git(clone, "pull", "-q", "origin", "main")
(clone / "SPEC.md").write_text("the spec, amended\n")
git(clone, "commit", "-qam", "Amend spec (#9)", author=("Dana Dev", "dana@example.com"))
git(clone, "push", "-q", "origin", "main")
run()
ext = [json.loads(r[0]) for r in store.conn.execute("SELECT metadata FROM audit_events WHERE event_type='EXTERNAL_CHANGE'")]
check("4 pushed commit pulled and credited", ext[-1]["author_email"] == "dana@example.com" and ext[-1]["pr"] == 9, ext[-1])
check("4 dependent PR stage re-opened a PR", store.get_stage_pr("r", "impl").number == 2
      and store.get_node("r", "impl").status == NodeStatus.AWAITING_APPROVAL)

# 5. Both sides move: the orchestrator commits locally while a developer pushes.
(ws / "LOCAL.md").write_text("orchestrator side\n")
local_sha = RunRepo(ws).commit(["LOCAL.md"], "local stage output", "r", "spec")
git(clone, "pull", "-q", "origin", "main")
(clone / "REMOTE.md").write_text("developer side\n")
git(clone, "add", "REMOTE.md")
git(clone, "commit", "-qm", "Remote change", author=("Dana Dev", "dana@example.com"))
git(clone, "push", "-q", "origin", "main")
gh.publish_base("main")  # rejected first, then syncs (merge) and pushes
names = git(origin, "ls-tree", "--name-only", "main").split()
check("5 diverged branches joined and pushed", "LOCAL.md" in names and "REMOTE.md" in names, names)
check("5 local SHA kept (merge, not rebase)", local_sha in git(origin, "rev-list", "main"))

# 6. GitHub refuses the merge of an approved PR for a non-conflict reason: keep the PR, retry.
import orchestrator.forge as forge_mod
from orchestrator.forge import MergeConflict
forge_mod.time.sleep = lambda _s: None
gh.review(2, "rita", "APPROVED", "")
gh.refuse_merges = 100  # e.g. a required check still pending
before = sum(1 for c in gh.calls if c[:2] == ("pr", "merge"))
check("6 refused merge leaves the stage awaiting", run() == "AWAITING_APPROVAL" and gh.prs[2]["state"] == "OPEN", gh.prs[2])
tries = sum(1 for c in gh.calls if c[:2] == ("pr", "merge")) - before
check("6 a run tries the merge a bounded number of times", 2 <= tries <= 6, tries)
blocked = store.conn.execute("SELECT COUNT(*) FROM audit_events WHERE event_type='PR_MERGE_BLOCKED'").fetchone()[0]
check("6 PR not superseded, block recorded", store.get_stage_pr("r", "impl").state == "OPEN" and blocked == 1, blocked)
gh.refuse_merges = 1  # transient: the forge's own retry gets it through
check("6 merged on the next round", run() == "COMPLETED" and gh.prs[2]["state"] == "MERGED", store.get_node("r", "impl"))

# 7. Only a refusal while GitHub reports CONFLICTING counts as a conflict.
gh.prs[3] = {"base": "main", "head": "x", "state": "OPEN", "merge": None, "mergedBy": None}
gh.refuse_merges, gh.mergeable = 1, "CONFLICTING"
try:
    gh.merge(3, "m", "impl")
    check("7 conflict raises MergeConflict", False)
except MergeConflict:
    check("7 conflict raises MergeConflict", True)

# 8. Reviews are requested on GitHub; one that GitHub refuses is recorded and doesn't stop the run.
tmp = Path(tempfile.mkdtemp())
origin = tmp / "origin.git"
subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
ws = tmp / "ws"
ws.mkdir()
git(ws, "init", "-q", "-b", "main")
git(ws, "remote", "add", "origin", str(origin))
(tmp / "wf.yaml").write_text("""
workflow:
  people:
    gone: {roles: [engineer], github: gone-gh}
    rita: {roles: [engineer], github: Rita}
""" + YAML + "    approval: {roles: [engineer]}\n")
stages, _, guard = load_workflow_from_yaml(str(tmp / "wf.yaml"), ws)
store = StateStore(str(tmp / "s.db"))
gh = FakeGh(RunRepo(ws), origin)
gh.no_access = {"gone-gh"}
eng = OrchestrationEngine(store, stages, Exec(), guard, workspace_dir=ws, forge=gh, people=load_people(str(tmp / "wf.yaml")))
check("8 the run waits for review although one request was refused", run() == "AWAITING_APPROVAL", store.get_node("r", "impl"))
check("8 the other reviewer was still asked", gh.requested == [("repos/{owner}/{repo}/pulls/1/requested_reviewers", "rita")], gh.requested)
check("8 the request is recorded", [e["reviewers"] for e in store.events_of("r", "REVIEW_REQUESTED", "impl")] == [["rita"]])
bad = store.events_of("r", "REVIEW_REQUEST_FAILED", "impl")
check("8 the refusal is recorded with its reason", len(bad) == 1 and bad[0]["reviewer"] == "gone-gh"
      and "collaborators" in bad[0]["error"], bad)
gh.review(1, "rita", "APPROVED", "")
check("8 her approval merges it", run() == "COMPLETED", store.get_node("r", "impl"))

print("\nALL PASS" if not failures else f"\n{len(failures)} FAILED: {failures}")
