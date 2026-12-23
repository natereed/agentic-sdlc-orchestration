"""Exit-gate helper: an ambiguous request becomes options, a person's decision, then requirements.

    python decision_check.py options      OPTIONS.md [--min N]
    python decision_check.py decision     DECISION.md --options OPTIONS.md
    python decision_check.py requirements REQS.md --decision DECISION.md [--id SR]

options:      at least N (default 3) options, each a heading "### O-1: ...", a
              "## Recommendation" that names one, and "## Questions" as "- Q-1: ...".
decision:     every option is under "## Chosen" or "## Not chosen" ("- O-1: why"), at
              least one is chosen, every question has an answer under "## Answers"
              ("- Q-1: ..."), and "## Success" says how to tell that it worked.
requirements: every "- SR-1: ..." names a chosen option or an answered question, and
              none that wasn't chosen; "## Out of scope" lists the options not chosen.

Exits 0 if all of that holds, 1 with the problems on stderr, 2 on bad input.
"""
import argparse
import re
import sys
from collections import Counter
from pathlib import Path

PLACEHOLDER = re.compile(r"<(?:why|answer|success)>")


def section(text: str, title: str) -> str:
    """What's under '## <title>', up to the next heading of that level."""
    match = re.search(rf"^##[ \t]+{re.escape(title)}[ \t]*\n(.*?)(?=^##[ \t]|\Z)", text, re.MULTILINE | re.DOTALL | re.IGNORECASE)
    return match[1].strip() if match else ""


def items(text: str, prefix: str) -> list:
    """List items that start with an id, as (id, text), with their continuation lines."""
    found = re.findall(rf"^[ \t]*[-*][ \t]+\**({prefix}-\d+)\b\**[ \t]*:?\**[ \t]*(.*?)(?=^[ \t]*[-*][ \t]|^#|\n[ \t]*\n|\Z)",
                       text + "\n", re.MULTILINE | re.DOTALL)
    return [(ident, body.strip()) for ident, body in found]


def ids(text: str, prefix: str) -> set:
    return set(re.findall(rf"(?<![\w-]){prefix}-\d+\b", text))


def repeated(found) -> list:
    return [f"{i} is defined {n} times" for i, n in Counter(found).items() if n > 1]


def option_ids(text: str) -> list:
    return re.findall(r"^###[ \t]+\**(O-\d+)\b", text, re.MULTILINE)


def check_options(text: str, fewest: int) -> list:
    options, questions = option_ids(text), [i for i, body in items(section(text, "Questions"), "Q") if body]
    problems = repeated(options) + repeated(questions)
    if len(set(options)) < fewest:
        problems.append(f"only {len(set(options))} options (headings like '### O-1: ...'); at least {fewest} are needed")
    if not ids(section(text, "Recommendation"), "O") & set(options):
        problems.append("'## Recommendation' must name one of the options")
    if not questions:
        problems.append("no questions under '## Questions' (list items like '- Q-1: ...')")
    return problems


def check_decision(text: str, options_text: str) -> list:
    options = set(option_ids(options_text))
    questions = {i for i, _ in items(section(options_text, "Questions"), "Q")}
    chosen = {i for i, _ in items(section(text, "Chosen"), "O")}
    rejected = {i for i, _ in items(section(text, "Not chosen"), "O")}
    answered = {i for i, body in items(section(text, "Answers"), "Q") if body}
    problems = []
    if not chosen:
        problems.append("'## Chosen' must list at least one option ('- O-1: ...')")
    for i in sorted((chosen | rejected) - options):
        problems.append(f"{i} isn't one of the options ({', '.join(sorted(options))})")
    for i in sorted(options - chosen - rejected):
        problems.append(f"{i} is neither under '## Chosen' nor '## Not chosen'")
    for i in sorted(chosen & rejected):
        problems.append(f"{i} is under both '## Chosen' and '## Not chosen'")
    for i in sorted(questions - answered):
        problems.append(f"{i} has no answer under '## Answers'")
    if not section(text, "Success"):
        problems.append("'## Success' must say how to tell that it worked")
    for left in sorted(set(PLACEHOLDER.findall(text))):
        problems.append(f"replace the placeholder {left}")
    return problems


def check_requirements(text: str, decision_text: str, prefix: str) -> list:
    chosen = {i for i, _ in items(section(decision_text, "Chosen"), "O")}
    rejected = {i for i, _ in items(section(decision_text, "Not chosen"), "O")}
    basis = chosen | {i for i, _ in items(section(decision_text, "Answers"), "Q")}
    requirements = items(text, prefix)
    problems = repeated(i for i, _ in requirements)
    if not requirements:
        problems.append(f"no requirements (list items like '- {prefix}-1: ...')")
    for i, body in requirements:
        cited = ids(body, "O") | ids(body, "Q")
        if cited & rejected:
            problems.append(f"{i} rests on {', '.join(sorted(cited & rejected))}, which wasn't chosen")
        elif not cited & basis:
            problems.append(f"{i} doesn't name the chosen option or answer it follows from ({', '.join(sorted(basis))})")
    for i in sorted(rejected - ids(section(text, "Out of scope"), "O")):
        problems.append(f"{i} wasn't chosen, so '## Out of scope' must list it")
    return problems


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("what", choices=["options", "decision", "requirements"])
    ap.add_argument("doc")
    ap.add_argument("--min", type=int, default=3, help="fewest options (default 3)")
    ap.add_argument("--options", help="the options a decision is about")
    ap.add_argument("--decision", help="the decision that requirements follow from")
    ap.add_argument("--id", default="SR", help="the requirements' id prefix (default SR)")
    args = ap.parse_args(argv)
    other = {"options": None, "decision": args.options, "requirements": args.decision}[args.what]
    if args.what != "options" and not other:
        ap.error(f"{args.what} needs --{'options' if args.what == 'decision' else 'decision'}")
    texts = []
    for path in filter(None, (args.doc, other)):
        if not Path(path).is_file():
            print(f"{path} not found", file=sys.stderr)
            return 2
        texts.append(Path(path).read_text(encoding="utf-8"))
    if args.what == "options":
        problems = check_options(texts[0], args.min)
    elif args.what == "decision":
        problems = check_decision(*texts)
    else:
        problems = check_requirements(*texts, args.id)
    if problems:
        print(f"{len(problems)} problem(s) in the {args.what}:\n" + "\n".join(f"  - {p}" for p in problems), file=sys.stderr)
        return 1
    print(f"OK: the {args.what} document is complete")
    return 0


if __name__ == "__main__":
    sys.exit(main())
