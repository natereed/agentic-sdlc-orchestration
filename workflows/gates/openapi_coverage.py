"""Exit-gate helper: does the service's own OpenAPI spec cover the agreed contract?

    python openapi_coverage.py CONTRACT GENERATED [--only REGEX] [--exclude REGEX] [--strict]

CONTRACT is the api_contract stage's openapi.yaml; GENERATED is the spec the
service produced (e.g. springdoc's /v3/api-docs, written to a file by a test).
Every operation (method + path) in the contract must be in the generated spec.
Path parameter names may differ ({code} and {id} are the same path), and a
server URL's path (servers[0].url) is prefixed to each document's paths.

--only / --exclude limit which contract paths are checked (a stage that builds
part of the API); --strict also fails on operations the contract doesn't have.
Exits 0 if covered, 1 with the differences on stderr otherwise, 2 on bad input.
"""
import argparse
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

import yaml

METHODS = ("get", "put", "post", "delete", "patch", "head", "options", "trace")


def load(path: str, what: str) -> dict:
    p = Path(path)
    if not p.is_file():
        hint = " (was it written by the tests?)" if what == "generated spec" else ""
        sys.exit(_fail(f"{what} not found: {path}{hint}", 2))
    try:
        doc = yaml.safe_load(p.read_text(encoding="utf-8"))  # JSON is YAML too
    except yaml.YAMLError as err:
        sys.exit(_fail(f"{what} {path} doesn't parse: {err}", 2))
    if not isinstance(doc, dict) or not isinstance(doc.get("paths"), dict):
        sys.exit(_fail(f"{what} {path} has no 'paths' mapping", 2))
    return doc


def _fail(message: str, code: int) -> int:
    print(message, file=sys.stderr)
    return code


def operations(doc: dict) -> dict:
    """{(METHOD, normalized path): path as written}."""
    prefix = ""
    servers = doc.get("servers") or []
    if servers and isinstance(servers[0], dict) and servers[0].get("url"):
        prefix = urlparse(servers[0]["url"]).path.rstrip("/")
    ops = {}
    for path, item in doc["paths"].items():
        if not isinstance(item, dict):
            continue
        full = prefix + path
        norm = re.sub(r"\{[^}/]+\}", "{}", full.rstrip("/") or "/")
        for method in METHODS:
            if method in item:
                ops[(method.upper(), norm)] = full
    return ops


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("contract")
    ap.add_argument("generated")
    ap.add_argument("--only", help="check only contract paths matching this regex")
    ap.add_argument("--exclude", help="skip contract paths matching this regex")
    ap.add_argument("--strict", action="store_true", help="also fail on operations not in the contract")
    args = ap.parse_args(argv)

    contract = operations(load(args.contract, "contract"))
    generated = operations(load(args.generated, "generated spec"))
    wanted = {
        op: written for op, written in contract.items()
        if (not args.only or re.search(args.only, written))
        and not (args.exclude and re.search(args.exclude, written))
    }
    if not wanted:
        return _fail("no contract operations selected: check --only / --exclude", 2)

    missing = sorted(f"{m} {wanted[(m, p)]}" for m, p in wanted if (m, p) not in generated)
    extra = sorted(f"{m} {generated[(m, p)]}" for m, p in generated if (m, p) not in contract)
    if missing:
        print(f"{len(missing)} of {len(wanted)} contract operations are missing from {Path(args.generated).name}:", file=sys.stderr)
        for line in missing:
            print(f"  - {line}", file=sys.stderr)
    if extra:
        print(f"{'Not in the contract' if args.strict else 'Note: not in the contract'}: {', '.join(extra)}",
              file=sys.stderr if args.strict else sys.stdout)
    if missing or (args.strict and extra):
        return 1
    print(f"OK: {Path(args.generated).name} has all {len(wanted)} selected contract operations")
    return 0


if __name__ == "__main__":
    sys.exit(main())
