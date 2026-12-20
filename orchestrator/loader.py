import json
import re
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Callable, Dict, List, Optional
import yaml

from .engine import StageSpec

DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([mhdw])\s*$")
DURATION_UNITS = {"m": 60, "h": 3600, "d": 86400, "w": 604800}


def parse_duration(value, where: str) -> Optional[float]:
    """'90m', '12h', '3d', '1w' -> seconds."""
    if value is None:
        return None
    match = DURATION_RE.match(str(value))
    if not match:
        raise ValueError(f"{where}: expected a duration like '12h' or '3d', not {value!r}")
    return float(match.group(1)) * DURATION_UNITS[match.group(2)]


def describe_gate(cfg: dict) -> str:
    """The exit gate in words, for a person doing the stage."""
    parts = []
    if cfg.get("min_length"):
        parts.append(f"at least {cfg['min_length']} characters")
    parts += [f"contains `{t}`" for t in cfg.get("must_contain", [])]
    parts += [f"a line matches `{p}`" for p in cfg.get("must_match", [])]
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
        review = item.get("review")
        if review not in (None, "pr"):
            raise ValueError(f"Stage '{nid}': review must be 'pr' (or omitted), not {review!r}")
        executor = item.get("executor", "agent")
        if executor not in ("agent", "human"):
            raise ValueError(f"Stage '{nid}': executor must be 'agent' or 'human', not {executor!r}")
        human_keys = [k for k in ("assignees", "due_in", "escalate_to", "brief") if k in item]
        if executor == "agent" and human_keys:
            raise ValueError(f"Stage '{nid}': {human_keys} only apply to executor: human")
        if executor == "human" and item.get("requires_hitl"):
            raise ValueError(f"Stage '{nid}': a human stage is approved by reviewing its PR; drop requires_hitl")
        gate_cfg = item.get("exit_gate", {})
        agent_configs[nid] = item.get("agent", {})
        # Upstream artifacts are passed as file paths, so a stage with dependencies
        # must be able to read them. (An empty list means Claude's default tools.)
        tools = agent_configs[nid].get("allowed_tools", [])
        if executor == "agent" and item.get("dependencies") and tools and "Read" not in tools:
            raise ValueError(
                f"Stage '{nid}' has dependencies but its allowed_tools lack 'Read', "
                f"so it couldn't open its upstream files"
            )

        def make_exit_gate(cfg: dict, file_rel: Optional[str]):
            def _gate(node_id: str, output: str, staging_dir: Path) -> tuple[bool, str]:
                min_len = cfg.get("min_length", 0)
                if len(output.strip()) < min_len:
                    return False, f"Output length {len(output.strip())} < required {min_len}"

                for token in cfg.get("must_contain", []):
                    if token not in output:
                        return False, f"Missing required marker: '{token}'"

                # Regexes, matched per line, for checks substring matching can't express
                # (e.g. FR-1 must start a requirement line, not appear in a sentence).
                for pattern in cfg.get("must_match", []):
                    if not re.search(pattern, output, re.MULTILINE):
                        return False, f"No line matches required pattern: {pattern}"

                # Structured check for JSON artifacts: parse, then compare fields
                # ("a.b" reaches nested objects). Immune to spacing and key order.
                expected_fields = cfg.get("json_fields")
                if expected_fields:
                    try:
                        doc = json.loads(output)
                    except json.JSONDecodeError as err:
                        return False, f"Output is not valid JSON ({err}); reply with only the JSON document"
                    for path, want in expected_fields.items():
                        value = doc
                        for key in path.split("."):
                            if not isinstance(value, dict) or key not in value:
                                return False, f"JSON field '{path}' is missing"
                            value = value[key]
                        if value != want or type(value) is not type(want):
                            return False, f"JSON field '{path}' is {json.dumps(value)}, expected {json.dumps(want)}"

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
                        # The orchestrator's own interpreter, so checks don't depend on PATH.
                        python=shlex.quote(sys.executable),
                    )
                    proc = subprocess.run(
                        cmd, shell=True, cwd=staging_dir, capture_output=True, text=True
                    )
                    if proc.returncode != 0:
                        return False, f"Shell check failed: {proc.stderr.strip() or proc.stdout.strip()}"
                    # A zero exit isn't always a clean pass (e.g. unittest exits 0 with
                    # "OK (expected failures=1)"), so output can be checked too.
                    check_output = f"{proc.stdout}\n{proc.stderr}"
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
            )
        )

    return stages, agent_configs, yaml_policy_guard


REVIEW_DEFAULTS = {"forge": "local", "remote": "origin", "max_rounds": 3, "blocked_issues": True}


def load_review_config(yaml_path: str) -> dict:
    """The workflow's `review:` settings for stages with `review: pr`.

    workflow:
      review:
        forge: local        # local (PRs in the state DB) or github (gh CLI + git remote)
        remote: origin      # github only: the workspace's remote
        max_rounds: 3       # change requests per PR before the stage fails
        blocked_issues: true  # open an issue when an agent replies STAGE-BLOCKED
    """
    raw = yaml.safe_load(Path(yaml_path).read_text(encoding="utf-8"))
    config = {**REVIEW_DEFAULTS, **(raw.get("workflow", {}).get("review") or {})}
    if config["forge"] not in ("local", "github"):
        raise ValueError(f"workflow.review.forge must be 'local' or 'github', not {config['forge']!r}")
    if not isinstance(config["max_rounds"], int) or config["max_rounds"] < 1:
        raise ValueError("workflow.review.max_rounds must be a positive integer")
    if not isinstance(config["blocked_issues"], bool):
        raise ValueError("workflow.review.blocked_issues must be true or false")
    return config
