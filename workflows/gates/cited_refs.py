"""Exit-gate helper: do the code references in a document point at real code?

    python cited_refs.py DOC ROOT [--min N]

An impact analysis is only useful if it's about the code that exists. Every
`path/to/File.java:42` (or `:42-60`) in DOC must name a file under ROOT that has
that many lines, and there must be at least N different references (default 1).
Exits 0 if they all resolve, 1 with the bad ones on stderr, 2 on bad input.
"""
import argparse
import re
import sys
from pathlib import Path

# A path with an extension, then :line or :first-last. URLs and times don't match:
# the path has to contain a letter-led extension, and nothing may precede it but a delimiter.
REF = re.compile(r"(?<![\w/:.-])((?:[\w.-]+/)*[\w.-]+\.[A-Za-z]\w*):(\d+)(?:-(\d+))?\b")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("doc")
    ap.add_argument("root")
    ap.add_argument("--min", type=int, default=1, help="fewest different references allowed (default 1)")
    args = ap.parse_args(argv)
    doc, root = Path(args.doc), Path(args.root)
    if not doc.is_file() or not root.is_dir():
        print(f"{doc} is not a file" if not doc.is_file() else f"{root} is not a folder", file=sys.stderr)
        return 2
    base = root.resolve()
    refs = sorted({(m[1], int(m[2]), int(m[3] or m[2])) for m in REF.finditer(doc.read_text(encoding="utf-8"))})
    bad = []
    for rel, first, last in refs:
        path = (base / rel).resolve()
        label = f"{rel}:{first}" + (f"-{last}" if last != first else "")
        if base not in path.parents or not path.is_file():
            bad.append(f"{label}: no such file (write paths relative to the baseline folder)")
            continue
        count = len(path.read_text(encoding="utf-8", errors="replace").splitlines())
        if first < 1 or last < first or last > count:
            bad.append(f"{label}: the file has {count} lines")
    if bad:
        print(f"{len(bad)} of {len(refs)} code references don't resolve:", file=sys.stderr)
        for line in bad:
            print(f"  - {line}", file=sys.stderr)
        return 1
    if len(refs) < args.min:
        print(f"only {len(refs)} code references (path:line); at least {args.min} are needed", file=sys.stderr)
        return 1
    print(f"OK: all {len(refs)} code references resolve")
    return 0


if __name__ == "__main__":
    sys.exit(main())
