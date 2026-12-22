"""Exit-gate helper: do a fix's regression tests fail on the code from before the fix?

    python fails_on_baseline.py BASE WORK --tests GLOB [--command CMD] [--reports GLOB]

A regression test that passes with or without the fix proves nothing. This copies
BASE (the project before the fix) to a temporary folder, adds only WORK's test files
matching GLOB, and runs them there. They must run and at least one must fail on an
assertion: a build that doesn't compile, or a test that crashes, isn't evidence of
the bug. (That they pass with the fix is the ordinary build's job.)

--command runs in the copy; {classes} is the matching files' class names, comma
separated. The default is Maven's; --reports finds its JUnit XML results.
Exits 0 if the tests fail as they should, 1 if not, 2 on bad input.
"""
import argparse
import fnmatch
import shlex
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path

# verify, not test: classes named *IT run in failsafe. -D...failIfNoSpecifiedTests=false
# because each plugin sees only its own share of the names.
MAVEN = ("mvn -q -B verify -Dtest={classes} -Dit.test={classes} "
         "-Dsurefire.failIfNoSpecifiedTests=false -Dfailsafe.failIfNoSpecifiedTests=false")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("base")
    ap.add_argument("work")
    ap.add_argument("--tests", required=True, help="the regression tests, relative to WORK")
    ap.add_argument("--command", default=MAVEN)
    ap.add_argument("--reports", default="target/*-reports/TEST-*.xml")
    args = ap.parse_args(argv)
    base, work = Path(args.base), Path(args.work)
    for p in (base, work):
        if not p.is_dir():
            print(f"{p} is not a folder", file=sys.stderr)
            return 2
    tests = sorted(
        p.relative_to(work) for p in work.rglob("*")
        if p.is_file() and fnmatch.fnmatchcase(p.relative_to(work).as_posix(), args.tests)
        and p.relative_to(work).parts[0] != "target"
    )
    if not tests:
        print(f"no regression tests match {args.tests}", file=sys.stderr)
        return 1

    with tempfile.TemporaryDirectory(prefix="baseline-") as tmp:
        copy = Path(tmp) / "project"
        shutil.copytree(base, copy, ignore=shutil.ignore_patterns("target"))
        for path in [copy, *copy.rglob("*")]:  # the inputs are read-only
            path.chmod(path.stat().st_mode | 0o200)
        for rel in tests:
            (copy / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(work / rel, copy / rel)
        command = args.command.replace("{classes}", shlex.quote(",".join(t.stem for t in tests)))
        proc = subprocess.run(command, shell=True, cwd=copy, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, errors="replace")
        ran, failed, crashed = 0, [], []
        for report in copy.glob(args.reports):
            for case in ET.parse(report).getroot().iter("testcase"):
                name = f"{case.get('classname', '').rsplit('.', 1)[-1]}.{case.get('name')}"
                if case.find("skipped") is not None:
                    continue
                ran += 1
                if case.find("failure") is not None:
                    failed.append(name)
                elif case.find("error") is not None:
                    crashed.append(name)
        tail = "\n".join(proc.stdout.rstrip().splitlines()[-40:])

    if failed:
        print(f"OK: {len(failed)} of {ran} regression tests fail without the fix: {', '.join(failed)}")
        return 0
    if ran and not crashed:
        print(f"all {ran} regression tests pass on the code from before the fix, so they don't "
              f"demonstrate the bug", file=sys.stderr)
    elif crashed:
        print(f"without the fix the regression tests crash instead of failing an assertion: "
              f"{', '.join(crashed)}\n{tail}", file=sys.stderr)
    else:
        print(f"the regression tests didn't run on the code from before the fix (do they compile "
              f"without it?):\n{tail}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
