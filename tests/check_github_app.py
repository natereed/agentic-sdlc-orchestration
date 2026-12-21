"""Checks acting as a GitHub App: JWTs, installation tokens, the bot identity, and
handing the token to gh and git without exposing it.

A local HTTP server stands in for the GitHub API and verifies each JWT's signature
with the app's public key (openssl), the way GitHub does.
"""
import asyncio
import base64
import json
import os
import subprocess
import sys
import tempfile
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from orchestrator.engine import ApprovalRefused, OrchestrationEngine
from orchestrator.forge import GitHubForge, LocalForge, make_forge
from orchestrator.github_app import GitHubAppAuth, GitHubAppError, parse_remote
from orchestrator.gitrepo import GitError, RunRepo
from orchestrator.loader import load_people, load_review_config, load_workflow_from_yaml
from orchestrator.state import StateStore

failures = []


def check(label, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + label + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(label)


tmp = Path(tempfile.mkdtemp())
key, pub, other_key = tmp / "app.pem", tmp / "app.pub", tmp / "other.pem"
for k in (key, other_key):
    subprocess.run(["openssl", "genrsa", "-out", str(k), "2048"], capture_output=True, check=True)
subprocess.run(["openssl", "rsa", "-in", str(key), "-pubout", "-out", str(pub)], capture_output=True, check=True)


def b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


class Api(BaseHTTPRequestHandler):
    calls = []
    jwts = []
    token_n = 0
    expires_in = 3600
    now = None

    def log_message(self, *a):
        pass

    def _send(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(data)

    def _jwt_ok(self):
        auth = self.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return False
        token = auth[7:]
        Api.jwts.append(token)
        head, claims, sig = token.split(".")
        sigfile = Path(tempfile.mkstemp()[1])
        sigfile.write_bytes(b64d(sig))
        proc = subprocess.run(["openssl", "dgst", "-sha256", "-verify", str(pub), "-signature", str(sigfile)],
                              input=f"{head}.{claims}".encode(), capture_output=True)
        return proc.returncode == 0

    def do_GET(self):
        Api.calls.append(("GET", self.path, self.headers.get("User-Agent")))
        if self.path == "/repos/acme/ws/installation":
            return self._send(200, {"id": 42}) if self._jwt_ok() else self._send(401, {"message": "A JSON web token could not be decoded"})
        if self.path == "/app":
            return self._send(200, {"slug": "orch-bot"}) if self._jwt_ok() else self._send(401, {"message": "bad"})
        if self.path == "/users/orch-bot%5Bbot%5D":
            ok = self.headers.get("Authorization", "").startswith("token ghs_")
            return self._send(200, {"id": 41898282, "login": "orch-bot[bot]"}) if ok else self._send(401, {"message": "bad"})
        self._send(404, {"message": "Not Found"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length) or b"{}")
        Api.calls.append(("POST", self.path, body))
        if self.path.startswith("/app/installations/") and self.path.endswith("/access_tokens"):
            if not self._jwt_ok():
                return self._send(401, {"message": "A JSON web token could not be decoded"})
            Api.token_n += 1
            exp = datetime.fromtimestamp(Api.now() + Api.expires_in, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            return self._send(201, {"token": f"ghs_test{Api.token_n}", "expires_at": exp})
        self._send(404, {"message": "Not Found"})


server = ThreadingHTTPServer(("127.0.0.1", 0), Api)
threading.Thread(target=server.serve_forever, daemon=True).start()
API = f"http://127.0.0.1:{server.server_port}"


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t

clock = Clock()
Api.now = clock


def auth(**over):
    cfg = {"app_id": 99, "private_key": str(key), "api_url": API, **over}
    return GitHubAppAuth(cfg, lambda: "git@github.com:acme/ws.git", clock=clock)

# ---------------------------------------------------------------------------
# P. Remote URLs
cases = {
    "https://github.com/acme/ws.git": ("github.com", "acme", "ws"),
    "https://github.com/acme/ws": ("github.com", "acme", "ws"),
    "https://user@github.com/acme/ws.git": ("github.com", "acme", "ws"),
    "git@github.com:acme/ws.git": ("github.com", "acme", "ws"),
    "ssh://git@github.com/acme/ws.git": ("github.com", "acme", "ws"),
    "https://ghe.example.com/team/svc.git": ("ghe.example.com", "team", "svc"),
}
check("P1 remote URLs parse", all(parse_remote(u) == want for u, want in cases.items()),
      {u: parse_remote(u) for u in cases})
try:
    parse_remote("/tmp/some/dir")
    check("P2 a non-GitHub remote is refused", False)
except GitHubAppError as err:
    check("P2 a non-GitHub remote is refused", "Not a GitHub repository URL" in str(err))
check("P3 API URL: github.com and Enterprise", GitHubAppAuth({"app_id": 1, "private_key": "k"}, lambda: "https://github.com/a/b").api_url
      == "https://api.github.com" and GitHubAppAuth({"app_id": 1, "private_key": "k"}, lambda: "https://ghe.example.com/a/b").api_url
      == "https://ghe.example.com/api/v3")

# ---------------------------------------------------------------------------
# J. The JWT
a = auth()
jwt = a.jwt()
head, claims, sig = jwt.split(".")
c = json.loads(b64d(claims))
check("J1 header RS256", json.loads(b64d(head)) == {"alg": "RS256", "typ": "JWT"})
check("J1 claims: issuer, issued a minute ago, 10 minutes' validity",
      c["iss"] == "99" and c["iat"] == clock.t - 60 and c["exp"] - c["iat"] == 600, c)
check("J2 client_id is used as the issuer when given", json.loads(b64d(auth(client_id="Iv23liABC").jwt().split(".")[1]))["iss"] == "Iv23liABC")

# ---------------------------------------------------------------------------
# T. Installation tokens
Api.calls.clear()
tok = a.token()
check("T1 a token is minted", tok == "ghs_test1", tok)
check("T1 the installation is looked up from the repository, and every JWT verifies",
      [c[:2] for c in Api.calls] == [("GET", "/repos/acme/ws/installation"), ("POST", "/app/installations/42/access_tokens")])
check("T1 the token is limited to this repository", Api.calls[-1][2] == {"repositories": ["ws"]}, Api.calls[-1])
check("T1 requests name the client, not a person", all(c[2] == "sdlc-orchestrator" for c in Api.calls if c[0] == "GET"))
check("T2 the token is reused while it's fresh", a.token() == "ghs_test1" and Api.token_n == 1)
clock.t += 3600 - 200
check("T3 renewed five minutes before it expires", a.token() == "ghs_test2" and Api.token_n == 2)
Api.calls.clear()
b = auth(installation_id=42)
b.token()
check("T4 a configured installation id skips the lookup", [c[1] for c in Api.calls] == ["/app/installations/42/access_tokens"])

# ---------------------------------------------------------------------------
# I. Identity
check("I1 the bot's git identity", a.identity() == ("orch-bot[bot]", "41898282+orch-bot[bot]@users.noreply.github.com"),
      a.identity())

# ---------------------------------------------------------------------------
# E. The environment for gh and git
env = a.env()
check("E1 gh gets the token as GH_TOKEN", env["GH_TOKEN"] == a.token())


def git_config(*args, extra=None):
    return subprocess.run(["git", "config", *args], capture_output=True, text=True,
                          env={**os.environ, **env, **(extra or {})}).stdout.strip().splitlines()

header = git_config("--get-all", "http.https://github.com/.extraheader")
expected = "AUTHORIZATION: basic " + base64.b64encode(f"x-access-token:{a.token()}".encode()).decode()
check("E2 git gets the token as an Authorization header, through the environment", header == [expected], header)
check("E2 ssh remotes are rewritten to https", git_config("--get-all", "url.https://github.com/.insteadof")
      == ["git@github.com:", "ssh://git@github.com/"])
helpers = subprocess.run(["git", "config", "--get-all", "credential.helper"], capture_output=True, text=True,
                         env={**os.environ, **env}).stdout.split("\n")[:-1]
# An empty value, last, resets the list: a person's stored credentials aren't used.
check("E2 a person's credential helper isn't used", helpers[-1:] == [""], helpers)
os.environ["GIT_CONFIG_COUNT"] = "1"
os.environ["GIT_CONFIG_KEY_0"], os.environ["GIT_CONFIG_VALUE_0"] = "user.signingkey", "ABC"
env = a.env()
check("E3 existing GIT_CONFIG_* settings are kept", env["GIT_CONFIG_COUNT"] == "5" and "GIT_CONFIG_KEY_0" not in env
      and git_config("--get", "user.signingkey") == ["ABC"])
for k in ("GIT_CONFIG_COUNT", "GIT_CONFIG_KEY_0", "GIT_CONFIG_VALUE_0"):
    del os.environ[k]
ghe = GitHubAppAuth({"app_id": 99, "private_key": str(key), "api_url": API, "installation_id": 42},
                    lambda: "https://ghe.example.com/acme/ws.git", clock=clock)
e = ghe.env()
check("E4 Enterprise: GH_ENTERPRISE_TOKEN and GH_HOST", e.get("GH_HOST") == "ghe.example.com" and "GH_TOKEN" not in e
      and e["GH_ENTERPRISE_TOKEN"].startswith("ghs_"))

# ---------------------------------------------------------------------------
# X. Errors
bad = auth(private_key=str(other_key))
try:
    bad.token()
    check("X1 a wrong key is reported", False)
except GitHubAppError as err:
    check("X1 a wrong key is reported", "returned 401: A JSON web token could not be decoded" in str(err)
          and Api.jwts[-1] not in str(err), err)
try:
    auth(private_key=str(tmp / "missing.pem")).token()
    check("X2 a missing key file is reported", False)
except GitHubAppError as err:
    check("X2 a missing key file is reported", "private key not found" in str(err), err)
dead = GitHubAppAuth({"app_id": 99, "private_key": str(key), "api_url": "http://127.0.0.1:9"}, lambda: "https://github.com/a/b")
try:
    dead.token()
    check("X3 an unreachable API is reported", False)
except GitHubAppError as err:
    check("X3 an unreachable API is reported", "failed:" in str(err), err)

# ---------------------------------------------------------------------------
# L. Loading
def review_err(review):
    w = Path(tempfile.mkdtemp()) / "wf.yaml"
    w.write_text(json.dumps({"workflow": {"review": review}, "stages": []}))
    try:
        return load_review_config(str(w))
    except ValueError as err:
        return str(err)

check("L1 needs forge: github", "needs forge: github" in str(review_err({"forge": "local", "github_app": {"app_id": 1, "private_key": "k"}})))
check("L2 unknown settings", "unknown settings ['key']" in str(review_err({"forge": "github", "github_app": {"app_id": 1, "key": "k"}})))
check("L3 needs a private key", "needs private_key" in str(review_err({"forge": "github", "github_app": {"app_id": 1}})))
check("L4 needs an app id", "needs app_id" in str(review_err({"forge": "github", "github_app": {"private_key": "k"}})))
ok = review_err({"forge": "github", "github_app": {"app_id": 1, "private_key": "k"}})
check("L5 a valid config loads", isinstance(ok, dict) and ok["github_app"]["app_id"] == 1, ok)

# ---------------------------------------------------------------------------
# F. The forge and engine act as the app
bindir = Path(tempfile.mkdtemp())
record = bindir / "gh-calls"
(bindir / "gh").write_text(f'#!/bin/sh\nprintf "%s\\n%s\\n" "$GH_TOKEN" "$*" >> {record}\ncat > /dev/null\n')
(bindir / "gh").chmod(0o755)
os.environ["PATH"] = f"{bindir}:{os.environ['PATH']}"

ws = tmp / "ws"
origin = tmp / "origin.git"
subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True)
repo = RunRepo(ws)
repo.ensure("r")
repo._git("remote", "add", "origin", str(origin))
app = GitHubAppAuth({"app_id": 99, "private_key": str(key), "api_url": API, "installation_id": 42},
                    lambda: "https://github.com/acme/ws.git", clock=clock)
forge = GitHubForge(repo, "origin", app)
forge.comment(7, "hello")
lines = record.read_text().splitlines()
check("F1 gh runs with the app's token, not in its arguments", lines[0] == app.token()
      and lines[1] == "pr comment 7 --body-file -" and app.token() not in lines[1], lines)
(ws / "a.md").write_text("x\n")
repo.commit(["a.md"], "Add a", "r", "a")
forge.publish_base("main")
log = subprocess.run(["git", "-C", str(origin), "log", "-1", "--format=%an|%ae"], capture_output=True, text=True).stdout.strip()
check("F2 commits are the bot's, and push with the app's environment",
      log == "orch-bot[bot]|41898282+orch-bot[bot]@users.noreply.github.com", log)
forge.remote = "nowhere"
try:
    forge.push_branch("main")
    check("F3 a failed push doesn't reveal the token", False)
except GitError as err:
    check("F3 a failed push doesn't reveal the token", app.token() not in str(err)
          and base64.b64encode(f"x-access-token:{app.token()}".encode()).decode() not in str(err), err)

cfg_ws = tmp / "ws2"
RunRepo(cfg_ws).ensure("r2")
RunRepo(cfg_ws)._git("remote", "add", "origin", "git@github.com:acme/ws.git")
Api.calls.clear()
built = make_forge({"forge": "github", "remote": "origin",
                    "github_app": {"app_id": 99, "private_key": str(key), "api_url": API}},
                   None, cfg_ws, "r2")
check("F4 make_forge builds the app without calling GitHub", isinstance(built.app, GitHubAppAuth) and Api.calls == []
      and built.app.target == ("github.com", "acme", "ws"))

# The engine commits as the app too; separation of duties still recognises the
# orchestrator's request commits by their trailer, not by author.
PEOPLE = """
workflow:
  people:
    pat:  {roles: [release-manager], emails: [pat@example.com]}
    dana: {roles: [release-manager], emails: [dana@example.com]}
stages:
  - id: release
    artifact: release.md
    requires_hitl: true
    approval: {roles: [release-manager], separate_from: [requester]}
"""
w = tmp / "people.yaml"
w.write_text(PEOPLE)
ws3 = tmp / "ws3"
ws3.mkdir()
(ws3 / "request.md").write_text("ship it\n")
stages, _, guard = load_workflow_from_yaml(str(w), ws3)
store = StateStore(str(tmp / "s3.db"))
local = LocalForge(store.conn, RunRepo(ws3), "r")
local.repo.identity = app.identity


async def reply(spec, ctx, fb, staging):
    return "release notes", "r"

eng = OrchestrationEngine(store, stages, reply, guard, workspace_dir=ws3, forge=local, blocked_issues=False,
                          people=load_people(str(w)))
asyncio.run(eng.run("r", requested_by="pat@example.com"))
author = RunRepo(ws3)._git("log", "-1", "--format=%ae").strip()
check("F5 the engine's own commits are the bot's", author == "41898282+orch-bot[bot]@users.noreply.github.com", author)
lineage = store.conn.execute("SELECT author FROM decision_lineage WHERE node_id = 'release'").fetchone()[0]
check("F5 lineage names the bot as the author", lineage == "orch-bot[bot] <41898282+orch-bot[bot]@users.noreply.github.com>", lineage)
try:
    eng.approve_node("r", "release", "pat")
    check("F6 the requester is still recognised with a bot identity", False)
except ApprovalRefused as err:
    check("F6 the requester is still recognised with a bot identity", "pat wrote or changed the run's request" in str(err), err)
check("F6 ...and someone else may approve", eng.approve_node("r", "release", "dana") is None)

server.shutdown()
print("\nALL PASS" if not failures else f"\n{len(failures)} FAILED: {failures}")
