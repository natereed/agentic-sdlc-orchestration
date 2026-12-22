"""Exit-gate helper: did a stage change only the files it's allowed to?

    python unchanged_outside.py BASE WORK --allow GLOB [--allow GLOB ...]
        [--allow-added GLOB ...] [--freeze GLOB ...] [--ignore GLOB ...]

BASE is the version the stage started from (its input, e.g. {inputs_dir}/implementation);
WORK is its output ({artifact_dir}). Any file added, removed or changed outside the
--allow globs fails the gate: e.g. a testing stage may add tests but not change the
code under test. Globs use fnmatch on relative paths, so * also crosses folders.
--allow-added globs may gain files, but the ones already there must stay as they are:
e.g. a refactor may add tests, not edit the ones that pin the behaviour. --freeze
says the same of files --allow would let change: e.g. released database migrations.
--ignore skips build output (default: target/**).
Exits 0 if only allowed files changed, 1 with the others on stderr, 2 on bad input.
"""
import argparse
import fnmatch
import hashlib
import sys
from pathlib import Path


def files(root: Path, ignore) -> dict:
    out = {}
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if any(fnmatch.fnmatchcase(rel, g) for g in ignore) or "__pycache__" in rel:
            continue
        out[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("base")
    ap.add_argument("work")
    ap.add_argument("--allow", action="append", required=True, help="files the stage may change (repeatable)")
    ap.add_argument("--allow-added", action="append", default=[], help="files the stage may add, not change (repeatable)")
    ap.add_argument("--freeze", action="append", default=[], help="files that can't be changed or removed, even if allowed (repeatable)")
    ap.add_argument("--ignore", action="append", help="files to skip (repeatable; default target/**)")
    args = ap.parse_args(argv)
    base, work = Path(args.base), Path(args.work)
    for p in (base, work):
        if not p.is_dir():
            print(f"{p} is not a folder", file=sys.stderr)
            return 2
    ignore = args.ignore or ["target/**"]
    before, after = files(base, ignore), files(work, ignore)
    changed = sorted(
        [f"added {r}" for r in after.keys() - before.keys()]
        + [f"removed {r}" for r in before.keys() - after.keys()]
        + [f"changed {r}" for r in before.keys() & after.keys() if before[r] != after[r]],
        key=lambda s: s.split(" ", 1)[1],
    )
    def matches(rel, globs):
        return any(fnmatch.fnmatchcase(rel, g) for g in globs)

    def allowed(entry):
        kind, rel = entry.split(" ", 1)
        if kind == "added":
            return matches(rel, args.allow + args.allow_added)
        return matches(rel, args.allow) and not matches(rel, args.freeze)

    outside = [c for c in changed if not allowed(c)]
    if outside:
        rules = f"outside {', '.join(args.allow)}"
        if args.allow_added:
            rules += f" (only additions in {', '.join(args.allow_added)})"
        if args.freeze:
            rules += f", or to frozen files ({', '.join(args.freeze)})"
        print(f"{len(outside)} change(s) {rules}:", file=sys.stderr)
        for line in outside[:50]:
            print(f"  - {line}", file=sys.stderr)
        return 1
    print(f"OK: {len(changed)} change(s), all within {', '.join(args.allow)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
