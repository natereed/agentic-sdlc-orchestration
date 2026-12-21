"""Acting on GitHub as a GitHub App: PRs, comments and commits by `<app>[bot]`.

workflow:
  review:
    forge: github
    github_app:
      app_id: 123456                      # or client_id: Iv23li...
      private_key: ~/.config/sdlc-orchestrator/app.pem   # never inside a repository
      installation_id: 7654321            # optional: looked up from the repository

The app's private key signs a short-lived JWT (RS256, by `openssl`, so there are
no extra Python dependencies), which is exchanged for an installation token
limited to the one repository. Tokens last an hour and are renewed five minutes
before they expire.

The token is handed to `gh` (GH_TOKEN) and `git` (an Authorization header set
through GIT_CONFIG_* environment variables) only through the environment: it
never appears in a command line, an error message or the audit log.
"""
import base64
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

APP_KEYS = ("app_id", "client_id", "private_key", "installation_id", "api_url")
KEY_ENV = "ORCHESTRATOR_GITHUB_APP_KEY"  # overrides private_key: a path to the PEM file
REFRESH_BEFORE = 300  # seconds before expiry to fetch a new token
USER_AGENT = "sdlc-orchestrator"

_REMOTE_RE = re.compile(
    r"^(?:https?://(?:[^@/]+@)?(?P<h1>[^/:]+)(?::\d+)?/|(?:ssh://)?git@(?P<h2>[^:/]+)[:/])"
    r"(?P<owner>[^/]+)/(?P<repo>[^/]+?)(?:\.git)?/?$"
)


class GitHubAppError(RuntimeError):
    pass


def parse_remote(url: str) -> Tuple[str, str, str]:
    """(host, owner, repo) from an https or ssh GitHub remote URL."""
    match = _REMOTE_RE.match(url.strip())
    if not match:
        raise GitHubAppError(f"Not a GitHub repository URL: {url!r}")
    return match.group("h1") or match.group("h2"), match.group("owner"), match.group("repo")


def validate_app_config(cfg) -> dict:
    """The `review.github_app` settings, checked."""
    if not isinstance(cfg, dict):
        raise ValueError("workflow.review.github_app must be a mapping")
    unknown = sorted(set(cfg) - set(APP_KEYS))
    if unknown:
        raise ValueError(f"workflow.review.github_app: unknown settings {unknown}; use {list(APP_KEYS)}")
    if not (cfg.get("app_id") or cfg.get("client_id")):
        raise ValueError("workflow.review.github_app needs app_id (or client_id)")
    if not (cfg.get("private_key") or os.environ.get(KEY_ENV)):
        raise ValueError(f"workflow.review.github_app needs private_key: the path to the app's .pem file "
                         f"(or set {KEY_ENV})")
    if cfg.get("installation_id") is not None and not str(cfg["installation_id"]).isdigit():
        raise ValueError("workflow.review.github_app.installation_id must be a number")
    return dict(cfg)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


class GitHubAppAuth:
    """Installation tokens and the bot identity for one repository."""

    def __init__(
        self,
        config: dict,
        repo_url: Callable[[], str],
        clock: Callable[[], float] = time.time,
        opener: Optional[Callable] = None,
    ):
        self.issuer = str(config.get("client_id") or config["app_id"])
        key = os.environ.get(KEY_ENV) or config["private_key"]
        self.key_file = Path(os.path.expanduser(str(key)))
        self.installation_id = config.get("installation_id")
        self._api_url = config.get("api_url")
        self._repo_url = repo_url  # the workspace's remote URL, read when first needed
        self.clock = clock
        self._open = opener or urllib.request.urlopen
        self._token: Optional[str] = None
        self._expires = 0.0
        self._identity: Optional[Tuple[str, str]] = None
        self._target: Optional[Tuple[str, str, str]] = None

    # -- where -------------------------------------------------------------
    @property
    def target(self) -> Tuple[str, str, str]:
        if self._target is None:
            self._target = parse_remote(self._repo_url())
        return self._target

    @property
    def api_url(self) -> str:
        if self._api_url:
            return self._api_url.rstrip("/")
        host = self.target[0]
        return "https://api.github.com" if host == "github.com" else f"https://{host}/api/v3"

    # -- JWT and tokens ------------------------------------------------------
    def jwt(self) -> str:
        """A JWT signed with the app's key, valid for 9 minutes (GitHub allows 10)."""
        if not self.key_file.is_file():
            raise GitHubAppError(f"GitHub App private key not found: {self.key_file}")
        now = int(self.clock())
        header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode())
        claims = _b64url(json.dumps({"iat": now - 60, "exp": now + 540, "iss": self.issuer},
                                    separators=(",", ":")).encode())
        signing_input = f"{header}.{claims}".encode("ascii")
        try:
            proc = subprocess.run(["openssl", "dgst", "-sha256", "-sign", str(self.key_file)],
                                  input=signing_input, capture_output=True)
        except FileNotFoundError as err:
            raise GitHubAppError("openssl is needed to sign GitHub App tokens") from err
        if proc.returncode != 0:
            raise GitHubAppError(f"Couldn't sign with {self.key_file}: {proc.stderr.decode().strip()[:200]}")
        return f"{header}.{claims}.{_b64url(proc.stdout)}"

    def _request(self, method: str, path: str, auth: str, body: Optional[dict] = None) -> dict:
        req = urllib.request.Request(
            self.api_url + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": auth,
                "User-Agent": USER_AGENT,
                "X-GitHub-Api-Version": "2022-11-28",
                **({"Content-Type": "application/json"} if body is not None else {}),
            },
        )
        try:
            with self._open(req, timeout=30) as resp:
                return json.loads(resp.read().decode() or "{}")
        except urllib.error.HTTPError as err:
            try:
                detail = json.loads(err.read().decode()).get("message", "")
            except (ValueError, AttributeError):
                detail = ""
            raise GitHubAppError(f"GitHub API {method} {path} returned {err.code}: {detail}".rstrip(": ")) from None
        except urllib.error.URLError as err:
            raise GitHubAppError(f"GitHub API {method} {path} failed: {err.reason}") from None

    def token(self) -> str:
        """An installation token for the repository, renewed before it expires."""
        if self._token and self.clock() < self._expires - REFRESH_BEFORE:
            return self._token
        bearer = f"Bearer {self.jwt()}"
        _, owner, repo = self.target
        if not self.installation_id:
            self.installation_id = self._request("GET", f"/repos/{owner}/{repo}/installation", bearer)["id"]
        data = self._request("POST", f"/app/installations/{self.installation_id}/access_tokens", bearer,
                             body={"repositories": [repo]})  # only this repository
        self._token = data["token"]
        self._expires = datetime.fromisoformat(data["expires_at"].replace("Z", "+00:00")).timestamp()
        return self._token

    def identity(self) -> Tuple[str, str]:
        """The bot's git identity: commits by it link to `<slug>[bot]` on GitHub."""
        if self._identity is None:
            slug = self._request("GET", "/app", f"Bearer {self.jwt()}")["slug"]
            login = f"{slug}[bot]"
            user = self._request("GET", f"/users/{urllib.parse.quote(login)}", f"token {self.token()}")
            host = self.target[0]
            domain = "users.noreply.github.com" if host == "github.com" else f"users.noreply.{host}"
            self._identity = (login, f"{user['id']}+{login}@{domain}")
        return self._identity

    # -- handing the token to gh and git -------------------------------------
    def env(self) -> Dict[str, str]:
        """Environment for `gh` and network `git` commands, carrying a current token."""
        token = self.token()
        host = self.target[0]
        basic = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        config = [
            (f"http.https://{host}/.extraheader", f"AUTHORIZATION: basic {basic}"),
            # ssh remotes go over https with the token, so pushes are the app's too
            (f"url.https://{host}/.insteadOf", f"git@{host}:"),
            (f"url.https://{host}/.insteadOf", f"ssh://git@{host}/"),
            ("credential.helper", ""),  # don't fall back to a person's stored credentials
        ]
        start = int(os.environ.get("GIT_CONFIG_COUNT", "0") or 0)
        env = {"GIT_CONFIG_COUNT": str(start + len(config)), "GIT_TERMINAL_PROMPT": "0"}
        for i, (key, value) in enumerate(config, start):
            env[f"GIT_CONFIG_KEY_{i}"] = key
            env[f"GIT_CONFIG_VALUE_{i}"] = value
        if host == "github.com":
            env["GH_TOKEN"] = token
        else:
            env.update({"GH_ENTERPRISE_TOKEN": token, "GH_HOST": host})
        return env
