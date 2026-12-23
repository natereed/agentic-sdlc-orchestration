"""Exit-gate helper: does an updated threat model keep the mitigations it had?

    python threats_kept.py OLD NEW [--min-new N]

Tests name mitigations by id, so an id must keep its meaning. Every "- M-1: ..." in
OLD must be in NEW with the same text, unless NEW names it under a heading that
starts with "Changes". No id is defined twice, and at least N (default 0) are new.
Exits 0 if that holds, 1 with the problems on stderr, 2 on bad input.
"""
import argparse
import re
import sys
from collections import Counter
from pathlib import Path

ITEM = re.compile(r"^[ \t]*[-*][ \t]+\**(M-\d+)\b\**[ \t]*:\**[ \t]*(.*?)(?=^[ \t]*[-*][ \t]|^#|\n[ \t]*\n|\Z)", re.MULTILINE | re.DOTALL)
CHANGES = re.compile(r"^#{2,}[ \t]+Changes\b.*?$(.*?)(?=^#{1,2}[ \t]|\Z)", re.MULTILINE | re.DOTALL)


def mitigations(text: str) -> list:
    return [(i, " ".join(body.split())) for i, body in ITEM.findall(text + "\n")]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("old")
    ap.add_argument("new")
    ap.add_argument("--min-new", type=int, default=0, help="fewest new mitigations (default 0)")
    args = ap.parse_args(argv)
    for path in (args.old, args.new):
        if not Path(path).is_file():
            print(f"{path} not found", file=sys.stderr)
            return 2
    text = Path(args.new).read_text(encoding="utf-8")
    old = dict(mitigations(Path(args.old).read_text(encoding="utf-8")))
    if not old:
        print(f"no mitigations ('- M-1: ...') in {args.old}", file=sys.stderr)
        return 2
    changes = " ".join(CHANGES.findall(text))
    explained = set(re.findall(r"(?<![\w-])M-\d+\b", changes))
    # What the "Changes" section says about an id isn't a second definition of it.
    found = mitigations(CHANGES.sub("", text))
    new = dict(found)
    problems = [f"{i} is defined {n} times" for i, n in Counter(i for i, _ in found).items() if n > 1]
    for i, body in old.items():
        if i not in new:
            problems.append(f"{i} is gone: keep it, because tests refer to it")
        elif new[i] != body and i not in explained:
            problems.append(f"{i} says something else now: restore it, or explain it under '## Changes in this version'")
    added = set(new) - set(old)
    if len(added) < args.min_new:
        problems.append(f"{len(added)} new mitigations; at least {args.min_new} needed")
    if problems:
        print("The threat model doesn't build on the released one:\n" + "\n".join(f"  - {p}" for p in problems), file=sys.stderr)
        return 1
    print(f"OK: all {len(old)} mitigations kept, {len(added)} new")
    return 0


if __name__ == "__main__":
    sys.exit(main())
