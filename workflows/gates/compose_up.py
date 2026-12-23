"""Exit-gate helper: check that `docker compose up` starts the service in the current folder.

    python compose_up.py --url http://localhost:8080/actuator/health/readiness [--timeout 120]

Builds and starts the folder's compose file under a project name of its own, waits
until the URL answers 200, then removes the containers, volumes and images it made.
Fails if something already answers at the URL: that would pass for the service.
"""
import argparse
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request


def answer(url: str):
    """The URL's HTTP status, or None if nothing answers."""
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return resp.status
    except urllib.error.HTTPError as err:
        return err.code
    except (OSError, ValueError):
        return None


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--url", required=True)
    ap.add_argument("--timeout", type=float, default=120, help="seconds to wait for the URL once the containers are up")
    args = ap.parse_args(argv)

    if answer(args.url) is not None:
        print(f"Something already answers at {args.url}: stop it first (a `docker compose up` left running?)", file=sys.stderr)
        return 1

    compose = ["docker", "compose", "-p", f"sdlc-gate-{os.getpid()}"]

    def run(*command, tail=40):
        proc = subprocess.run([*compose, *command], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, errors="replace")
        return proc.returncode, "\n".join(proc.stdout.rstrip().splitlines()[-tail:])

    try:
        code, output = run("up", "-d", "--build")
        if code != 0:
            print(f"{output}\n`docker compose up` exited with status {code}", file=sys.stderr)
            return 1
        start = time.monotonic()
        while True:
            status = answer(args.url)
            if status == 200:
                print(f"docker compose up: {args.url} answered 200 after {time.monotonic() - start:.0f}s")
                return 0
            if time.monotonic() - start > args.timeout:
                print(f"{run('logs', '--no-color')[1]}\n{args.url} did not answer 200 within {args.timeout:.0f}s "
                      f"of `docker compose up` (last answer: {status or 'none'})", file=sys.stderr)
                return 1
            time.sleep(1)
    except FileNotFoundError:
        print("docker: command not found", file=sys.stderr)
        return 127
    finally:
        try:
            run("down", "-v", "--rmi", "local")
        except FileNotFoundError:
            pass


if __name__ == "__main__":
    sys.exit(main())
