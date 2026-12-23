"""Rehearses the ambiguous workflow up to the code: real gates, a scripted agent, a local forge.

The person hands in an incomplete decision, then chooses an option that wasn't
recommended, and changes their mind after the analysis has been approved.
"""
import asyncio
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from orchestrator.engine import OrchestrationEngine
from orchestrator.forge import APPROVED, LocalForge
from orchestrator.gitrepo import RunRepo
from orchestrator.loader import load_baseline, load_people, load_workflow_from_yaml
from orchestrator.state import NodeStatus, StateStore

failures = []
NATE = ("natereed", "1+natereed@users.noreply.github.com")


def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(label)


def git(cwd, *args, author=NATE):
    return subprocess.run(
        ["git", "-C", str(cwd), "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", "-c", "core.hooksPath=/dev/null",
         "-c", f"user.name={author[0]}", "-c", f"user.email={author[1]}", *args],
        capture_output=True, text=True, check=True).stdout.strip()


API = """openapi: 3.1.0
info:
  title: t
  version: %s
paths:
  /api/v1/links:
    post: {responses: {'201': {description: ok}, '400': {description: bad}}}
  /api/v1/links/{code}:
    get: {responses: {'200': {description: ok}, '404': {description: none}}}
    delete: {responses: {'204': {description: ok}, '404': {description: none}}}
  /api/v1/links/{code}/stats:
    get: {responses: {'200': {description: ok}, '404': {description: none}}}
  /{code}:
    get: {responses: {'302': {description: ok}, '404': {description: none}}}
"""
THREATS = "# Threat model\n\n" + "Background. " * 900 + "\n\n- M-1: reject bad schemes.\n\n## Residual risks\n\n- **R-1: x.** y\n"
FILL = "Reasoning. " * 450
CITES = ", ".join(f"`service/A.java:{n}`" for n in range(1, 13))


class Agent:
    """Answers each stage from its inputs, as the real agents are asked to."""

    def __init__(self):
        self.calls = []
        self.inputs = {}

    async def __call__(self, spec, ctx, feedback, staging):
        nid = spec.node_id
        self.calls.append(nid)
        inputs = staging.parent / "inputs"
        if nid == "clarify":
            options = "\n".join(f"### O-{n}: reading {n}\n- Protects: someone\n" for n in (1, 2, 3))
            return (f"# Options\n\n## What the request doesn't say\n{FILL}\n\n## What exists today\n{CITES}\n\n## Options\n\n{options}\n"
                    "## Comparison\n\n| a | b |\n\n## Recommendation\n\nO-1.\n\n## Questions\n\n- Q-1: Old links? Default: keep.\n"), "r"
        if nid == "change_request":
            decision = (inputs / "decision/changes/v1.2/decision.md").read_text()
            self.inputs[len(self.calls)] = decision
            chosen = decision.split("## Chosen")[1].split("- ")[1].split(":")[0]
            rest = " ".join(o for o in ("O-1", "O-2", "O-3") if o != chosen)
            return (f"# Requirements\n\n- SR-1: does {chosen}. ({chosen})\n- SR-2: old links work. (Q-1)\n\n## Unchanged behaviour\n{FILL}\n\n"
                    f"## Assumptions\n\n- none\n\n## Success\n\nx\n\n## Out of scope\n\n- {rest}\n"), "r"
        if nid == "impact_analysis":
            return ("# Impact\n\n" + "".join(f"## {h}\n{FILL if h == 'Design' else 'x'}\n\n" for h in
                    ("Impacted components", "Data flows", "Compatibility", "Design"))
                    + f"{CITES} for SR-1\n\n## Risks\n\n- RK-1: x\n\n## Accepted gaps\n\nNone\n\n## Rollback\nx\n\n## Task breakdown\n\n- T-1: x\n"), "r"
        if nid == "contract_change":
            return API % "1.2.0", "r"
        if nid == "threat_model_update":
            return THREATS.replace("schemes.\n", "schemes.\n- M-2: does the new thing.\n") + "\n## Changes in this version\n\n- M-2 is new.\n", "r"
        raise AssertionError(nid)


# The real workflow, cut off before the stages that need Maven and Docker.
raw = yaml.safe_load((ROOT / "workflows/urlshortener-ambiguous.yaml").read_text())
ids = [s["id"] for s in raw["stages"]]
raw["stages"] = raw["stages"][:ids.index("implementation")]
raw["workflow"]["review"] = {"forge": "local"}
raw["workflow"]["baseline"]["paths"] = ["service", "openapi.yaml", "threat-model.md"]
tmp = Path(tempfile.mkdtemp())
(tmp / "gates").symlink_to(ROOT / "workflows/gates")
(tmp / "contracts").symlink_to(ROOT / "workflows/contracts")
wf = tmp / "wf.yaml"
wf.write_text(yaml.safe_dump(raw, sort_keys=False))

ws = tmp / "ws"
(ws / "service").mkdir(parents=True)
(ws / "service/A.java").write_text("line\n" * 40)
(ws / "openapi.yaml").write_text(API % "1.1.0")
(ws / "threat-model.md").write_text(THREATS)
git(ws, "init", "-q", "-b", "main")
git(ws, "add", ".")
git(ws, "commit", "-qm", "Release 1.1")
git(ws, "tag", "-am", "x", "brownfield-v1")
(ws / "request.md").write_text("Make links safer.\n")

stages, _, guard = load_workflow_from_yaml(str(wf), ws)
store = StateStore(str(tmp / "s.db"))
forge = LocalForge(store.conn, RunRepo(ws), "r")
agent = Agent()
eng = OrchestrationEngine(store, stages, agent, guard, workspace_dir=ws, forge=forge, people=load_people(str(wf)),
                          baseline=load_baseline(str(wf)))
run = lambda: asyncio.run(eng.run("r"))
status = lambda n: store.get_node("r", n).status
why = lambda: {n: (store.get_node("r", n).status.name, store.get_node("r", n).last_error) for n in eng.stages if store.get_node("r", n)}

check("A1 the run stops for a person after one agent stage", run() == "AWAITING_HUMAN" and agent.calls == ["clarify"], (agent.calls, why()))
task = store.get_task("r", "decision")
issue = forge.get_issue(task.number)
check("A2 the issue says what to decide, and how to write it", all(
    t in issue["body"] for t in ("## Not chosen", "changes/v1.2/decision.md", "don't have to follow the recommendation")), issue["body"])

wt = tmp / "nate"
git(ws, "worktree", "add", "-q", str(wt), task.branch)
doc = wt / "changes/v1.2/decision.md"
doc.parent.mkdir(parents=True, exist_ok=True)
good = "# Decision\n\n## Chosen\n\n- O-2: fits us\n\n## Not chosen\n\n- O-1: later\n- O-3: no\n\n## Answers\n\n- Q-1: Keep them.\n\n## Success\n\nIt works.\n"
doc.write_text(good.replace("- Q-1: Keep them.", "- Q-1: <answer>"))
git(wt, "add", ".")
git(wt, "commit", "-qm", "Decide")
check("B1 an incomplete decision isn't accepted", run() == "AWAITING_HUMAN" and "<answer>" in (store.get_node("r", "decision").last_error or "")
      and agent.calls == ["clarify"], why())
doc.write_text(good)
git(wt, "commit", "-qam", "Answer the question")
check("B2 a complete one, for an option that wasn't recommended, is", run() == "AWAITING_APPROVAL" and agent.calls == ["clarify"], why())
pr = store.get_stage_pr("r", "decision")
forge.submit_review(pr.number, "natereed", APPROVED, "")
check("B3 whoever decided may approve it, and the analysis follows", run() == "AWAITING_APPROVAL"
      and agent.calls == ["clarify", "change_request", "impact_analysis"] and status("decision") == NodeStatus.COMPLETED, (agent.calls, why()))
check("B4 the requirements follow the decision, not the recommendation", "(O-2)" in (ws / "changes/v1.2/change-request.md").read_text())
eng.approve_node("r", "impact_analysis", "natereed")
check("B5 the contract and the threat model then pass their gates", run() == "COMPLETED"
      and set(agent.calls[3:]) == {"contract_change", "threat_model_update"}, (agent.calls, why()))

agent.calls.clear()
(ws / "changes/v1.2/decision.md").write_text(good.replace("O-2: fits us", "O-3: fits better").replace("- O-3: no", "- O-2: no"))
git(ws, "commit", "-qam", "Choose the other option")
state = run()
check("C1 a changed decision re-runs what follows from it, and asks for approval again", state == "AWAITING_APPROVAL"
      and agent.calls == ["change_request", "impact_analysis"] and status("impact_analysis") == NodeStatus.AWAITING_APPROVAL, (state, agent.calls, why()))
check("C2 the requirements now follow the new choice", "(O-3)" in (ws / "changes/v1.2/change-request.md").read_text()
      and "(O-2)" not in (ws / "changes/v1.2/change-request.md").read_text())

print("ALL PASS" if not failures else f"{len(failures)} FAILED: {failures}")
sys.exit(1 if failures else 0)
