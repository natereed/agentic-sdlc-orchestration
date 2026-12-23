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

refactor = ("--allow", "src/main/**", "--allow-added", "src/test/**", "--freeze", "src/main/db/**")
tmp = Path(tempfile.mkdtemp())
for root in ("base", "work"):
    write(tmp / root / "src/main/A.java", "class A {}")
    write(tmp / root / "src/main/db/V1.sql", "create")
    write(tmp / root / "src/test/ATest.java", "class ATest {}")
write(tmp / "work/src/main/A.java", "class A { int changed; }")
write(tmp / "work/src/test/BTest.java", "class BTest {}")
write(tmp / "work/src/main/db/V2.sql", "alter")
code, out = helper("unchanged_outside.py", tmp / "base", tmp / "work", *refactor)
check("U4 --allow-added and --freeze let new tests and migrations in", code == 0, out)
write(tmp / "work/src/test/ATest.java", "class ATest { /* weaker */ }")
write(tmp / "work/src/main/db/V1.sql", "edited")
code, out = helper("unchanged_outside.py", tmp / "base", tmp / "work", *refactor)
check("U5 editing an existing test or a released migration fails", code == 1 and "changed src/test/ATest.java" in out
      and "changed src/main/db/V1.sql" in out and "2 change(s)" in out, out)

# ---------------------------------------------------------------------------
# C. cited_refs.py
tmp = Path(tempfile.mkdtemp())
write(tmp / "code/svc/A.java", "one\ntwo\nthree\n")
write(tmp / "outside.txt", "x\n")
doc = write(tmp / "impact.md", "See `svc/A.java:2` and svc/A.java:1-3 at http://localhost:8080 since 10:30.")
code, out = helper("cited_refs.py", doc, tmp / "code", "--min", "2")
check("C1 real references pass; URLs and times aren't references", code == 0 and "all 2" in out, out)
code, out = helper("cited_refs.py", doc, tmp / "code", "--min", "3")
check("C2 too few references fail", code == 1 and "only 2" in out, out)
write(doc, "`svc/A.java:4`, `svc/Gone.java:1`, `../outside.txt:1`, `svc/A.java:3-2`")
code, out = helper("cited_refs.py", doc, tmp / "code")
check("C3 lines past the end, missing files and files outside the root fail", code == 1 and "4 of 4" in out and "has 3 lines" in out, out)

# ---------------------------------------------------------------------------
# B. fails_on_baseline.py, with a stand-in for Maven that writes a JUnit report
tmp = Path(tempfile.mkdtemp())
write(tmp / "mvn.py", """
    import sys, pathlib
    code = pathlib.Path('src/Code.txt').read_text().strip()
    out = pathlib.Path('target/surefire-reports'); out.mkdir(parents=True)
    body = ''
    for name in sys.argv[1].split(','):
        want = pathlib.Path(f'test/{name}.java').read_text().strip()
        if want == 'nocompile':
            sys.exit('COMPILATION ERROR')
        inner = '<error/>' if want == 'crash' else '' if want == code else '<failure/>'
        body += f'<testcase classname="x.{name}" name="t">{inner}</testcase>'
    (out / 'TEST-x.xml').write_text(f'<testsuite>{body}</testsuite>')
""")
write(tmp / "base/src/Code.txt", "buggy")
write(tmp / "work/src/Code.txt", "fixed")
(tmp / "base/src/Code.txt").chmod(0o444)
command = ("--command", f"{sys.executable} {tmp / 'mvn.py'} {{classes}}")


def on_baseline(text):
    write(tmp / "work/test/LinkRegressionTest.java", text)
    return helper("fails_on_baseline.py", tmp / "base", tmp / "work", "--tests", "test/*RegressionTest.java", *command)


code, out = on_baseline("fixed")
check("B1 a test that fails without the fix is accepted", code == 0 and "LinkRegressionTest.t" in out, out)
code, out = on_baseline("buggy")
check("B2 one that passes without the fix isn't", code == 1 and "don't demonstrate" in out, out)
code, out = on_baseline("nocompile")
check("B3 nor one that doesn't compile without it", code == 1 and "didn't run" in out and "COMPILATION ERROR" in out, out)
code, out = on_baseline("crash")
check("B4 nor one that crashes", code == 1 and "crash" in out, out)
code, out = helper("fails_on_baseline.py", tmp / "base", tmp / "work", "--tests", "test/*Nope.java", *command)
check("B5 no matching tests fails", code == 1 and "no regression tests" in out, out)
check("B6 the baseline itself isn't touched", not (tmp / "base/test").exists() and not (tmp / "base/target").exists())

# ---------------------------------------------------------------------------
# K. openapi_compat.py
import copy
tmp = Path(tempfile.mkdtemp())
OLD = {
    "openapi": "3.1.0",
    "paths": {
        "/links": {"post": {
            "parameters": [{"name": "Idempotency-Key", "in": "header", "schema": {"type": "string", "maxLength": 255}}],
            "requestBody": {"required": True, "content": {"application/json": {"schema": {"$ref": "#/components/schemas/Create"}}}},
            "responses": {"201": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Link"}}}}, "400": {}},
        }},
        "/links/{code}": {"get": {
            "parameters": [{"name": "code", "in": "path", "required": True, "schema": {"type": "string"}}],
            "responses": {"200": {"content": {"application/json": {"schema": {"$ref": "#/components/schemas/Link"}}}}},
        }},
    },
    "components": {"schemas": {
        "Create": {"type": "object", "required": ["url"], "properties": {"url": {"type": "string", "maxLength": 2048}, "alias": {"type": "string"}}},
        "Link": {"type": "object", "required": ["code"], "properties": {"code": {"type": "string"}, "expiresAt": {"type": ["string", "null"]}}},
    }},
}


def compat(edit):
    new = copy.deepcopy(OLD)
    edit(new)
    return helper("openapi_compat.py", write(tmp / "old.yaml", json.dumps(OLD)), write(tmp / "new.yaml", json.dumps(new)))


def additive(d):
    d["components"]["schemas"]["Create"]["properties"]["idleExpiryDays"] = {"type": "integer", "minimum": 1}
    d["components"]["schemas"]["Link"]["properties"]["idleExpiryDays"] = {"type": ["integer", "null"]}
    d["paths"]["/links"]["post"]["responses"]["422"] = {}
    d["paths"]["/health"] = {"get": {"responses": {"200": {}}}}
    item = d["paths"].pop("/links/{code}")
    item["get"]["parameters"][0]["name"] = "id"
    d["paths"]["/links/{id}"] = item


code, out = compat(additive)
check("K1 optional inputs, new fields, errors and operations, and a renamed path parameter are compatible", code == 0 and "GET /health" in out, out)
schemas = lambda d: d["components"]["schemas"]
post = lambda d: d["paths"]["/links"]["post"]
for label, edit, want in [
    ("K2 a removed operation", lambda d: d["paths"].pop("/links/{code}"), "GET /links/{}: removed"),
    ("K3 a new required field", lambda d: schemas(d)["Create"]["required"].append("alias"), "body.alias: now required"),
    ("K4 a tighter limit", lambda d: schemas(d)["Create"]["properties"]["url"].update(maxLength=100), "maxLength is tighter"),
    ("K5 a removed response field", lambda d: schemas(d)["Link"]["properties"].pop("expiresAt"), "201.expiresAt: removed"),
    ("K6 a response field that may now be null", lambda d: schemas(d)["Link"]["properties"]["code"].update(type=["string", "null"]), "may now be null"),
    ("K7 a response field no longer always there", lambda d: schemas(d)["Link"].update(required=[]), "no longer always present"),
    ("K8 a removed success status", lambda d: post(d)["responses"].pop("201"), "201: response removed"),
    ("K9 a header that becomes required", lambda d: post(d)["parameters"][0].update(required=True), "Idempotency-Key: now required"),
    ("K10 a changed request type", lambda d: schemas(d)["Create"]["properties"]["alias"].update(type="integer"), "no longer accepts string"),
]:
    code, out = compat(edit)
    check(f"{label} breaks clients", code == 1 and want in out, out)
code, out = helper("openapi_compat.py", tmp / "nope.yaml", tmp / "new.yaml")
check("K11 an unreadable contract is bad input", code == 2, (code, out))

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

# ---------------------------------------------------------------------------
# D. compose_up.py, with a fake docker that serves the URL while it's "up"
import os
import socket
fake = Path(tempfile.mkdtemp())
write(fake / "server.py", """
    import http.server, sys
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(int(sys.argv[2])); self.end_headers()
        def log_message(self, *a): pass
    http.server.HTTPServer(("127.0.0.1", int(sys.argv[1])), H).serve_forever()
""")
write(fake / "docker", f"""\
    #!/bin/sh
    echo "$@" >> "{fake}/calls"
    case "$4" in
      up) [ "$MODE" = broken ] && echo "no such base image" && exit 17
          "{sys.executable}" "{fake}/server.py" "$PORT" "$ANSWER" > /dev/null 2>&1 &
          echo $! > "{fake}/pid" ;;
      logs) echo "log line from the service" ;;
      down) [ -f "{fake}/pid" ] && kill "$(cat "{fake}/pid")"; rm -f "{fake}/pid" ;;
    esac
    exit 0
""").chmod(0o755)


def compose_up(mode="ok", answer="200", timeout=20, path=f"{fake}:{os.environ['PATH']}", port=None):
    (fake / "calls").write_text("")
    if port is None:
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
    proc = subprocess.run([sys.executable, str(GATES / "compose_up.py"), "--url", f"http://127.0.0.1:{port}/ready",
                           "--timeout", str(timeout)], capture_output=True, text=True,
                          env={**os.environ, "PATH": path, "MODE": mode, "PORT": str(port), "ANSWER": answer})
    return proc.returncode, proc.stdout + proc.stderr, (fake / "calls").read_text().splitlines()


code, out, calls = compose_up()
check("D1 passes once the service answers 200", code == 0 and "answered 200" in out, out)
projects = {c.split()[2] for c in calls}
check("D1 removes what it started, under its own project name", calls[-1].endswith("down -v --rmi local")
      and len(projects) == 1 and projects.pop().startswith("sdlc-gate-"), calls)
code, out, calls = compose_up(mode="broken")
check("D2 a failed start fails with docker's output, and is cleaned up", code == 1 and "no such base image" in out
      and "status 17" in out and " down " in calls[-1] + " ", (out, calls))
code, out, calls = compose_up(answer="503", timeout=2)
check("D3 a service that never gets ready fails with its log, and is cleaned up", code == 1 and "last answer: 503" in out
      and "log line from the service" in out and " down " in calls[-1] + " ", (out, calls))
with socket.create_server(("127.0.0.1", 0)) as free:
    port = free.getsockname()[1]
srv = subprocess.Popen([sys.executable, str(fake / "server.py"), str(port), "404"])
import time
for _ in range(100):
    with socket.socket() as s:
        if s.connect_ex(("127.0.0.1", port)) == 0:
            break
    time.sleep(0.05)
code, out, calls = compose_up(port=port)
srv.kill()
srv.wait()
check("D4 refuses when something else already answers, without starting anything", code == 1
      and "already answers" in out and calls == [], (out, calls))
code, out, _ = compose_up(path="/nonexistent")
check("D5 no docker: says so", code == 127 and "docker: command not found" in out, out)

# ---------------------------------------------------------------------------
# F. The brownfield workflow loads, with the shape its plan describes
from orchestrator.loader import load_baseline, load_people
wf = ROOT / "workflows" / "urlshortener-brownfield.yaml"
stages, _, guard = load_workflow_from_yaml(str(wf), Path(tempfile.mkdtemp()))
eng = OrchestrationEngine(StateStore(":memory:"), stages, None, guard, workspace_dir=Path(tempfile.mkdtemp()),
                          forge=object(), people=load_people(str(wf)), baseline=load_baseline(str(wf)))
line = [s.node_id for s in stages if s.artifact_dir == "service"]
check("F1 the code stages build on one folder in turn, each as a PR", line == ["bugfix", "refactor", "enhancement", "verification"]
      and all(eng.stages[n].review == "pr" for n in line), line)
check("F2 the contract changes in parallel with the fix", "bugfix" not in eng._ancestors("contract_change")
      and "contract_change" not in eng._ancestors("bugfix") and "contract_change" in eng.stages["enhancement"].dependencies)
check("F3 stages whose gates read the baseline ask for it", all(
    eng.stages[n].baseline for n in ("change_request", "impact_analysis", "contract_change", "bugfix")))

# ---------------------------------------------------------------------------
# Q. decision_check.py: options, a person's decision, and requirements that follow from it
tmp = Path(tempfile.mkdtemp())
OPTIONS = """
    # Options

    ## Options

    ### O-1: Block harmful sites
    - **Protects:** visitors
    ### O-2: Random codes
    - **Protects:** owners
    ### O-3: Preview page
    - **Protects:** visitors

    ## Recommendation

    O-1, because it closes the largest risk.

    ## Questions

    - Q-1: What happens to existing links?
    - Q-2: Who may block?
"""
DECISION = """
    # Decision

    ## Chosen

    - O-2: only for new links

    ## Not chosen

    - O-1: later
    - O-3: not needed

    ## Answers

    - Q-1: They keep working.
    - Q-2: Nobody.

    ## Success

    A stranger can't list our links.
"""
REQS = """
    # Requirements

    - SR-1: New codes are random. (O-2)
    - SR-2: Existing codes keep working. (Q-1)

    ## Out of scope

    - O-1 and O-3.
"""
opts = write(tmp / "options.md", OPTIONS)


def q(label, mode, text, want, *args):
    code, out = helper("decision_check.py", mode, write(tmp / "doc.md", text), *args)
    check(label, code == (0 if want is None else 1) and (want is None or want in out), (code, out))


q("Q1 three options, a recommendation and questions pass", "options", OPTIONS, None)
q("Q2 two options are too few", "options", OPTIONS.replace("### O-3: Preview page", "Preview"), "at least 3")
q("Q3 a repeated option is refused", "options", OPTIONS.replace("### O-3", "### O-2"), "O-2 is defined 2 times")
q("Q4 the recommendation names an option that exists", "options", OPTIONS.replace("O-1, because", "O-9, because"), "Recommendation")
q("Q5 there must be questions", "options", OPTIONS.replace("- Q-", "- "), "no questions")
D = ("--options", opts)
q("Q6 a complete decision passes, whichever option it picks", "decision", DECISION, None, *D)
q("Q7 it can't choose an option that isn't there", "decision", DECISION.replace("- O-2: only", "- O-7: only"), "O-7", *D)
q("Q8 every option is chosen or not", "decision", DECISION.replace("- O-3: not needed", ""), "O-3", *D)
q("Q9 no option is both", "decision", DECISION.replace("- O-3: not needed", "- O-3: no\n    - O-2: no"), "O-2", *D)
q("Q10 every question is answered", "decision", DECISION.replace("- Q-2: Nobody.", "- Q-2:"), "Q-2", *D)
q("Q11 success is described", "decision", DECISION.replace("A stranger can't list our links.", ""), "Success", *D)
q("Q12 the brief's placeholders don't count as a decision", "decision", DECISION.replace("Nobody.", "<answer>"), "<answer>", *D)
q("Q13 nor does choosing nothing", "decision", DECISION.replace("- O-2: only for new links", "").replace("- O-1: later", "- O-1: later\n    - O-2: no"), "Chosen", *D)
R = ("--decision", write(tmp / "decision.md", DECISION))
q("Q14 requirements that cite the decision pass", "requirements", REQS, None, *R)
q("Q15 one that cites nothing is refused", "requirements", REQS.replace(" (Q-1)", ""), "SR-2", *R)
q("Q16 one that rests on an option nobody chose is refused", "requirements", REQS.replace("(O-2)", "(O-2, O-1)"), "SR-1", *R)
q("Q17 options not chosen are listed as out of scope", "requirements", REQS.replace("- O-1 and O-3.", "- O-1."), "O-3", *R)
q("Q18 a requirement's continuation lines count", "requirements", REQS.replace("random. (O-2)", "random.\n      Hard to guess. (O-2)"), None, *R)
code, out = helper("decision_check.py", "decision", tmp / "nope.md", *D)
check("Q19 a missing file is bad input", code == 2, (code, out))

# T. threats_kept.py: an updated threat model keeps the mitigations it had
OLD = "- M-1: reject bad schemes.\n- M-2: reject user info.\n\n- **R-1: Phishing.** Unchecked.\n"
old = write(tmp / "old.md", OLD)


def t(label, text, want, *args):
    code, out = helper("threats_kept.py", old, write(tmp / "new.md", text), *args)
    check(label, code == (0 if want is None else 1) and (want is None or want in out), (code, out))


t("T1 adding a mitigation passes", OLD + "- M-3: block listed domains.\n", None, "--min-new", "1")
t("T2 dropping one is refused", OLD.replace("- M-2: reject user info.\n", "") + "- M-3: x\n", "M-2")
t("T3 rewording one silently is refused", OLD.replace("bad schemes", "some schemes"), "M-1")
t("T4 rewording one is fine if the document says so", OLD.replace("bad schemes", "some schemes")
  + "\n## Changes in this version\n\n- M-1: ftp is allowed.\n", None)
t("T5 the same id can't be used twice", OLD + "- M-2: something else.\n", "M-2 is defined 2 times")
t("T6 nothing new is refused when something is expected", OLD, "at least 1", "--min-new", "1")

# ---------------------------------------------------------------------------
# U. The ambiguous workflow
wf = ROOT / "workflows" / "urlshortener-ambiguous.yaml"
stages, agents, guard = load_workflow_from_yaml(str(wf), Path(tempfile.mkdtemp()))
eng = OrchestrationEngine(StateStore(":memory:"), stages, None, guard, workspace_dir=Path(tempfile.mkdtemp()),
                          forge=object(), people=load_people(str(wf)), baseline=load_baseline(str(wf)))
check("U1 a person makes the decision", eng.stages["decision"].executor == "human"
      and eng.stages["decision"].dependencies == ["clarify"])
check("U2 nothing but the analysis of the request runs before it", all(
    "decision" in eng._ancestors(n) for n in eng.stages if n not in ("clarify", "decision")))
check("U3 the contract and the threat model are updated in parallel, before the code",
      "threat_model_update" not in eng._ancestors("contract_change")
      and "contract_change" not in eng._ancestors("threat_model_update")
      and {"contract_change", "threat_model_update"} <= set(eng.stages["implementation"].dependencies))
check("U4 the request is one sentence", (ROOT / "workflows/requests/urlshortener-ambiguous.md").read_text().strip()
      == "Make links safer.")
check("U5 nothing in the workflow hints at an answer", not [w for w in ("blocklist", "block list", "phishing", "preview", "random", "guess", "password")
      if w in wf.read_text().lower()])
old_stages, _, _ = load_workflow_from_yaml(str(ROOT / "workflows/urlshortener-brownfield.yaml"), Path(tempfile.mkdtemp()))
check("U6 its ids can't be mistaken for the last release's", "CR-" not in wf.read_text()
      and r"\bR-\d" not in wf.read_text())

print("ALL PASS" if not failures else f"{len(failures)} FAILED: {failures}")
sys.exit(1 if failures else 0)
