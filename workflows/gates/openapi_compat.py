"""Exit-gate helper: can existing clients keep using the API after a contract change?

    python openapi_compat.py OLD NEW

Fails on changes that break a client written against OLD:
- an operation, or one of its success (2xx/3xx) responses, is gone;
- a request needs something new: a required parameter, header or body field;
- a request accepts less: a field or parameter is gone, a type changed, or a limit,
  pattern or enum is tighter;
- a success response promises less: a field is gone, no longer required, may now be
  null, or changed type.
New operations, optional inputs, response fields and error responses are fine.
Local $refs and allOf are followed; oneOf/anyOf are compared as written, so any
change to them is reported. Exits 0, 1 with the list on stderr, or 2 on bad input.
"""
import argparse
import json
import re
import sys
from pathlib import Path

import yaml

METHODS = ("get", "put", "post", "delete", "patch", "head", "options", "trace")
UPPER = ("maximum", "exclusiveMaximum", "maxLength", "maxItems")
LOWER = ("minimum", "exclusiveMinimum", "minLength", "minItems")


class Doc:
    def __init__(self, path: str):
        try:
            self.raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
        except (OSError, yaml.YAMLError) as err:
            raise SystemExit(_bad(f"can't read {path}: {err}"))
        if not isinstance(self.raw, dict) or not isinstance(self.raw.get("paths"), dict):
            raise SystemExit(_bad(f"{path} has no 'paths' mapping"))

    def deref(self, node):
        seen = set()
        while isinstance(node, dict) and "$ref" in node:
            ref = node["$ref"]
            if not ref.startswith("#/") or ref in seen:
                raise SystemExit(_bad(f"can't follow $ref {ref}"))
            seen.add(ref)
            siblings = {k: v for k, v in node.items() if k != "$ref"}
            target = self.raw
            for part in ref[2:].split("/"):
                target = (target or {}).get(part.replace("~1", "/").replace("~0", "~"))
            if target is None:
                raise SystemExit(_bad(f"$ref {ref} points at nothing"))
            node = {**target, **siblings}
        return node or {}

    def schema(self, node) -> dict:
        """The schema with $ref followed and allOf merged."""
        node = dict(self.deref(node))
        for part in node.pop("allOf", []):
            part = self.schema(part)
            node = {
                **part, **node,
                "properties": {**part.get("properties", {}), **node.get("properties", {})},
                "required": sorted(set(part.get("required", [])) | set(node.get("required", []))),
            }
        return node

    def operations(self) -> dict:
        ops = {}
        for path, item in self.raw["paths"].items():
            item = self.deref(item)
            norm = re.sub(r"\{[^}/]+\}", "{}", path.rstrip("/") or "/")
            for method in METHODS:
                if method in item:
                    op = dict(item[method])
                    # Path parameters are matched by position: renaming one changes nothing.
                    names = re.findall(r"\{([^}/]+)\}", path)
                    params = {}
                    for p in [*item.get("parameters", []), *op.get("parameters", [])]:
                        p = self.deref(p)
                        name = p["name"]
                        if p["in"] == "path" and name in names:
                            name = f"#{names.index(name) + 1}"
                        elif p["in"] == "header":
                            name = name.lower()
                        params[(p["in"], name)] = p
                    op["parameters"] = params
                    ops[(method.upper(), norm)] = op
        return ops


def _bad(message: str) -> int:
    print(message, file=sys.stderr)
    return 2


def types(schema: dict) -> set:
    t = schema.get("type")
    out = set(t) if isinstance(t, list) else {t} if t else set()
    return out | ({"null"} if schema.get("nullable") else set())


def compare(old_doc, new_doc, old, new, where, request, problems, depth=0):
    """Appends what breaks between two schemas. request: the client sends it (else receives it)."""
    if depth > 12:  # recursive schemas
        return
    old, new = old_doc.schema(old), new_doc.schema(new)
    told, tnew = types(old), types(new)
    if request:
        # "number" also accepts integers
        lost = {t for t in told - tnew if not (t == "integer" and "number" in tnew)} if tnew else set()
        if lost or (tnew and not told):
            problems.append(f"{where}: no longer accepts {', '.join(sorted(lost)) or 'any type'}")
    else:
        extra = {t for t in tnew - told if not (t == "integer" and "number" in told)} if told else set()
        if extra or (told and not tnew):
            problems.append(f"{where}: may now be {', '.join(sorted(extra)) or 'any type'}")
    for key in ("oneOf", "anyOf"):
        if json.dumps(old.get(key), sort_keys=True) != json.dumps(new.get(key), sort_keys=True):
            problems.append(f"{where}: {key} changed; check by hand that clients still work")
    if old.get("format") != new.get("format") and (old.get("format") if not request else new.get("format")):
        problems.append(f"{where}: format changed from {old.get('format')} to {new.get('format')}")

    if request:
        if new.get("enum") is not None and (old.get("enum") is None or set(map(str, old["enum"])) - set(map(str, new["enum"]))):
            problems.append(f"{where}: accepts fewer values (enum)")
        for key in UPPER:
            if key in new and (key not in old or new[key] < old[key]):
                problems.append(f"{where}: {key} is tighter ({old.get(key, 'none')} -> {new[key]})")
        for key in LOWER:
            if key in new and (key not in old or new[key] > old[key]):
                problems.append(f"{where}: {key} is tighter ({old.get(key, 'none')} -> {new[key]})")
        if new.get("pattern") and new.get("pattern") != old.get("pattern"):
            problems.append(f"{where}: pattern changed ({old.get('pattern', 'none')} -> {new['pattern']})")
        if new.get("additionalProperties") is False and old.get("additionalProperties") is not False and old.get("properties"):
            problems.append(f"{where}: unknown fields are now refused")

    old_props, new_props = old.get("properties", {}), new.get("properties", {})
    old_req, new_req = set(old.get("required", [])), set(new.get("required", []))
    for name in sorted(old_props.keys() - new_props.keys()):
        problems.append(f"{where}.{name}: removed")
    if request:
        for name in sorted(new_req - old_req):
            problems.append(f"{where}.{name}: now required")
    else:
        for name in sorted((old_req - new_req) & new_props.keys()):
            problems.append(f"{where}.{name}: no longer always present")
    for name in sorted(old_props.keys() & new_props.keys()):
        compare(old_doc, new_doc, old_props[name], new_props[name], f"{where}.{name}", request, problems, depth + 1)
    if "items" in old and "items" in new:
        compare(old_doc, new_doc, old["items"], new["items"], f"{where}[]", request, problems, depth + 1)


def content(doc: Doc, body: dict) -> dict:
    return {m: c.get("schema", {}) for m, c in (doc.deref(body).get("content") or {}).items()}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("old")
    ap.add_argument("new")
    args = ap.parse_args(argv)
    old_doc, new_doc = Doc(args.old), Doc(args.new)
    old_ops, new_ops = old_doc.operations(), new_doc.operations()
    problems = []
    for key, old in old_ops.items():
        label = " ".join(key)
        new = new_ops.get(key)
        if new is None:
            problems.append(f"{label}: removed")
            continue
        for pkey, p in new["parameters"].items():
            before = old["parameters"].get(pkey)
            where = f"{label} {pkey[0]} parameter {p['name']}"
            if p.get("required") and pkey[0] != "path" and not (before and before.get("required")):
                problems.append(f"{where}: now required")
            if before:
                compare(old_doc, new_doc, before.get("schema", {}), p.get("schema", {}), where, True, problems)
        for pkey in old["parameters"].keys() - new["parameters"].keys():
            problems.append(f"{label} {pkey[0]} parameter {old['parameters'][pkey]['name']}: removed")

        old_body, new_body = old_doc.deref(old.get("requestBody")), new_doc.deref(new.get("requestBody"))
        if new_body.get("required") and not old_body.get("required"):
            problems.append(f"{label} body: now required")
        old_content, new_content = content(old_doc, old_body), content(new_doc, new_body)
        for media in old_content:
            if media not in new_content:
                problems.append(f"{label} body: no longer accepts {media}")
            else:
                compare(old_doc, new_doc, old_content[media], new_content[media], f"{label} body", True, problems)

        new_responses = {str(k): v for k, v in (new.get("responses") or {}).items()}
        for status, response in (old.get("responses") or {}).items():
            status = str(status)
            if status[0] not in "23":
                continue
            if status not in new_responses:
                problems.append(f"{label} {status}: response removed")
                continue
            old_content = content(old_doc, response)
            new_content = content(new_doc, new_responses[status])
            for media in old_content:
                if media not in new_content:
                    problems.append(f"{label} {status}: no longer returns {media}")
                else:
                    compare(old_doc, new_doc, old_content[media], new_content[media], f"{label} {status}", False, problems)
    if problems:
        print(f"{len(problems)} changes break existing clients:", file=sys.stderr)
        for line in problems:
            print(f"  - {line}", file=sys.stderr)
        return 1
    added = sorted(" ".join(k) for k in new_ops.keys() - old_ops.keys())
    print(f"OK: all {len(old_ops)} operations stay compatible" + (f"; new: {', '.join(added)}" if added else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
