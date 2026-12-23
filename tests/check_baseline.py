"""Checks `workflow.baseline`: runs that change an existing codebase (brownfield)."""
import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from cli import describe_upstream
from orchestrator.engine import OrchestrationEngine
from orchestrator.forge import APPROVED, LocalForge
from orchestrator.gitrepo import RunRepo
from orchestrator.loader import load_baseline, load_people, load_workflow_from_yaml
from orchestrator.state import NodeStatus, StateStore

failures = []


def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(label)


def git(ws, *args):
    return subprocess.run(
        ["git", "-C", str(ws), "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false",
         "-c", "user.name=Dana Dev", "-c", "user.email=dana@example.com", *args],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def files_in(root: Path):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


# ---------------------------------------------------------------------------
# L. Loading
def baseline_error(text):
    path = Path(tempfile.mkdtemp()) / "wf.yaml"
    path.write_text(text)
    try:
        load_baseline(str(path))
        return None
    except ValueError as err:
        return str(err)


for label, body, want in [
    ("L1 no baseline is fine", "workflow: {name: x}\n", None),
    ("L2 paths are required", "workflow: {baseline: {ref: v1}}\n", "paths"),
    ("L3 unknown settings are refused", "workflow: {baseline: {paths: [a], tag: v1}}\n", "unknown settings"),
    ("L4 a path outside the repository is refused", "workflow: {baseline: {paths: [../x]}}\n", "inside"),
    ("L5 an absolute path is refused", "workflow: {baseline: {paths: [/etc]}}\n", "inside"),
    ("L6 a ref that looks like an option is refused", "workflow: {baseline: {paths: [a], ref: '--all'}}\n", "tag or commit"),
]:
    err = baseline_error(body)
    check(label, err is None if want is None else bool(err and want in err), err)

# ---------------------------------------------------------------------------
WF = """
workflow:
  baseline:
    paths: [svc, api.yaml]
    %(ref)s
  people:
    dana: {roles: [architect], emails: [dana@example.com]}
    rae: {roles: [architect], emails: [rae@example.com]}
stages:
  - id: impact
    artifact: changes/impact.md
    baseline: true
    requires_hitl: true
    approval: {roles: [architect], separate_from: [author, requester]}
    max_retries: 0
  - id: fix
    dependencies: [impact]
    artifact_dir: svc
    baseline: true
    max_retries: 0
    exit_gate:
      shell_check: "test -f {inputs_dir}/baseline/svc/A.java && ! cmp -s A.java {inputs_dir}/baseline/svc/A.java"
  - id: feature
    dependencies: [fix]
    artifact_dir: svc
    extends: fix
    max_retries: 0
"""


class Exec:
    def __init__(self):
        self.calls, self.ctx, self.seen, self.prompt = [], {}, {}, {}

    async def __call__(self, spec, ctx, feedback, staging):
        nid = spec.node_id
        self.calls.append(nid)
        self.ctx[nid] = {
            k: {rel: (v.root / rel).read_text() for rel in v.files} for k, v in ctx.items()
        }
        self.prompt[nid] = describe_upstream(ctx)
        self.seen[nid] = files_in(staging)
        if nid == "impact":
            return "impact: svc/A.java:1", "r"
        if nid == "fix":
            (staging / "A.java").write_text("class A { /* fixed */ }\n")
            return "fixed", "r"
        (staging / "B.java").write_text("class B {}\n")
        return "feature", "r"


def existing_repo(ws):
    """A repository with history: a developer's commits and an earlier run's."""
    (ws / "svc").mkdir(parents=True)
    (ws / "svc" / "A.java").write_text("class A {}\n")
    (ws / "api.yaml").write_text("openapi: 3.1.0\n")
    (ws / "secret.txt").write_text("not in the baseline paths\n")
    (ws / "request.md").write_text("the first run's request\n")
    git(ws, "init", "-q", "-b", "main")
    git(ws, "add", "-A")
    git(ws, "commit", "-qm", "Existing service")
    git(ws, "tag", "-a", "v1", "-m", "v1")
    return git(ws, "rev-parse", "HEAD")


def engine(ws, tmp, ref="", store=None, ex=None):
    (tmp / "wf.yaml").write_text(WF % {"ref": ref})
    stages, _, guard = load_workflow_from_yaml(str(tmp / "wf.yaml"), ws)
    store = store or StateStore(str(tmp / "s.db"))
    ex = ex or Exec()
    eng = OrchestrationEngine(
        store, stages, ex, guard, workspace_dir=ws, forge=LocalForge(store.conn, RunRepo(ws), "r"),
        people=load_people(str(tmp / "wf.yaml")), baseline=load_baseline(str(tmp / "wf.yaml")),
    )
    return store, ex, eng


def run(eng, by=None):
    return asyncio.run(eng.run("r", requested_by=by))


def kinds(store, kind):
    return store.events_of("r", kind)


tmp = Path(tempfile.mkdtemp())
ws = tmp / "ws"
v1 = existing_repo(ws)
(ws / "request.md").write_text("change it\n")  # as the CLI does before the run starts
store, ex, eng = engine(ws, tmp)
state = run(eng, by="dana@example.com")
rec = kinds(store, "BASELINE_RECORDED")
check("B1 the starting commit is recorded once", [r["commit"] for r in rec] == [v1], rec)
check("B2 the first stage gets the request and the baseline", set(ex.ctx["impact"]) == {"request", "baseline"}, ex.ctx["impact"].keys())
check("B2 only the listed paths are in it", sorted(ex.ctx["impact"]["baseline"]) == ["api.yaml", "svc/A.java"], ex.ctx["impact"]["baseline"])
check("B3 the prompt says what the baseline is", "baseline: " in ex.prompt["impact"] and "existing code" in ex.prompt["impact"], ex.prompt["impact"])
check("B4 earlier commits aren't reported as outside changes", not kinds(store, "EXTERNAL_CHANGE"), kinds(store, "EXTERNAL_CHANGE"))
check("B4 the run waits for approval", state == "AWAITING_APPROVAL", state)

refusal = eng.approval_refusal("r", eng.stages["impact"], "dana@example.com", None)
check("S1 whoever wrote this run's request can't approve", refusal and "request" in refusal, refusal)
refusal = eng.approval_refusal("r", eng.stages["impact"], "rae@example.com", None)
check("S2 someone else can, although an earlier request's author isn't on record", refusal is None, refusal)
fix_like = eng.stages["fix"]
conflicts, _ = eng._conflicts("r", eng.stages["impact"].__class__(
    node_id="fix", artifact_dir="svc", approval=type(eng.stages["impact"].approval)(roles=[], separate_from=["author"])), "HEAD")
check("S3 the existing code's author isn't an author of this run's output", not conflicts, conflicts)

eng.approve_node("r", "impact", "rae@example.com")
state = run(eng)
check("R1 the run completes", state == "COMPLETED", (state, store.get_node("r", "fix").last_error))
check("R2 the first code stage starts from the existing files", ex.seen["fix"] == ["A.java"], ex.seen["fix"])
check("R2 the next one from its result", ex.seen["feature"] == ["A.java"], ex.seen["feature"])
check("R3 baseline files are the original ones", ex.ctx["fix"]["baseline"]["svc/A.java"] == "class A {}\n", ex.ctx["fix"]["baseline"])
check("R4 a stage that doesn't ask doesn't get it", set(ex.ctx["feature"]) == {"fix"}, ex.ctx["feature"].keys())
row = store.conn.execute("SELECT upstream_hashes FROM decision_lineage WHERE node_id='fix'").fetchone()
check("R5 lineage records the baseline as an input", "baseline" in json.loads(row[0]), row[0])

calls = len(ex.calls)
state = run(eng)
check("N1 a second run is a no-op", state == "COMPLETED" and len(ex.calls) == calls, ex.calls[calls:])
git(ws, "tag", "-f", "-a", "v1", "-m", "moved")
store, ex, eng = engine(ws, tmp, "ref: v1", store=store, ex=ex)
state = run(eng)
check("N2 the recorded baseline holds even if the workflow or tag changes", state == "COMPLETED" and len(ex.calls) == calls
      and eng._baseline("r")["commit"] == v1, (state, ex.calls[calls:]))

(ws / "svc" / "A.java").write_text("class A { /* by hand */ }\n")
git(ws, "commit", "-qam", "Fix by hand")
run(eng)
check("E1 a developer's commit during the run is still an outside change", len(kinds(store, "EXTERNAL_CHANGE")) == 1, kinds(store, "EXTERNAL_CHANGE"))

(ws / "request.md").write_text("change something else\n")
run(eng, by="dana@example.com")
check("E2 a changed request still re-runs the first stage", ex.calls.count("impact") == 2, ex.calls)
own = store.verify_audit("r", eng.repo.audit_anchors("r"))
check("E3 the audit chain verifies", not own["problems"], own["problems"])

# The run that built the released code left its own audit anchors in the history: they're not this run's.
tmp = Path(tempfile.mkdtemp())
ws = tmp / "ws"
existing_repo(ws)
(ws / "svc" / "A.java").write_text("class A { int released; }\n")
git(ws, "commit", "-qam", f"build: accept attempt 1\n\nOrchestrator-Run: earlier\nOrchestrator-Stage: build\nOrchestrator-Audit: 91:{'ab' * 32}")
git(ws, "tag", "-f", "-a", "v1", "-m", "release")
(ws / "request.md").write_text("change it\n")
store, ex, eng = engine(ws, tmp)
run(eng, by="dana@example.com")
res = store.verify_audit("r", eng.repo.audit_anchors("r"))
check("E4 an earlier run's anchors aren't held against this run", res["problems"] == [] and res["anchors_checked"] >= 2, res)
check("E4 the earlier run is still checked against its own", [a[1] for a in eng.repo.audit_anchors("earlier")] == [91],
      eng.repo.audit_anchors("earlier"))
last = max(seq for _, seq, _ in eng.repo.audit_anchors("r"))
store.conn.execute("DELETE FROM audit_events WHERE run_id = 'r' AND seq >= ?", (last,))
store.conn.commit()
res = store.verify_audit("r", eng.repo.audit_anchors("r"))
check("E5 removing this run's events is still caught", any("no longer in the log" in p for p in res["problems"]), res)

# ---------------------------------------------------------------------------
# Stages delivered as PRs: a merge credits only the commits made on that PR.
tmp = Path(tempfile.mkdtemp())
ws = tmp / "ws"
existing_repo(ws)
(ws / "request.md").write_text("change it\n")
store, ex, eng = engine(ws, tmp)
for nid in ("fix", "feature"):
    eng.stages[nid].review = "pr"
run(eng, by="dana@example.com")
eng.approve_node("r", "impact", "rae@example.com")
run(eng)
fix_pr = store.get_stage_pr("r", "fix")
wt = tmp / "wt"
git(ws, "worktree", "add", "-q", str(wt), fix_pr.branch)
(wt / "svc" / "C.java").write_text("class C {}\n")
git(wt, "add", "-A")
git(wt, "commit", "-qm", "Review fixup")
fixup = git(wt, "rev-parse", "HEAD")
git(ws, "worktree", "remove", str(wt))
eng.forge.submit_review(fix_pr.number, "rae@example.com", APPROVED, "")
run(eng)
feature_pr = store.get_stage_pr("r", "feature")
eng.forge.submit_review(feature_pr.number, "rae@example.com", APPROVED, "")
state = run(eng)
found = [(r["node_id"], json.loads(r["metadata"])["sha"]) for r in store.audit_rows("r") if r["event_type"] == "EXTERNAL_CHANGE"]
check("P1 both PRs merge", state == "COMPLETED", state)
check("P2 the first merge doesn't report the existing code's history", all(sha == fixup for _, sha in found), found)
check("P3 a reviewer's commit is credited once, to the PR it was made on", found == [("fix", fixup)], found)

# ---------------------------------------------------------------------------
# A tag behind HEAD, and starting points that can't be used
tmp = Path(tempfile.mkdtemp())
ws = tmp / "ws"
v1 = existing_repo(ws)
(ws / "svc" / "A.java").write_text("class A { /* after v1 */ }\n")
git(ws, "commit", "-qam", "After v1")
store, ex, eng = engine(ws, tmp, "ref: v1")
run(eng, by="dana@example.com")
check("T1 ref picks the tagged version", eng._baseline("r")["commit"] == v1 and ex.ctx["impact"]["baseline"]["svc/A.java"] == "class A {}\n")
check("T2 commits after the tag are outside changes", len(kinds(store, "EXTERNAL_CHANGE")) == 1, kinds(store, "EXTERNAL_CHANGE"))


def start_error(prepare, ref=""):
    tmp = Path(tempfile.mkdtemp())
    ws = tmp / "ws"
    ws.mkdir()
    prepare(ws)
    store, ex, eng = engine(ws, tmp, ref)
    try:
        run(eng)
        return None, ex
    except ValueError as err:
        return str(err), ex


def no_api(ws):
    existing_repo(ws)
    git(ws, "rm", "-q", "api.yaml")
    git(ws, "commit", "-qm", "Remove the contract")


def side_branch(ws):
    existing_repo(ws)
    git(ws, "checkout", "-q", "-b", "side")
    git(ws, "commit", "-q", "--allow-empty", "-m", "side")
    git(ws, "tag", "side-tag")
    git(ws, "checkout", "-q", "main")


for label, prepare, ref, want in [
    ("X1 an empty workspace is refused", lambda ws: None, "", "clone the repository"),
    ("X2 a missing path is refused", no_api, "", "api.yaml"),
    ("X3 an unknown tag is refused", lambda ws: existing_repo(ws), "ref: v9", "isn't in"),
    ("X4 a tag from another branch is refused", side_branch, "ref: side-tag", "history"),
]:
    err, ex = start_error(prepare, ref)
    check(label + ", before any agent runs", err and want in err and not ex.calls, err)

try:
    (tmp / "wf2.yaml").write_text("stages:\n  - id: a\n    artifact: a.md\n    baseline: true\n")
    stages, _, guard = load_workflow_from_yaml(str(tmp / "wf2.yaml"), tmp / "w")
    OrchestrationEngine(store, stages, ex, guard, workspace_dir=tmp / "w")
    err = None
except ValueError as e:
    err = str(e)
check("X5 baseline: true without workflow.baseline is refused", err and "workflow.baseline" in err, err)

print("ALL PASS" if not failures else f"{len(failures)} FAILED: {failures}")
sys.exit(1 if failures else 0)
