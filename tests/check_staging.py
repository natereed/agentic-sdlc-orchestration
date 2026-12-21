"""Checks folder-stage staging: failed attempts never touch src/, retries keep files, drift is detected."""
import asyncio
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from orchestrator.engine import OrchestrationEngine
from orchestrator.loader import load_workflow_from_yaml
from orchestrator.state import NodeStatus, StateStore

YAML = """
stages:
  - id: impl
    artifact_dir: src
    include: ["**/*.py"]
    max_retries: 1
    exit_gate:
      shell_check: "python -m compileall -q {artifact_dir}"
  - id: docs
    dependencies: [impl]
    artifact: README.md
"""


failures = []


def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(label)


class Exec:
    def __init__(self, plan):
        self.plan = plan  # list of callables(staging) per impl attempt
        self.seen_on_retry = None

    async def __call__(self, spec, ctx, feedback, staging):
        if spec.node_id == "docs":
            return "docs text", "r"
        if feedback:
            self.seen_on_retry = sorted(p.name for p in staging.glob("*.py"))
        self.plan.pop(0)(staging)
        return "summary", "r"


def run(engine, run_id):
    return asyncio.run(engine.run(run_id, {}))


tmp = Path(tempfile.mkdtemp())
(tmp / "wf.yaml").write_text(YAML)
run_dir = tmp / "ws"
stages, _, guard = load_workflow_from_yaml(str(tmp / "wf.yaml"), run_dir)

# 1. First attempt broken, retry fixes it in place -> promoted.
ex = Exec([
    lambda s: (s / "a.py").write_text("def broken(:\n"),
    lambda s: (s / "a.py").write_text("x = 1\n"),
])
store = StateStore(str(tmp / "s.db"))
eng = OrchestrationEngine(store, stages, ex, guard, workspace_dir=run_dir)
state = run(eng, "r1")
check("1 a broken first attempt is retried and the fix promoted", state == "COMPLETED", state)
check("1 the retry starts from the failed attempt's files", ex.seen_on_retry == ["a.py"], ex.seen_on_retry)
src = sorted(p.name for p in (run_dir / "src").iterdir())
check("1 only the stage's files are promoted", src == ["a.py"], src)
left = list((run_dir / ".staging").glob("*"))
check("1 staging is cleaned up", left == [], left)

# 2. A rerun whose every attempt fails must leave the promoted src/ unchanged.
before = (run_dir / "src" / "a.py").read_text()
rec = store.get_node("r1", "impl"); rec.status = NodeStatus.STALE; store.upsert_node(rec)
ex2 = Exec([lambda s: (s / "a.py").write_text("def bad(:\n")] * 2)
eng2 = OrchestrationEngine(store, stages, ex2, guard, workspace_dir=run_dir)
state = run(eng2, "r1")
check("2 every attempt failing ends the run", state == "BLOCKED_OR_FAILED", state)
check("2 the stage is rolled back", store.get_node("r1", "impl").status == NodeStatus.ROLLED_BACK)
check("2 promoted src/ is unchanged", (run_dir / "src" / "a.py").read_text() == before)
check("2 no stray files reach src/", not (run_dir / "src" / "b.py").exists())

# 3. Hand-editing a promoted file marks downstream stages STALE.
from orchestrator.workspace import bundle_dir
store3 = StateStore(str(tmp / "s3.db"))
eng3 = OrchestrationEngine(store3, stages, Exec([lambda s: (s / "a.py").write_text("x = 1\n")]), guard, workspace_dir=tmp / "ws3")
run(eng3, "r3")
(tmp / "ws3" / "src" / "a.py").write_text("x = 2\n")
eng3.propagate_upstream_drift("r3", {"impl": bundle_dir(tmp / "ws3" / "src", ["**/*.py"])})
check("3 editing a promoted file marks downstream STALE", store3.get_node("r3", "docs").status == NodeStatus.STALE)

print("\nALL PASS" if not failures else f"\n{len(failures)} FAILED: {failures}")
