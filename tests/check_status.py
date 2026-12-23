"""Checks what cli.py does when the workflow isn't the run's, or the run doesn't exist."""
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
failures = []


def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(label)


cwd = Path(tempfile.mkdtemp())
(cwd / "workflows").mkdir()


def workflow(name, *ids):
    path = cwd / "workflows" / name
    path.write_text("stages:\n" + "".join(
        f"  - {{id: {i}, artifact: {i}.md, exit_gate: {{min_length: 5}}}}\n" for i in ids))
    return f"workflows/{name}"


def cli(*args):
    p = subprocess.run([sys.executable, str(REPO / "cli.py"), *args], cwd=cwd, capture_output=True, text=True)
    return p.returncode, p.stdout + p.stderr


workflow("sdlc.yaml", "requirements", "architecture")  # the default
other = workflow("other.yaml", "requirements", "testing")
cli("run", "--workflow", other, "--run-id", "r1", "--request", "do it", "--requested-by", "me@example.com")

code, out = cli("status", "--workflow", other, "--run-id", "r1")
check("S1 status with the run's own workflow", code == 0 and "testing" in out and "WARNING" not in out, out)

code, out = cli("status", "--run-id", "r1")
check("S2 without --workflow: no crash, exit 1, and the command to use instead",
      code == 1 and "Traceback" not in out and f"cli.py status --run-id r1 --workflow {other}" in out, out)
check("S2 and no table of stages the run doesn't have", "architecture " not in out, out)

code, out = cli("status", "--run-id", "nope")
check("S3 an unknown run: says so and lists the runs", code == 1 and "Traceback" not in out
      and "No run 'nope'" in out and "r1" in out, out)
check("S3 and doesn't create a workspace for it", not (cwd / ".orchestrator" / "workspace" / "nope").exists())

workflow("other.yaml", "requirements", "testing", "release")
code, out = cli("status", "--workflow", other, "--run-id", "r1")
check("S4 a stage added to the workflow since the last run is shown as not started",
      code == 0 and any(l.startswith("release") and "NOT_STARTED" in l for l in out.splitlines()), out)

workflow("other.yaml", "requirements", "checking")
code, out = cli("status", "--workflow", other, "--run-id", "r1")
check("S5 a renamed stage, and no workflow that fits: the table, with a warning that names the old stage",
      code == 0 and "WARNING" in out and "testing" in out
      and any(l.startswith("checking") and "NOT_STARTED" in l for l in out.splitlines()), out)

# W. Commands that change a run
workflow("other.yaml", "requirements", "testing")


def recorded():
    c = sqlite3.connect(cwd / ".orchestrator" / "state.db")
    return (sorted(r[0] for r in c.execute("SELECT node_id FROM node_states WHERE run_id = 'r1'")),
            c.execute("SELECT count(*) FROM audit_events WHERE run_id = 'r1'").fetchone()[0],
            (cwd / ".orchestrator" / "workspace" / "r1" / "request.md").read_text())


before = recorded()
changing = {
    "run": ["run", "--run-id", "r1"],
    "run --request": ["run", "--run-id", "r1", "--request", "something else", "--requested-by", "me@example.com"],
    "approve": ["approve", "--run-id", "r1", "--node", "requirements", "--approver", "me@example.com"],
    "rerun": ["rerun", "--run-id", "r1", "--node", "requirements"],
    "pr review": ["pr", "review", "--run-id", "r1", "--pr", "1", "--approve", "--reviewer", "me@example.com"],
    "pr close": ["pr", "close", "--run-id", "r1", "--pr", "1"],
    "task close": ["task", "close", "--run-id", "r1", "--node", "testing"],
    "task checkout": ["task", "checkout", "--run-id", "r1", "--node", "testing", "--path", str(cwd / "copy")],
}
for name, args in changing.items():
    code, out = cli(*args)
    check(f"W1 {name} without --workflow: refused, with the command to use, and the run is untouched",
          code == 1 and "Traceback" not in out and f"--workflow {other}" in out and recorded() == before, out)
code, out = cli("run", "--run-id", "r1", "--request", "it's new", "--requested-by", "me@example.com")
check("W1 the suggested command is quoted for the shell", """'it'"'"'s new'""" in out, out)
for name in ("approve", "rerun", "pr close", "task close"):
    code, out = cli(*["nope" if a == "r1" else a for a in changing[name]])
    check(f"W2 {name} on an unknown run", code == 1 and "No run 'nope'" in out
          and not (cwd / ".orchestrator" / "workspace" / "nope").exists(), out)

code, out = cli("rerun", "--run-id", "r1", "--node", "requirements", "--workflow", other)
check("W3 with the right --workflow the command works", code == 0 and "Marked 'requirements'" in out, out)
code, out = cli("run", "--run-id", "fresh", "--request", "do it", "--requested-by", "me@example.com")
check("W4 a new run still starts without --workflow", code == 0 and "architecture" in out, out)
workflow("sdlc.yaml", "requirements", "architecture", "release")
code, out = cli("run", "--run-id", "fresh")
check("W5 a stage added to the default workflow: the run continues without --workflow",
      code == 0 and "release" in out and "Refused" not in out, out)

before = recorded()
workflow("sdlc.yaml", "requirements", "testing", "extra")  # has every stage of r1, and one more
code, out = cli("run", "--run-id", "r1")
check("W6 a default with all the run's stages and more: refused if another workflow fits exactly",
      code == 1 and f"--workflow {other}" in out and recorded() == before, out)

workflow("other.yaml", "requirements", "checking")  # r1's stage `testing` was renamed: nothing fits now
workflow("sdlc.yaml", "requirements", "architecture")
code, out = cli("run", "--run-id", "r1")
check("W7 no workflow fits, and --workflow left out: refused, the run is untouched",
      code == 1 and "Refused" in out and recorded() == before, out)
workflow("unrelated.yaml", "x", "y")
code, out = cli("run", "--run-id", "r1", "--workflow", "workflows/unrelated.yaml")
check("W8 a workflow with no stage in common: refused even if named", code == 1 and "Refused" in out
      and recorded() == before, out)
code, out = cli("run", "--run-id", "r1", "--workflow", other)
check("W9 a renamed stage in the named workflow: continues, with a warning",
      code == 0 and "WARNING" in out and "checking" in recorded()[0], out)

print(f"\n{len(failures)} FAILED: {failures}" if failures else "\nALL PASS")
sys.exit(1 if failures else 0)
