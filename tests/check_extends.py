"""Checks `extends:`: stages that build on an earlier stage's folder, one after another."""
import asyncio
import json
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from orchestrator.engine import OrchestrationEngine
from orchestrator.forge import APPROVED, LocalForge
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


def files_in(root: Path):
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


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


def wf(*stages):
    return "stages:\n" + "".join(textwrap.indent(textwrap.dedent(s).strip() + "\n", "  ") for s in stages)


A = "- id: a\n  artifact_dir: svc\n"
err = loader_error(wf(A, "- id: b\n  artifact_dir: svc\n  extends: a\n"))
check("L1 extends without listing the stage in dependencies is refused", err and "dependencies" in err, err)
err = loader_error(wf(A, "- id: b\n  dependencies: [a]\n  artifact_dir: other\n  extends: a\n"))
check("L2 extends with a different artifact_dir is refused", err and "artifact_dir must be 'svc'" in err, err)
err = loader_error(wf(A, "- id: b\n  dependencies: [a]\n  artifact_dir: svc\n  extends: a\n",
                      "- id: c\n  dependencies: [a]\n  artifact_dir: svc\n  extends: a\n"))
check("L3 two stages extending one stage is refused", err and "both extend 'a'" in err, err)
err = loader_error(wf(A, "- id: b\n  dependencies: [a]\n  artifact_dir: svc\n"))
check("L4 two stages writing one folder without extends is refused", err and "both write" in err, err)
err = loader_error(wf(A, "- id: b\n  dependencies: [a]\n  artifact_dir: svc/extra\n"))
check("L5 a folder inside another stage's folder is refused", err and "both write" in err, err)
err = loader_error(wf("- id: a\n  artifact: x.md\n", "- id: b\n  dependencies: [a]\n  artifact: x.md\n"))
check("L6 two stages writing one file is refused", err and "both write" in err, err)
err = loader_error(wf("- id: a\n  artifact: x.md\n", "- id: b\n  dependencies: [a]\n  artifact: y.md\n  extends: a\n"))
check("L7 extends on a single-file stage is refused", err and "artifact_dir" in err, err)
err = loader_error(wf(A, "- id: b\n  dependencies: [a]\n  artifact_dir: svc\n  include: ['**/*.py']\n  extends: a\n"))
check("L8 extends with a different include is refused", err and "include must match" in err, err)
err = loader_error(wf(A, "- id: b\n  dependencies: [a]\n  artifact_dir: svc\n  extends: a\n  seed_from: [a]\n"))
check("L9 extending and seeding from the same stage is refused", err and "seed from" in err, err)
err = loader_error(wf(A, "- id: b\n  dependencies: [a]\n  artifact_dir: svc\n  extends: a\n",
                      "- id: c\n  dependencies: [b]\n  artifact_dir: svc\n  extends: b\n",
                      "- id: d\n  dependencies: [b]\n  artifact: d.md\n"))
check("L10 a line of three stages loads", err is None, err)

# ---------------------------------------------------------------------------
# A line: core -> analytics -> testing on svc/, with docs reading analytics.
BASE = """
stages:
  - id: req
    artifact: req.md
  - id: core
    dependencies: [req]
    artifact_dir: svc
    include: ["**/*", "!target/**"]
    max_retries: 0
  - id: analytics
    dependencies: [core]
    artifact_dir: svc
    include: ["**/*", "!target/**"]
    extends: core
    max_retries: 0
    %(analytics_extra)s
  - id: testing
    dependencies: [analytics]
    artifact_dir: svc
    include: ["**/*", "!target/**"]
    extends: analytics
    max_retries: 0
    %(testing_extra)s
  - id: docs
    dependencies: [analytics]
    artifact: docs.md
"""


class Exec:
    def __init__(self):
        self.calls = []
        self.seen = {}  # stage -> files in its working folder when it started
        self.fail = set()
        self.version = 1

    async def __call__(self, spec, ctx, feedback, staging):
        nid = spec.node_id
        self.calls.append(nid)
        self.seen[nid] = files_in(staging)
        if nid in self.fail:
            raise RuntimeError(f"{nid} broke")
        if nid == "req":
            return f"FR-1 v{self.version}", "r"
        if nid == "core":
            (staging / "A.java").write_text(f"class A {{ /* v{self.version} */ }}\n")
            (staging / "target" / "classes").mkdir(parents=True, exist_ok=True)
            (staging / "target" / "classes" / "A.class").write_bytes(b"\xca\xfe")
            return "core", "r"
        if nid == "analytics":
            (staging / "B.java").write_text("class B {}\n")
            a = staging / "A.java"
            a.write_text(a.read_text() + "// uses B\n")
            return "analytics", "r"
        if nid == "testing":
            (staging / "test").mkdir(exist_ok=True)
            (staging / "test" / "ATest.java").write_text("class ATest {}\n")
            return "testing", "r"
        if nid == "docs":
            up = ctx["analytics"]
            return "docs of " + ", ".join(sorted(up.files)), "r"
        raise AssertionError(nid)

    def count(self, nid):
        return self.calls.count(nid)


def setup(analytics_extra="", testing_extra=""):
    tmp = Path(tempfile.mkdtemp())
    (tmp / "wf.yaml").write_text(BASE % {"analytics_extra": analytics_extra, "testing_extra": testing_extra})
    ws = tmp / "ws"
    ws.mkdir()
    (ws / "request.md").write_text("shorten urls\n")
    stages, _, guard = load_workflow_from_yaml(str(tmp / "wf.yaml"), ws)
    store = StateStore(str(tmp / "s.db"))
    forge = LocalForge(store.conn, RunRepo(ws), "r")
    ex = Exec()
    eng = OrchestrationEngine(store, stages, ex, guard, workspace_dir=ws, forge=forge)
    return ws, store, forge, ex, eng


def run(eng):
    return asyncio.run(eng.run("r"))


def node(store, nid):
    return store.get_node("r", nid)


def bundle_files(text):
    """File names in a bundled folder artifact."""
    return sorted(line.split("=== ", 1)[1].split(" ===")[0] for line in text.splitlines() if line.startswith("=== "))


ws, store, forge, ex, eng = setup()
state = run(eng)
check("F1 the line runs to completion", state == "COMPLETED", state)
check("F2 the folder holds every stage's work, without build output",
      files_in(ws / "svc") == ["A.java", "B.java", "test/ATest.java"], files_in(ws / "svc"))
check("F3 analytics started from core's files", ex.seen.get("analytics") == ["A.java"], ex.seen.get("analytics"))
check("F3 testing started from analytics' files", ex.seen.get("testing") == ["A.java", "B.java"], ex.seen.get("testing"))
check("F4 no stage saw another's output as drift", not events(store, "UPSTREAM_DRIFT_DETECTED"),
      events(store, "UPSTREAM_DRIFT_DETECTED"))
arts = eng.load_artifacts("r")
sample = arts.get("core", "")
check("F5 core's output is its own version (no later stage's files)",
      "class A" in sample and "B.java" not in sample and "uses B" not in sample, sample[:200])
check("F5 analytics' output has B but not testing's test",
      "B.java" in arts.get("analytics", "") and "ATest" not in arts.get("analytics", ""), arts.get("analytics", "")[:300])
check("F5 testing's output is the folder", "ATest" in arts.get("testing", ""))
check("F6 docs read analytics' version", "B.java" in (ws / "docs.md").read_text() and "ATest" not in (ws / "docs.md").read_text(),
      (ws / "docs.md").read_text())
calls = len(ex.calls)
state = run(eng)
check("F7 a second run is a no-op", state == "COMPLETED" and len(ex.calls) == calls, (state, ex.calls[calls:]))

# A developer's commit to the folder belongs to the stage whose work it holds.
(ws / "svc" / "A.java").write_text("class A { /* fixed by hand */ }\n")
git(ws, "commit", "-qam", "Fix A by hand")
state = run(eng)
ext = [(r["node_id"]) for r in store.conn.execute("SELECT node_id FROM audit_events WHERE event_type='EXTERNAL_CHANGE'")]
check("D1 the developer's commit is credited to testing alone", ext == ["testing"], ext)
check("D1 core and analytics are untouched", node(store, "core").status == NodeStatus.COMPLETED
      and node(store, "analytics").status == NodeStatus.COMPLETED and ex.count("core") == 1 and ex.count("analytics") == 1,
      (node(store, "core").status, node(store, "analytics").status, ex.calls))
check("D1 the run completes", state == "COMPLETED", state)
drift = [r["node_id"] for r in store.conn.execute("SELECT node_id FROM audit_events WHERE event_type='UPSTREAM_DRIFT_DETECTED'")]
check("D1 only testing's output changed", drift == ["testing"], drift)

# Re-running the first stage: it starts from its own version, and the line re-runs after it.
ex.version = 2
eng.invalidate("r", "core")
state = run(eng)
check("R1 core re-ran from its own version, not the folder", ex.seen.get("core") == ["A.java"], ex.seen.get("core"))
check("R1 analytics started from core's new version", ex.seen.get("analytics") == ["A.java"], ex.seen.get("analytics"))
check("R1 analytics and testing re-ran after it", ex.count("analytics") == 2 and ex.count("testing") == 2, ex.calls)
check("R1 the run completes", state == "COMPLETED", state)
a = (ws / "svc" / "A.java").read_text()
check("R2 the folder has core v2 plus analytics' change", "v2" in a and "uses B" in a, a)
check("R2 no further drift reported", len(events(store, "UPSTREAM_DRIFT_DETECTED")) == 1, events(store, "UPSTREAM_DRIFT_DETECTED"))

# Rollback: a middle stage that a later stage has built on can't be rolled back alone.
ws, store, forge, ex, eng = setup(analytics_extra="rollback: {to: last_good}")
check("B0 baseline completes", run(eng) == "COMPLETED")
ex.fail.add("analytics")
eng.invalidate("r", "analytics")
run(eng)
rb = events(store, "NODE_ROLLBACK", "analytics")
check("B1 analytics' rollback is refused while testing has built on it",
      rb and "testing' has built on 'analytics'" in rb[-1].get("not_restored", ""), rb)
check("B1 the folder still has testing's work", (ws / "svc" / "test" / "ATest.java").exists())

# The last stage of the line rolls back to its good version.
ws, store, forge, ex, eng = setup(testing_extra="rollback: {to: last_good}")
check("B2 baseline completes", run(eng) == "COMPLETED")
good = node(store, "testing").good_commit
ex.fail.add("testing")
(ws / "svc" / "test" / "ATest.java").unlink()
git(ws, "commit", "-qam", "Delete the test")
eng.invalidate("r", "testing")
run(eng)
rb = events(store, "NODE_ROLLBACK", "testing")
check("B3 testing rolled back to its good version", rb and rb[-1].get("restored_to") == good, rb)
check("B3 the test is back", (ws / "svc" / "test" / "ATest.java").exists())
check("B3 testing is COMPLETED again", node(store, "testing").status == NodeStatus.COMPLETED, node(store, "testing"))

# A reviewed middle stage: its PR merges, and nothing drifts.
ws, store, forge, ex, eng = setup(analytics_extra="review: pr")
state = run(eng)
check("P1 analytics waits on its PR", node(store, "analytics").status == NodeStatus.AWAITING_APPROVAL, node(store, "analytics"))
forge.submit_review(store.get_stage_pr("r", "analytics").number, "ana@example.com", APPROVED, "ok")
state = run(eng)
check("P2 after approval the line completes", state == "COMPLETED", state)
check("P2 the folder has everyone's work", files_in(ws / "svc") == ["A.java", "B.java", "test/ATest.java"], files_in(ws / "svc"))
check("P2 no drift reported", not events(store, "UPSTREAM_DRIFT_DETECTED"))
check("P2 each stage ran once", [ex.count(n) for n in ("core", "analytics", "testing")] == [1, 1, 1], ex.calls)

print("ALL PASS" if not failures else f"{len(failures)} FAILED: {failures}")
sys.exit(1 if failures else 0)
