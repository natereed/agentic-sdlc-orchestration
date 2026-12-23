"""Git history for a run's workspace.

Every accepted stage output is a commit made by the orchestrator. Any other
commit that touches an artifact is a developer's change (a merged PR, a hand
fix): the engine records it, with its author, as an external change.
"""
import io
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

ORCHESTRATOR_NAME = "SDLC Orchestrator"
ORCHESTRATOR_EMAIL = "orchestrator@localhost"
STAGE_TRAILER = "Orchestrator-Stage"
RUN_TRAILER = "Orchestrator-Run"
# '<seq>:<hash>' of the run's audit chain when the commit was made: git history
# (pushed elsewhere) then vouches for the log up to that event.
AUDIT_TRAILER = "Orchestrator-Audit"

# Staging, blocked-file copies and promote's swap folders live inside the
# workspace but are never part of an artifact's history.
WORKSPACE_GITIGNORE = """\
.staging/
.blocked/
.*.incoming/
.*.previous/
__pycache__/
*.py[cod]
"""

# "Fix X (#42)" from a squash merge, or "Merge pull request #42 from ...".
PR_RE = re.compile(r"\(#(\d+)\)|[Pp]ull request #(\d+)")

_FIELD, _RECORD = "\x1f", "\x1e"


class GitError(RuntimeError):
    pass


@dataclass
class Commit:
    sha: str
    author_name: str
    author_email: str
    subject: str
    pr: Optional[int] = None

    @property
    def author(self) -> str:
        return f"{self.author_name} <{self.author_email}>"

    def describe(self) -> str:
        pr = f" (PR #{self.pr})" if self.pr else ""
        return f"{self.sha[:10]} by {self.author}: {self.subject}{pr}"

    def to_dict(self) -> Dict[str, object]:
        return asdict(self)


class RunRepo:
    def __init__(self, root: Path):
        self.root = Path(root)
        # Set by the engine: returns the audit chain head to anchor in each commit.
        self.audit_anchor: Optional[Callable[[], Optional[str]]] = None
        # (name, email) the orchestrator commits as; a GitHub App sets its bot's.
        self.identity: Callable[[], Tuple[str, str]] = lambda: (ORCHESTRATOR_NAME, ORCHESTRATOR_EMAIL)

    def _git(
        self, *args: str, input_text: Optional[str] = None, cwd: Optional[Path] = None,
        env: Optional[Dict[str, str]] = None,
    ) -> str:
        """Runs git. env adds variables (credentials go there, never in args: args appear in errors)."""
        proc = subprocess.run(
            # The orchestrator's own commits must not depend on the user's git
            # config: no signing prompts, no hooks.
            ["git", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
            cwd=cwd or self.root,
            input=input_text,
            capture_output=True,
            text=True,
            env={**os.environ, **env} if env else None,
        )
        if proc.returncode != 0:
            raise GitError(f"git {' '.join(args)} failed: {proc.stderr.strip() or proc.stdout.strip()}")
        return proc.stdout

    def ensure(self, run_id: str):
        """Makes the workspace a repository, adopting any files already in it."""
        self.root.mkdir(parents=True, exist_ok=True)
        if not (self.root / ".git").exists():
            self._git("init", "-q", "-b", "main")
        ignore = self.root / ".gitignore"
        if not ignore.exists():
            ignore.write_text(WORKSPACE_GITIGNORE, encoding="utf-8")
        if self.head() is None:
            self._git("add", "-A")
            self._commit(
                "Start run workspace",
                run_id,
                "workspace",
                extra=["--allow-empty"],
            )

    def head(self) -> Optional[str]:
        try:
            return self._git("rev-parse", "--verify", "-q", "HEAD").strip() or None
        except GitError:
            return None

    def is_ancestor(self, older: str, newer: str) -> bool:
        """True if older is newer or one of its ancestors."""
        proc = subprocess.run(
            ["git", "merge-base", "--is-ancestor", older, newer], cwd=self.root, capture_output=True,
        )
        return proc.returncode == 0

    def has_commit(self, sha: str) -> bool:
        try:
            self._git("cat-file", "-e", f"{sha}^{{commit}}")
            return True
        except GitError:
            return False

    def dirty(self, paths: Iterable[str]) -> List[str]:
        """Uncommitted changes (including new files) under paths, relative to the root."""
        paths = list(paths)
        if not paths:
            return []
        out = self._git("status", "--porcelain=v1", "-z", "--untracked-files=all", "--", *paths)
        entries = out.split("\0")
        found, i = [], 0
        while i < len(entries):
            entry = entries[i]
            i += 1
            if not entry:
                continue
            status, path = entry[:2], entry[3:]
            found.append(path)
            if status[0] in "RC":  # a rename's source path follows as its own entry
                i += 1
        return sorted(set(found))

    def commit(self, paths: Iterable[str], message: str, run_id: str, stage: str) -> Optional[str]:
        """Commits paths (only) as the orchestrator. Returns the SHA, or None if nothing changed."""
        known = [p for p in paths if (self.root / p).exists() or self._git("ls-files", "--", p).strip()]
        if not known:
            return None
        self._git("add", "-A", "--", *known)
        if not self._git("diff", "--cached", "--name-only", "--", *known).strip():
            return None
        return self._commit(message, run_id, stage, extra=["--", *known])

    def _message(self, message: str, run_id: str, stage: str) -> str:
        trailers = f"{RUN_TRAILER}: {run_id}\n{STAGE_TRAILER}: {stage}\n"
        anchor = self.audit_anchor() if self.audit_anchor else None
        if anchor:
            trailers += f"{AUDIT_TRAILER}: {anchor}\n"
        return f"{message}\n\n{trailers}"

    def audit_anchors(self, run_id: str) -> List[Tuple[str, int, str]]:
        """(commit, seq, hash) for the run's commits, on any branch, with an Orchestrator-Audit trailer.

        A run on an existing codebase also has the commits of the runs that built it, which anchor their own logs.
        """
        if self.head() is None or not (self.root / ".git").exists():
            return []
        out = self._git("log", "--all", "--format=" + _FIELD.join([
            "%H", *(f"%(trailers:key={key},valueonly,separator=%x2C)" for key in (RUN_TRAILER, AUDIT_TRAILER))]) + _RECORD)
        anchors = []
        for record in out.split(_RECORD):
            record = record.strip("\n")
            if not record or _FIELD not in record:
                continue
            sha, run, value = record.split(_FIELD)
            if run.strip() != run_id:
                continue
            for item in filter(None, (v.strip() for v in value.split(","))):
                seq, _, digest = item.partition(":")
                if seq.isdigit() and digest:
                    anchors.append((sha, int(seq), digest))
        return anchors

    def _identity(self) -> List[str]:
        name, email = self.identity()
        return ["-c", f"user.name={name}", "-c", f"user.email={email}"]

    def author(self) -> str:
        """'name <email>' of the orchestrator's commits."""
        name, email = self.identity()
        return f"{name} <{email}>"

    def _commit(
        self, message: str, run_id: str, stage: str, extra: List[str], cwd: Optional[Path] = None
    ) -> str:
        self._git(
            *self._identity(), "commit", "-q", "-F", "-", *extra,
            input_text=self._message(message, run_id, stage), cwd=cwd,
        )
        return self._git("rev-parse", "HEAD", cwd=cwd).strip()

    # -- branches, for stages delivered as pull requests ---------------------

    def current_branch(self) -> str:
        return self._git("symbolic-ref", "--short", "HEAD").strip()

    def rev(self, ref: str) -> Optional[str]:
        try:
            return self._git("rev-parse", "--verify", "-q", f"{ref}^{{commit}}").strip() or None
        except GitError:
            return None

    def has_path(self, ref: str, path: str) -> bool:
        """Is path a file or folder in ref's tree?"""
        try:
            self._git("cat-file", "-e", f"{ref}:{path}")
            return True
        except GitError:
            return False

    def set_branch(self, branch: str, start: str):
        """Points branch at start, creating it or resetting it (e.g. a leftover merged branch)."""
        self._git("branch", "-f", branch, start)

    def head_commit(self, ref: str) -> Commit:
        """The commit at ref, with its author and subject."""
        sha, name, email, subject = self._git(
            "log", "-1", f"--format=%H{_FIELD}%an{_FIELD}%ae{_FIELD}%s", ref
        ).strip().split(_FIELD)
        match = PR_RE.search(subject)
        return Commit(sha, name, email, subject, int(match.group(1) or match.group(2)) if match else None)

    def commit_on_branch(
        self,
        branch: str,
        start: str,
        write: Callable[[Path], None],
        paths: Iterable[str],
        message: str,
        run_id: str,
        stage: str,
    ) -> Tuple[str, bool]:
        """Commits write()'s changes to branch (created at start if needed) without
        touching the workspace's own checkout. Returns (branch head, whether it changed).

        write() receives the root of a temporary worktree of the branch.
        """
        paths = list(paths)
        wt = Path(tempfile.mkdtemp(prefix="orchestrator-wt-"))
        shutil.rmtree(wt)
        self._git("worktree", "add", "-q", "-B", branch, str(wt), start)
        try:
            write(wt)
            self._git("add", "-A", "--", *paths, cwd=wt)
            if not self._git("diff", "--cached", "--name-only", "--", *paths, cwd=wt).strip():
                return self._git("rev-parse", "HEAD", cwd=wt).strip(), False
            return self._commit(message, run_id, stage, extra=[], cwd=wt), True
        finally:
            self._git("worktree", "remove", "--force", str(wt))
            shutil.rmtree(wt, ignore_errors=True)

    def export(self, ref: str, path: str, dest: Path):
        """Writes the files under path, as of ref, into dest (keeping path's layout)."""
        proc = subprocess.run(
            ["git", "archive", "--format=tar", ref, "--", path],
            cwd=self.root, capture_output=True,
        )
        if proc.returncode != 0:
            raise GitError(f"git archive {ref} {path} failed: {proc.stderr.decode().strip()}")
        dest.mkdir(parents=True, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(proc.stdout)) as tar:
            tar.extractall(dest, filter="data")

    def restore(self, source: str, paths: Iterable[str]):
        """Makes paths in the checkout and index match commit source.

        Files under a path that source doesn't have are deleted; a path source
        doesn't have at all is removed. Commit the result with commit().
        """
        for path in paths:
            if self._git("ls-tree", "--name-only", source, "--", path.rstrip("/")).strip():
                self._git("restore", f"--source={source}", "--staged", "--worktree", "--", path)
            elif self._git("ls-files", "--", path).strip():
                self._git("rm", "-r", "-q", "--", path)

    def merge(self, branch: str, message: str, run_id: str, stage: str) -> Optional[str]:
        """Merges branch into the checked-out branch (always a merge commit).

        Returns the merge commit, or None if it conflicted (the merge is aborted).
        """
        try:
            self._git(
                *self._identity(), "merge", "--no-ff", "-q",
                "-m", self._message(message, run_id, stage), branch,
            )
        except GitError:
            # Only a merge left in progress is a conflict; anything else is a real error.
            if self.rev("MERGE_HEAD") is None:
                raise
            self._git("merge", "--abort")
            return None
        return self.head()

    def external_commits(self, since: Optional[str], paths: Iterable[str], head: str = "HEAD") -> List[Commit]:
        """Commits after `since` (all history if None) up to head touching paths, not made by the orchestrator.

        Oldest first. Raises GitError if head isn't in the repo.
        """
        paths = list(paths)
        if not paths or self.head() is None:
            return []
        if since and not self.has_commit(since):
            since = None  # e.g. the workspace was re-created; fall back to all history
        rev = f"{since}..{head}" if since else head
        return [c for c, stage in self.log(rev, paths) if not stage]

    def log(self, rev: str, paths: Iterable[str]) -> List[Tuple[Commit, str]]:
        """Every commit in rev touching paths, oldest first, with its Orchestrator-Stage trailer ('' if none)."""
        fmt = _FIELD.join(
            ["%H", "%an", "%ae", "%s", f"%(trailers:key={STAGE_TRAILER},valueonly,separator=%x2C)"]
        ) + _RECORD
        out = self._git("log", "--reverse", f"--format={fmt}", rev, "--", *paths)
        commits = []
        for record in out.split(_RECORD):
            record = record.strip("\n")
            if not record:
                continue
            sha, name, email, subject, stage = record.split(_FIELD)
            match = PR_RE.search(subject)
            pr = int(match.group(1) or match.group(2)) if match else None
            commits.append((Commit(sha, name, email, subject, pr), stage.strip()))
        return commits
