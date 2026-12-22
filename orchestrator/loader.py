import json
import re
import shlex
import sys
from pathlib import Path
from typing import Callable, Dict, List, Optional
import yaml

from .engine import StageSpec
from .github_app import validate_app_config
from .governance import People, parse_approval
from .workspace import run_shell

# workflow.limits defaults: no cost limit; an agent attempt may take 30 minutes and
# a shell check 10, so a hung agent or test can't hang the run.
LIMIT_DEFAULTS = {"max_cost_usd": None, "stage_timeout": "30m", "check_timeout": "10m"}


def positive_number(value, where: str) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ValueError(f"{where} must be a positive number of dollars, not {value!r}")
    return float(value)


def load_limits(raw: dict) -> dict:
    """The workflow's `limits:`, validated: {max_cost_usd, stage_timeout, check_timeout}.

    workflow:
      limits:
        max_cost_usd: 25      # all agent calls in a run; none by default
        stage_timeout: 30m    # each agent attempt, unless the stage sets timeout
        check_timeout: 10m    # each exit-gate shell_check, unless the gate sets timeout
    """
    cfg = (raw.get("workflow") or {}).get("limits") or {}
    unknown = sorted(set(cfg) - set(LIMIT_DEFAULTS))
    if unknown:
        raise ValueError(f"workflow.limits: unknown settings {unknown}; use {list(LIMIT_DEFAULTS)}")
    merged = {**LIMIT_DEFAULTS, **cfg}
    return {
        "max_cost_usd": positive_number(merged["max_cost_usd"], "workflow.limits.max_cost_usd"),
        "stage_timeout": parse_duration(merged["stage_timeout"], "workflow.limits.stage_timeout"),
        "check_timeout": parse_duration(merged["check_timeout"], "workflow.limits.check_timeout"),
    }

DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhdw])\s*$")
DURATION_UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_duration(value, where: str) -> Optional[float]:
    """'45s', '90m', '12h', '3d', '1w' -> seconds."""
    if value is None:
        return None
    match = DURATION_RE.match(str(value))
    if not match:
        raise ValueError(f"{where}: expected a duration like '12h' or '3d', not {value!r}")
    return float(match.group(1)) * DURATION_UNITS[match.group(2)]


# Checks on an artifact's text, shared by exit gates and entry gates.
TEXT_CHECKS = ("min_length", "must_contain", "must_match", "must_not_match", "json_fields")
EXIT_GATE_KEYS = TEXT_CHECKS + ("required_files", "shell_check", "shell_check_forbid", "timeout")
ENTRY_CHECK_KEYS = TEXT_CHECKS + ("required_files",)
AGENT_KEYS = ("role", "prompt_template", "allowed_tools", "model")


def check_text(cfg: dict, text: str) -> Optional[str]:
    """Why text fails cfg's text checks, or None if it passes."""
    min_len = cfg.get("min_length", 0)
    if len(text.strip()) < min_len:
        return f"length {len(text.strip())} < required {min_len}"

    for token in cfg.get("must_contain", []):
        if token not in text:
            return f"missing required marker: '{token}'"

    # Regexes, matched per line, for checks substring matching can't express
    # (e.g. FR-1 must start a requirement line, not appear in a sentence).
    for pattern in cfg.get("must_match", []):
        if not re.search(pattern, text, re.MULTILINE):
            return f"no line matches required pattern: {pattern}"
    for pattern in cfg.get("must_not_match", []):
        hit = re.search(pattern, text, re.MULTILINE)
        if hit:
            return f"forbidden pattern {pattern} matches '{hit.group(0)}'"

    # Structured check for JSON artifacts: parse, then compare fields
    # ("a.b" reaches nested objects). Immune to spacing and key order.
    expected_fields = cfg.get("json_fields")
    if expected_fields:
        try:
            doc = json.loads(text)
        except json.JSONDecodeError as err:
            return f"not valid JSON ({err})"
        for path, want in expected_fields.items():
            value = doc
            for key in path.split("."):
                if not isinstance(value, dict) or key not in value:
                    return f"JSON field '{path}' is missing"
                value = value[key]
            if value != want or type(value) is not type(want):
                return f"JSON field '{path}' is {json.dumps(value)}, expected {json.dumps(want)}"
    return None


def describe_gate(cfg: dict) -> str:
    """The exit gate in words, for a person doing the stage."""
    parts = []
    if cfg.get("min_length"):
        parts.append(f"at least {cfg['min_length']} characters")
    parts += [f"contains `{t}`" for t in cfg.get("must_contain", [])]
    parts += [f"a line matches `{p}`" for p in cfg.get("must_match", [])]
    parts += [f"no line matches `{p}`" for p in cfg.get("must_not_match", [])]
    parts += [f"JSON field `{k}` is `{json.dumps(v)}`" for k, v in (cfg.get("json_fields") or {}).items()]
    parts += [f"file `{f}` exists" for f in cfg.get("required_files", [])]
    if cfg.get("shell_check"):
        parts.append(f"`{cfg['shell_check']}` succeeds")
    parts += [f"its output doesn't match `{p}`" for p in cfg.get("shell_check_forbid", [])]
    return "; ".join(parts)


def load_workflow_from_yaml(
    yaml_path: str, workspace_dir: Path
) -> tuple[List[StageSpec], Dict[str, dict], Callable[[str, str], tuple[bool, str]]]:
    """Parses a declarative YAML workflow into StageSpecs, agent configs, and a policy guard."""
    raw = yaml.safe_load(Path(yaml_path).read_text(encoding="utf-8"))
    limits = load_limits(raw)
    common_placeholders = {
        # The orchestrator's own interpreter, so checks don't depend on PATH.
        "python": shlex.quote(sys.executable),
        # The workflow file's folder, for gate helpers kept beside it.
        "workflow_dir": shlex.quote(str(Path(yaml_path).resolve().parent)),
    }

    # 1. Compile global policy guardrails from YAML
    block_rules = raw.get("workflow", {}).get("global_policies", {}).get("block_patterns", [])

    def yaml_policy_guard(node_id: str, output: str) -> tuple[bool, str]:
        for rule in block_rules:
            if re.search(rule["pattern"], output):
                return False, rule["reason"]
        return True, "OK"

    # 2. Build StageSpecs + declarative exit gates
    stages: List[StageSpec] = []
    agent_configs: Dict[str, dict] = {}

    for item in raw.get("stages", []):
        nid = item["id"]
        artifact_file = item.get("artifact")
        artifact_dir = item.get("artifact_dir")
        if bool(artifact_file) == bool(artifact_dir):
            raise ValueError(f"Stage '{nid}' must set exactly one of 'artifact' or 'artifact_dir'")
        if artifact_dir:
            artifact_dir = str(artifact_dir).strip("/")
            if artifact_dir in ("", ".") or Path(artifact_dir).is_absolute() or ".." in Path(artifact_dir).parts:
                raise ValueError(f"Stage '{nid}': artifact_dir must be a subfolder of the run workspace")
        include = item.get("include", ["**/*"])
        seed_from = item.get("seed_from", [])
        if seed_from and not artifact_dir:
            raise ValueError(f"Stage '{nid}': seed_from requires an artifact_dir stage")
        unknown = [d for d in seed_from if d not in item.get("dependencies", [])]
        if unknown:
            raise ValueError(f"Stage '{nid}': seed_from {unknown} must also be listed in dependencies")
        extends = item.get("extends")
        if extends is not None:
            if not artifact_dir:
                raise ValueError(f"Stage '{nid}': extends needs an artifact_dir stage (it takes over a folder)")
            if extends not in item.get("dependencies", []):
                raise ValueError(f"Stage '{nid}': extends '{extends}' must also be listed in dependencies")
            if extends in seed_from:
                raise ValueError(f"Stage '{nid}': a stage can't both extend '{extends}' and seed from it")
        baseline = item.get("baseline", False)
        if not isinstance(baseline, bool):
            raise ValueError(f"Stage '{nid}': baseline must be true or false, not {baseline!r}")
        review = item.get("review")
        if review not in (None, "pr"):
            raise ValueError(f"Stage '{nid}': review must be 'pr' (or omitted), not {review!r}")
        executor = item.get("executor", "agent")
        if executor not in ("agent", "human"):
            raise ValueError(f"Stage '{nid}': executor must be 'agent' or 'human', not {executor!r}")
        human_keys = [k for k in ("assignees", "due_in", "escalate_to", "brief") if k in item]
        if executor == "agent" and human_keys:
            raise ValueError(f"Stage '{nid}': {human_keys} only apply to executor: human")
        agent_only = [k for k in ("timeout", "max_cost_usd") if k in item]
        if executor == "human" and agent_only:
            raise ValueError(f"Stage '{nid}': {agent_only} apply to agent stages; a person's stage has due_in")
        if executor == "human" and extends:
            raise ValueError(f"Stage '{nid}': extends applies to agent stages")
        if executor == "human" and item.get("requires_hitl"):
            raise ValueError(f"Stage '{nid}': a human stage is approved by reviewing its PR; drop requires_hitl")
        gate_cfg = item.get("exit_gate", {})
        unknown = sorted(set(gate_cfg) - set(EXIT_GATE_KEYS))
        if unknown:
            raise ValueError(f"Stage '{nid}': unknown exit_gate checks {unknown}; use {list(EXIT_GATE_KEYS)}")
        agent_configs[nid] = dict(item.get("agent", {}))
        fallback_retries, rollback = parse_failure_settings(nid, item, executor, agent_configs[nid])
        # Upstream artifacts are passed as file paths, so a stage with dependencies
        # must be able to read them. (An empty list means Claude's default tools.)
        tools = agent_configs[nid].get("allowed_tools", [])
        if executor == "agent" and (item.get("dependencies") or baseline) and tools and "Read" not in tools:
            raise ValueError(
                f"Stage '{nid}' has {'dependencies' if item.get('dependencies') else 'a baseline'} but its allowed_tools lack 'Read', "
                f"so it couldn't open its upstream files"
            )

        check_timeout = parse_duration(gate_cfg.get("timeout"), f"Stage '{nid}' exit_gate.timeout") or limits["check_timeout"]

        def make_exit_gate(cfg: dict, file_rel: Optional[str], check_timeout: float = check_timeout):
            def _gate(node_id: str, output: str, staging_dir: Path) -> tuple[bool, str]:
                problem = check_text(cfg, output)
                if problem:
                    if problem.startswith("not valid JSON"):
                        problem = f"Output is {problem}; reply with only the JSON document"
                    return False, problem[0].upper() + problem[1:]

                for rel in cfg.get("required_files", []):
                    if not (staging_dir / rel).is_file():
                        return False, f"Required file '{rel}' was not written"

                shell_cmd = cfg.get("shell_check")
                if shell_cmd:
                    # Gates run against the staging folder, before anything is promoted.
                    # For a single-file stage, the candidate reply is written there first.
                    if file_rel:
                        candidate = staging_dir / file_rel
                        candidate.parent.mkdir(parents=True, exist_ok=True)
                        candidate.write_text(output, encoding="utf-8")
                    else:
                        candidate = staging_dir
                    cmd = shell_cmd.format(
                        artifact_full_path=shlex.quote(str(candidate)),
                        artifact_dir=shlex.quote(str(staging_dir)),
                        # Read-only copies of the stage's inputs, one folder per input
                        # (see OrchestrationEngine._snapshot_inputs).
                        inputs_dir=shlex.quote(str(staging_dir.parent / "inputs")),
                        **common_placeholders,
                    )
                    status, out, err = run_shell(cmd, staging_dir, check_timeout)
                    if status is None:
                        tail = (err.strip() or out.strip()).splitlines()[-1:] or [""]
                        return False, f"Shell check timed out after {check_timeout:.0f}s and was killed (last output: {tail[0][:200]})"
                    if status != 0:
                        return False, f"Shell check failed: {err.strip() or out.strip()}"
                    # A zero exit isn't always a clean pass (e.g. unittest exits 0 with
                    # "OK (expected failures=1)"), so output can be checked too.
                    check_output = f"{out}\n{err}"
                    for pattern in cfg.get("shell_check_forbid", []):
                        hit = re.search(pattern, check_output, re.MULTILINE)
                        if hit:
                            tail = check_output.strip().splitlines()[-1] if check_output.strip() else ""
                            return False, (
                                f"Shell check output matched forbidden pattern {pattern!r} "
                                f"('{hit.group(0)}'; last line: {tail})"
                            )

                return True, "Passed"

            return _gate

        stages.append(
            StageSpec(
                node_id=nid,
                dependencies=item.get("dependencies", []),
                artifact_path=artifact_file or "",
                artifact_dir=artifact_dir,
                include=include,
                seed_from=seed_from,
                extends=extends,
                baseline=baseline,
                requires_hitl=item.get("requires_hitl", False),
                review="pr" if executor == "human" else review,
                executor=executor,
                brief=item.get("brief") or agent_configs[nid].get("prompt_template", ""),
                assignees=list(item.get("assignees", [])),
                due_in=parse_duration(item.get("due_in"), f"Stage '{nid}' due_in"),
                escalate_to=list(item.get("escalate_to", [])),
                gate_summary=describe_gate(gate_cfg),
                max_retries=item.get("max_retries", 2),
                exit_gate=make_exit_gate(gate_cfg, artifact_file) if gate_cfg else None,
                fallback_retries=fallback_retries,
                timeout=None if executor == "human" else (
                    parse_duration(item.get("timeout"), f"Stage '{nid}' timeout") or limits["stage_timeout"]
                ),
                max_cost_usd=positive_number(item.get("max_cost_usd"), f"Stage '{nid}' max_cost_usd"),
                rollback_to=rollback["to"],
                rollback_command=rollback["command"],
                rollback_timeout=rollback["timeout"],
            )
        )

    # Entry gates and approval rules name other stages, so they're built once every stage is known.
    by_id = {spec.node_id: spec for spec in stages}
    check_extends(by_id)
    check_overlaps(by_id)
    people = People.from_yaml(raw)
    for item in raw.get("stages", []):
        spec = by_id[item["id"]]
        requires = parse_requires(spec.node_id, item.get("requires"), limits["check_timeout"])
        if item.get("entry_gate") or requires:
            spec.entry_gate = make_entry_gate(
                spec, item.get("entry_gate") or {}, by_id, Path(workspace_dir), requires, common_placeholders,
            )
        if "approval" in item:
            if not (spec.requires_hitl or spec.review == "pr"):
                raise ValueError(
                    f"Stage '{spec.node_id}': approval needs a gate to apply to (requires_hitl: true, "
                    f"review: pr, or executor: human)"
                )
            spec.approval = parse_approval(spec.node_id, item["approval"], people, set(by_id))

    return stages, agent_configs, yaml_policy_guard


def parse_failure_settings(nid: str, item: dict, executor: str, agent_cfg: dict) -> tuple[Optional[int], dict]:
    """A stage's `fallback:` and `rollback:` settings, validated.

    fallback:
      max_retries: 1            # retries for the fallback agent (default 0: one attempt)
      agent: {model: opus}      # replaces these keys of the stage's agent settings
    rollback:
      to: last_good             # or none (default)
      command: "./undo.sh {run_id} {stage}"   # optional; runs first, in the run workspace
      timeout: 10m

    The fallback's merged agent settings are stored under agent_cfg["fallback"].
    """
    fallback = item.get("fallback")
    rollback = item.get("rollback")
    if executor == "human" and (fallback or rollback):
        raise ValueError(f"Stage '{nid}': fallback and rollback apply to agent stages; a person's stage doesn't run out of attempts")

    fallback_retries = None
    if fallback is not None:
        if not isinstance(fallback, dict):
            raise ValueError(f"Stage '{nid}': fallback must be a mapping with 'agent' (and optionally 'max_retries')")
        unknown = sorted(set(fallback) - {"agent", "max_retries"})
        if unknown:
            raise ValueError(f"Stage '{nid}': unknown fallback settings {unknown}")
        overrides = fallback.get("agent") or {}
        if not isinstance(overrides, dict) or not overrides:
            raise ValueError(
                f"Stage '{nid}': fallback.agent must change at least one of {list(AGENT_KEYS)}; "
                f"for more attempts by the same agent, raise max_retries"
            )
        unknown = sorted(set(overrides) - set(AGENT_KEYS))
        if unknown:
            raise ValueError(f"Stage '{nid}': unknown fallback.agent settings {unknown}; use {list(AGENT_KEYS)}")
        fallback_retries = fallback.get("max_retries", 0)
        if not isinstance(fallback_retries, int) or isinstance(fallback_retries, bool) or fallback_retries < 0:
            raise ValueError(f"Stage '{nid}': fallback.max_retries must be a whole number, 0 or more")
        merged = {k: v for k, v in agent_cfg.items() if k != "fallback"}
        merged.update(overrides)
        tools = merged.get("allowed_tools", [])
        if item.get("dependencies") and tools and "Read" not in tools:
            raise ValueError(f"Stage '{nid}': the fallback agent's allowed_tools lack 'Read', so it couldn't open its upstream files")
        agent_cfg["fallback"] = merged

    rollback = rollback or {}
    if not isinstance(rollback, dict):
        raise ValueError(f"Stage '{nid}': rollback must be a mapping, e.g. {{to: last_good}}")
    unknown = sorted(set(rollback) - {"to", "command", "timeout"})
    if unknown:
        raise ValueError(f"Stage '{nid}': unknown rollback settings {unknown}")
    to = rollback.get("to", "none")
    if to not in ("none", "last_good"):
        raise ValueError(f"Stage '{nid}': rollback.to must be 'none' or 'last_good', not {to!r}")
    command = rollback.get("command")
    if command is not None and (not isinstance(command, str) or not command.strip()):
        raise ValueError(f"Stage '{nid}': rollback.command must be a shell command")
    if "timeout" in rollback and not command:
        raise ValueError(f"Stage '{nid}': rollback.timeout applies to rollback.command")
    timeout = parse_duration(rollback.get("timeout", "10m"), f"Stage '{nid}' rollback.timeout")
    return fallback_retries, {"to": to, "command": command, "timeout": timeout}


def check_extends(by_id: Dict[str, StageSpec]):
    """extends: the later stage takes over the same folder; at most one stage extends each."""
    extended_by: Dict[str, str] = {}
    for spec in by_id.values():
        if not spec.extends:
            continue
        base = by_id.get(spec.extends)
        if base is None:
            raise ValueError(f"Stage '{spec.node_id}': extends unknown stage '{spec.extends}'")
        if base.artifact_dir != spec.artifact_dir:
            raise ValueError(
                f"Stage '{spec.node_id}': extends '{base.node_id}', so its artifact_dir must be "
                f"'{base.artifact_dir}' too, not '{spec.artifact_dir}'"
            )
        if list(base.include) != list(spec.include):
            raise ValueError(f"Stage '{spec.node_id}': extends '{base.node_id}', so its include must match {base.include}")
        if base.node_id in extended_by:
            raise ValueError(
                f"Stages '{extended_by[base.node_id]}' and '{spec.node_id}' both extend '{base.node_id}'; "
                f"a folder is handed on in a line, so only one stage may extend each"
            )
        extended_by[base.node_id] = spec.node_id
    for spec in by_id.values():
        stale_seeds = [d for d in spec.seed_from if d in extended_by]
        if spec.executor == "human" and stale_seeds:
            raise ValueError(
                f"Stage '{spec.node_id}': a person's stage can't seed from {stale_seeds}, which later stages "
                f"extend; seed from the last stage of the line instead"
            )


def check_overlaps(by_id: Dict[str, StageSpec]):
    """Two stages may write the same files only if one extends the other (directly or along a line).

    Otherwise each would see the other's output as a change to its own, and re-run forever.
    """
    def chain_root(spec: StageSpec) -> str:
        while spec.extends:
            spec = by_id[spec.extends]
        return spec.node_id

    specs = list(by_id.values())
    for i, a in enumerate(specs):
        for b in specs[i + 1:]:
            pa, pb = Path(a.artifact_dir or a.artifact_path), Path(b.artifact_dir or b.artifact_path)
            if not (pa == pb or pa in pb.parents or pb in pa.parents):
                continue
            if a.artifact_dir and b.artifact_dir and pa == pb and chain_root(a) == chain_root(b):
                continue
            raise ValueError(
                f"Stages '{a.node_id}' and '{b.node_id}' both write '{a.artifact_ref}' / '{b.artifact_ref}'. "
                f"Give each its own file or folder, or have the later stage extend the earlier one"
            )


def parse_requires(nid: str, raw, default_timeout: float) -> List[dict]:
    """A stage's `requires:`, things outside the workflow that must hold before it starts.

    requires:
      - check: "docker info"                     # a shell command; must exit 0
        message: "Docker isn't running: start it, then rerun this stage"
        timeout: 1m                              # default: workflow.limits.check_timeout
    """
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError(f"Stage '{nid}': requires must be a list of {{check, message}} items")
    out = []
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict) or not isinstance(entry.get("check"), str) or not entry["check"].strip():
            raise ValueError(f"Stage '{nid}': requires[{i}] needs a 'check' shell command")
        unknown = sorted(set(entry) - {"check", "message", "timeout"})
        if unknown:
            raise ValueError(f"Stage '{nid}': unknown requires[{i}] settings {unknown}; use check, message, timeout")
        out.append({
            "check": entry["check"],
            "message": entry.get("message"),
            "timeout": parse_duration(entry.get("timeout"), f"Stage '{nid}' requires[{i}].timeout") or default_timeout,
        })
    return out


def make_entry_gate(
    spec: StageSpec, cfg, by_id: Dict[str, StageSpec], workspace_dir: Path,
    requires: Optional[List[dict]] = None, placeholders: Optional[Dict[str, str]] = None,
):
    """Checks before a stage starts: its `requires:` commands, then its inputs, one set per input.

    entry_gate:
      architecture:                       # an input: a dependency, or `request`
        must_match: ['^##\\s+Trade-offs']
      implementation:
        required_files: [webhooks/handler.py]   # folder inputs: paths inside the folder

    `requires:` commands run in the run's workspace with {python} and {workflow_dir}.
    A failure stops the stage before any agent runs, so no attempt is spent on it.
    """
    requires = requires or []
    placeholders = placeholders or {}
    nid = spec.node_id
    inputs = list(spec.dependencies) or ["request"]
    if not isinstance(cfg, dict):
        raise ValueError(f"Stage '{nid}': entry_gate maps each input to its checks, e.g. {{{inputs[0]}: {{min_length: 40}}}}")
    for input_id, checks in cfg.items():
        if input_id not in inputs:
            raise ValueError(f"Stage '{nid}': entry_gate input '{input_id}' isn't one of its inputs {inputs}")
        if not isinstance(checks, dict) or not checks:
            raise ValueError(f"Stage '{nid}': entry_gate.{input_id} must be a mapping of checks")
        unknown = sorted(set(checks) - set(ENTRY_CHECK_KEYS))
        if unknown:
            raise ValueError(f"Stage '{nid}': unknown entry_gate.{input_id} checks {unknown}; use {list(ENTRY_CHECK_KEYS)}")
        if checks.get("required_files") and not (input_id in by_id and by_id[input_id].artifact_dir):
            raise ValueError(f"Stage '{nid}': entry_gate.{input_id}.required_files needs a folder (artifact_dir) input")

    def _gate(node_id: str, upstream_text: Dict[str, str]) -> tuple[bool, str]:
        for req in requires:
            cmd = req["check"].format(**placeholders)
            status, out, err = run_shell(cmd, workspace_dir, req["timeout"])
            if status != 0:
                lines = (err.strip() or out.strip()).splitlines()
                detail = f"timed out after {req['timeout']:.0f}s" if status is None else (lines[-1][:300] if lines else f"exit status {status}")
                why = req["message"] or f"required check `{req['check']}` failed"
                return False, f"{why} ({detail})"
        for input_id, checks in cfg.items():
            text = upstream_text.get(input_id)
            if text is None:
                return False, f"input '{input_id}' is missing"
            problem = check_text(checks, text)
            if problem:
                return False, f"input '{input_id}': {problem}"
            for rel in checks.get("required_files", []):
                if not (workspace_dir / by_id[input_id].artifact_dir / rel).is_file():
                    return False, f"input '{input_id}': required file '{rel}' is missing"
        return True, "Passed"

    return _gate


REVIEW_DEFAULTS = {"forge": "local", "remote": "origin", "max_rounds": 3, "blocked_issues": True}


def load_baseline(yaml_path: str) -> Optional[dict]:
    """The workflow's `baseline:`, for runs that change an existing codebase.

    workflow:
      baseline:
        paths: [service, openapi.yaml]   # files or folders in the run's repository
        ref: v1.0                        # tag or commit; default: HEAD at the run's first start
    """
    raw = (yaml.safe_load(Path(yaml_path).read_text(encoding="utf-8")) or {}).get("workflow", {}).get("baseline")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("workflow.baseline must be a mapping with 'paths' (and optionally 'ref')")
    unknown = sorted(set(raw) - {"paths", "ref"})
    if unknown:
        raise ValueError(f"workflow.baseline: unknown settings {unknown}; use paths, ref")
    paths = raw.get("paths")
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) and p.strip("/") for p in paths):
        raise ValueError("workflow.baseline.paths must list files or folders in the run's repository")
    for p in paths:
        if Path(p).is_absolute() or ".." in Path(p).parts or Path(p) == Path("."):
            raise ValueError(f"workflow.baseline.paths: '{p}' must be inside the run's repository")
    ref = raw.get("ref")
    if ref is not None and (not isinstance(ref, str) or not ref or ref.startswith("-")):
        raise ValueError(f"workflow.baseline.ref must be a tag or commit, not {ref!r}")
    return {"paths": [p.strip("/") for p in paths], "ref": ref}


def load_people(yaml_path: str) -> People:
    """The workflow's `people:` (see orchestrator.governance)."""
    return People.from_yaml(yaml.safe_load(Path(yaml_path).read_text(encoding="utf-8")) or {})


def load_review_config(yaml_path: str) -> dict:
    """The workflow's `review:` settings for stages with `review: pr`.

    workflow:
      review:
        forge: local        # local (PRs in the state DB) or github (gh CLI + git remote)
        remote: origin      # github only: the workspace's remote
        max_rounds: 3       # change requests per PR before the stage fails
        blocked_issues: true  # open an issue when an agent replies STAGE-BLOCKED
        github_app:         # github only: act as a GitHub App (see orchestrator.github_app)
          app_id: 123456
          private_key: ~/.config/sdlc-orchestrator/app.pem
    """
    raw = yaml.safe_load(Path(yaml_path).read_text(encoding="utf-8"))
    config = {**REVIEW_DEFAULTS, **(raw.get("workflow", {}).get("review") or {})}
    if config["forge"] not in ("local", "github"):
        raise ValueError(f"workflow.review.forge must be 'local' or 'github', not {config['forge']!r}")
    if not isinstance(config["max_rounds"], int) or config["max_rounds"] < 1:
        raise ValueError("workflow.review.max_rounds must be a positive integer")
    if not isinstance(config["blocked_issues"], bool):
        raise ValueError("workflow.review.blocked_issues must be true or false")
    if config.get("github_app") is not None:
        if config["forge"] != "github":
            raise ValueError("workflow.review.github_app needs forge: github")
        config["github_app"] = validate_app_config(config["github_app"])
    return config
