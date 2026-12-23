"""Checks approval roles and separation of duties."""
import asyncio
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = str(Path(__file__).resolve().parent.parent)
sys.path.insert(0, REPO)
from orchestrator.engine import ApprovalRefused, OrchestrationEngine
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
    return store.events_of("r", kind, node)


def git(ws, *args, author=("Ana Architect", "ana@example.com")):
    return subprocess.run(
        ["git", "-C", str(ws), "-c", "commit.gpgsign=false",
         "-c", f"user.name={author[0]}", "-c", f"user.email={author[1]}", *args],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


PEOPLE = """
workflow:
  people:
    pat:  {roles: [product-owner], emails: [pat@example.com]}
    ana:  {roles: [architect], emails: [ana@example.com], github: ana-gh}
    abe:  {roles: [architect], emails: [abe@example.com]}
    ben:  {roles: [engineer, release-manager], emails: [ben@example.com]}
    bo:   {roles: [engineer], emails: [bo@example.com]}
    dana: {roles: [release-manager], emails: [dana@example.com]}
    eli:  {roles: [release-manager], emails: [eli@example.com]}
"""
STAGES = """
stages:
  - id: design
    artifact: design.md
    requires_hitl: true
    approval: {roles: [architect], separate_from: [author]}
  - id: impl
    dependencies: [design]
    artifact: impl.md
    review: pr
    approval: {roles: [engineer], separate_from: [author]}
  - id: release
    dependencies: [impl]
    artifact: release.md
    requires_hitl: true
    approval: {roles: [release-manager], min_approvers: 2, separate_from: [requester, impl]}
"""


# ---------------------------------------------------------------------------
# N. GitHub's no-reply addresses belong to the login in them
from orchestrator.governance import People
people = People.from_yaml({"workflow": {"people": {
    "ana": {"roles": ["architect"], "github": "Ana-GH"},
    "zed": {"roles": ["architect"], "github": "zed-gh"},
    "old": {"roles": ["architect"]},
    "bot": {"github": "helper[bot]"},
}}})
who = lambda identity: getattr(people.resolve(identity), "id", None)
check("N1 a no-reply address with an id is that login's", who("Ana A <123+ana-gh@users.noreply.github.com>") == "ana")
check("N2 so is the older form without an id", who("ana-gh@users.noreply.github.com") == "ana")
check("N3 and an app's", who("9+helper[bot]@users.noreply.github.com") == "bot")
check("N4 it's matched to logins only, not to people's ids", who("1+old@users.noreply.github.com") is None)
check("N5 an unknown login, or a look-alike domain, is nobody", who("1+eve@users.noreply.github.com") is None
      and who("1+ana-gh@users.noreply.github.com.evil.example") is None and who("1+ana-gh@noreply.example") is None)


class Exec:
    def __init__(self):
        self.n = 0

    async def __call__(self, spec, ctx, feedback, staging):
        self.n += 1
        return f"{spec.node_id} v{self.n}", "r"


def setup(stages_yaml=STAGES, people_yaml=PEOPLE, request=True):
    tmp = Path(tempfile.mkdtemp())
    (tmp / "wf.yaml").write_text(people_yaml + stages_yaml)
    ws = tmp / "ws"
    ws.mkdir()
    if request:
        (ws / "request.md").write_text("build it\n")
    stages, _, guard = load_workflow_from_yaml(str(tmp / "wf.yaml"), ws)
    store = StateStore(str(tmp / "s.db"))
    forge = LocalForge(store.conn, RunRepo(ws), "r")
    eng = OrchestrationEngine(store, stages, Exec(), guard, workspace_dir=ws, forge=forge,
                              blocked_issues=False, people=load_people(str(tmp / "wf.yaml")))
    return tmp, ws, store, forge, eng


def run(eng, **kw):
    return asyncio.run(eng.run("r", **kw))


def refused(eng, node, who):
    try:
        eng.approve_node("r", node, who)
    except ApprovalRefused as err:
        return str(err)
    return None


# ---------------------------------------------------------------------------
# L. Loading
def load_err(people, stages):
    tmp = Path(tempfile.mkdtemp())
    (tmp / "wf.yaml").write_text(people + stages)
    try:
        load_workflow_from_yaml(str(tmp / "wf.yaml"), tmp / "ws")
        load_people(str(tmp / "wf.yaml"))
    except ValueError as err:
        return str(err)
    return None

one = "stages:\n  - id: a\n    artifact: a.md\n    requires_hitl: true\n    approval: {}\n"
check("L1 a role nobody holds", "nobody in workflow.people has role ['cto']" in (load_err(PEOPLE, one.replace("{}", "{roles: [cto]}")) or ""))
check("L2 separate_from names an unknown stage", "not 'author', 'requester' or a stage id" in (load_err(PEOPLE, one.replace("{}", "{separate_from: [nope]}")) or ""))
check("L3 approval on a stage without a gate", "needs a gate" in (load_err(PEOPLE, one.replace("    requires_hitl: true\n", "")) or ""))
check("L4 min_approvers must be positive", "min_approvers must be a positive integer" in (load_err(PEOPLE, one.replace("{}", "{min_approvers: 0}")) or ""))
check("L5 approval needs people", "needs workflow.people" in (load_err("", one.replace("{}", "{min_approvers: 1}")) or ""))
check("L6 an email can't belong to two people", "belongs to both" in (load_err(
    "workflow:\n  people:\n    a: {emails: [x@e.com]}\n    b: {emails: [X@e.com]}\n", "stages: []\n") or ""))
check("L7 unknown approval setting", "unknown settings ['role']" in (load_err(PEOPLE, one.replace("{}", "{role: architect}")) or ""))
check("L8 the stage's own id isn't a party", "use 'author'" in (load_err(PEOPLE, one.replace("{}", "{separate_from: [a]}")) or ""))

# ---------------------------------------------------------------------------
# R. Roles, unknown approvers, author
tmp, ws, store, forge, eng = setup()
check("R0 design waits for approval", run(eng, requested_by="pat@example.com") == "AWAITING_APPROVAL")
err = refused(eng, "design", "stranger@example.com")
check("R1 an unlisted approver is refused", err and "not listed in workflow.people" in err, err)
err = refused(eng, "design", "ben@example.com")
check("R2 an approver without the role is refused", err and "needs role architect (has: engineer, release-manager)" in err, err)
check("R2 refusals are recorded; the stage still waits", len(events(store, "APPROVAL_REJECTED", "design")) == 2
      and store.get_node("r", "design").status == NodeStatus.AWAITING_APPROVAL)
(ws / "design.md").write_text("design v1, edited by ana\n")
git(ws, "commit", "-q", "-am", "Tweak design")
run(eng)  # records the external change; the stage waits again on the new version
err = refused(eng, "design", "ana@example.com")
check("R3 an architect who committed to the design is refused", err and "separation of duties: ana committed" in err, err)
check("R3 their GitHub login is the same person", "separation of duties: ana" in (refused(eng, "design", "ana-gh") or ""))
check("R4 another architect may approve", eng.approve_node("r", "design", "Abe <ABE@example.com>") is None
      and store.get_node("r", "design").status == NodeStatus.COMPLETED)
approved = events(store, "HITL_APPROVED", "design")
check("R4 HITL_APPROVED names the person", approved[-1]["approvers"] == ["abe"], approved)

# ---------------------------------------------------------------------------
# P. A PR stage: approvals the rules don't accept are ignored
check("P0 impl opens a PR", run(eng) == "AWAITING_APPROVAL" and store.get_stage_pr("r", "impl"))
pr = store.get_stage_pr("r", "impl")
forge.submit_review(pr.number, "dana@example.com", APPROVED, "lgtm")
check("P1 an approval without the role doesn't merge", run(eng) == "AWAITING_APPROVAL"
      and store.get_node("r", "impl").status == NodeStatus.AWAITING_APPROVAL)
run(eng)
rej = events(store, "APPROVAL_REJECTED", "impl")
check("P1 recorded once, not every round", len(rej) == 1 and "needs role engineer" in rej[0]["reason"], rej)
wt = Path(tempfile.mkdtemp()) / "wt"
git(ws, "worktree", "add", "-q", str(wt), pr.branch)
(wt / "impl.md").write_text("impl with ben's fixup\n")
git(wt, "commit", "-q", "-am", "Fixup", author=("Ben", "ben@example.com"))
git(ws, "worktree", "remove", str(wt))
forge.submit_review(pr.number, "ben@example.com", APPROVED, "fixed it myself")
check("P2 an engineer who pushed to the PR can't approve it", run(eng) == "AWAITING_APPROVAL"
      and "ben committed" in events(store, "APPROVAL_REJECTED", "impl")[-1]["reason"])
needs = eng.approval_needs("r", "impl")
check("P2 status says who's excluded", "0 of 1 approvals" in needs and "excluded: ben" in needs, needs)
forge.submit_review(pr.number, "bo@example.com", APPROVED, "lgtm")
check("P3 a qualified engineer's approval merges", run(eng) == "AWAITING_APPROVAL"
      and store.get_node("r", "impl").status == NodeStatus.COMPLETED)
check("P3 approval recorded for the person", [a["person"] for a in store.approvals("r", "impl")] == ["bo"])

# ---------------------------------------------------------------------------
# S. Two approvers, requester and upstream approvers excluded
check("S0 release waits", store.get_node("r", "release").status == NodeStatus.AWAITING_APPROVAL)
err = refused(eng, "release", "ben@example.com")
check("S1 ben committed to impl: refused for release", err and "ben committed" in err and "'impl'" in err, err)
tmp2 = setup()  # unused; keeps numbering obvious
waiting = eng.approve_node("r", "release", "dana@example.com")
check("S2 one of two approvals: still waiting", waiting and waiting.startswith("1 of 2 approvals (dana)")
      and store.get_node("r", "release").status == NodeStatus.AWAITING_APPROVAL, waiting)
check("S2 the same person again doesn't count twice", eng.approve_node("r", "release", "dana") .startswith("1 of 2"))
check("S2 HITL_APPROVAL_RECORDED", len(events(store, "HITL_APPROVAL_RECORDED", "release")) == 2)
check("S3 the second release manager completes it", eng.approve_node("r", "release", "eli@example.com") is None
      and store.get_node("r", "release").status == NodeStatus.COMPLETED)
check("S3 both named", events(store, "HITL_APPROVED", "release")[-1]["approvers"] == ["dana", "eli"])
lin = store.conn.execute("SELECT approved_by FROM decision_lineage WHERE node_id='release'").fetchall()
check("S3 lineage records both", [r[0] for r in lin][-1] == "dana, eli", [r[0] for r in lin])

# Requester
REL = PEOPLE.replace("eli:  {roles: [release-manager]", "eli:  {roles: [release-manager, product-owner]") + """
stages:
  - id: release
    artifact: release.md
    requires_hitl: true
    approval: {roles: [release-manager], separate_from: [requester]}
"""
tmp, ws, store, forge, eng = setup(stages_yaml="", people_yaml=REL)
run(eng, requested_by="eli@example.com")
err = refused(eng, "release", "eli")
check("Q1 whoever wrote the request can't approve the release", err and "eli wrote or changed the run's request" in err, err)
(ws / "request.md").write_text("build it, and more\n")
git(ws, "commit", "-q", "-am", "Change the request", author=("Dana", "dana@example.com"))
run(eng)
err = refused(eng, "release", "dana")
check("Q2 a developer who committed to request.md is a requester too", err and "dana changed the run's request" in err, err)
tmp, ws, store, forge, eng = setup(stages_yaml="", people_yaml=REL)
run(eng)  # nobody recorded as requester
err = refused(eng, "release", "dana")
check("Q3 an unrecorded requester refuses everyone (fails closed)", err and "isn't recorded" in err, err)
(ws / "request.md").write_text("restated\n")
run(eng, requested_by="pat@example.com")
err = refused(eng, "release", "dana")
check("Q3 saving the request again doesn't hide the unrecorded first version", err and "isn't recorded" in err, err)

# ---------------------------------------------------------------------------
# B. Merged on the forge without a qualified approval
tmp, ws, store, forge, eng = setup()
run(eng, requested_by="pat")
eng.approve_node("r", "design", "abe")
run(eng)
pr = store.get_stage_pr("r", "impl")
sha = forge.repo.merge(pr.branch, "merged by hand", "r", "impl")
forge._set_state(pr.number, "MERGED", "mallory", merge_sha=sha)
run(eng)
byp = events(store, "APPROVAL_BYPASSED", "impl")
rec = store.get_node("r", "impl")
check("B1 a merge without qualified approvals is recorded as a bypass", len(byp) == 1 and byp[0]["merged_by"] == "mallory", byp)
check("B1 the stage completes (the merge is done) with a warning", rec.status == NodeStatus.COMPLETED
      and rec.last_error.startswith("Approval bypassed: PR #"), rec.last_error)

# ---------------------------------------------------------------------------
# N. Stages without approval rules are unchanged
tmp, ws, store, forge, eng = setup(stages_yaml="stages:\n  - {id: a, artifact: a.md, requires_hitl: true}\n", people_yaml="")
run(eng)
check("N1 no rules: anyone may approve", eng.approve_node("r", "a", "whoever") is None
      and store.get_node("r", "a").status == NodeStatus.COMPLETED)

# ---------------------------------------------------------------------------
# V. Reviews are requested from the people whose approval would count
TEAM = """
workflow:
  people:
    ana:  {roles: [architect], github: ana-gh}
    ben:  {roles: [engineer], emails: [ben@example.com], github: ben-gh}
    bo:   {roles: [engineer], emails: [bo@example.com], github: bo-gh}
    cy:   {roles: [engineer], emails: [cy@example.com]}
    app:  {roles: [], github: "app[bot]"}
"""
ONE_PR = "stages:\n  - {id: impl, artifact: impl.md, review: pr, approval: %s}\n"


def asked(store):
    return [e["reviewers"] for e in events(store, "REVIEW_REQUESTED", "impl")]


tmp, ws, store, forge, eng = setup(ONE_PR % "{roles: [engineer], separate_from: [author]}", TEAM)
run(eng)
check("V1 a new PR asks everyone with the role and a login, and nobody else", asked(store) == [["ben-gh", "bo-gh"]], asked(store))
shown = [a["body"] for a in forge.activity(1) if a["kind"] == "review_request"]
check("V1 the PR shows who was asked", shown == ["Asked for a review: ben-gh", "Asked for a review: bo-gh"], shown)
run(eng)
check("V1 waiting for the review doesn't ask again", len(asked(store)) == 1, asked(store))
wt = tmp / "bo"
git(ws, "worktree", "add", "-q", str(wt), store.get_stage_pr("r", "impl").branch)
(wt / "impl.md").write_text("bo's fix\n")
git(wt, "commit", "-qam", "Fix by bo", author=("Bo", "bo@example.com"))
git(ws, "worktree", "remove", str(wt))
forge.submit_review(1, "ben-gh", CHANGES_REQUESTED, "tidy up")
run(eng)
check("V2 a revision asks again, but not someone who has committed to it", asked(store)[1:] == [["ben-gh"]], asked(store))

tmp, ws, store, forge, eng = setup(ONE_PR % "{separate_from: [author]}", TEAM)
run(eng)
check("V3 without roles, every listed person is asked, but never a bot", asked(store) == [["ana-gh", "ben-gh", "bo-gh"]], asked(store))

tmp, ws, store, forge, eng = setup("stages:\n  - {id: impl, artifact: impl.md, review: pr}\n", TEAM)
run(eng)
check("V4 a stage without approval rules asks nobody", asked(store) == [] and store.get_stage_pr("r", "impl"), asked(store))

# ---------------------------------------------------------------------------
# C. The CLI: identity from git config, refusals as errors
cwd = Path(tempfile.mkdtemp())
wf = cwd / "wf.yaml"
wf.write_text(PEOPLE + "stages:\n  - id: design\n    artifact: design.md\n    requires_hitl: true\n"
              "    approval: {roles: [architect], separate_from: [requester]}\n")
gitcfg = cwd / "gitconfig"
gitcfg.write_text("[user]\n\temail = ana@example.com\n\tname = Ana\n")
env = {**os.environ, "GIT_CONFIG_GLOBAL": str(gitcfg)}


def cli(*args):
    p = subprocess.run(["uv", "run", "--project", REPO, "python", f"{REPO}/cli.py", *args],
                       cwd=cwd, env=env, capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr

code, out = cli("run", "--workflow", str(wf), "--run-id", "c1", "--request", "do it")
check("C1 run records the git identity as requester", code == 0 and "approval: 0 of 1" in out and "excluded: ana" in out, out[-600:])
code, out = cli("approve", "--workflow", str(wf), "--run-id", "c1", "--node", "design")
check("C2 approve as the requester (from git config) is refused", code == 1
      and "ana@example.com can't approve 'design': separation of duties: ana wrote" in out, out[-400:])
code, out = cli("approve", "--workflow", str(wf), "--run-id", "c1", "--node", "design", "--approver", "abe")
check("C3 --approver another architect: approved", code == 0 and "as abe" in out and "COMPLETED" in out, out[-400:])

print("\nALL PASS" if not failures else f"\n{len(failures)} FAILED: {failures}")
