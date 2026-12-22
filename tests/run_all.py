"""Runs every check script in tests/ and reports which passed.

    uv run python tests/run_all.py            # all of them
    uv run python tests/run_all.py pr usage   # check_pr.py and check_usage.py
    uv run python tests/run_all.py -j 1       # one at a time (default: up to 4 at once)

Each check_*.py is a standalone script that prints PASS/FAIL per check and ends
with "ALL PASS" or "N FAILED: [...]". They build their own temporary workspaces
and state databases, so they don't touch .orchestrator/ or each other.
"""
import argparse
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent


def run(script: Path):
    start = time.monotonic()
    proc = subprocess.run([sys.executable, str(script)], cwd=HERE.parent, capture_output=True, text=True)
    return script, proc, time.monotonic() - start


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("scripts", nargs="*", help="e.g. pr usage (default: all)")
    ap.add_argument("-j", "--jobs", type=int, default=min(4, max(1, (os.cpu_count() or 2) // 2)))
    args = ap.parse_args()
    wanted = args.scripts
    scripts = sorted(HERE.glob("check_*.py"))
    if wanted:
        scripts = [s for s in scripts if s.stem.removeprefix("check_") in wanted or s.stem in wanted]
        if not scripts:
            print(f"No check scripts match {wanted}")
            return 2
    failed = []
    pool = ThreadPoolExecutor(max(1, args.jobs))
    for script, proc, seconds in pool.map(run, scripts):
        out = proc.stdout + proc.stderr
        lines = [l for l in out.strip().splitlines() if l.strip()]
        last = lines[-1] if lines else "(no output)"
        ok = proc.returncode == 0 and last == "ALL PASS"
        checks = sum(1 for l in lines if l.startswith(("PASS ", "FAIL ")))
        print(f"{'ok  ' if ok else 'FAIL'} {script.name:<22} {checks:>3} checks  {seconds:5.1f}s"
              + ("" if ok else f"  {last}"))
        if not ok:
            failed.append(script.name)
            print("\n".join("     " + l for l in lines if l.startswith("FAIL ") or "Error" in l or "Traceback" in l))
    print(f"\n{len(scripts) - len(failed)} of {len(scripts)} scripts passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
