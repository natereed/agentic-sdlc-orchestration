"""Git history for a run's workspace.

Every accepted stage output is a commit made by the orchestrator. Any other
commit that touches an artifact is a developer's change (a merged PR, a hand
fix): the engine records it, with its author, as an external change.
"""
import re
import subprocess
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional

ORCHESTRATOR_NAME = "SDLC Orchestrator"
ORCHESTRATOR_EMAIL = "orchestrator@localhost"
STAGE_TRAILER = "Orchestrator-Stage"
RUN_TRAILER = "Orchestrator-Run"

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

    def _git(self, *args: str, input_text: Optional[str] = None) -> str:
        proc = subprocess.run(
            # The orchestrator's own commits must not depend on the user's git
            # config: no signing prompts, no hooks.
            ["git", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
            cwd=self.root,
            input=input_text,
            capture_output=True,
            text=True,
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

    def _commit(self, message: str, run_id: str, stage: str, extra: List[str]) -> str:
        body = f"{message}\n\n{RUN_TRAILER}: {run_id}\n{STAGE_TRAILER}: {stage}\n"
        self._git(
            "-c", f"user.name={ORCHESTRATOR_NAME}",
            "-c", f"user.email={ORCHESTRATOR_EMAIL}",
            "commit", "-q", "-F", "-", *extra,
            input_text=body,
        )
        return self.head()

    def external_commits(self, since: Optional[str], paths: Iterable[str]) -> List[Commit]:
        """Commits after `since` (all history if None) touching paths, not made by the orchestrator.

        Oldest first.
        """
        paths = list(paths)
        if not paths or self.head() is None:
            return []
        if since and not self.has_commit(since):
            since = None  # e.g. the workspace was re-created; fall back to all history
        rev = f"{since}..HEAD" if since else "HEAD"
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
            if stage.strip():
                continue
            match = PR_RE.search(subject)
            pr = int(match.group(1) or match.group(2)) if match else None
            commits.append(Commit(sha, name, email, subject, pr))
        return commits
