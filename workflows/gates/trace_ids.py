"""Exit-gate helper: is every id defined in one file referenced in another set of files?

    python trace_ids.py --ids FILE --pattern REGEX --in DIR [--glob GLOB ...] [--what NAME]

Collects every match of --pattern in FILE (e.g. 'FR-\\d+' in requirements.md, or
'M-\\d+' in threat-model.md), then checks each appears in at least one file under
DIR matching --glob (default **/*). An id must stand alone: FR-1 isn't found in
FR-10. Use it to trace requirements and mitigations to the tests that cover them.
Exits 0 if all are found, 1 with the missing ids on stderr, 2 on bad input.
"""
import argparse
import re
import sys
from pathlib import Path


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--ids", required=True, help="file the ids are defined in")
    ap.add_argument("--pattern", required=True, help="regex matching one id, e.g. 'FR-\\d+'")
    ap.add_argument("--in", dest="root", required=True, help="folder to search for references")
    ap.add_argument("--glob", action="append", help="files to search (repeatable; default **/*)")
    ap.add_argument("--what", default="ids", help="what the ids are, for messages (e.g. requirements)")
    args = ap.parse_args(argv)

    source, root = Path(args.ids), Path(args.root)
    if not source.is_file():
        print(f"{args.ids} not found", file=sys.stderr)
        return 2
    if not root.is_dir():
        print(f"{args.root} is not a folder", file=sys.stderr)
        return 2
    try:
        pattern = re.compile(args.pattern)
    except re.error as err:
        print(f"bad --pattern: {err}", file=sys.stderr)
        return 2

    if pattern.groups:
        print(f"--pattern must match the whole id, without groups: {args.pattern!r}", file=sys.stderr)
        return 2
    ids = sorted(set(pattern.findall(source.read_text(encoding="utf-8"))), key=_natural)
    if not ids:
        print(f"no {args.what} matching {args.pattern!r} in {args.ids}", file=sys.stderr)
        return 2

    texts = []
    for glob in args.glob or ["**/*"]:
        for path in root.glob(glob):
            if path.is_file() and "target" not in path.relative_to(root).parts:
                try:
                    texts.append(path.read_text(encoding="utf-8"))
                except UnicodeDecodeError:
                    continue
    corpus = "\n".join(texts)
    missing = [i for i in ids if not re.search(rf"(?<![\w-]){re.escape(i)}(?![\w])", corpus)]
    if missing:
        print(f"{len(missing)} of {len(ids)} {args.what} from {source.name} are not referenced in "
              f"{args.root} ({', '.join(args.glob or ['**/*'])}): {', '.join(missing)}", file=sys.stderr)
        return 1
    print(f"OK: all {len(ids)} {args.what} are referenced")
    return 0


def _natural(text: str):
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", text)]


if __name__ == "__main__":
    sys.exit(main())
