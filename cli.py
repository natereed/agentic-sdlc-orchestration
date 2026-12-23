import argparse
import asyncio
import functools
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

import yaml

from orchestrator.engine import (
    BASELINE_ID,
    REQUEST_FILENAME,
    REQUEST_ID,
    OrchestrationEngine,
    StageSpec,
    UncommittedChanges,
    ApprovalRefused,
    UpstreamArtifact,
    UsageLimitReached,
)
from orchestrator.forge import APPROVED, CHANGES_REQUESTED, COMMENTED, LocalForge, make_forge
from orchestrator.gitrepo import RunRepo
from orchestrator.loader import load_baseline, load_limits, load_people, load_review_config, load_workflow_from_yaml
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
        note = " (the existing code this run changes, as it was when the run started)" if dep.node_id == BASELINE_ID else ""
        lines.append(f"- {dep.node_id}: {dep.root}/{note}")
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
    if spec.agent_variant == "fallback":
        # The stage's agent settings with the workflow's `fallback.agent` overrides.
        cfg = cfg["fallback"]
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
        f"\n\nFEEDBACK ON YOUR PREVIOUS ATTEMPT (validation failures or a code review):\n{feedback}\n{retry_fix}"
        if feedback
        else ""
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
    if cfg.get("model"):
        cmd += ["--model", cfg["model"]]
    if allowed_tools:
        tools = ",".join(allowed_tools)
        # --tools limits which built-ins exist; --allowedTools pre-approves them
        # so headless runs don't stall on permission prompts.
        cmd += ["--tools", tools, "--allowedTools", tools]
    # The upstream snapshots sit outside Claude's working folder; grant it access to them.
    input_dirs = sorted({str(dep.root.parent) for dep in upstream_ctx.values()})
    if input_dirs:
        cmd += ["--add-dir", *input_dirs]

    if spec.call_budget_usd is not None:
        # What's left of the stage's and the run's budgets: Claude stops at this.
        cmd += ["--max-budget-usd", f"{max(spec.call_budget_usd, 0.01):.2f}"]

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(staging_dir),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,  # so a cancelled call can kill Claude and its tools' processes
    )
    try:
        # Prompt goes over stdin so it can't be swallowed by the variadic tool flags.
        stdout, stderr = await proc.communicate(prompt.encode("utf-8"))
    except asyncio.CancelledError:
        # Timed out, or the run was stopped: don't leave Claude running.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await proc.wait()
        raise

    try:
        payload = json.loads(stdout.decode())
    except json.JSONDecodeError:
        payload = {}
    # Claude Code's own estimate: tokens x API list price. Not a charge on a subscription plan.
    cost = payload.get("total_cost_usd")
    failed = proc.returncode != 0 or payload.get("is_error") or not payload
    detail = payload.get("result") or stderr.decode().strip() or stdout.decode().strip()
    # A plan's usage limit has come back both as an error and as a short "result".
    if failed or len(detail) < 300:
        limit = usage_limit(detail)
        if limit:
            raise UsageLimitReached(f"Claude usage limit: {detail.strip()[:200]}", limit["resets"], cost)
    if failed:
        raise AgentError(f"Claude CLI error: {detail}", cost)
    result_text = payload.get("result", "")
    rationale = (
        f"Generated by '{role}' via Claude Code CLI "
        f"(model={cfg.get('model') or 'default'}, tools={allowed_tools or 'default'}, "
        f"est_cost_usd={payload.get('total_cost_usd', 'n/a')})"
    )
    if spec.artifact_dir:
        # For folder stages the reply is a change summary, not the artifact. Keep all of it: reviewers read it.
        rationale += f"\nSummary: {result_text.strip()}"
    return result_text, rationale, {"cost_usd": cost}


# Messages Claude Code gives when a subscription plan's limit is hit, e.g.
# "Claude AI usage limit reached|1767225600", "You've hit your limit · resets 3pm (Europe/London)",
# "5-hour limit reached ∙ resets 2am", "Weekly limit reached ∙ resets Mon 9am".
USAGE_LIMIT_RE = re.compile(
    r"usage limit reached|hit your (?:usage )?limit|\b(?:5-hour|session|weekly|opus|sonnet)\b[\w -]{0,20}limit reached",
    re.IGNORECASE,
)
RESETS_RE = re.compile(r"\bresets?\s+(?:at\s+)?(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
EPOCH_RE = re.compile(r"limit reached\|(\d{9,11})\b", re.IGNORECASE)


def usage_limit(detail: str) -> Optional[dict]:
    """{"resets": when or None} if Claude's message says the plan's usage limit was hit."""
    if not detail or not USAGE_LIMIT_RE.search(detail):
        return None
    epoch = EPOCH_RE.search(detail)
    if epoch:
        resets = time.strftime("%Y-%m-%d %H:%M %Z", time.localtime(int(epoch.group(1))))
    else:
        match = RESETS_RE.search(detail)
        resets = match.group(1).strip(" .") if match else None
    return {"resets": resets}


class AgentError(RuntimeError):
    """A failed agent call, with what it cost (counted against budgets)."""

    def __init__(self, message: str, cost_usd: Optional[float] = None):
        super().__init__(message)
        self.cost_usd = cost_usd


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
            # Like Claude, it edits what's already there (the accepted version, or the open
            # PR's latest revision) rather than starting over.
            pkg = staging_dir / "webhooks"
            pkg.mkdir(parents=True, exist_ok=True)
            if feedback and "Changes were requested" in feedback:
                (pkg / "dedupe.py").write_text(
                    "import threading\n\n"
                    "_seen: set[str] = set()\n"
                    "_lock = threading.Lock()\n\n\n"
                    "def first_time(event_id: str) -> bool:\n"
                    "    with _lock:  # check-and-add must be atomic across request threads\n"
                    "        if event_id in _seen:\n            return False\n"
                    "        _seen.add(event_id)\n        return True\n",
                    encoding="utf-8",
                )
                return (
                    "Made first_time() atomic with a lock, as requested in review.",
                    "Addressed review: guarded the dedupe check-and-add with a lock.",
                )
            if (pkg / "handler.py").exists():
                return "No changes needed.", "Implementation already matches the approved architecture."
            (pkg / "__init__.py").write_text(
                "from .handler import handle_webhook\n", encoding="utf-8"
            )
            (pkg / "dedupe.py").write_text(
                "_seen: set[str] = set()\n\n\n"
                "def first_time(event_id: str) -> bool:\n"
                "    if event_id in _seen:\n        return False\n"
                "    _seen.add(event_id)\n    return True\n",
                encoding="utf-8",
            )
            (pkg / "handler.py").write_text(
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


def build_engine(store: StateStore, workflow_path: str, run_id: str, live: bool):
    """The engine for a run: its stages, executor, policy guard and (if needed) forge."""
    run_dir = WORKSPACE_DIR / run_id
    stages, agent_configs, policy_guard = load_workflow_from_yaml(workflow_path, run_dir)
    review = load_review_config(workflow_path)
    # PR stages and human stages need a forge; so do issues for blocked stages.
    needs_forge = review["blocked_issues"] or any(s.review == "pr" or s.executor == "human" for s in stages)
    forge = make_forge(review, store.conn, run_dir, run_id) if needs_forge else None
    if live:
        executor = functools.partial(live_claude_executor, agent_configs=agent_configs)
    else:
        executor = SimulatedClaudeExecutor()
    limits = load_limits(yaml.safe_load(Path(workflow_path).read_text(encoding="utf-8")))
    engine = OrchestrationEngine(
        store, stages, executor, policy_guard, workspace_dir=run_dir,
        forge=forge, max_review_rounds=review["max_rounds"], blocked_issues=review["blocked_issues"],
        max_run_cost_usd=limits["max_cost_usd"], people=load_people(workflow_path),
        baseline=load_baseline(workflow_path),
    )
    return engine, stages


def whoami() -> Optional[str]:
    """The local identity: git's user.email. Self-asserted, like --approver; GitHub logins are verified."""
    try:
        out = subprocess.run(["git", "config", "user.email"], capture_output=True, text=True)
    except OSError:
        return None
    return out.stdout.strip() or None


def identity(given: Optional[str], flag: str) -> str:
    who = given or whoami()
    if not who:
        sys.exit(f"Who are you? Pass {flag}, or set git config user.email.")
    return who


def local_forge(store: StateStore, workflow_path: str, run_id: str) -> LocalForge:
    if load_review_config(workflow_path)["forge"] != "local":
        sys.exit("This workflow's PRs and issues are on GitHub: use them there.")
    return LocalForge(store.conn, RunRepo(WORKSPACE_DIR / run_id), run_id)


def print_prs(forge: LocalForge):
    rows = forge.list()
    if not rows:
        print("No pull requests.")
    for pr in rows:
        reviews = forge.activity(pr["number"], kind="review")
        last = f"; last review: {reviews[-1]['state']} by {reviews[-1]['actor']}" if reviews else ""
        print(f"#{pr['number']:<3} {pr['state']:<7} {pr['title']}  ({pr['branch']}{last})")


def print_pr(forge: LocalForge, number: int, diff: bool):
    pr = forge.get(number)
    print(f"PR #{number}: {pr['title']}\nState: {pr['state']}   {pr['branch']} -> {pr['base']}\n")
    print(pr["body"] or "")
    print("--- activity ---")
    for a in forge.activity(number):
        sha = f" @{a['commit_sha'][:10]}" if a["commit_sha"] else ""
        state = f" {a['state']}" if a["state"] else ""
        print(f"{a['created_at'][:19]}  {a['kind']}{state} by {a['actor']}{sha}")
        for line in (a["body"] or "").strip().splitlines()[:8]:
            print(f"    {line}")
    print("--- changes ---")
    print(forge.diff(number, stat=not diff))


def check_workflow(store: StateStore, run_id: str, given: Optional[str], changes_run: bool = False):
    """Exits, with the command to use instead, if the run doesn't exist or belongs to another workflow file.

    given is the --workflow option, or None if it was left out. A run doesn't record its workflow,
    so this compares stage ids. A workflow may gain, lose or rename stages between runs, so a
    difference alone isn't refused, except in a command that changes the run and relies on the
    default: that would add another workflow's stages to the run, and could start them.
    """
    if not store.run_exists(run_id):
        sys.exit(f"No run '{run_id}'. Runs: {', '.join(store.run_ids()) or 'none yet'}")

    def stage_ids(path) -> set:
        raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        return {item.get("id") for item in raw.get("stages", [])}

    path = given or DEFAULT_WORKFLOW
    recorded, listed = set(store.node_ids(run_id)), stage_ids(path)
    renamed = bool(recorded - listed and listed - recorded)  # stages missing on both sides
    if recorded == listed or not recorded:
        return
    fits = [p for p in sorted(Path(DEFAULT_WORKFLOW).parent.glob("*.yaml")) if stage_ids(p) == recorded]
    if fits and (renamed or (changes_run and not given)):
        commands = "\n".join(f"  {command_with_workflow(str(p))}" for p in fits)
        sys.exit(f"Run '{run_id}' isn't a run of {path}: their stages differ. Use:\n{commands}")
    if not renamed:
        return
    gone = f"this run has stages that aren't in {path}: {', '.join(sorted(recorded - listed))}"
    if changes_run and not recorded & listed:
        sys.exit(f"Refused: {gone}. They have no stage in common. Pass the run's own workflow with --workflow.")
    if changes_run and not given:
        sys.exit(f"Refused: {gone}. Pass the run's own workflow with --workflow. If you renamed or replaced "
                 f"stages in {path}, confirm it:\n  {command_with_workflow(path)}")
    print(f"\nWARNING: {gone}. If it belongs to another workflow, pass --workflow.")


def command_with_workflow(path: str) -> str:
    """The command being run, with this --workflow."""
    words, argv = [], iter(sys.argv[1:])
    for word in argv:
        if word == "--workflow":
            next(argv, None)
        elif not word.startswith("--workflow="):
            words.append(word)
    return shlex.join(["python", "cli.py", *words, "--workflow", path])


def print_status(
    store: StateStore, run_id: str, stages: List[StageSpec], max_cost_usd: Optional[float] = None,
    engine: Optional[OrchestrationEngine] = None,
):
    halted = store.halt_reason(run_id)
    if halted and halted.startswith("paused"):
        print(f"\nPAUSED: {halted[len('paused: '):]}. It retries on the next cli.py run.")
    elif halted:
        print(f"\nSTOPPED: {halted}. Clear it with: cli.py stop --run-id {run_id} --clear"
              if halted.startswith("run stopped") else f"\nSTOPPED: {halted}. Clear it with: cli.py stop --clear")
    spent = store.agent_spend(run_id)
    if spent or max_cost_usd:
        limit = f" of ${max_cost_usd:.2f} budget" if max_cost_usd else ""
        print(f"\nAgent usage: est. ${spent:.2f}{limit} (API-equivalent; not billed on a subscription plan)")
    print(f"\n{'STAGE':<20} {'STATUS':<20} {'ATTEMPTS':<10} {'OUTPUT_HASH':<18} {'COMMIT':<10}")
    print("-" * 82)
    recorded = store.node_ids(run_id)
    for stage in stages:
        if stage.node_id not in recorded:  # added to the workflow since the run last started
            print(f"{stage.node_id:<20} {'NOT_STARTED':<20} {0:<10} {'-':<18} {'-':<10}")
            continue
        rec = store.get_node(run_id, stage.node_id)
        commit = (rec.checkpoint_ref or "-")[:10]
        print(
            f"{rec.node_id:<20} {rec.status.value:<20} {rec.attempt:<10} {(rec.output_hash or '-'):<18} {commit:<10}"
        )
        if rec.last_error and (
            rec.status.value in ("FAILED", "ROLLED_BACK", "STALE") or rec.last_error.startswith("Rolled back")
        ):
            print(f"  └─ {rec.last_error}")
        pr = store.get_stage_pr(run_id, stage.node_id) if stage.review == "pr" else None
        if pr and pr.state == "OPEN" and rec.status.value == "AWAITING_APPROVAL":
            print(f"  └─ PR #{pr.number} awaiting review: {pr.url}")
        if engine and stage.approval and rec.status.value == "AWAITING_APPROVAL":
            print(f"  └─ approval: {engine.approval_needs(run_id, stage.node_id)}")
        task = store.get_task(run_id, stage.node_id)
        if task and task.state == "OPEN" and task.kind == "assignment" and rec.status.value == "AWAITING_HUMAN":
            who = ", ".join(stage.assignees) or "unassigned"
            due = f", due {time.strftime('%Y-%m-%d %H:%M', time.localtime(task.due_at))}" if task.due_at else ""
            overdue = " (overdue)" if task.escalated else ""
            print(f"  └─ assigned to {who}{due}{overdue}: issue #{task.number} {task.url}")
            print(f"     deliver on branch {task.branch}" + (f"; {rec.last_error}" if rec.last_error else ""))
        if task and task.state == "OPEN" and task.kind == "blocked":
            print(f"  └─ asked for help in issue #{task.number}: {task.url}")


def print_tasks(store: StateStore, run_id: str):
    tasks = store.list_tasks(run_id)
    if not tasks:
        print("No assignments or blocked-stage issues.")
    for t in tasks:
        kind = "assigned" if t.kind == "assignment" else "blocked"
        extra = f"  branch {t.branch}" if t.branch else f"  {t.reason[:70]}" if t.reason else ""
        print(f"#{t.number:<3} {t.state:<6} {kind:<9} {t.node_id:<18} {t.url}{extra}")


def print_task(forge: LocalForge, store: StateStore, run_id: str, node: str):
    task = store.get_task(run_id, node)
    if task is None:
        sys.exit(f"'{node}' has no assignment or blocked-stage issue in {run_id}.")
    issue = forge.get_issue(task.number)
    print(f"Issue #{task.number}: {issue['title']}\nState: {issue['state']}"
          + (f"   Assignees: {issue['assignees']}" if issue["assignees"] else "") + "\n")
    print(issue["body"] or "")
    print("--- activity ---")
    for a in forge.activity(task.number):
        print(f"{a['created_at'][:19]}  {a['kind']} by {a['actor']}")
        for line in (a["body"] or "").strip().splitlines()[:12]:
            print(f"    {line}")


def checkout_task(store: StateStore, workflow_path: str, run_id: str, node: str, path: str):
    """Gives a person a working copy of their assignment's branch."""
    task = store.get_task(run_id, node)
    if task is None or task.kind != "assignment" or task.state != "OPEN":
        sys.exit(f"'{node}' has no open assignment in {run_id}.")
    run_dir = WORKSPACE_DIR / run_id
    review = load_review_config(workflow_path)
    if review["forge"] == "github":
        remote = RunRepo(run_dir)._git("remote", "get-url", review["remote"]).strip()
        print(f"The assignment is on GitHub ({task.url}). Work in your own clone:\n"
              f"  git clone {remote} && cd <repo> && git switch {task.branch}\n"
              f"Commit there and push; the orchestrator checks each push on its next run.")
        return
    RunRepo(run_dir)._git("worktree", "add", "-q", str(Path(path).resolve()), task.branch)
    workflow = f" --workflow {workflow_path}" if workflow_path != DEFAULT_WORKFLOW else ""
    print(f"Checked out {task.branch} at {path}. Commit your work there (no push needed), then:\n"
          f"  python cli.py run{workflow} --run-id {run_id}\n"
          f"to have it checked. When it's merged, remove the checkout with:\n"
          f"  git -C {run_dir} worktree remove {path}")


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
        kind = (
            "rollback" if r["prompt_hash"] == "rollback"
            else "external change" if r["attempt"] == 0 else f"attempt {r['attempt']}"
        )
        commit = (r["commit_sha"] or "-")[:10]
        approved = f"  approved by {r['approved_by']}" if r["approved_by"] else ""
        print(f"{when}  {r['node_id']:<18} {kind:<16} {commit:<10}  {r['author'] or '-'}{approved}")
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

    store = StateStore(db_file)
    engine, stages = build_engine(store, workflow_path, run_id, live=False)
    forge = engine.forge

    async def step(title: str):
        print(f"\n=== {title} ===")
        status = await engine.run(run_id)
        print(f"Workflow State: {status}")
        print_status(store, run_id, stages, engine=engine)

    def open_pr(node: str) -> int:
        return store.get_stage_pr(run_id, node).number

    print("=== STEP 1: Initial Run (Executes Requirements -> Self-Heals Architecture -> Pauses at HITL) ===")
    status = await engine.run(run_id, requested_by="pat@example.com")
    print(f"Workflow State: {status}")
    print_status(store, run_id, stages, engine=engine)

    engine.approve_node(run_id, "architecture", approver="ana@example.com")
    await step("STEP 2: Architecture Approved -> Implementation Opens a Pull Request")
    print()
    print_prs(forge)

    number = open_pr("implementation")
    forge.submit_review(
        number, "ben@example.com", CHANGES_REQUESTED,
        "dedupe.first_time() checks and adds without a lock: two concurrent deliveries of the "
        "same event can both be processed. Make it atomic.",
    )
    await step(f"STEP 3: Reviewer Requests Changes on PR #{number} -> Agent Pushes a Revision")
    print()
    print_pr(forge, number, diff=False)

    forge.submit_review(number, "ben@example.com", APPROVED, "Thanks, LGTM.")
    await step(f"STEP 4: PR #{number} Approved -> Merged; Testing Opens Its PR, Docs Run in Parallel")
    forge.submit_review(open_pr("testing"), "chen@example.com", APPROVED, "Tests look right.")
    await step("STEP 5: Testing PR Approved -> Merged; Release Readiness Waits for Sign-Off")

    print("\n=== STEP 6: A Developer Merges a Requirements Change (PR #42) ===")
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
    print_status(store, run_id, stages, engine=engine)

    engine.approve_node(run_id, "architecture", approver="ana@example.com")
    await step("STEP 7: Re-Approve Architecture -> Unchanged Code Needs No New PR")
    print("\n=== STEP 8: Release Sign-Off Needs Two Release Managers, Neither Involved Upstream ===")
    try:
        engine.approve_node(run_id, "release_readiness", approver="ben@example.com")
    except ApprovalRefused as err:
        print(f"Refused: {err}")
    print(f"dana: {engine.approve_node(run_id, 'release_readiness', approver='dana@example.com')}")
    engine.approve_node(run_id, "release_readiness", approver="eli@example.com")
    await step("STEP 8b: Second Release Manager Approves -> Release Approved")

    print("\n=== STEP 9: Who Changed What (Lineage With Commits, Authors and Approvers) ===")
    print_history(store, run_id)

    print("\n=== STEP 10: Reliability & Observability Metrics ===")
    print_metrics(store.compute_metrics(run_id))

    print("\n=== STEP 11: Audit Event Log (PR Events) ===")
    rows = store.conn.execute(
        "SELECT node_id, event_type, metadata FROM audit_events "
        "WHERE run_id = ? AND (event_type LIKE 'PR_%' OR event_type = 'HITL_APPROVED') ORDER BY id",
        (run_id,),
    ).fetchall()
    for r in rows:
        print(f"  [{r['event_type']:<22}] node={str(r['node_id']):<18} meta={r['metadata'][:110]}")

    print("\n=== STEP 12: Audit Log Integrity (Hash Chain, Anchored in Git Commits) ===")
    print_audit_check(store, run_id, RunRepo(run_dir))


class PeopleDemoExecutor(SimulatedClaudeExecutor):
    """The simulator, plus a tester that blocks when a threat-model mitigation is missing."""

    async def __call__(self, spec, upstream_ctx, feedback, staging_dir):
        if spec.node_id == "testing":
            handler = staging_dir / "webhooks" / "handler.py"
            if "verify_signature" not in handler.read_text(encoding="utf-8"):
                return (
                    "STAGE-BLOCKED: Mitigation M-1 (reject unsigned or forged webhooks) is not implemented: "
                    "webhooks/handler.py:4 handle_webhook() never checks X-Signature. Reproduce: "
                    "handle_webhook('e1', {}) is accepted with no signature at all.",
                    "Blocked: threat model mitigation M-1 missing from the implementation.",
                )
            (staging_dir / "tests").mkdir(exist_ok=True)
            (staging_dir / "tests" / "__init__.py").write_text("", encoding="utf-8")
            (staging_dir / "tests" / "test_qa_mitigations.py").write_text(
                "import hashlib\nimport hmac\nimport unittest\n\n"
                "from webhooks.handler import SECRET, handle_webhook\n\n\n"
                "def sign(body: bytes) -> str:\n"
                "    return hmac.new(SECRET, body, hashlib.sha256).hexdigest()\n\n\n"
                "class Mitigations(unittest.TestCase):\n"
                "    def test_m1_rejects_unsigned_and_forged(self):\n"
                "        self.assertEqual(handle_webhook('m1-a', {}, b'{}', '')['status'], 'rejected')\n"
                "        self.assertEqual(handle_webhook('m1-b', {}, b'{}', 'forged')['status'], 'rejected')\n\n"
                "    def test_m2_duplicate_not_reprocessed(self):\n"
                "        body = b'{}'\n"
                "        self.assertEqual(handle_webhook('m2', {}, body, sign(body))['status'], 'accepted')\n"
                "        self.assertEqual(handle_webhook('m2', {}, body, sign(body))['status'], 'duplicate')\n",
                encoding="utf-8",
            )
            (staging_dir / "test_report.txt").write_text(
                "M-1: unsigned and forged requests rejected. M-2: duplicates acknowledged, not reprocessed. "
                "2 passed, 0 failed.\n", encoding="utf-8",
            )
            return "Added tests/test_qa_mitigations.py and test_report.txt.", "One test per threat-model mitigation."
        return await super().__call__(spec, upstream_ctx, feedback, staging_dir)


THREAT_MODEL_DRAFT = """# Threat model: webhook ingestion

## Assets
- The audit trail of received events.

## Threats
- Spoofing: anyone can POST forged events.
- Repudiation: duplicate deliveries muddy the audit trail.
"""

THREAT_MODEL_FINAL = THREAT_MODEL_DRAFT + """
## Mitigations
- M-1: Verify an HMAC-SHA256 signature (X-Signature) on every request; reject unsigned or forged ones.
- M-2: Deduplicate by X-Event-ID before processing.
"""

SIGNED_HANDLER = """import hashlib
import hmac

from .dedupe import first_time

SECRET = b"rotate-me"


def verify_signature(body: bytes, signature: str) -> bool:
    # M-1: reject unsigned or forged requests.
    expected = hmac.new(SECRET, body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature or "")


def handle_webhook(event_id: str, payload: dict, body: bytes = b"", signature: str = "") -> dict:
    if not verify_signature(body, signature):
        return {'status': 'rejected', 'id': event_id}
    status = 'accepted' if first_time(event_id) else 'duplicate'  # M-2
    return {'status': status, 'id': event_id}
"""


async def run_people_demo(workflow_path: str = "workflows/sdlc-threat-model.yaml"):
    """Case 3: a stage done by a person, and a blocked agent asking people for help."""
    run_id = "demo-people-001"
    db_file = ".orchestrator/demo_people_state.db"
    if os.path.exists(db_file):
        os.remove(db_file)
    run_dir = WORKSPACE_DIR / run_id
    shutil.rmtree(run_dir, ignore_errors=True)
    checkout = Path(".orchestrator/checkouts") / run_id / "threat_model"
    shutil.rmtree(checkout, ignore_errors=True)
    save_request(run_id, WEBHOOK_REQUEST)

    store = StateStore(db_file)
    engine, stages = build_engine(store, workflow_path, run_id, live=False)
    engine.executor = PeopleDemoExecutor()
    forge = engine.forge
    clock_offset = [0.0]
    engine.clock = lambda: time.time() + clock_offset[0]

    async def step(title: str):
        print(f"\n=== {title} ===")
        status = await engine.run(run_id)
        print(f"Workflow State: {status}")
        print_status(store, run_id, stages, engine=engine)

    def engineer_commits(text: str, message: str):
        (checkout / "threat-model.md").write_text(text, encoding="utf-8")
        commit_as_developer(checkout, "threat-model.md", "Sam Security <sam@company.com>", message)

    await step("STEP 1: Requirements Done -> Threat Model Assigned to a Person (Issue #1)")
    print()
    print_task(forge, store, run_id, "threat_model")

    clock_offset[0] = 3 * 86400
    await step("STEP 2: Three Days Later, No Delivery -> Overdue, Escalated to @security-lead")

    print("\n=== STEP 3: The Engineer Checks Out the Branch and Pushes a Draft Without Mitigations ===")
    checkout.parent.mkdir(parents=True, exist_ok=True)
    RunRepo(run_dir)._git("worktree", "add", "-q", str(checkout.resolve()), "orchestrator/demo-people-001/threat_model")
    engineer_commits(THREAT_MODEL_DRAFT, "Draft threat model")
    await step("STEP 3: Checks Fail on the Draft -> Stays With the Engineer; PR #2 Shows the Failing Check")

    engineer_commits(THREAT_MODEL_FINAL, "Add mitigations M-1 and M-2")
    await step("STEP 4: Mitigations Added -> Checks Pass, PR #2 Ready for Review")

    forge.submit_review(store.get_stage_pr(run_id, "threat_model").number, "security-lead@company.com",
                        APPROVED, "Covers what we need.")
    await step("STEP 5: Threat Model Approved -> Merged, Issue #1 Closed; Implementation Opens PR #3")

    forge.submit_review(store.get_stage_pr(run_id, "implementation").number, "staff-engineer@company.com",
                        APPROVED, "LGTM.")
    await step("STEP 6: Implementation Merged -> Testing Finds M-1 Missing and Blocks (Issue #4)")
    print()
    print_task(forge, store, run_id, "testing")

    print("\n=== STEP 7: A Developer Commits the Missing Signature Check (PR #51) ===")
    handler = run_dir / "src" / "webhooks" / "handler.py"
    handler.write_text(SIGNED_HANDLER, encoding="utf-8")
    commit_as_developer(run_dir, "src/webhooks/handler.py", "Demo Developer <dev@company.com>",
                        "Verify webhook signatures, threat model M-1 (#51)")
    await step("STEP 7: Fix Recorded -> Testing Re-Runs and Passes; Issue #4 Closes Itself")
    print()
    print_tasks(store, run_id)

    print("\n=== STEP 8: Who Did What ===")
    print_history(store, run_id)

    print("\n=== STEP 9: Audit Events for People ===")
    rows = store.conn.execute(
        "SELECT node_id, event_type, metadata FROM audit_events WHERE run_id = ? AND event_type IN "
        "('TASK_ASSIGNED','TASK_OVERDUE','DELIVERY_CHECKS_FAILED','DELIVERY_CHECKS_PASSED','TASK_COMPLETED',"
        "'BLOCKED_ISSUE_OPENED','BLOCK_RESOLVED','EXTERNAL_CHANGE','PR_MERGED') ORDER BY id",
        (run_id,),
    ).fetchall()
    for r in rows:
        print(f"  [{r['event_type']:<22}] node={str(r['node_id']):<15} meta={r['metadata'][:100]}")
    RunRepo(run_dir)._git("worktree", "remove", "--force", str(checkout.resolve()))


def main():
    parser = argparse.ArgumentParser(description="Agentic SDLC Orchestration CLI")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_run = sub.add_parser("run", help="Start or resume a workflow run")
    p_run.add_argument("--workflow", help=f"default: {DEFAULT_WORKFLOW}")
    p_run.add_argument("--run-id", default="run-001")
    p_run.add_argument("--live", action="store_true", help="Use real claude CLI instead of simulator")
    req = p_run.add_mutually_exclusive_group()
    req.add_argument("--request", help="What to build. Required on a run's first start; "
                                       "giving a new one later re-runs every stage.")
    req.add_argument("--request-file", help="Read the request from this file")
    p_run.add_argument("--requested-by", help="Who wrote the request (default: git config user.email); "
                       "recorded for separation of duties")
    p_app = sub.add_parser("approve", help="Approve a node paused at an HITL gate")
    p_app.add_argument("--workflow", help=f"default: {DEFAULT_WORKFLOW}")
    p_app.add_argument("--run-id", default="run-001")
    p_app.add_argument("--node", required=True)
    p_app.add_argument("--approver", help="Who is approving (default: git config user.email)")
    p_app.add_argument("--live", action="store_true", help="Resume with real claude CLI instead of simulator")
    p_rerun = sub.add_parser("rerun", help="Re-run a stage and everything after it, then continue the run")
    p_rerun.add_argument("--workflow", help=f"default: {DEFAULT_WORKFLOW}")
    p_rerun.add_argument("--run-id", default="run-001")
    p_rerun.add_argument("--node", required=True)
    p_rerun.add_argument("--live", action="store_true", help="Use real claude CLI instead of simulator")
    p_stat = sub.add_parser("status", help="Show current DAG node statuses")
    p_stat.add_argument("--workflow", help=f"default: {DEFAULT_WORKFLOW}")
    p_stat.add_argument("--run-id", default="run-001")
    p_pr = sub.add_parser("pr", help="Pull requests for review: pr stages (local forge)")
    pr_sub = p_pr.add_subparsers(dest="pr_cmd", required=True)
    for name, help_text in (("list", "List the run's pull requests"), ("show", "Show a PR's summary, activity and changes"),
                            ("review", "Review a PR, then continue the run"), ("close", "Close a PR without merging (fails its stage)")):
        sp = pr_sub.add_parser(name, help=help_text)
        sp.add_argument("--workflow", help=f"default: {DEFAULT_WORKFLOW}")
        sp.add_argument("--run-id", default="run-001")
        if name != "list":
            sp.add_argument("--pr", type=int, required=True)
        if name == "show":
            sp.add_argument("--diff", action="store_true", help="Full diff instead of a summary")
        if name == "review":
            decision = sp.add_mutually_exclusive_group(required=True)
            decision.add_argument("--approve", action="store_true")
            decision.add_argument("--request-changes", action="store_true")
            decision.add_argument("--comment", action="store_true")
            sp.add_argument("--body", default="", help="Your review. With --request-changes, the agent's feedback")
            sp.add_argument("--reviewer", help="Who is reviewing (default: git config user.email)")
            sp.add_argument("--live", action="store_true", help="Continue with real claude CLI instead of simulator")
        if name == "close":
            sp.add_argument("--by", default="human-reviewer")
    p_task = sub.add_parser("task", help="Stages assigned to people, and issues for blocked stages")
    task_sub = p_task.add_subparsers(dest="task_cmd", required=True)
    for name, help_text in (("list", "List the run's assignments and blocked-stage issues"),
                            ("show", "Show a stage's issue and its activity (local forge)"),
                            ("checkout", "Check out an assignment's branch to work on it"),
                            ("close", "Close a stage's issue (local forge): hands an assignment back")):
        sp = task_sub.add_parser(name, help=help_text)
        sp.add_argument("--workflow", help=f"default: {DEFAULT_WORKFLOW}")
        sp.add_argument("--run-id", default="run-001")
        if name != "list":
            sp.add_argument("--node", required=True)
        if name == "checkout":
            sp.add_argument("--path", required=True, help="Where to put the working copy")
        if name == "close":
            sp.add_argument("--by", default="human-reviewer")
            sp.add_argument("--comment", default="")
    p_hist = sub.add_parser("history", help="Show who changed each artifact: agent attempts and developer commits")
    p_hist.add_argument("--run-id", default="run-001")
    p_hist.add_argument("--node", help="Only this stage")
    p_met = sub.add_parser("metrics", help="Show reliability, latency, agent and governance metrics")
    p_met.add_argument("--run-id", default="run-001")
    p_met.add_argument("--all", action="store_true", help="Across every run in the state database")
    p_met.add_argument("--json", action="store_true", help="Everything, as JSON")
    p_aud = sub.add_parser("audit", help="Check or export the hash-chained audit log")
    aud_sub = p_aud.add_subparsers(dest="audit_cmd", required=True)
    p_ver = aud_sub.add_parser("verify", help="Recompute the chain and compare it with the anchors in git commits")
    p_ver.add_argument("--run-id", default="run-001")
    p_ver.add_argument("--all", action="store_true", help="Every run in the state database")
    p_exp = aud_sub.add_parser("export", help="Write the run's events, with their hashes, as JSON lines")
    p_exp.add_argument("--run-id", default="run-001")
    p_exp.add_argument("--out", help="File to write (default: stdout)")
    p_stop = sub.add_parser(
        "stop", help="Stop one run (--run-id), or every run (the global SAFE_STOP); --clear to resume"
    )
    p_stop.add_argument("--run-id", help="Stop only this run; a running agent call is cancelled within seconds")
    p_stop.add_argument("--reason", default=None, help="Why (recorded with the stop)")
    p_stop.add_argument("--by", default=None, help="Who stopped it")
    p_stop.add_argument("--clear", action="store_true", help="Resume: clear the run's stop, or SAFE_STOP")
    p_demo = sub.add_parser("demo", help="Run full end-to-end simulation with HITL, drift, and metrics")
    p_demo.add_argument("--workflow", default=DEFAULT_WORKFLOW)
    p_demo_people = sub.add_parser(
        "demo-people", help="Simulate a stage done by a person, and a blocked agent asking for help"
    )
    p_demo_people.add_argument("--workflow", default="workflows/sdlc-threat-model.yaml")
    args = parser.parse_args()
    given = getattr(args, "workflow", None)  # None: --workflow was left out
    if "workflow" in args and not given:
        args.workflow = DEFAULT_WORKFLOW
    store = StateStore()
    if args.cmd == "demo":
        asyncio.run(run_demo(args.workflow))
    elif args.cmd == "demo-people":
        asyncio.run(run_people_demo(args.workflow))
    elif args.cmd == "stop" and args.run_id:
        if not store.run_exists(args.run_id):
            sys.exit(f"No run '{args.run_id}'.")
        if args.clear:
            store.set_halted(args.run_id, False)
            store.emit_event(args.run_id, "RUN_RESUMED", metadata={"by": args.by})
            print(f"Run {args.run_id} may run again: continue it with cli.py run --run-id {args.run_id}.")
        else:
            reason = " ".join(x for x in (args.reason, f"(by {args.by})" if args.by else None) if x) or None
            store.set_halted(args.run_id, True, reason)
            store.emit_event(args.run_id, "RUN_STOPPED", metadata={"reason": args.reason, "by": args.by})
            print(f"Run {args.run_id} stopped. A running agent call is cancelled within seconds, and its "
                  f"stage re-runs on resume. Nothing starts until cli.py stop --run-id {args.run_id} --clear.")
    elif args.cmd == "stop":
        stop_file = Path(".orchestrator/SAFE_STOP")
        if args.clear:
            stop_file.unlink(missing_ok=True)
            print("SAFE_STOP cleared.")
        else:
            stop_file.parent.mkdir(parents=True, exist_ok=True)
            stop_file.touch()
            print("SAFE_STOP activated. Every run halts: running agent calls are cancelled within seconds.")
    elif args.cmd == "status":
        check_workflow(store, args.run_id, given)
        engine, stages = build_engine(store, args.workflow, args.run_id, live=False)
        print_status(store, args.run_id, stages, engine.max_run_cost_usd, engine)
    elif args.cmd == "pr":
        check_workflow(store, args.run_id, given, changes_run=args.pr_cmd in ("review", "close"))
        forge = local_forge(store, args.workflow, args.run_id)
        if args.pr_cmd == "list":
            print_prs(forge)
            return
        if args.pr_cmd == "show":
            print_pr(forge, args.pr, args.diff)
            return
        if args.pr_cmd == "close":
            forge.close(args.pr, "", actor=args.by)
            print(f"Closed PR #{args.pr}. Its stage fails on the next run.")
            return
        state = APPROVED if args.approve else CHANGES_REQUESTED if args.request_changes else COMMENTED
        reviewer = identity(args.reviewer, "--reviewer")
        engine, stages = build_engine(store, args.workflow, args.run_id, args.live)
        if state == APPROVED:
            refuse_pr_approval(engine, store, args.run_id, forge.get(args.pr)["branch"], args.pr, reviewer)
        head = forge.submit_review(args.pr, reviewer, state, args.body)
        print(f"Recorded {state} on PR #{args.pr} at {head[:10]} by {reviewer}.")
        if state == COMMENTED:
            return
        resume(engine, store, args.run_id, stages)
    elif args.cmd == "task":
        if args.task_cmd == "list":
            print_tasks(store, args.run_id)
        elif args.task_cmd == "checkout":
            check_workflow(store, args.run_id, given, changes_run=True)
            checkout_task(store, args.workflow, args.run_id, args.node, args.path)
        else:
            check_workflow(store, args.run_id, given, changes_run=args.task_cmd == "close")
            forge = local_forge(store, args.workflow, args.run_id)
            if args.task_cmd == "show":
                print_task(forge, store, args.run_id, args.node)
            else:
                task = store.get_task(args.run_id, args.node)
                if task is None or task.state != "OPEN":
                    sys.exit(f"'{args.node}' has no open issue in {args.run_id}.")
                forge.close_issue(task.number, args.comment, actor=args.by)
                print(f"Closed issue #{task.number}; the orchestrator acts on it on the next run.")
    elif args.cmd == "history":
        print_history(store, args.run_id, args.node)
    elif args.cmd == "metrics":
        metrics = store.compute_metrics_all() if args.all else store.compute_metrics(args.run_id)
        if args.json:
            print(json.dumps(metrics, indent=2))
        else:
            (print_metrics_all if args.all else print_metrics)(metrics)
    elif args.cmd == "audit":
        if args.audit_cmd == "verify":
            runs = store.run_ids() if args.all else [args.run_id]
            if not args.all and not store.run_exists(args.run_id):
                sys.exit(f"No run '{args.run_id}'.")
            results = [print_audit_check(store, rid, RunRepo(WORKSPACE_DIR / rid)) for rid in runs]
            sys.exit(0 if all(results) else 1)
        rows = store.audit_rows(args.run_id)
        lines = [json.dumps({k: r[k] for k in r.keys()}, sort_keys=True) for r in rows]
        if args.out:
            Path(args.out).write_text("\n".join(lines) + "\n", encoding="utf-8")
            print(f"Wrote {len(lines)} events to {args.out}. Check them with: cli.py audit verify --run-id {args.run_id}")
        else:
            print("\n".join(lines))
    elif args.cmd in ("run", "approve", "rerun"):
        run_dir = WORKSPACE_DIR / args.run_id
        if args.cmd != "run" or store.run_exists(args.run_id):  # `run` also starts new runs
            check_workflow(store, args.run_id, given, changes_run=True)
        engine, stages = build_engine(store, args.workflow, args.run_id, args.live)
        if args.cmd == "run":
            request = getattr(args, "request", None)
            if getattr(args, "request_file", None):
                request = Path(args.request_file).read_text(encoding="utf-8")
            if request:
                save_request(args.run_id, request)
            elif not (run_dir / REQUEST_FILENAME).exists():
                parser.error(f"run '{args.run_id}' has no request yet: pass --request or --request-file")
        if args.cmd == "approve":
            approver = identity(args.approver, "--approver")
            spec = engine.stages.get(args.node)
            pr = store.get_stage_pr(args.run_id, args.node) if spec and spec.review == "pr" else None
            if pr and pr.state == "OPEN" and isinstance(engine.forge, LocalForge):
                # On the local forge, approving the stage means approving its PR.
                refuse_pr_approval(engine, store, args.run_id, pr.branch, pr.number, approver)
                engine.forge.submit_review(pr.number, approver, APPROVED, "Approved via cli.py approve")
                print(f"Approved PR #{pr.number} ('{args.node}') for {args.run_id} as {approver}.")
            else:
                try:
                    waiting = engine.approve_node(args.run_id, args.node, approver)
                except RuntimeError as err:  # includes ApprovalRefused
                    sys.exit(str(err))
                print(f"Approved '{args.node}' for {args.run_id} as {approver}."
                      + (f" Still waiting: {waiting}." if waiting else ""))
        elif args.cmd == "rerun":
            engine.invalidate(args.run_id, args.node)
            print(f"Marked '{args.node}' and everything after it for re-run in {args.run_id}.")
        requested_by = identity(args.requested_by, "--requested-by") if getattr(args, "requested_by", None) or (
            args.cmd == "run" and request) else None
        resume(engine, store, args.run_id, stages, requested_by)


def refuse_pr_approval(engine: OrchestrationEngine, store: StateStore, run_id: str, branch: str, number: int, who: str):
    """Refuses up front an approval the stage's rules would ignore."""
    spec = next((s for s in engine.stages.values() if (pr := store.get_stage_pr(run_id, s.node_id))
                 and pr.number == number), None)
    if spec and spec.approval:
        refusal = engine.approval_refusal(run_id, spec, who, engine.repo.rev(branch))
        if refusal:
            store.emit_event(run_id, "APPROVAL_REJECTED", spec.node_id, metadata={
                "approver": who, "reason": refusal, "commit": engine.repo.rev(branch), "pr": number, "via": "cli",
            })
            sys.exit(f"{who} can't approve PR #{number} ('{spec.node_id}'): {refusal}")


def _seconds(value: Optional[float]) -> str:
    if value is None:
        return "-"
    if value < 120:
        return f"{value:.1f}s"
    return f"{value / 60:.1f}m" if value < 7200 else f"{value / 3600:.1f}h"


def _pct(value: Optional[float]) -> str:
    return "-" if value is None else f"{value * 100:.0f}%"


def print_metrics(m: dict):
    rel, lat, ag, gov = m["reliability"], m["latency"], m["agents"], m["governance"]
    out = rel["outcomes"]
    print(f"Run {m['run_id']}: {m['stages_completed']} stages completed")
    print(f"\nReliability ({rel['executions']} stage executions: {out['passed']} passed, {out['failed']} failed, "
          f"{out['blocked']} blocked, {out['interrupted']} interrupted)")
    print(f"  success rate {_pct(rel['success_rate'])}   first-pass rate {_pct(rel['first_pass_rate'])}   "
          f"attempts per execution {rel['attempts_per_execution'] or '-'}")
    print(f"  retries {rel['retries']} ({_pct(rel['retry_rate'])} of executions)   fallbacks {rel['fallbacks']} "
          f"({rel['fallback_successes']} succeeded)   rollbacks {rel['rollbacks']} ({rel['rollbacks_restored']} restored)")
    causes = ", ".join(f"{k} {v}" for k, v in rel["failed_attempt_causes"].items()) or "none"
    print(f"  failed attempts by cause: {causes}")
    print(f"  incidents {rel['incidents']} ({rel['incidents_open']} open)   MTTR {_seconds(rel['mttr_seconds'])}")
    print(f"\nLatency: end to end {_seconds(lat['end_to_end_seconds'])} (elapsed {_seconds(lat['elapsed_seconds'])}); "
          f"agents {_seconds(lat['agent_seconds'])}, waiting for approval {_seconds(lat['approval_wait_seconds'])}, "
          f"people's work {_seconds(lat['human_work_seconds'])}")
    print(f"Agents: {ag['calls']} calls, {ag['timeouts']} timeouts, {ag['usage_limit_pauses']} usage-limit pauses, "
          f"est. ${ag['cost_usd_est']:.2f} (API-equivalent)")
    print(f"Governance: {gov['approvals']} approvals, {gov['approvals_rejected']} refused, {gov['approvals_bypassed']} "
          f"bypassed; {gov['policy_violations']} policy violations; {gov['external_changes']} developer commits; "
          f"{gov['upstream_changes']} upstream changes; {gov['stops']} stops")
    if m["stages"]:
        print(f"\n{'STAGE':<20} {'EXEC':>4} {'PASS':>4} {'FAIL':>4} {'1ST':>4} {'TRIES':>5} {'AGENT':>7} {'WAIT':>7} {'EST $':>7}")
        for nid, st in m["stages"].items():
            print(f"{nid:<20} {st['executions']:>4} {st['passed']:>4} {st['failed'] + st['blocked']:>4} "
                  f"{st['first_pass']:>4} {st['attempts']:>5} {_seconds(st['agent_seconds']):>7} "
                  f"{_seconds(st['approval_wait_seconds'] + st['human_work_seconds']):>7} {st['cost_usd_est']:>7.2f}")


def print_metrics_all(m: dict):
    out = m["outcomes"]
    print(f"{m['runs']} runs ({m['runs_completed']} completed), {m['executions']} stage executions: "
          f"{out['passed']} passed, {out['failed']} failed, {out['blocked']} blocked, {out['interrupted']} interrupted")
    print(f"  success rate {_pct(m['success_rate'])}   first-pass rate {_pct(m['first_pass_rate'])}   "
          f"retry rate {_pct(m['retry_rate'])}   rollback rate {_pct(m['rollback_rate'])}")
    print(f"  incidents {m['incidents']}   MTTR {_seconds(m['mttr_seconds'])}   "
          f"mean end to end {_seconds(m['mean_end_to_end_seconds'])}   est. ${m['cost_usd_est']:.2f}")
    print(f"\n{'RUN':<28} {'EXEC':>5} {'SUCCESS':>8} {'END TO END':>11}")
    for rid, r in m["per_run"].items():
        print(f"{rid:<28} {r['executions']:>5} {_pct(r['success_rate']):>8} {_seconds(r['end_to_end_seconds']):>11}")


def print_audit_check(store: StateStore, run_id: str, repo: RunRepo) -> bool:
    result = store.verify_audit(run_id, repo.audit_anchors(run_id))
    ok = not result["problems"]
    verdict = "TAMPERING DETECTED" if not ok else "OK" if result["chained"] else "UNPROTECTED (no chained events)"
    print(f"{run_id}: {verdict}: {result['chained']} chained events, "
          f"{result['anchors_checked']} anchors in git checked"
          + (f", {result['unchained_before_chain']} earlier events from before the chain (not protected)"
             if result["unchained_before_chain"] else ""))
    if result["head"]:
        print(f"  head {result['head']}")
    for problem in result["problems"]:
        print(f"  - {problem}")
    return ok


def resume(
    engine: OrchestrationEngine, store: StateStore, run_id: str, stages: List[StageSpec],
    requested_by: Optional[str] = None,
):
    try:
        result = asyncio.run(engine.run(run_id, requested_by=requested_by))
    except UncommittedChanges as err:
        explain_uncommitted(err)
        print_status(store, run_id, stages)
        sys.exit(1)
    print(f"Workflow state: {result}")
    if result == "USAGE_LIMIT":
        print("Claude's usage limit was reached, so the run is paused; no attempt was counted. "
              "Run it again (cli.py run) once the limit resets.")
    if result == "BUDGET_EXCEEDED":
        print(f"The run's agent budget (${engine.max_run_cost_usd:.2f}) is used up. Raise "
              f"workflow.limits.max_cost_usd in the workflow, then run again.")
    print_status(store, run_id, stages, engine.max_run_cost_usd, engine)


if __name__ == "__main__":
    main()