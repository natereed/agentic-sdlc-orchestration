"""Checks gate placeholders, `requires:` checks, "!" include patterns and the helpers in workflows/gates/."""
import asyncio
import json
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from orchestrator.engine import OrchestrationEngine
from orchestrator.loader import load_workflow_from_yaml
from orchestrator.state import NodeStatus, StateStore
from orchestrator.workspace import list_files

GATES = ROOT / "workflows" / "gates"
failures = []


def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(label)


def helper(name, *args):
    proc = subprocess.run([sys.executable, str(GATES / name), *map(str, args)], capture_output=True, text=True)
    return proc.returncode, proc.stdout + proc.stderr


def write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text))
    return path


# ---------------------------------------------------------------------------
# I. "!" patterns in include
tmp = Path(tempfile.mkdtemp())
for rel in ["pom.xml", "src/A.java", "target/classes/A.class", "src/target/Keep.java", "docs/x.md"]:
    write(tmp / rel, "x")
got = [p.relative_to(tmp).as_posix() for p in list_files(tmp, ["**/*", "!target/**"])]
check("I1 '!target/**' leaves out the build folder only", got == ["docs/x.md", "pom.xml", "src/A.java", "src/target/Keep.java"], got)
got = [p.relative_to(tmp).as_posix() for p in list_files(tmp, ["**/*.java", "!src/target/*"])]
check("I2 '!' applies whichever pattern matched", got == ["src/A.java"], got)

# ---------------------------------------------------------------------------
# O. openapi_coverage.py
tmp = Path(tempfile.mkdtemp())
contract = write(tmp / "openapi.yaml", """
    openapi: 3.1.0
    info: {title: t, version: '1'}
    paths:
      /api/v1/links:
        post: {responses: {'201': {description: ok}}}
      /api/v1/links/{code}:
        get: {responses: {'200': {description: ok}}}
        delete: {responses: {'204': {description: ok}}}
      /api/v1/links/{code}/stats:
        get: {responses: {'200': {description: ok}}}
      /{code}:
        get: {responses: {'302': {description: ok}}}
""")
full = {"openapi": "3.0.1", "paths": {
    "/api/v1/links": {"post": {}}, "/api/v1/links/{id}": {"get": {}, "delete": {}},
    "/api/v1/links/{id}/stats": {"get": {}}, "/{shortCode}": {"get": {}},
}}
gen = write(tmp / "gen.json", json.dumps(full))
code, out = helper("openapi_coverage.py", contract, gen)
check("O1 a full implementation passes, whatever its path parameters are called", code == 0 and "all 5" in out, out)
partial = json.loads(json.dumps(full))
del partial["paths"]["/api/v1/links/{id}/stats"]
del partial["paths"]["/api/v1/links/{id}"]["delete"]
write(tmp / "partial.json", json.dumps(partial))
code, out = helper("openapi_coverage.py", contract, tmp / "partial.json")
check("O2 missing operations fail, and are named", code == 1 and "DELETE /api/v1/links/{code}" in out
      and "GET /api/v1/links/{code}/stats" in out and "2 of 5" in out, out)
del partial["paths"]["/api/v1/links/{id}"]["get"]
partial["paths"]["/api/v1/links/{id}"]["delete"] = {}
write(tmp / "core.json", json.dumps(partial))
code, out = helper("openapi_coverage.py", contract, tmp / "core.json", "--exclude", "/stats$")
check("O3 --exclude limits the check (a stage building part of the API)", code == 1 and "1 of 4" in out, out)
partial["paths"]["/api/v1/links/{id}"]["get"] = {}
write(tmp / "core.json", json.dumps(partial))
code, out = helper("openapi_coverage.py", contract, tmp / "core.json", "--exclude", "/stats$")
check("O3 the core subset passes", code == 0, out)
code, out = helper("openapi_coverage.py", contract, tmp / "core.json", "--only", "^/nothing")
check("O4 a filter that selects nothing is an error", code == 2 and "no contract operations selected" in out, out)
extra = json.loads(json.dumps(full))
extra["paths"]["/api/v1/admin"] = {"post": {}}
write(tmp / "extra.json", json.dumps(extra))
code, out = helper("openapi_coverage.py", contract, tmp / "extra.json")
check("O5 an extra operation is noted but passes", code == 0 and "Note: not in the contract: POST /api/v1/admin" in out, out)
code, out = helper("openapi_coverage.py", contract, tmp / "extra.json", "--strict")
check("O5 --strict fails on it", code == 1 and "POST /api/v1/admin" in out, out)
served = write(tmp / "served.yaml", """
    openapi: 3.1.0
    servers: [{url: 'http://localhost:8080/api/v1'}]
    paths:
      /links: {post: {}}
""")
code, out = helper("openapi_coverage.py", contract, served, "--only", "^/api/v1/links$")
check("O6 a server URL's path is prefixed to paths", code == 0, out)
code, out = helper("openapi_coverage.py", contract, tmp / "nope.json")
check("O7 a missing generated spec is a clear error", code == 2 and "generated spec not found" in out and "tests" in out, out)

# ---------------------------------------------------------------------------
# T. trace_ids.py
tmp = Path(tempfile.mkdtemp())
req = write(tmp / "requirements.md", "- FR-1 shorten\n- FR-2 redirect\n- FR-10 stats\n- NFR-1 fast\n")
write(tmp / "svc/src/test/LinksIT.java", "// FR-1, FR-2\nclass LinksIT {}\n")
write(tmp / "svc/target/Old.java", "// FR-10\n")
write(tmp / "svc/src/main/Stats.java", "// FR-10\n")
code, out = helper("trace_ids.py", "--ids", req, "--pattern", r"\bFR-\d+", "--in", tmp / "svc",
                   "--glob", "src/test/**/*.java", "--what", "requirements")
check("T1 an id only in main code (or build output) is missing from the tests", code == 1 and "FR-10" in out
      and "1 of 3 requirements" in out, out)
write(tmp / "svc/src/test/StatsIT.java", "// covers FR-10\n")
code, out = helper("trace_ids.py", "--ids", req, "--pattern", r"\bFR-\d+", "--in", tmp / "svc", "--glob", "src/test/**/*.java")
check("T2 all ids referenced passes", code == 0 and "all 3" in out, out)
write(tmp / "only1.md", "FR-1\nFR-10\n")
write(tmp / "t/X.java", "// FR-10\n")
code, out = helper("trace_ids.py", "--ids", tmp / "only1.md", "--pattern", r"FR-\d+", "--in", tmp / "t")
check("T3 FR-1 isn't found inside FR-10", code == 1 and "FR-1" in out and "1 of 2" in out, out)
code, out = helper("trace_ids.py", "--ids", req, "--pattern", r"(FR)-\d+", "--in", tmp / "t")
check("T4 a pattern with a group is refused", code == 2, out)

# ---------------------------------------------------------------------------
# U. unchanged_outside.py
tmp = Path(tempfile.mkdtemp())
for root in ("base", "work"):
    write(tmp / root / "pom.xml", "<project/>")
    write(tmp / root / "src/main/A.java", "class A {}")
write(tmp / "work/src/test/ATest.java", "class ATest {}")
write(tmp / "work/target/A.class", "bin")
code, out = helper("unchanged_outside.py", tmp / "base", tmp / "work", "--allow", "src/test/**")
check("U1 adding tests (and build output) is allowed", code == 0 and "1 change(s)" in out, out)
write(tmp / "work/src/main/A.java", "class A { int changed; }")
(tmp / "work/pom.xml").unlink()
code, out = helper("unchanged_outside.py", tmp / "base", tmp / "work", "--allow", "src/test/**")
check("U2 changing the code under test, or removing a file, fails", code == 1 and "changed src/main/A.java" in out
      and "removed pom.xml" in out, out)
code, out = helper("unchanged_outside.py", tmp / "base", tmp / "work", "--allow", "src/test/**", "--allow", "src/main/**", "--allow", "pom.xml")
check("U3 more --allow globs widen what may change", code == 0, out)

# ---------------------------------------------------------------------------
# P. {workflow_dir} and {inputs_dir} in exit gates; R. requires
class Exec:
    def __init__(self):
        self.calls = []

    async def __call__(self, spec, ctx, feedback, staging):
        self.calls.append(spec.node_id)
        if spec.node_id == "req":
            return "FR-1 shorten\n", "r"
        (staging / "Test.java").write_text("// FR-1\n")
        return "impl", "r"


def setup(extra_impl="", limits=""):
    tmp = Path(tempfile.mkdtemp())
    write(tmp / "wf" / "gates" / "ok.py", "import sys; sys.exit(0)\n")
    (tmp / "wf" / "wf.yaml").write_text(textwrap.dedent("""
        workflow:
          limits: {check_timeout: 20s}
        stages:
          - id: req
            artifact: requirements.md
          - id: impl
            dependencies: [req]
            artifact_dir: svc
            max_retries: 0
            exit_gate:
              shell_check: >-
                {python} {workflow_dir}/gates/ok.py &&
                {python} %s --ids {inputs_dir}/req/requirements.md --pattern 'FR-\\d+' --in {artifact_dir}
        """) % (GATES / "trace_ids.py") + textwrap.indent(textwrap.dedent(extra_impl), "    "))
    ws = tmp / "ws"
    ws.mkdir()
    (ws / "request.md").write_text("shorten urls\n")
    stages, _, guard = load_workflow_from_yaml(str(tmp / "wf" / "wf.yaml"), ws)
    store = StateStore(str(tmp / "s.db"))
    ex = Exec()
    return tmp, ws, store, ex, OrchestrationEngine(store, stages, ex, guard, workspace_dir=ws)


tmp, ws, store, ex, eng = setup()
state = asyncio.run(eng.run("r"))
check("P1 a gate using {workflow_dir} and {inputs_dir} passes", state == "COMPLETED", (state, store.get_node("r", "impl").last_error))

tmp, ws, store, ex, eng = setup("""
    requires:
      - check: "test -f {workflow_dir}/docker-is-up"
        message: "Docker isn't running: start it, then rerun this stage"
""")
state = asyncio.run(eng.run("r"))
rec = store.get_node("r", "impl")
check("R1 a failing requires check stops the stage before the agent runs",
      rec.status == NodeStatus.FAILED and ex.calls == ["req"], (rec.status, ex.calls))
check("R1 the stage's error gives the message", "Entry gate failed: Docker isn't running: start it, then rerun this stage"
      in (rec.last_error or ""), rec.last_error)
calls = [r["node_id"] for r in store.conn.execute("SELECT node_id FROM audit_events WHERE event_type='AGENT_CALL'")]
check("R1 no attempt was spent", calls == ["req"], calls)
(tmp / "wf" / "docker-is-up").write_text("")
eng.invalidate("r", "impl")
state = asyncio.run(eng.run("r"))
check("R2 once it holds, a rerun goes ahead", state == "COMPLETED" and ex.calls.count("impl") == 1, (state, ex.calls))


def loader_error(stage_extra):
    tmp = Path(tempfile.mkdtemp())
    (tmp / "wf.yaml").write_text("stages:\n  - id: a\n    artifact: a.md\n" + textwrap.indent(textwrap.dedent(stage_extra), "    "))
    try:
        load_workflow_from_yaml(str(tmp / "wf.yaml"), tmp / "ws")
        return None
    except ValueError as err:
        return str(err)


err = loader_error("requires: {check: 'true'}\n")
check("R3 requires must be a list", err and "must be a list" in err, err)
err = loader_error("requires: [{message: 'x'}]\n")
check("R3 each requires item needs a check", err and "needs a 'check'" in err, err)
err = loader_error("requires: [{check: 'true', retries: 2}]\n")
check("R3 unknown requires settings are refused", err and "retries" in err, err)
err = loader_error("requires: [{check: 'true', timeout: soon}]\n")
check("R3 a bad timeout is refused", err and "duration" in err, err)
tmp, ws, store, ex, eng = setup("""
    requires:
      - check: "sleep 5"
        timeout: 1s
""")
asyncio.run(eng.run("r"))
err = store.get_node("r", "impl").last_error or ""
check("R4 a requires check that hangs times out", "required check `sleep 5` failed (timed out after 1s)" in err, err)

# ---------------------------------------------------------------------------
# Q. quiet.py
code, out = helper("quiet.py", "--tail", "3", "--", sys.executable, "-c",
                   "import sys; [print(i) for i in range(10)]; sys.exit(4)")
check("Q1 a failing command shows only its last lines, and its status", code == 4 and "7 earlier lines omitted" in out
      and out.splitlines()[1:4] == ["7", "8", "9"] and "exited with status 4" in out, out)
code, out = helper("quiet.py", "--", sys.executable, "-c", "print('lots of output')")
check("Q2 a passing command is silent", code == 0 and out == "", out)
code, out = helper("quiet.py", "--", "no-such-command-xyz")
check("Q3 a missing command says so", code == 127 and "command not found" in out, out)

# ---------------------------------------------------------------------------
# W. workflows/urlshortener.yaml
WF = ROOT / "workflows" / "urlshortener.yaml"
stages, _, _ = load_workflow_from_yaml(str(WF), Path(tempfile.mkdtemp()))
by = {s.node_id: s for s in stages}
check("W1 the URL shortener workflow loads, with the service built in three steps",
      [by[n].extends for n in ("implementation_core", "implementation_analytics", "testing")]
      == [None, "implementation_core", "implementation_analytics"], [s.node_id for s in stages])
ops = (ROOT / "workflows" / "contracts" / "urlshortener-operations.yaml").read_text()
work = Path(tempfile.mkdtemp()) / "work"
work.mkdir()
check("W2 a contract with every required operation passes api_contract's gate",
      by["api_contract"].exit_gate("api_contract", ops, work) == (True, "Passed"))
ok, msg = by["api_contract"].exit_gate("api_contract", ops.replace("  /{code}:\n    get: {responses: {\"302\": {description: redirect}}}\n", ""), work)
check("W2 one without the redirect fails it", not ok and "GET /{code}" in msg, msg)
root = Path(tempfile.mkdtemp())
(root / "inputs" / "api_contract").mkdir(parents=True)
(root / "inputs" / "api_contract" / "openapi.yaml").write_text(ops)
write(root / "work" / "operations.md", "ops\n")
readme = "## Setup\ndocker compose up\n## Configuration\nPOST /api/v1/links\nGET /api/v1/links/{code}\n"
write(root / "work" / "README.md", readme)
bundle = "\n".join((root / "work" / f).read_text() for f in ("README.md", "operations.md"))
ok, msg = by["documentation"].exit_gate("documentation", bundle, root / "work")
check("W3 a README missing an API path fails documentation's gate, naming it",
      not ok and "/api/v1/links/{code}/stats" in msg, msg)
write(root / "work" / "README.md", readme + "GET /api/v1/links/{code}/stats\n")
ok, msg = by["documentation"].exit_gate("documentation", bundle, root / "work")
check("W3 with every path it passes", ok, msg)

# ---------------------------------------------------------------------------
# W. The CLI's workspace path is relative (.orchestrator/workspace/<run>), but gates and
# agents run inside the stage's folder: the paths they're given must still work there.
import os
tmp = Path(tempfile.mkdtemp())
write(tmp / "wf.yaml", """
    stages:
      - id: a
        artifact: a.md
        max_retries: 0
      - id: b
        dependencies: [a]
        artifact: sub/b.md
        max_retries: 0
        exit_gate:
          shell_check: "test -f {artifact_full_path} && test -f {inputs_dir}/a/a.md"
""")
write(tmp / "rel/ws/request.md", "do it")
roots = []


async def from_staging(spec, ctx, feedback, staging):
    roots.extend(staging / dep.root for dep in ctx.values())  # as an agent working in staging resolves them
    assert all((staging / dep.root / rel).is_file() for dep in ctx.values() for rel in dep.files), "inputs not found"
    return "text", "r"


here = os.getcwd()
os.chdir(tmp)
try:
    ws = Path("rel/ws")
    stages, _, guard = load_workflow_from_yaml("wf.yaml", ws)
    store = StateStore("s.db")
    state = asyncio.run(OrchestrationEngine(store, stages, from_staging, guard, workspace_dir=ws).run("r"))
finally:
    os.chdir(here)
check("W1 gates and agents find their files with a relative workspace path", state == "COMPLETED" and len(roots) == 2,
      (state, [store.get_node("r", n).last_error for n in "ab"]))

print("ALL PASS" if not failures else f"{len(failures)} FAILED: {failures}")
sys.exit(1 if failures else 0)
