"""Checks case 1: developer commits are attributed, uncommitted edits stop the run,
and promotion never overwrites a change made while a stage ran."""
import asyncio
import json
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from orchestrator.engine import OrchestrationEngine, UncommittedChanges
from orchestrator.loader import load_workflow_from_yaml
from orchestrator.state import StateStore

YAML = """
stages:
  - id: impl
    artifact_dir: src
    include: ["**/*.py"]
    max_retries: 0
  - id: docs
    dependencies: [impl]
    artifact: README.md
"""
failures = []


def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(label)


def dev_commit(ws, path, msg, author=("Dana Dev", "dana@example.com")):
    git = ["git", "-C", str(ws), "-c", "commit.gpgsign=false"]
    subprocess.run([*git, "add", "--", path], check=True)
    subprocess.run([*git, "-c", f"user.name={author[0]}", "-c", f"user.email={author[1]}",
                    "commit", "-q", "-m", msg], check=True)
    return subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip()


def events(store, run_id, kind):
    return [(r["node_id"], json.loads(r["metadata"])) for r in store.conn.execute(
        "SELECT * FROM audit_events WHERE run_id=? AND event_type=? ORDER BY id", (run_id, kind))]


class Exec:
    """impl writes a.py (plus whatever `during` does); docs counts its runs."""

    def __init__(self, during=None):
        self.during = during
        self.impl_calls = 0
        self.docs_calls = 0
        self.staging_seen = []

    async def __call__(self, spec, ctx, feedback, staging):
        if spec.node_id == "docs":
            self.docs_calls += 1
            return f"docs v{self.docs_calls}", "r"
        self.impl_calls += 1
        self.staging_seen.append(sorted(p.name for p in staging.glob("*.py")))
        (staging / "a.py").write_text(f"x = {self.impl_calls}\n")
        if self.during:
            self.during(self.impl_calls)
        return "summary", "r"


def setup(name, during=None, pre=None):
    tmp = Path(tempfile.mkdtemp())
    (tmp / "wf.yaml").write_text(YAML)
    ws = tmp / "ws"
    if pre:
        pre(ws)
    stages, _, guard = load_workflow_from_yaml(str(tmp / "wf.yaml"), ws)
    store = StateStore(str(tmp / "s.db"))
    ex = Exec(during)
    return ws, store, ex, OrchestrationEngine(store, stages, ex, guard, workspace_dir=ws)


def run(engine, run_id="r"):
    return asyncio.run(engine.run(run_id))


# A. Hand edit without a commit stops the run; committing it is attributed once.
ws, store, ex, eng = setup("A")
check("A0 first run completes", run(eng) == "COMPLETED")
check("A0 README.md written by the engine", (ws / "README.md").read_text() == "docs v1")
check("A0 workspace clean after run",
      subprocess.run(["git", "-C", str(ws), "status", "--porcelain"], capture_output=True, text=True).stdout == "")
(ws / "src" / "a.py").write_text("x = 99\n")
(ws / "notes.txt").write_text("scratch, not an artifact\n")
try:
    run(eng)
    check("A1 uncommitted edit raises", False)
except UncommittedChanges as err:
    check("A1 uncommitted edit raises", err.paths == ["src/a.py"], err.paths)
check("A1 docs not re-run", ex.docs_calls == 1)
sha = dev_commit(ws, "src/a.py", "Fix overflow in a (#7)")
check("A2 run after commit completes", run(eng) == "COMPLETED")
ext = events(store, "r", "EXTERNAL_CHANGE")
check("A2 one EXTERNAL_CHANGE with author and PR",
      len(ext) == 1 and ext[0][0] == "impl" and ext[0][1]["sha"] == sha
      and ext[0][1]["author_email"] == "dana@example.com" and ext[0][1]["pr"] == 7, ext)
check("A2 docs re-ran on the developer's version", ex.docs_calls == 2)
check("A2 impl not re-run (developer's version accepted)", ex.impl_calls == 1)
check("A2 impl checkpoint is the developer commit", store.get_node("r", "impl").checkpoint_ref == sha)
lin = store.conn.execute("SELECT * FROM decision_lineage WHERE attempt=0").fetchall()
check("A2 lineage row with commit and author",
      len(lin) == 1 and lin[0]["commit_sha"] == sha and lin[0]["author"] == "Dana Dev <dana@example.com>")
run(eng)
check("A3 re-running doesn't report the commit again", len(events(store, "r", "EXTERNAL_CHANGE")) == 1)


# B. A developer commits to src/ while impl runs: not overwritten, impl re-runs on top.
holder = {}


def commit_during(call):
    if call == 1:  # only the first attempt races with the developer
        ws_ = holder["ws"]
        (ws_ / "src").mkdir(exist_ok=True)
        (ws_ / "src" / "dev.py").write_text("y = 1\n")
        holder["sha"] = dev_commit(ws_, "src/dev.py", "Add dev helper (#9)")


ws, store, ex, eng = setup("B", during=commit_during)
holder["ws"] = ws
check("B0 run completes", run(eng) == "COMPLETED")
check("B1 PROMOTE_CONFLICT recorded", len(events(store, "r", "PROMOTE_CONFLICT")) == 1)
check("B1 impl ran twice", ex.impl_calls == 2, ex.impl_calls)
check("B1 second attempt started from the developer's file", "dev.py" in ex.staging_seen[1], ex.staging_seen)
check("B1 developer file survives promotion", (ws / "src" / "dev.py").read_text() == "y = 1\n")
check("B1 impl output promoted", (ws / "src" / "a.py").read_text() == "x = 2\n")
ext = events(store, "r", "EXTERNAL_CHANGE")
check("B1 one EXTERNAL_CHANGE for the racing commit", len(ext) == 1 and ext[0][1]["sha"] == holder["sha"], ext)
run(eng)
check("B2 not reported again", len(events(store, "r", "EXTERNAL_CHANGE")) == 1)


# C. An uncommitted edit while impl runs: not promoted, run stops, impl STALE.
def edit_during(call):
    (holder["ws"] / "src").mkdir(exist_ok=True)
    (holder["ws"] / "src" / "wip.py").write_text("z = 1\n")


ws, store, ex, eng = setup("C", during=edit_during)
holder["ws"] = ws
try:
    run(eng)
    check("C1 run stops on uncommitted mid-stage edit", False)
except UncommittedChanges as err:
    check("C1 run stops on uncommitted mid-stage edit", err.paths == ["src/wip.py"], err.paths)
rec = store.get_node("r", "impl")
check("C1 impl STALE, not promoted", rec.status.value == "STALE" and not (ws / "src" / "a.py").exists(),
      (rec.status, rec.last_error))
check("C1 error says to commit", "commit them" in (rec.last_error or ""), rec.last_error)


# D. An existing workspace (no git) is adopted without reporting its files as external.
def pre(ws_):
    (ws_ / "src").mkdir(parents=True)
    (ws_ / "src" / "old.py").write_text("old = 1\n")
    (ws_ / "request.md").write_text("build it\n")


ws, store, ex, eng = setup("D", pre=pre)
check("D1 adopted run completes", run(eng) == "COMPLETED")
check("D1 no EXTERNAL_CHANGE for adopted files", events(store, "r", "EXTERNAL_CHANGE") == [])
log = subprocess.run(["git", "-C", str(ws), "log", "--format=%an|%s"], capture_output=True, text=True).stdout
check("D1 adoption commit by orchestrator", "SDLC Orchestrator|Start run workspace" in log, log)
(ws / "request.md").write_text("build it better\n")
run(eng)
rc = events(store, "r", "REQUEST_COMMITTED")
check("D2 request change committed (after the adopted first version)", len(rc) == 2 and rc[0][1]["commit"] != rc[1][1]["commit"], rc)

print("\nALL PASS" if not failures else f"\n{len(failures)} FAILED: {failures}")
