import argparse
import asyncio
import functools
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

from orchestrator.engine import (
    REQUEST_FILENAME,
    REQUEST_ID,
    OrchestrationEngine,
    StageSpec,
    UncommittedChanges,
    UpstreamArtifact,
)
from orchestrator.loader import load_workflow_from_yaml
from orchestrator.state import StateStore

WORKSPACE_DIR = Path(".orchestrator/workspace")
DEFAULT_WORKFLOW = "workflows/sdlc.yaml"

# Example request used by the demo; also a handy --request for live runs.
WEBHOOK_REQUEST = """\
Build an idempotent webhook ingestion API in Python 3 using only the standard library.
- Accept POST /webhooks; each event carries an X-Event-ID header.
- Deduplicate by event ID: a repeated event is acknowledged but not processed twice.
- Verify an HMAC-SHA256 signature of the body (X-Signature header) against a shared secret.
- Persist an audit trail of every received event (SQLite is fine).
"""


# ---------------------------------------------------------------------------
# 1. Claude Code Executors (Live CLI vs. Deterministic Demo Simulator)
# ---------------------------------------------------------------------------
MAX_LISTED_FILES = 200


def describe_upstream(upstream_ctx: Dict[str, UpstreamArtifact]) -> str:
    """Lists upstream files by path; the agent reads the ones it needs with its Read tool."""
    if not upstream_ctx:
        return ""
    lines = [
        "### Upstream artifacts",
        "Read-only copies of the outputs this stage depends on. Their contents are not "
        "included here: use the Read tool on the files you need.",
    ]
    for dep in upstream_ctx.values():
        lines.append(f"- {dep.node_id}: {dep.root}/")
        if not dep.files:
            lines.append("  (no output)")
        for rel in dep.files[:MAX_LISTED_FILES]:
            lines.append(f"  - {rel}")
        if len(dep.files) > MAX_LISTED_FILES:
            lines.append(f"  - ... and {len(dep.files) - MAX_LISTED_FILES} more files in that folder")
    return "\n".join(lines)


async def live_claude_executor(
    spec: StageSpec,
    upstream_ctx: Dict[str, UpstreamArtifact],
    feedback: Optional[str],
    staging_dir: Path,
    *,
    agent_configs: Dict[str, dict],
) -> tuple[str, str]:
    """Invokes Claude Code headlessly, configured per stage from the workflow YAML.

    Bind agent_configs with functools.partial so the result matches the engine's
    (spec, upstream_ctx, feedback, staging_dir) executor signature. Claude runs
    inside staging_dir, the stage's private working folder.
    """
    cfg = agent_configs.get(spec.node_id, {})
    role = cfg.get("role", "Software Engineer")
    instructions = cfg.get("prompt_template", "").strip()
    allowed_tools: List[str] = cfg.get("allowed_tools", [])

    context_blob = describe_upstream(upstream_ctx)
    if spec.artifact_dir:
        deliverable = (
            f"Your working directory is this stage's output folder ('{spec.artifact_ref}'). "
            f"Create or edit the deliverable files there with your tools. It starts with the last "
            f"accepted version, if there is one. Only files matching {spec.include} are kept, and "
            f"nothing is accepted until it passes validation. When you're done, reply with a short "
            f"summary of what you changed."
        )
        if spec.seed_from:
            deliverable += (
                f" The folder also holds read-only copies of the output of {spec.seed_from}. "
                f"Do not modify, move or delete them: they are not part of your output, and "
                f"changing them fails the stage."
            )
        retry_fix = "Your previous attempt's files are still in the folder; fix them in place."
    else:
        deliverable = (
            f"Your final response becomes the complete contents of '{spec.artifact_path}'. "
            f"Reply with only those contents: no commentary, and do not wrap them in a code fence."
        )
        retry_fix = "Fix this issue."
    retry_clause = (
        f"\n\nPREVIOUS ATTEMPT FAILED VALIDATION:\n{feedback}\n{retry_fix}" if feedback else ""
    )
    blocked_rule = (
        "If you cannot do this stage's work because an input is missing or unusable, do not "
        "produce a placeholder deliverable. Instead, reply with exactly one line: "
        "STAGE-BLOCKED: <what is missing>"
    )
    prompt = f"{instructions}\n\n{deliverable}\n\n{blocked_rule}\n\n{context_blob}{retry_clause}"

    cmd = [
        "claude",
        "-p",
        "--output-format", "json",
        "--append-system-prompt",
        f"You are the {role}, executing SDLC stage '{spec.node_id}'.",
    ]
    if allowed_tools:
        tools = ",".join(allowed_tools)
        # --tools limits which built-ins exist; --allowedTools pre-approves them
        # so headless runs don't stall on permission prompts.
        cmd += ["--tools", tools, "--allowedTools", tools]
    # The upstream snapshots sit outside Claude's working folder; grant it access to them.
    input_dirs = sorted({str(dep.root.parent) for dep in upstream_ctx.values()})
    if input_dirs:
        cmd += ["--add-dir", *input_dirs]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(staging_dir),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    # Prompt goes over stdin so it can't be swallowed by the variadic tool flags.
    stdout, stderr = await proc.communicate(prompt.encode("utf-8"))
    if proc.returncode != 0:
        raise RuntimeError(f"Claude CLI error: {stderr.decode().strip() or stdout.decode().strip()}")

    payload = json.loads(stdout.decode())
    if payload.get("is_error"):
        raise RuntimeError(f"Claude CLI reported an error: {payload.get('result', '')}")
    result_text = payload.get("result", "")
    rationale = (
        f"Generated by '{role}' via Claude Code CLI "
        f"(tools={allowed_tools or 'default'}, cost_usd={payload.get('total_cost_usd', 'n/a')})"
    )
    if spec.artifact_dir:
        # For folder stages the reply is a change summary, not the artifact.
        rationale += f"\nSummary: {result_text.strip()[:1000]}"
    return result_text, rationale


class SimulatedClaudeExecutor:
    """Simulates Claude Code responses, including an intentional first-attempt gate failure."""

    def __init__(self):
        self.fail_once = True

    async def __call__(
        self,
        spec: StageSpec,
        upstream_ctx: Dict[str, UpstreamArtifact],
        feedback: Optional[str],
        staging_dir: Path,
    ) -> tuple[str, str]:
        await asyncio.sleep(0.15)  # Simulate realistic async execution & parallel overlap

        if spec.node_id == "requirements":
            return (
                "# Functional Requirements\n- FR-1: Build idempotent webhook ingestion API.\n- FR-2: Persist audit trail.",
                "Extracted structured requirements from initial prompt.",
            )

        if spec.node_id == "architecture":
            # Demonstrate bounded self-healing retry on first attempt
            if self.fail_once and not feedback:
                self.fail_once = False
                return (
                    "# System Architecture\nUses async queue + PostgreSQL.",
                    "Drafted initial architecture (omitted trade-offs).",
                )
            # Read upstream from its path, as Claude would with the Read tool.
            req = upstream_ctx["requirements"]
            req_summary = (req.root / req.files[0]).read_text(encoding="utf-8").splitlines()[-1]
            return (
                f"# System Architecture\nAligned with: {req_summary}\n\n## Trade-offs\nChose SQLite/Postgres over Kafka for operational simplicity.",
                "Incorporated upstream requirements and added explicit trade-offs.",
            )

        if spec.node_id == "implementation":
            # Folder stage: write files into the staging folder, as Claude would with its tools.
            (staging_dir / "webhooks").mkdir(parents=True, exist_ok=True)
            (staging_dir / "webhooks" / "__init__.py").write_text(
                "from .handler import handle_webhook\n", encoding="utf-8"
            )
            (staging_dir / "webhooks" / "dedupe.py").write_text(
                "_seen: set[str] = set()\n\n\n"
                "def first_time(event_id: str) -> bool:\n"
                "    if event_id in _seen:\n        return False\n"
                "    _seen.add(event_id)\n    return True\n",
                encoding="utf-8",
            )
            (staging_dir / "webhooks" / "handler.py").write_text(
                "from .dedupe import first_time\n\n\n"
                "def handle_webhook(event_id: str, payload: dict) -> dict:\n"
                "    status = 'accepted' if first_time(event_id) else 'duplicate'\n"
                "    return {'status': status, 'id': event_id}\n",
                encoding="utf-8",
            )
            return (
                "Wrote webhooks/ package: handler.py, dedupe.py, __init__.py.",
                "Implemented idempotent handler matching approved architecture.",
            )

        if spec.node_id == "testing":
            # Folder stage seeded with the implementation: add tests beside it plus a report.
            (staging_dir / "tests").mkdir(exist_ok=True)
            (staging_dir / "tests" / "__init__.py").write_text("", encoding="utf-8")
            (staging_dir / "tests" / "test_qa_handler.py").write_text(
                "import unittest\n\nfrom webhooks import handle_webhook\n\n\n"
                "class HandlerContract(unittest.TestCase):\n"
                "    def test_duplicate_is_acknowledged_not_reprocessed(self):\n"
                "        self.assertEqual(handle_webhook('qa-1', {})['status'], 'accepted')\n"
                "        self.assertEqual(handle_webhook('qa-1', {})['status'], 'duplicate')\n",
                encoding="utf-8",
            )
            (staging_dir / "test_report.txt").write_text(
                "Test Suite Summary: 1 passed, 0 failed. Status: PASSED\n", encoding="utf-8"
            )
            return (
                "Added tests/test_qa_handler.py and test_report.txt.",
                "Executed unit and contract tests against implementation.",
            )

        if spec.node_id == "documentation":
            return (
                "# API Documentation\nEndpoint: `POST /webhooks` — Requires `X-Event-ID` header.",
                "Generated API reference from implementation signatures.",
            )

        if spec.node_id == "release_readiness":
            return (
                json.dumps({"ready": True, "checks": ["tests_passed", "docs_synced", "policy_clean"]}),
                "Verified all parallel branches passed and compliance checks are green.",
            )

        return "Completed", "Default rationale"


# ---------------------------------------------------------------------------
# 2. Workflow & Workspace Helpers
# ---------------------------------------------------------------------------
def save_request(run_id: str, text: str):
    """Stores the run's request. Changing it later marks every stage out of date."""
    run_dir = WORKSPACE_DIR / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    (run_dir / REQUEST_FILENAME).write_text(text.strip() + "\n", encoding="utf-8")


def print_status(store: StateStore, run_id: str, stages: List[StageSpec]):
    print(f"\n{'STAGE':<20} {'STATUS':<20} {'ATTEMPTS':<10} {'OUTPUT_HASH':<18} {'COMMIT':<10}")
    print("-" * 82)
    for stage in stages:
        rec = store.get_node(run_id, stage.node_id)
        commit = (rec.checkpoint_ref or "-")[:10]
        print(
            f"{rec.node_id:<20} {rec.status.value:<20} {rec.attempt:<10} {(rec.output_hash or '-'):<18} {commit:<10}"
        )
        if rec.status.value in ("FAILED", "ROLLED_BACK", "STALE") and rec.last_error:
            print(f"  └─ {rec.last_error}")


def print_history(store: StateStore, run_id: str, node: Optional[str] = None):
    """Who changed each artifact, and why: agent attempts and developers' commits."""
    query = "SELECT * FROM decision_lineage WHERE run_id = ?"
    params: list = [run_id]
    if node:
        query += " AND node_id = ?"
        params.append(node)
    rows = store.conn.execute(query + " ORDER BY id", params).fetchall()
    if not rows:
        print(f"No history for {run_id}" + (f" / {node}" if node else ""))
        return
    for r in rows:
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(r["timestamp"]))
        kind = "external change" if r["attempt"] == 0 else f"attempt {r['attempt']}"
        commit = (r["commit_sha"] or "-")[:10]
        print(f"{when}  {r['node_id']:<18} {kind:<16} {commit:<10}  {r['author'] or '-'}")
        summary = (r["rationale"] or "").strip().splitlines()
        if summary:
            print(f"    {summary[0][:110]}")


def explain_uncommitted(err: UncommittedChanges):
    print(f"Stopped: {err}", file=sys.stderr)
    print(
        "Artifact changes must be committed so the change has an author on record. Commit them, then re-run:\n"
        f"  git -C {err.workspace_dir} add -- {' '.join(err.paths)}\n"
        f"  git -C {err.workspace_dir} commit -m \"<what and why>\"",
        file=sys.stderr,
    )


def commit_as_developer(run_dir: Path, path: str, author: str, message: str):
    """Demo only: a developer's change, merged the way a PR would be."""
    git = ["git", "-C", str(run_dir), "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null"]
    subprocess.run([*git, "add", "--", path], check=True)
    name, email = author.split(" <")
    subprocess.run(
        [*git, "-c", f"user.name={name}", "-c", f"user.email={email.rstrip('>')}",
         "commit", "-q", "-m", message, "--", path],
        check=True,
    )


# ---------------------------------------------------------------------------
# 3. End-to-End Interactive Demo Walkthrough
# ---------------------------------------------------------------------------
async def run_demo(workflow_path: str = DEFAULT_WORKFLOW):
    run_id = "demo-sdlc-001"
    db_file = ".orchestrator/demo_state.db"
    if os.path.exists(db_file):
        os.remove(db_file)
    run_dir = WORKSPACE_DIR / run_id
    shutil.rmtree(run_dir, ignore_errors=True)
    save_request(run_id, WEBHOOK_REQUEST)

    stages, _agent_configs, policy_guard = load_workflow_from_yaml(workflow_path, run_dir)
    store = StateStore(db_file)
    engine = OrchestrationEngine(
        store=store,
        stages=stages,
        executor=SimulatedClaudeExecutor(),
        policy_guard=policy_guard,
        workspace_dir=run_dir,
    )

    print("=== STEP 1: Initial Run (Executes Requirements -> Self-Heals Architecture -> Pauses at HITL) ===")
    status = await engine.run(run_id)
    print(f"Workflow State: {status}")
    print_status(store, run_id, stages)

    print("\n=== STEP 2: Human Approves Architecture Gate -> Parallel Fan-Out & Sync ===")
    engine.approve_node(run_id, "architecture", approver="staff-engineer@company.com")
    status = await engine.run(run_id)
    print(f"Workflow State: {status}")
    print_status(store, run_id, stages)

    print("\n=== STEP 3: A Developer Merges a Requirements Change (PR #42) ===")
    req_path = run_dir / "requirements.md"
    req_path.write_text(
        req_path.read_text(encoding="utf-8") + "\n- FR-3: Enforce HMAC-SHA256 signature verification.",
        encoding="utf-8",
    )
    commit_as_developer(
        run_dir, "requirements.md", "Demo Developer <dev@company.com>",
        "Require HMAC-SHA256 signatures on webhooks (#42)",
    )
    print("Committed 'requirements.md' as dev@company.com. Re-invoking orchestrator...")
    status = await engine.run(run_id)
    print(f"Workflow State after Drift Re-Planning: {status}")
    print_status(store, run_id, stages)

    print("\n=== STEP 4: Re-Approve Updated Architecture & Approve Final Release Readiness ===")
    engine.approve_node(run_id, "architecture", approver="staff-engineer@company.com")
    await engine.run(run_id)
    engine.approve_node(run_id, "release_readiness", approver="release-manager@company.com")

    final_status = await engine.run(run_id)
    print(f"Final Workflow State: {final_status}")
    print_status(store, run_id, stages)

    print("\n=== STEP 4b: Who Changed What (Lineage With Commits and Authors) ===")
    print_history(store, run_id)

    print("\n=== STEP 5: Reliability & Observability Metrics ===")
    print(json.dumps(store.compute_metrics(run_id), indent=2))

    print("\n=== STEP 6: Audit Event Log (Last 10 Events) ===")
    rows = store.conn.execute(
        "SELECT node_id, event_type, duration_ms, metadata FROM audit_events WHERE run_id = ? ORDER BY id DESC LIMIT 10",
        (run_id,),
    ).fetchall()
    for r in reversed(rows):
        dur = f"{r['duration_ms']:.1f}ms" if r["duration_ms"] else "-"
        print(f"  [{r['event_type']:<24}] node={str(r['node_id']):<18} duration={dur:<10} meta={r['metadata']}")

def main():
    parser = argparse.ArgumentParser(description="Agentic SDLC Orchestration CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_run = sub.add_parser("run", help="Start or resume a workflow run")
    p_run.add_argument("--workflow", default=DEFAULT_WORKFLOW)
    p_run.add_argument("--run-id", default="run-001")
    p_run.add_argument("--live", action="store_true", help="Use real claude CLI instead of simulator")
    req = p_run.add_mutually_exclusive_group()
    req.add_argument("--request", help="What to build. Required on a run's first start; "
                                       "giving a new one later re-runs every stage.")
    req.add_argument("--request-file", help="Read the request from this file")
    p_app = sub.add_parser("approve", help="Approve a node paused at an HITL gate")
    p_app.add_argument("--workflow", default=DEFAULT_WORKFLOW)
    p_app.add_argument("--run-id", default="run-001")
    p_app.add_argument("--node", required=True)
    p_app.add_argument("--approver", default="human-reviewer")
    p_app.add_argument("--live", action="store_true", help="Resume with real claude CLI instead of simulator")
    p_rerun = sub.add_parser("rerun", help="Re-run a stage and everything after it, then continue the run")
    p_rerun.add_argument("--workflow", default=DEFAULT_WORKFLOW)
    p_rerun.add_argument("--run-id", default="run-001")
    p_rerun.add_argument("--node", required=True)
    p_rerun.add_argument("--live", action="store_true", help="Use real claude CLI instead of simulator")
    p_stat = sub.add_parser("status", help="Show current DAG node statuses")
    p_stat.add_argument("--workflow", default=DEFAULT_WORKFLOW)
    p_stat.add_argument("--run-id", default="run-001")
    p_hist = sub.add_parser("history", help="Show who changed each artifact: agent attempts and developer commits")
    p_hist.add_argument("--run-id", default="run-001")
    p_hist.add_argument("--node", help="Only this stage")
    p_met = sub.add_parser("metrics", help="Show reliability, retry, rollback, and MTTR metrics")
    p_met.add_argument("--run-id", default="run-001")
    p_stop = sub.add_parser("stop", help="Trigger global SAFE_STOP kill switch")
    p_stop.add_argument("--clear", action="store_true", help="Remove SAFE_STOP lock")
    p_demo = sub.add_parser("demo", help="Run full end-to-end simulation with HITL, drift, and metrics")
    p_demo.add_argument("--workflow", default=DEFAULT_WORKFLOW)
    args = parser.parse_args()
    store = StateStore()
    if args.cmd == "demo":
        asyncio.run(run_demo(args.workflow))
    elif args.cmd == "stop":
        stop_file = Path(".orchestrator/SAFE_STOP")
        if args.clear:
            stop_file.unlink(missing_ok=True)
            print("SAFE_STOP cleared.")
        else:
            stop_file.parent.mkdir(parents=True, exist_ok=True)
            stop_file.touch()
            print("SAFE_STOP activated. All running workflows will halt before next transition.")
    elif args.cmd == "status":
        stages, _, _ = load_workflow_from_yaml(args.workflow, WORKSPACE_DIR / args.run_id)
        print_status(store, args.run_id, stages)
    elif args.cmd == "history":
        print_history(store, args.run_id, args.node)
    elif args.cmd == "metrics":
        print(json.dumps(store.compute_metrics(args.run_id), indent=2))
    elif args.cmd in ("run", "approve", "rerun"):
        run_dir = WORKSPACE_DIR / args.run_id
        stages, agent_configs, policy_guard = load_workflow_from_yaml(args.workflow, run_dir)
        if args.cmd == "run":
            request = getattr(args, "request", None)
            if getattr(args, "request_file", None):
                request = Path(args.request_file).read_text(encoding="utf-8")
            if request:
                save_request(args.run_id, request)
            elif not (run_dir / REQUEST_FILENAME).exists():
                parser.error(f"run '{args.run_id}' has no request yet: pass --request or --request-file")
        if args.live:
            executor = functools.partial(live_claude_executor, agent_configs=agent_configs)
        else:
            executor = SimulatedClaudeExecutor()
        engine = OrchestrationEngine(store, stages, executor, policy_guard, workspace_dir=run_dir)
        if args.cmd == "approve":
            engine.approve_node(args.run_id, args.node, args.approver)
            print(f"Approved '{args.node}' for {args.run_id}.")
        elif args.cmd == "rerun":
            engine.invalidate(args.run_id, args.node)
            print(f"Marked '{args.node}' and everything after it for re-run in {args.run_id}.")
        try:
            result = asyncio.run(engine.run(args.run_id))
        except UncommittedChanges as err:
            explain_uncommitted(err)
            print_status(store, args.run_id, stages)
            sys.exit(1)
        print(f"Workflow state: {result}")
        print_status(store, args.run_id, stages)


if __name__ == "__main__":
    main()