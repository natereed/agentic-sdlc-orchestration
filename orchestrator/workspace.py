"""Filesystem helpers for stages whose artifact is a folder of files.

Each stage attempt works in a private staging folder. Nothing in the run's
workspace changes until the attempt passes policy and exit gates; then the
staged files are promoted into place.
"""
import fnmatch
import hashlib
import os
import shutil
import signal
import subprocess
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

STAGING_DIRNAME = ".staging"
# A blocked stage's working files are kept here (<run>/.blocked/<stage>/) so whoever
# fixes the problem has the agent's reproduction, e.g. the failing tests.
BLOCKED_DIRNAME = ".blocked"

# Build/test by-products that should never count as part of an artifact.
IGNORED_PARTS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".git"}
IGNORED_SUFFIXES = {".pyc", ".pyo"}


def _ignored(rel: Path) -> bool:
    return any(part in IGNORED_PARTS for part in rel.parts) or rel.suffix in IGNORED_SUFFIXES


def list_files(root: Path, include: Iterable[str], exclude: Iterable[str] = ()) -> List[Path]:
    """Files under root matching any include glob, sorted by relative path.

    An include pattern starting with "!" leaves out the files it matches instead,
    whichever other pattern matched them: ["**/*", "!target/**"] is everything but
    a build's output. "!" patterns are matched against the relative path with
    fnmatch, where * also crosses folders.
    exclude holds relative paths (posix) to leave out, e.g. files seeded from upstream.
    """
    if not root.is_dir():
        return []
    skip = set(exclude)
    patterns = list(include)
    negated = [p[1:] for p in patterns if p.startswith("!")]
    found = set()
    for pattern in patterns:
        if pattern.startswith("!"):
            continue
        for path in root.glob(pattern):
            rel = path.relative_to(root)
            posix = rel.as_posix()
            if (
                path.is_file() and not _ignored(rel) and posix not in skip
                and not any(fnmatch.fnmatchcase(posix, neg) for neg in negated)
            ):
                found.add(path)
    return sorted(found, key=lambda p: p.relative_to(root).as_posix())


def file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def bundle_dir(root: Path, include: Iterable[str], exclude: Iterable[str] = ()) -> str:
    """Deterministic text form of a folder: used for hashing, policy checks and upstream context.

    Paths are relative to root, so a staged folder and its promoted copy bundle identically.
    """
    parts = []
    for path in list_files(root, include, exclude):
        rel = path.relative_to(root).as_posix()
        text = path.read_bytes().decode("utf-8", errors="replace")
        parts.append(f"=== FILE: {rel} ===\n{text}")
    return "\n\n".join(parts)


def copy_files(src: Path, dst: Path, include: Iterable[str], exclude: Iterable[str] = ()):
    dst.mkdir(parents=True, exist_ok=True)
    for path in list_files(src, include, exclude):
        dest = dst / path.relative_to(src)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)


def make_read_only(root: Path):
    """Marks every file under root read-only, so an agent's write tools can't change them."""
    for path in root.rglob("*"):
        if path.is_file():
            path.chmod(0o444)


def reset_staging(staging: Path, seed_from: Optional[Path] = None, include: Iterable[str] = ("**/*",)):
    """Create an empty staging folder, seeded with the last accepted version if there is one."""
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)
    if seed_from is not None and seed_from.is_dir():
        copy_files(seed_from, staging, include)


def promote(staging: Path, target: Path, include: Iterable[str], exclude: Iterable[str] = ()):
    """Replace target with the included files from staging (minus exclude).

    The new version is assembled beside target and swapped in with renames, so
    target is never left half-written.
    """
    incoming = target.with_name(f".{target.name}.incoming")
    previous = target.with_name(f".{target.name}.previous")
    for leftover in (incoming, previous):
        shutil.rmtree(leftover, ignore_errors=True)

    copy_files(staging, incoming, include, exclude)
    if target.exists():
        target.rename(previous)
    incoming.rename(target)
    shutil.rmtree(previous, ignore_errors=True)


def run_shell(cmd: str, cwd: Path, timeout: Optional[float]) -> Tuple[Optional[int], str, str]:
    """Runs a shell command; returns (exit status, stdout, stderr), status None on timeout.

    The command gets its own process group, so a timeout kills everything it
    started (e.g. a test runner under the shell), not just the shell.
    """
    proc = subprocess.Popen(
        cmd, shell=True, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
        return proc.returncode, out, err
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, err = proc.communicate()
        return None, out, err
