"""Runs every check script in tests/ and reports which passed.

    uv run python tests/run_all.py            # all of them
    uv run python tests/run_all.py pr usage   # check_pr.py and check_usage.py

Each check_*.py is a standalone script that prints PASS/FAIL per check and ends
with "ALL PASS" or "N FAILED: [...]". They build their own temporary workspaces
and state databases, so they don't touch .orchestrator/.
"""
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent


def main() -> int:
    wanted = sys.argv[1:]
    scripts = sorted(HERE.glob("check_*.py"))
    if wanted:
        scripts = [s for s in scripts if s.stem.removeprefix("check_") in wanted or s.stem in wanted]
        if not scripts:
            print(f"No check scripts match {wanted}")
            return 2
    failed = []
    for script in scripts:
        start = time.monotonic()
        proc = subprocess.run([sys.executable, str(script)], cwd=HERE.parent, capture_output=True, text=True)
        out = proc.stdout + proc.stderr
        lines = [l for l in out.strip().splitlines() if l.strip()]
        last = lines[-1] if lines else "(no output)"
        ok = proc.returncode == 0 and last == "ALL PASS"
        checks = sum(1 for l in lines if l.startswith(("PASS ", "FAIL ")))
        print(f"{'ok  ' if ok else 'FAIL'} {script.name:<22} {checks:>3} checks  {time.monotonic() - start:5.1f}s"
              + ("" if ok else f"  {last}"))
        if not ok:
            failed.append(script.name)
            print("\n".join("     " + l for l in lines if l.startswith("FAIL ") or "Error" in l or "Traceback" in l))
    print(f"\n{len(scripts) - len(failed)} of {len(scripts)} scripts passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
