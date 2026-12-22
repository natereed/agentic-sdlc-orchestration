"""Exit-gate helper: run a command, and on failure show only the end of its output.

    python quiet.py [--tail N] -- COMMAND [ARGS ...]

A failing build prints thousands of lines; the gate's message becomes the
agent's retry feedback, so only the last N lines (default 80) are kept. Exits
with the command's own status. Runs in the current folder (the gate's staging
folder).
"""
import argparse
import subprocess
import sys


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--tail", type=int, default=80)
    ap.add_argument("command", nargs=argparse.REMAINDER)
    args = ap.parse_args(argv)
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        print("no command given", file=sys.stderr)
        return 2
    try:
        proc = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    except FileNotFoundError:
        print(f"{command[0]}: command not found", file=sys.stderr)
        return 127
    if proc.returncode != 0:
        lines = proc.stdout.rstrip().splitlines()
        shown = lines[-args.tail:]
        if len(lines) > len(shown):
            print(f"... ({len(lines) - len(shown)} earlier lines omitted)", file=sys.stderr)
        print("\n".join(shown), file=sys.stderr)
        print(f"`{' '.join(command)}` exited with status {proc.returncode}", file=sys.stderr)
    return proc.returncode


if __name__ == "__main__":
    sys.exit(main())
