"""Where stage pull requests live.

A stage with `review: pr` doesn't commit to the run's branch. Its output goes on
a branch, a pull request is opened, and the stage waits for review: approval
merges it, "changes requested" sends the review back to the agent as feedback.

Two forges implement the same interface:
- LocalForge keeps PRs in the state database, reviewed with `cli.py pr ...`.
  It needs nothing outside this machine.
- GitHubForge uses the `gh` CLI against the workspace's git remote.
"""
import json
import os
import sqlite3
import subprocess
import time
from datetime import datetime, timezone
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Protocol

from .github_app import GitHubAppAuth
from .gitrepo import GitError, RunRepo

APPROVED = "APPROVED"
CHANGES_REQUESTED = "CHANGES_REQUESTED"
COMMENTED = "COMMENTED"
REVIEW_STATES = (APPROVED, CHANGES_REQUESTED, COMMENTED)

OPEN, MERGED, CLOSED = "OPEN", "MERGED", "CLOSED"

CHECK_CONTEXT = "orchestrator/exit-gate"


def iso_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@dataclass
class Review:
    reviewer: str
    state: str  # APPROVED | CHANGES_REQUESTED | COMMENTED
    body: str
    commit: Optional[str]  # the PR head the review was made on
    submitted_at: str  # ISO-8601 UTC, so strings sort by time
    comments: List[str] = field(default_factory=list)  # inline: "path:line: text"


@dataclass
class PRStatus:
    state: str  # OPEN | MERGED | CLOSED
    head_sha: Optional[str]
    merge_sha: Optional[str]
    reviews: List[Review]
    closed_by: Optional[str] = None  # who merged or closed it


@dataclass
class PRRef:
    number: int
    url: str


class MergeConflict(RuntimeError):
    """The PR's branch conflicts with the base branch: the stage must re-run on the new base."""


class MergeBlocked(RuntimeError):
    """The forge refused the merge for another reason (branch protection, a required
    check, a transient error). The PR stays open and the merge is retried next round."""


class Forge(Protocol):
    name: str

    def sync_base(self, base: str) -> None:
        """Brings the local base branch up to date with the forge (e.g. merged PRs)."""

    def publish_base(self, base: str) -> None:
        """Makes the orchestrator's direct commits on base visible to the forge."""

    def fetch_branch(self, branch: str) -> None:
        """Updates the local branch with commits pushed to it on the forge (reviewer fixups)."""

    def push_branch(self, branch: str, new: bool = False) -> None:
        """Publishes the branch. new=True for a fresh PR, replacing any old branch of that name."""

    def open_pr(self, branch: str, base: str, title: str, body: str) -> PRRef: ...

    def request_review(self, number: int, login: str) -> None:
        """Asks someone to review the PR. Raises RuntimeError if the forge refuses, e.g. they have no access."""

    def comment(self, number: int, body: str) -> None: ...

    def set_check(self, number: int, sha: str, ok: bool, description: str) -> None: ...

    def status(self, number: int) -> PRStatus: ...

    def merge(self, number: int, message: str, stage: str, head: Optional[str] = None) -> str:
        """Merges the PR; returns the merge commit.

        With head, merges only if the PR's head is still that commit (the one that was
        checked and approved). Raises MergeConflict if the branch conflicts with the
        base, MergeBlocked if the merge was refused for any other reason.
        """

    def close(self, number: int, comment: str) -> None: ...

    def find_pr(self, branch: str) -> Optional[PRRef]:
        """The open PR from branch, if someone (e.g. the assigned developer) opened one."""

    # Issues: assignments for human stages, and reports of blocked stages.
    def open_issue(self, title: str, body: str, assignees: List[str]) -> PRRef: ...

    def comment_issue(self, number: int, body: str) -> None: ...

    def close_issue(self, number: int, comment: str) -> None: ...

    def issue_state(self, number: int) -> str:
        """OPEN or CLOSED."""


# ---------------------------------------------------------------------------
# Local forge
# ---------------------------------------------------------------------------
class LocalForge:
    """Pull requests on the run workspace's own branches, stored in the state DB."""

    name = "local"

    def __init__(self, conn: sqlite3.Connection, repo: RunRepo, run_id: str):
        self.conn = conn
        self.repo = repo
        self.run_id = run_id
        with self.conn:
            self.conn.executescript("""
                CREATE TABLE IF NOT EXISTS local_prs (
                    run_id TEXT NOT NULL,
                    number INTEGER NOT NULL,
                    branch TEXT NOT NULL,
                    base TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT,
                    state TEXT NOT NULL,
                    merge_sha TEXT,
                    closed_by TEXT,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, number)
                );
                CREATE TABLE IF NOT EXISTS local_issues (
                    run_id TEXT NOT NULL,
                    number INTEGER NOT NULL,   -- shares numbering with local_prs, as on GitHub
                    title TEXT NOT NULL,
                    body TEXT,
                    assignees TEXT,            -- comma-separated
                    state TEXT NOT NULL,
                    closed_by TEXT,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY (run_id, number)
                );
                CREATE TABLE IF NOT EXISTS local_pr_activity (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    number INTEGER NOT NULL,
                    kind TEXT NOT NULL,          -- review | review_request | comment | check (PRs and issues alike)
                    actor TEXT NOT NULL,
                    state TEXT,                  -- review state, or check success/failure
                    body TEXT,
                    commit_sha TEXT,
                    created_at TEXT NOT NULL
                );
            """)

    # -- the Forge interface -------------------------------------------------
    def sync_base(self, base: str) -> None:
        pass  # the workspace is the forge

    def publish_base(self, base: str) -> None:
        pass

    def fetch_branch(self, branch: str) -> None:
        pass

    def push_branch(self, branch: str, new: bool = False) -> None:
        pass

    def _next_number(self) -> int:
        return self.conn.execute(
            """SELECT COALESCE(MAX(number), 0) + 1 FROM (
                   SELECT number FROM local_prs WHERE run_id = ?
                   UNION ALL SELECT number FROM local_issues WHERE run_id = ?)""",
            (self.run_id, self.run_id),
        ).fetchone()[0]

    def open_pr(self, branch: str, base: str, title: str, body: str) -> PRRef:
        number = self._next_number()
        with self.conn:
            self.conn.execute(
                """INSERT INTO local_prs (run_id, number, branch, base, title, body, state, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (self.run_id, number, branch, base, title, body, OPEN, iso_now()),
            )
        return PRRef(number, self.url(number))

    def request_review(self, number: int, login: str) -> None:
        self._activity(number, "review_request", "orchestrator", None, f"Asked for a review: {login}", None)

    def comment(self, number: int, body: str, actor: str = "orchestrator") -> None:
        self._activity(number, "comment", actor, None, body, None)

    def set_check(self, number: int, sha: str, ok: bool, description: str) -> None:
        self._activity(number, "check", CHECK_CONTEXT, "success" if ok else "failure", description, sha)

    def status(self, number: int) -> PRStatus:
        pr = self.get(number)
        reviews = [
            Review(r["actor"], r["state"], r["body"] or "", r["commit_sha"], r["created_at"])
            for r in self.activity(number, kind="review")
        ]
        return PRStatus(pr["state"], self.repo.rev(pr["branch"]), pr["merge_sha"], reviews, pr["closed_by"])

    def merge(self, number: int, message: str, stage: str, head: Optional[str] = None) -> str:
        pr = self.get(number)
        if pr["state"] != OPEN:
            raise RuntimeError(f"PR #{number} is {pr['state']}")
        if head and self.repo.rev(pr["branch"]) != head:
            raise MergeBlocked(f"PR #{number}'s head moved past {head[:10]}")
        sha = self.repo.merge(head or pr["branch"], message, self.run_id, stage)
        if sha is None:
            raise MergeConflict(f"PR #{number} ({pr['branch']}) conflicts with {pr['base']}")
        self._set_state(number, MERGED, "orchestrator", merge_sha=sha)
        return sha

    def close(self, number: int, comment: str, actor: str = "orchestrator") -> None:
        if comment:
            self.comment(number, comment, actor)
        self._set_state(number, CLOSED, actor)

    def find_pr(self, branch: str) -> Optional[PRRef]:
        row = self.conn.execute(
            "SELECT number FROM local_prs WHERE run_id = ? AND branch = ? AND state = ? ORDER BY number DESC",
            (self.run_id, branch, OPEN),
        ).fetchone()
        return PRRef(row[0], self.url(row[0])) if row else None

    def open_issue(self, title: str, body: str, assignees: List[str]) -> PRRef:
        number = self._next_number()
        with self.conn:
            self.conn.execute(
                """INSERT INTO local_issues (run_id, number, title, body, assignees, state, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (self.run_id, number, title, body, ",".join(assignees), OPEN, iso_now()),
            )
        return PRRef(number, self.issue_url(number))

    def comment_issue(self, number: int, body: str, actor: str = "orchestrator") -> None:
        self._activity(number, "comment", actor, None, body, None)

    def close_issue(self, number: int, comment: str, actor: str = "orchestrator") -> None:
        if comment:
            self.comment_issue(number, comment, actor)
        with self.conn:
            self.conn.execute(
                "UPDATE local_issues SET state = ?, closed_by = ? WHERE run_id = ? AND number = ?",
                (CLOSED, actor, self.run_id, number),
            )

    def issue_state(self, number: int) -> str:
        return self.get_issue(number)["state"]

    # -- used by the CLI -----------------------------------------------------
    def url(self, number: int) -> str:
        return f"local://{self.run_id}/pull/{number}"

    def issue_url(self, number: int) -> str:
        return f"local://{self.run_id}/issues/{number}"

    def get_issue(self, number: int) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM local_issues WHERE run_id = ? AND number = ?", (self.run_id, number)
        ).fetchone()
        if row is None:
            raise KeyError(f"No issue #{number} in run {self.run_id}")
        return row

    def get(self, number: int) -> sqlite3.Row:
        row = self.conn.execute(
            "SELECT * FROM local_prs WHERE run_id = ? AND number = ?", (self.run_id, number)
        ).fetchone()
        if row is None:
            raise KeyError(f"No PR #{number} in run {self.run_id}")
        return row

    def list(self) -> List[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM local_prs WHERE run_id = ? ORDER BY number", (self.run_id,)
        ).fetchall()

    def activity(self, number: int, kind: Optional[str] = None) -> List[sqlite3.Row]:
        query = "SELECT * FROM local_pr_activity WHERE run_id = ? AND number = ?"
        params: list = [self.run_id, number]
        if kind:
            query += " AND kind = ?"
            params.append(kind)
        return self.conn.execute(query + " ORDER BY id", params).fetchall()

    def submit_review(self, number: int, reviewer: str, state: str, body: str) -> str:
        """Records a review on the PR's current head; returns that head."""
        if state not in REVIEW_STATES:
            raise ValueError(f"Review state must be one of {REVIEW_STATES}")
        pr = self.get(number)
        if pr["state"] != OPEN:
            raise RuntimeError(f"PR #{number} is {pr['state']}, not open")
        if state == CHANGES_REQUESTED and not body.strip():
            raise ValueError("Requesting changes needs a body: it's what the agent gets as feedback")
        head = self.repo.rev(pr["branch"])
        self._activity(number, "review", reviewer, state, body, head)
        return head

    def diff(self, number: int, stat: bool = False) -> str:
        pr = self.get(number)
        target = pr["merge_sha"] or pr["branch"]
        if pr["merge_sha"]:
            rng = [f"{pr['merge_sha']}^1", pr["merge_sha"]]
        else:
            rng = [f"{pr['base']}...{target}"]
        return self.repo._git("diff", *(["--stat"] if stat else []), *rng)

    # -- internals -----------------------------------------------------------
    def _activity(self, number, kind, actor, state, body, sha):
        # Strictly increasing timestamps: two reviews in the same second must still sort.
        last = self.conn.execute(
            "SELECT MAX(created_at) FROM local_pr_activity WHERE run_id = ?", (self.run_id,)
        ).fetchone()[0]
        now = iso_now()
        if last and now <= last:
            now = _bump(last)
        with self.conn:
            self.conn.execute(
                """INSERT INTO local_pr_activity
                   (run_id, number, kind, actor, state, body, commit_sha, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (self.run_id, number, kind, actor, state, body, sha, now),
            )

    def _set_state(self, number: int, state: str, actor: str, merge_sha: Optional[str] = None):
        with self.conn:
            self.conn.execute(
                "UPDATE local_prs SET state = ?, closed_by = ?, merge_sha = COALESCE(?, merge_sha) "
                "WHERE run_id = ? AND number = ?",
                (state, actor, merge_sha, self.run_id, number),
            )


def _bump(stamp: str) -> str:
    """The smallest timestamp after stamp ('...:05.000001Z' -> '...:05.000002Z')."""
    head, frac = stamp[:-1].split(".")
    return f"{head}.{int(frac) + 1:06d}Z"


# ---------------------------------------------------------------------------
# GitHub
# ---------------------------------------------------------------------------
class GitHubForge:
    """Pull requests on GitHub, through the `gh` CLI and the workspace's remote.

    The workspace must have the remote configured (`git remote add origin ...`)
    and `gh` must be authenticated. Merges use a merge commit, so the
    orchestrator's commits keep their trailers in the base branch's history.
    """

    name = "github"

    def __init__(self, repo: RunRepo, remote: str = "origin", app: Optional["GitHubAppAuth"] = None):
        self.repo = repo
        self.remote = remote
        # With a GitHub App, PRs, comments, statuses, pushes and commits are the app's
        # bot's; without one, they're whoever `gh` and git are signed in as.
        self.app = app
        if app is not None:
            repo.identity = app.identity

    def _env(self) -> Optional[Dict[str, str]]:
        return self.app.env() if self.app else None

    def _net(self, *args: str) -> str:
        """A git command that talks to the remote (fetch, push), with the app's token if set."""
        return self.repo._git(*args, env=self._env())

    def _gh(self, *args: str, input_text: Optional[str] = None) -> str:
        env = self._env()
        proc = subprocess.run(
            ["gh", *args], cwd=self.repo.root, input=input_text, capture_output=True, text=True,
            env={**os.environ, **env} if env else None,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"gh {' '.join(args[:3])} failed: {proc.stderr.strip() or proc.stdout.strip()}")
        return proc.stdout

    def sync_base(self, base: str) -> None:
        """Pulls the remote base branch: merged PRs, developers' direct pushes.

        If both sides moved (the orchestrator committed a stage while someone
        pushed), they're joined with a merge commit rather than a rebase, so the
        SHAs already recorded in lineage stay valid.
        """
        try:
            self._net("fetch", "-q", self.remote, base)
        except GitError:
            return  # the remote has no base branch yet; publish_base creates it
        remote = f"{self.remote}/{base}"
        local_sha, remote_sha = self.repo.rev(base), self.repo.rev(remote)
        if local_sha == remote_sha or self._is_ancestor(remote, base):
            return
        if self._is_ancestor(base, remote):
            self.repo._git("merge", "--ff-only", "-q", remote)
            return
        if self.repo.merge(remote, f"Merge {remote} into {base}", "-", "sync") is None:
            raise GitError(
                f"{base} and {remote} changed the same files and can't be merged automatically. "
                f"Resolve it in {self.repo.root} (git merge {remote}), then re-run."
            )

    def _is_ancestor(self, older: str, newer: str) -> bool:
        try:
            self.repo._git("merge-base", "--is-ancestor", older, newer)
            return True
        except GitError:
            return False

    def publish_base(self, base: str) -> None:
        try:
            self._net("push", "-q", self.remote, base)
        except GitError:
            # Someone pushed since we last pulled: join their work, then try once more.
            self.sync_base(base)
            self._net("push", "-q", self.remote, base)

    def fetch_branch(self, branch: str) -> None:
        try:
            self._net("fetch", "-q", self.remote, f"+{branch}:{branch}")
        except GitError:
            pass  # not pushed yet

    def push_branch(self, branch: str, new: bool = False) -> None:
        self._net("push", "-q", "-u", *(["--force"] if new else []), self.remote, branch)

    def open_pr(self, branch: str, base: str, title: str, body: str) -> PRRef:
        url = self._gh(
            "pr", "create", "--base", base, "--head", branch, "--title", title, "--body-file", "-",
            input_text=body,
        ).strip().splitlines()[-1]
        return PRRef(int(url.rstrip("/").rsplit("/", 1)[-1]), url)

    def request_review(self, number: int, login: str) -> None:
        # The REST API, not `gh pr edit --add-reviewer`, which also reads the organization's teams.
        self._gh(
            "api", "-X", "POST", f"repos/{{owner}}/{{repo}}/pulls/{number}/requested_reviewers",
            "-f", f"reviewers[]={login}",
        )

    def comment(self, number: int, body: str) -> None:
        self._gh("pr", "comment", str(number), "--body-file", "-", input_text=body)

    def set_check(self, number: int, sha: str, ok: bool, description: str) -> None:
        self._gh(
            "api", "-X", "POST", f"repos/{{owner}}/{{repo}}/statuses/{sha}",
            "-f", f"state={'success' if ok else 'failure'}",
            "-f", f"context={CHECK_CONTEXT}",
            "-f", f"description={description[:140]}",
        )

    def status(self, number: int) -> PRStatus:
        pr = json.loads(self._gh("pr", "view", str(number), "--json", "state,headRefOid,mergeCommit,mergedBy"))
        raw_reviews = json.loads(self._gh("api", f"repos/{{owner}}/{{repo}}/pulls/{number}/reviews", "--paginate"))
        raw_comments = json.loads(self._gh("api", f"repos/{{owner}}/{{repo}}/pulls/{number}/comments", "--paginate"))
        inline: dict = {}
        for c in raw_comments:
            line = c.get("line") or c.get("original_line") or "?"
            inline.setdefault(c.get("pull_request_review_id"), []).append(f"{c['path']}:{line}: {c['body']}")
        reviews = [
            Review(
                reviewer=r["user"]["login"],
                state=r["state"],
                body=r.get("body") or "",
                commit=r.get("commit_id"),
                submitted_at=r.get("submitted_at") or "",
                comments=inline.get(r["id"], []),
            )
            for r in raw_reviews
            if r["state"] in REVIEW_STATES
        ]
        merged_by = (pr.get("mergedBy") or {}).get("login")
        merge_sha = (pr.get("mergeCommit") or {}).get("oid")
        return PRStatus(pr["state"], pr.get("headRefOid"), merge_sha, reviews, merged_by)

    def merge(self, number: int, message: str, stage: str, head: Optional[str] = None) -> str:
        match = ["--match-head-commit", head] if head else []
        for attempt in range(2):
            try:
                self._gh("pr", "merge", str(number), "--merge", "--subject", message.splitlines()[0], *match)
                break
            except RuntimeError as err:
                # Only a real conflict means the stage must re-run. GitHub also refuses
                # merges for branch protection, pending checks, and races such as
                # "Base branch was modified" right after a push; those keep the PR.
                if self._mergeable(number) == "CONFLICTING":
                    raise MergeConflict(str(err)) from err
                if attempt == 1:
                    raise MergeBlocked(str(err)) from err
                time.sleep(3)
        status = self.status(number)
        if status.state != MERGED or not status.merge_sha:
            raise MergeBlocked(f"PR #{number} did not merge (state {status.state})")
        return status.merge_sha

    def _mergeable(self, number: int) -> str:
        """MERGEABLE, CONFLICTING, or UNKNOWN (GitHub hasn't computed it yet)."""
        try:
            return json.loads(self._gh("pr", "view", str(number), "--json", "mergeable"))["mergeable"]
        except (RuntimeError, ValueError, KeyError):
            return "UNKNOWN"

    def close(self, number: int, comment: str) -> None:
        args = ["pr", "close", str(number)]
        if comment:
            args += ["--comment", comment]
        self._gh(*args)

    def find_pr(self, branch: str) -> Optional[PRRef]:
        prs = json.loads(self._gh("pr", "list", "--head", branch, "--state", "open", "--json", "number,url"))
        return PRRef(prs[0]["number"], prs[0]["url"]) if prs else None

    def open_issue(self, title: str, body: str, assignees: List[str]) -> PRRef:
        args = ["issue", "create", "--title", title, "--body-file", "-"]
        for login in assignees:
            args += ["--assignee", login]
        url = self._gh(*args, input_text=body).strip().splitlines()[-1]
        return PRRef(int(url.rstrip("/").rsplit("/", 1)[-1]), url)

    def comment_issue(self, number: int, body: str) -> None:
        self._gh("issue", "comment", str(number), "--body-file", "-", input_text=body)

    def close_issue(self, number: int, comment: str) -> None:
        args = ["issue", "close", str(number)]
        if comment:
            args += ["--comment", comment]
        self._gh(*args)

    def issue_state(self, number: int) -> str:
        return json.loads(self._gh("issue", "view", str(number), "--json", "state"))["state"]


def make_forge(config: dict, conn: sqlite3.Connection, workspace_dir: Path, run_id: str) -> Forge:
    kind = config.get("forge", "local")
    repo = RunRepo(workspace_dir)
    if kind == "local":
        return LocalForge(conn, repo, run_id)
    if kind == "github":
        remote = config.get("remote", "origin")
        app = None
        if config.get("github_app"):
            app = GitHubAppAuth(config["github_app"], lambda: repo._git("remote", "get-url", remote).strip())
        return GitHubForge(repo, remote, app)
    raise ValueError(f"Unknown forge '{kind}' (expected 'local' or 'github')")
