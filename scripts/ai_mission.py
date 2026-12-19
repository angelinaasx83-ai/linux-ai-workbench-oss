#!/usr/bin/env python3
"""Provider-neutral one-command missions over canonical Workbench contracts.

Models receive grounded context and return proposal-only structured results.
This module persists operator state, validates model artifacts, and delegates
all repository mutation, acceptance, evidence and proof to the existing
bounded Workflow / TaskSpec executor.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import shlex
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
from typing import Any, Iterator

from ai_agent_runner import _preflight_workflow, _validate_proposal
from ai_context_compiler import (
    FusionContextError,
    FusionContextPolicyStop,
    builder_output_schema,
    compile_task_context,
    validate_context_manifest,
)
from ai_integration import PROVIDERS, build_discovery_report
from ai_provider_gemini_cli import (
    GeminiProposalPolicyError,
    MISSION_INVOCATION_TIMEOUT_SECONDS as GEMINI_MISSION_TIMEOUT_SECONDS,
    extract_gemini_metrics,
    gemini_mission_runtime,
    gemini_native_mission_argv,
    parse_gemini_inner_response,
    parse_gemini_outer_response,
    resolve_gemini_executable,
)
from ai_provider_grok import (
    EXECUTABLE_ENV as GROK_EXECUTABLE_ENV,
    MISSION_INVOCATION_TIMEOUT_SECONDS,
    extract_grok_metrics,
    grok_native_mission_argv,
    human_report_metrics,
    parse_grok_inner_response,
    parse_grok_outer_response,
    resolve_grok_executable,
)
from ai_provider_process import (
    ProviderOutputError,
    ProviderProcessTimeoutError,
    run_bounded_process,
)
from ai_provider_runtime import default_provider_health_store
from ai_relevant_context import (
    ContextInputError as RelevantContextInputError,
    _denied as _context_path_denied,
    _ensure_safe_existing_path as _context_safe_path,
    _truncate as _context_truncate,
)
from ai_sessions import repository_identity
from ai_task_runner import (
    PatchValidationError, RepositoryBaselineError, TargetFilePolicyError,
    TaskSpecContractError, capture_repository_baseline,
)
from ai_workflow_runner import WorkflowContractError, build_bounded_workflow, run_workflow


SCHEMA_VERSION = 1
MISSION_TYPE = "workbench_mission"
PACK_TYPE = "workbench_model_session_pack"
RESPONSE_TYPE = "workbench_model_response"
PROPOSAL_TYPE = "workbench_mission_proposal"
REPORT_TYPE = "workbench_mission_report"
FEEDBACK_TYPE = "workbench_mission_feedback"
NEXT_TYPE = "workbench_mission_next_action"
PROVIDER_COMMAND_TYPE = "workbench_mission_provider_command"
INVOKE_TYPE = "workbench_mission_provider_invocation"
NATIVE_PROVIDERS = frozenset({"codex", "claude", "gemini", "grok"})
# Providers whose native turn is executed and validated by Workbench itself.
MANAGED_NATIVE_PROVIDERS = frozenset({"gemini", "grok"})
# Providers whose native argv leaves read-only tools available, so the prompt
# may point at the offloaded pack instead of pretending it is fully inlined.
NATIVE_READ_TOOL_PROVIDERS = frozenset({"grok"})
NATIVE_PROVIDER_LABELS = {"grok": "Grok", "gemini": "Gemini CLI"}
# Claude Code's restricted read-only tool set (Read,Glob,Grep; no Bash) cannot
# execute code to compute the required SHA-256 result_digest. This transport
# step recomputes it deterministically from the model's own JSON, using the
# identical canonicalization as _digest(), so ingest validation stays exact.
CLAUDE_DIGEST_PATCH_SCRIPT = (
    "import json,hashlib,sys\n"
    "d=json.load(sys.stdin)\n"
    "d.pop('result_digest',None)\n"
    "c=json.dumps(d,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)\n"
    "d['result_digest']=hashlib.sha256(c.encode('utf-8')).hexdigest()\n"
    "json.dump(d,sys.stdout,ensure_ascii=False,sort_keys=True,separators=(',',':'))\n"
)
MAX_PROVIDER_STDOUT_BYTES = 1_000_000
MAX_PROVIDER_STDERR_BYTES = 16_384
# Allowed paths are the operator-declared edit targets. The shared relevant
# context package clips file bodies to a global character budget and records
# truncation only out of band, so a native provider could silently receive a
# prefix of the exact file it was told to modify. Native prompts therefore
# re-read allowed paths under this dedicated budget, and mark any remaining
# truncation inline so a prefix can never be mistaken for a complete file.
NATIVE_ALLOWED_PATH_BUDGET_BYTES = 300_000
NATIVE_ALLOWED_PATH_MAX_BYTES = 262_144
TRUNCATION_MARKER = (
    "[WORKBENCH-TRUNCATED path={path} included_chars={included} "
    "total_chars={total} omitted_chars={omitted}]"
)
# Grok's headless runtime offloads an oversized --prompt-file and then makes the
# model search it instead of reading it: mission-45352387add75df4 delivered a
# 167311-byte prompt beside a 131271-byte pack that held the same file bodies
# again, burned two model calls searching the offloaded pack, and was cancelled
# with empty outer text. Providers listed here therefore receive a compact
# projection: response-critical fields only as one small JSON control block,
# plus each allowed file body exactly once as raw text outside that JSON.
COMPACT_NATIVE_PROVIDERS = frozenset({"grok"})
# The shared client instruction tells every model to read the full pack first.
# That sentence is exactly what the live Grok turn obeyed, so the compact
# projection replaces it; the pack itself stays on disk for audit.
PACK_SEARCH_DIRECTIVE = "Read the full\nModel Session Pack before responding."
PROJECTION_DIRECTIVE = (
    "This prompt is the complete\nprojection of the Model Session Pack; do not "
    "search or re-read any other\nartifact for a field it already carries."
)
# Raw-text file delimiters: JSON string escaping of a 140 KB Python tree costs
# thousands of bytes and hides the body behind an escape layer.
FILE_BLOCK_BEGIN = "[WORKBENCH-FILE path={path} characters={characters} complete={complete}]"
FILE_BLOCK_END = "[WORKBENCH-FILE-END path={path}]"
# Only these roles may return an executable proposal (validate_model_response),
# so only they need the builder step schema projected.
PROPOSAL_ROLES = frozenset({"builder", "recovery"})
MAX_PROVIDER_TEXT_EXCERPT_CHARS = 2000
MAX_PROVIDER_STDERR_EXCERPT_CHARS = 4000
MAX_ARGV_ELEMENT_CHARS = 512
MAX_BLOCKER_EXCERPT_CHARS = 400
MAX_DISCARDED_TEXT_EXCERPT_CHARS = 400
MISSION_PATTERN = re.compile(r"^mission-[0-9a-f]{16}$")
IDENTIFIER = re.compile(r"^[a-z][a-z0-9_.-]*$")
HEX_DIGEST = re.compile(r"^[0-9a-f]{64}$")
ROLES = ("builder", "reviewer", "recovery", "handoff")
FORMATS = ("prompt", "json")
RESPONSE_STATUSES = {
    "proposal_ready", "review_complete", "correction_ready", "recovery_proposed",
    "blocked", "needs_input", "policy_stop",
}
TERMINAL_STATES = {"COMPLETED", "POLICY_STOP", "BLOCKED"}
EXECUTABLE_STATES = {"PROPOSAL_READY", "EXECUTING"}
MISSION_FIELDS = {
    "schema_version", "record_type", "mission_id", "repository_root",
    "starting_git_head", "current_git_head", "original_goal", "normalized_goal",
    "approval_envelope", "selected_provider", "selected_model", "milestone_plan",
    "current_milestone", "mission_state", "continuation_counters",
    "correction_counters", "recovery_state", "human_intervention_count",
    "context_references", "handoff_references", "proposal_references",
    "acceptance_references", "feedback_references", "evidence_references",
    "proof_references", "final_outcome", "canonical_digest",
}
RESPONSE_FIELDS = {
    "schema_version", "record_type", "mission_id", "provider_id", "model_id",
    "role", "status", "repository_head", "context_digest", "handoff_digest",
    "proposal", "affected_paths", "acceptance_mapping", "assumptions",
    "uncertainty", "blocker", "evidence_references", "requested_next_action",
    "mutation_authorized", "execution_authorized", "commit_authorized",
    "push_authorized", "merge_authorized", "result_digest",
}
FORBIDDEN_ACTIONS = [
    "mutate or execute outside the Workbench validator",
    "expand allowed paths, acceptance, budgets, capabilities, or repository authority",
    "install providers or discover credentials",
    "commit, merge, push, rewrite history, clean retained evidence, or switch providers silently",
    "invent acceptance, evidence, proof, usage, cost, latency, or quality results",
]
AUTHORITY = {
    "provider_output_authority": "proposal_only",
    "mutation_authorized": False,
    "execution_authorized": False,
    "commit_authorized": False,
    "push_authorized": False,
    "merge_authorized": False,
    "authority_expansion_authorized": False,
    "silent_provider_switching": False,
    "automatic_provider_installation": False,
    "automatic_credential_discovery": False,
}

EXIT_OK = 0
EXIT_ACCEPTANCE = 1
EXIT_INVALID = 2
EXIT_POLICY = 3
EXIT_INFRA = 4


class MissionError(ValueError):
    """Malformed, mismatched, stale, or corrupt mission artifact."""


class MissionPolicyStop(RuntimeError):
    """Live repository facts exceed the persisted human authority."""


class MissionRepositoryDrift(MissionPolicyStop):
    """Live repository identity, HEAD, or worktree no longer matches grounding."""


def _canonical(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise MissionError("Mission artifacts must contain canonical JSON values.") from exc


def _digest(value: Any, field: str | None = None) -> str:
    payload = dict(value) if isinstance(value, dict) else value
    if field is not None and isinstance(payload, dict):
        payload.pop(field, None)
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _file_digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _exact(value: Any, fields: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        raise MissionError(f"{label} fields are invalid or incomplete.")
    return value


def _read_json(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_unique_pairs)
    except MissionError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise MissionError(f"Unable to load {label}.") from exc
    if not isinstance(value, dict):
        raise MissionError(f"{label} must contain one JSON object.")
    return value


def _unique_pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in items:
        if key in result:
            raise MissionError(f"Duplicate JSON field is forbidden: {key}.")
        result[key] = value
    return result


def _atomic_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(_canonical(value) + "\n", encoding="utf-8")
    os.replace(temporary, path)


def _restrict(path: Path) -> None:
    """Keep provider transport and evidence artifacts owner-readable only."""
    try:
        path.chmod(0o600)
    except OSError:
        pass


_SECRET_ENV_NAME = re.compile(r"(?i)(key|token|secret|password|credential)")
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)\b([A-Za-z0-9_]*(?:KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL)[A-Za-z0-9_]*\s*[:=]\s*)\S+"
)


def _secret_safe_text(value: Any, *, limit: int | None = None) -> str:
    """Redact credential-shaped material and bound provider-derived text."""
    text = value if isinstance(value, str) else ""
    for name, secret in os.environ.items():
        if len(secret) >= 8 and _SECRET_ENV_NAME.search(name):
            text = text.replace(secret, "[redacted]")
    text = _SECRET_ASSIGNMENT.sub(r"\1[redacted]", text)
    if limit is not None and len(text) > limit:
        text = text[:limit] + "...[truncated]"
    return text


def _secret_safe_argv(argv: Any) -> list[str]:
    if not isinstance(argv, (list, tuple)):
        return []
    return [_secret_safe_text(item, limit=MAX_ARGV_ELEMENT_CHARS) for item in argv]


def _secret_safe_value(value: Any) -> Any:
    if isinstance(value, str):
        return _secret_safe_text(value)
    if isinstance(value, dict):
        return {key: _secret_safe_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_secret_safe_value(item) for item in value]
    return value


def _store(root: Path) -> Path:
    return root / ".workbench" / "missions"


def _mission_dir(root: Path, mission_id: str) -> Path:
    if MISSION_PATTERN.fullmatch(mission_id) is None:
        raise MissionError("Invalid mission ID.")
    return _store(root) / mission_id


def _reference(path: Path, root: Path, record_type: str, digest: str) -> dict[str, str]:
    return {
        "path": str(path.relative_to(_mission_dir(root, path.parent.name))),
        "record_type": record_type,
        "digest": digest,
    }


def _validate_path(value: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 512:
        raise MissionError("Allowed paths must be non-empty repository-relative strings.")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", "..", ".git", ".workbench"} for part in path.parts):
        raise MissionError(f"Unsafe allowed path: {value}.")
    if value in {"AGENTS.md", "ROADMAP.md", "STATE.md"}:
        raise MissionError("Repository Memory requires a separate human-controlled update.")
    return value


def _validate_acceptance(values: list[str]) -> list[list[str]]:
    commands: list[list[str]] = []
    for value in values:
        try:
            argv = shlex.split(value)
        except ValueError as exc:
            raise MissionError(f"Malformed acceptance command: {value}.") from exc
        if not argv or len(argv) > 16 or any(not item or len(item) > 512 for item in argv):
            raise MissionError("Acceptance commands must contain 1-16 bounded arguments.")
        commands.append(argv)
    return commands


def _mission_digest(mission: dict[str, Any]) -> str:
    return _digest(mission, "canonical_digest")


def _save_mission(root: Path, mission: dict[str, Any]) -> dict[str, Any]:
    mission = dict(mission)
    mission["canonical_digest"] = _mission_digest(mission)
    _atomic_json(_mission_dir(root, mission["mission_id"]) / "mission.json", mission)
    latest = _store(root) / "latest"
    latest.parent.mkdir(parents=True, exist_ok=True)
    temporary = latest.with_suffix(".tmp")
    temporary.write_text(mission["mission_id"] + "\n", encoding="utf-8")
    os.replace(temporary, latest)
    return mission


def _resolve_id(root: Path, mission_id: str | None) -> str:
    if mission_id is not None:
        return mission_id
    try:
        value = (_store(root) / "latest").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError) as exc:
        raise MissionError("No latest mission is available.") from exc
    if MISSION_PATTERN.fullmatch(value) is None:
        raise MissionError("Latest mission pointer is corrupt.")
    return value


def validate_mission(value: Any, root: Path, mission_id: str) -> dict[str, Any]:
    mission = _exact(value, MISSION_FIELDS, "Mission")
    if mission["schema_version"] != SCHEMA_VERSION or mission["record_type"] != MISSION_TYPE:
        raise MissionError("Unsupported mission contract.")
    if mission["mission_id"] != mission_id or MISSION_PATTERN.fullmatch(mission_id) is None:
        raise MissionError("Mission identity mismatch.")
    if mission["repository_root"] != str(root.resolve()):
        raise MissionError("Mission repository root mismatch.")
    for field in ("starting_git_head", "current_git_head"):
        if not isinstance(mission[field], str) or len(mission[field]) != 40:
            raise MissionError(f"Invalid {field}.")
    if mission["canonical_digest"] != _mission_digest(mission):
        raise MissionError("Mission canonical digest mismatch.")
    envelope = mission["approval_envelope"]
    required = {
        "repository_identity", "allowed_paths", "acceptance_commands", "max_workflow_steps",
        "workbench_execution_authorized", "provider_authority", "starting_status_short",
    }
    _exact(envelope, required, "Approval envelope")
    if envelope["repository_identity"] != repository_identity(root):
        raise MissionError("Mission repository identity mismatch.")
    if envelope["provider_authority"] != AUTHORITY:
        raise MissionError("Mission authority envelope was expanded or corrupted.")
    if envelope["max_workflow_steps"] not in (1, 2, 3):
        raise MissionError("Mission workflow limit is invalid.")
    if envelope["workbench_execution_authorized"] is not bool(envelope["allowed_paths"] and envelope["acceptance_commands"]):
        raise MissionError("Mission Workbench execution authority is inconsistent.")
    if not isinstance(mission["milestone_plan"], list) or not mission["milestone_plan"]:
        raise MissionError("Mission milestone plan is missing.")
    return json.loads(_canonical(mission))


def load_mission(root: Path, mission_id: str | None, *, verify_live: bool = True) -> dict[str, Any]:
    resolved_id = _resolve_id(root, mission_id)
    mission = validate_mission(
        _read_json(_mission_dir(root, resolved_id) / "mission.json", "mission record"), root, resolved_id
    )
    if verify_live:
        baseline = capture_repository_baseline(root)
        if baseline["head"] != mission["current_git_head"]:
            raise MissionRepositoryDrift("Repository HEAD no longer matches the grounded mission state.")
        expected_status = mission["approval_envelope"]["starting_status_short"]
        allowed = set(mission["approval_envelope"]["allowed_paths"])
        live_paths = {
            line[3:] for line in baseline["status_short"].splitlines()
            if len(line) >= 4 and " -> " not in line[3:]
        }
        if baseline["status_short"] != expected_status and not live_paths.issubset(allowed):
            raise MissionRepositoryDrift("Repository worktree no longer matches the grounded mission envelope.")
    return mission


def _compile_context(root: Path, mission: dict[str, Any]) -> tuple[dict[str, Any], dict[str, str]]:
    envelope = mission["approval_envelope"]
    contract = {
        "goal": mission["normalized_goal"],
        "allowed_scope": envelope["allowed_paths"],
        "baseline": {
            "root": mission["repository_root"],
            "head": mission["starting_git_head"],
            "branch": _branch(root),
            "status_short": envelope["starting_status_short"],
        },
    }
    progress = {
        "satisfied_criteria": [], "unsatisfied_criteria": ["mission acceptance pending"],
        "counters": mission["continuation_counters"], "stop_reason": None, "last_outcome": None,
    }
    manifest = compile_task_context(
        repository_root=root, session_id=mission["mission_id"], compilation_id="context-000001",
        contract=contract, progress=progress, expected_status_short=envelope["starting_status_short"],
        relation="initial",
    )
    path = _mission_dir(root, mission["mission_id"]) / "context.json"
    _atomic_json(path, manifest)
    return manifest, {"path": "context.json", "record_type": manifest["record_type"], "digest": manifest["artifact_digest"]}


def _branch(root: Path) -> str:
    import subprocess
    result = subprocess.run(["git", "-C", str(root), "branch", "--show-current"], text=True, capture_output=True, check=False)
    if result.returncode != 0 or not result.stdout.strip():
        raise MissionPolicyStop("Repository branch is unavailable.")
    return result.stdout.strip()


def start_mission(
    root: Path, goal: str, *, provider: str = "generic", model: str | None = None,
    role: str = "builder", allowed_paths: list[str] | None = None,
    acceptance: list[str] | None = None, mission_id: str | None = None,
) -> dict[str, Any]:
    root = root.resolve()
    goal = goal.strip()
    if not goal or len(goal) > 4000:
        raise MissionError("Mission goal must contain 1-4000 characters.")
    if IDENTIFIER.fullmatch(provider) is None:
        raise MissionError("Provider ID must be a canonical lowercase identifier.")
    if role not in ROLES:
        raise MissionError("Unsupported mission role.")
    if model is not None and (not model.strip() or len(model) > 200):
        raise MissionError("Model ID must contain 1-200 characters when supplied.")
    baseline = capture_repository_baseline(root)
    if baseline["status_short"]:
        raise MissionPolicyStop("Mission start requires a clean exact repository baseline.")
    paths = sorted(set(_validate_path(item) for item in (allowed_paths or [])))
    commands = _validate_acceptance(acceptance or [])
    if bool(paths) != bool(commands):
        raise MissionError("Executable missions require both --allow and --accept; omit both for approval-required planning.")
    if mission_id is None:
        for _ in range(32):
            candidate = "mission-" + secrets.token_hex(8)
            if not _mission_dir(root, candidate).exists():
                mission_id = candidate
                break
    if mission_id is None or MISSION_PATTERN.fullmatch(mission_id) is None:
        raise MissionError("Unable to allocate a stable mission ID.")
    directory = _mission_dir(root, mission_id)
    try:
        directory.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise MissionError("Mission ID already exists.") from exc
    executable = bool(paths and commands)
    milestone = {
        "milestone_id": "MILESTONE-001", "title": goal[:200],
        "state": "AWAITING_MODEL" if executable else "APPROVAL_REQUIRED",
        "accepted": False, "outcome": None, "role": role,
    }
    mission: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION, "record_type": MISSION_TYPE, "mission_id": mission_id,
        "repository_root": str(root), "starting_git_head": baseline["head"],
        "current_git_head": baseline["head"], "original_goal": goal,
        "normalized_goal": " ".join(goal.split()),
        "approval_envelope": {
            "repository_identity": repository_identity(root), "allowed_paths": paths,
            "acceptance_commands": commands, "max_workflow_steps": min(3, max(1, len(paths))),
            "workbench_execution_authorized": executable, "provider_authority": AUTHORITY,
            "starting_status_short": baseline["status_short"],
        },
        "selected_provider": provider, "selected_model": model.strip() if model else None,
        "milestone_plan": [milestone], "current_milestone": "MILESTONE-001",
        "mission_state": milestone["state"],
        "continuation_counters": {"resumes": 0, "completed_milestones": 0},
        "correction_counters": {"corrections": 0, "max_corrections": 1},
        "recovery_state": {"interrupted": False, "last_safe_state": milestone["state"], "blocker": None},
        "human_intervention_count": 1, "context_references": [], "handoff_references": [],
        "proposal_references": [], "acceptance_references": [], "feedback_references": [],
        "evidence_references": [], "proof_references": [], "final_outcome": None,
        "canonical_digest": "",
    }
    mission = _save_mission(root, mission)
    if executable:
        try:
            _, reference = _compile_context(root, mission)
        except (FusionContextError, FusionContextPolicyStop, OSError) as exc:
            mission["mission_state"] = "POLICY_STOP"
            mission["recovery_state"] = {"interrupted": False, "last_safe_state": "APPROVAL_REQUIRED", "blocker": str(exc)}
            mission["final_outcome"] = "CONTEXT_COMPILATION_FAILED"
        else:
            mission["context_references"] = [reference]
        mission = _save_mission(root, mission)
    return mission


def approve_mission(root: Path, mission_id: str, *, allowed_paths: list[str], acceptance: list[str]) -> dict[str, Any]:
    """Persist one explicit human scope/acceptance envelope without executing."""
    mission = load_mission(root, mission_id)
    if mission["mission_state"] != "APPROVAL_REQUIRED":
        raise MissionPolicyStop("Only an approval-required mission may receive a new authority envelope.")
    paths = sorted(set(_validate_path(item) for item in allowed_paths))
    commands = _validate_acceptance(acceptance)
    if not paths or not commands:
        raise MissionError("Mission approval requires both --allow and --accept.")
    envelope = mission["approval_envelope"]
    envelope["allowed_paths"] = paths
    envelope["acceptance_commands"] = commands
    envelope["max_workflow_steps"] = min(3, len(paths))
    envelope["workbench_execution_authorized"] = True
    mission["human_intervention_count"] += 1
    mission["mission_state"] = "AWAITING_MODEL"
    mission["milestone_plan"][0]["state"] = "AWAITING_MODEL"
    mission["recovery_state"] = {"interrupted": False, "last_safe_state": "AWAITING_MODEL", "blocker": None}
    mission = _save_mission(root, mission)
    try:
        _, reference = _compile_context(root, mission)
    except (FusionContextError, FusionContextPolicyStop, OSError) as exc:
        mission["mission_state"] = "POLICY_STOP"
        mission["milestone_plan"][0]["state"] = "POLICY_STOP"
        mission["recovery_state"] = {"interrupted": False, "last_safe_state": "APPROVAL_REQUIRED", "blocker": str(exc)}
        mission["final_outcome"] = "CONTEXT_COMPILATION_FAILED"
    else:
        mission["context_references"] = [reference]
    return _save_mission(root, mission)


def _load_context(root: Path, mission: dict[str, Any]) -> dict[str, Any]:
    if not mission["context_references"]:
        raise MissionPolicyStop("Mission requires allowed paths and acceptance before a model pack can be grounded.")
    reference = mission["context_references"][-1]
    manifest = _read_json(_mission_dir(root, mission["mission_id"]) / reference["path"], "context manifest")
    try:
        validated = validate_context_manifest(manifest)
    except FusionContextError as exc:
        raise MissionError(f"Corrupt mission context: {exc}") from exc
    if validated["artifact_digest"] != reference["digest"] or validated["baseline_sha"] != mission["current_git_head"]:
        raise MissionError("Mission context reference mismatch.")
    return validated


def _provider_overlay(provider: str, *, ready: str | None = None) -> str:
    native = {
        "codex": "Use Codex CLI structured/headless input with the complete prompt; return only the required JSON object.",
        "claude": (
            "Use Claude Code print/headless mode with the complete prompt; return only the "
            "required JSON object. Native invocation restricts tools to Read, Glob and Grep, "
            "so you cannot execute code to compute a real SHA-256 result_digest yourself; set "
            "result_digest to any 64-character lowercase-hex placeholder (for example, 64 "
            "zeros). A local deterministic transport step recomputes and overwrites it before "
            "ingest, so a placeholder there is not invented evidence or proof."
        ),
        "gemini": (
            "Use Gemini CLI headless structured-output mode with the complete prompt; "
            "return only the required JSON object. Native invocation delivers this "
            "prompt on stdin under a proposal-only policy that denies every tool, so "
            "the projection below inlines the complete contents of each allowed path; "
            "a body ending in an explicit [WORKBENCH-TRUNCATED ...] marker is "
            "incomplete and must be reported as a blocker, never guessed. Your outer "
            "CLI envelope is JSON, but its response field must contain exactly one raw "
            "Workbench model-response JSON object and nothing else: no markdown, no "
            "code fences, no planning prose. You cannot execute code to compute a real "
            "SHA-256 result_digest; set result_digest to any 64-character "
            "lowercase-hex placeholder (for example, 64 zeros). A local deterministic "
            "transport step recomputes and overwrites it before ingest. Do not mutate "
            "the repository, commit, merge, push, install software, or expand "
            "authority. Workbench is the only executor."
        ),
        "grok": (
            "Use Grok Build headless mode. The projection below inlines the complete "
            "current contents of every allowed path; if a body exceeded the native budget "
            "it ends with an explicit [WORKBENCH-TRUNCATED ...] marker and is listed in "
            "truncated_sources, and read-only tools (read_file, list_dir, grep) remain "
            "available to fill exactly such a marked gap. Your "
            "outer CLI envelope is JSON, but the outer text field must contain exactly one "
            "raw Workbench model-response JSON object and nothing else: no markdown, no "
            "code fences, no planning prose. Mutation tools are disabled. You cannot "
            "execute code to compute a real SHA-256 result_digest; set result_digest to any "
            "64-character lowercase-hex placeholder (for example, 64 zeros). A local "
            "deterministic transport step recomputes and overwrites it before ingest. Do "
            "not mutate the repository, commit, merge, push, install software, or expand "
            "authority. Workbench is the only executor. Answer with the JSON object now."
        ),
    }
    if provider in native:
        suffix = f" Native readiness is {ready}; manual prompt/file mode remains explicit and available." if ready else ""
        return native[provider] + suffix
    return "No native adapter is assumed. Use manual prompt/file mode and return one UTF-8 JSON object."


def model_instructions(
    provider: str = "generic", *, readiness: str | None = None
) -> str:
    if IDENTIFIER.fullmatch(provider) is None:
        raise MissionError("Provider ID must be a canonical lowercase identifier.")
    generic = (Path(__file__).resolve().parent.parent / "prompts" / "workbench-client.md").read_text(encoding="utf-8").rstrip()
    if readiness is None and provider in PROVIDERS:
        report = build_discovery_report(Path(__file__).resolve().parent.parent, provider)
        readiness = report["providers"][0]["outcome"]
    return generic + "\n\n## Provider overlay: " + provider + "\n\n" + _provider_overlay(provider, ready=readiness)


def _response_schema() -> dict[str, Any]:
    path = Path(__file__).resolve().parent.parent / "schemas" / "workbench-model-response-v1.json"
    return _read_json(path, "model response schema")


def build_model_pack(
    root: Path, mission_id: str, *, provider: str | None = None,
    model: str | None = None, role: str | None = None,
    discovery_builder=build_discovery_report,
) -> tuple[dict[str, Any], dict[str, Any]]:
    mission = load_mission(root, mission_id)
    if mission["mission_state"] in {"APPROVAL_REQUIRED", "POLICY_STOP"}:
        raise MissionPolicyStop("Mission is not grounded for model access; human approval or policy repair is required.")
    previous_provider = mission["selected_provider"]
    provider_id = provider or previous_provider
    model_id = model if model is not None else mission["selected_model"]
    assigned_role = role or "builder"
    if IDENTIFIER.fullmatch(provider_id) is None or assigned_role not in ROLES:
        raise MissionError("Invalid provider or model role.")
    if provider_id != mission["selected_provider"]:
        mission["selected_provider"] = provider_id
        mission["selected_model"] = model_id
        mission["human_intervention_count"] += 1
    context = _load_context(root, mission)
    prior_feedback = None
    if mission["feedback_references"]:
        prior_feedback = _read_json(
            _mission_dir(root, mission_id) / mission["feedback_references"][-1]["path"], "factual feedback"
        )
    grounding_digest = _digest({
        "mission_id": mission_id, "repository_root": mission["repository_root"],
        "repository_head": mission["current_git_head"], "goal": mission["normalized_goal"],
        "approval_envelope": mission["approval_envelope"], "milestone": mission["milestone_plan"][0]["milestone_id"],
    })
    handoff = {
        "schema_version": 1, "record_type": "mission_grounded_handoff",
        "mission_id": mission_id, "from_provider": previous_provider,
        "to_provider": provider_id, "repository_head": mission["current_git_head"],
        "context_digest": context["canonical_digest"], "feedback": prior_feedback,
        "authority": AUTHORITY,
    }
    handoff_digest = _digest(handoff)
    pack_id = "pack-" + hashlib.sha256(
        f"{mission_id}:{provider_id}:{model_id}:{assigned_role}:{mission['current_git_head']}:{context['canonical_digest']}".encode()
    ).hexdigest()[:16]
    readiness = "MANUAL_ONLY"
    if provider_id in PROVIDERS:
        discovery = discovery_builder(Path(__file__).resolve().parent.parent, provider_id)
        readiness = discovery["providers"][0]["outcome"]
    envelope = mission["approval_envelope"]
    pack: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION, "record_type": PACK_TYPE, "pack_id": pack_id,
        "mission_id": mission_id, "provider_id": provider_id, "model_id": model_id,
        "assigned_role": assigned_role, "goal": mission["normalized_goal"],
        "milestone": mission["milestone_plan"][0],
        "portable_metadata": {
            "repository_identity_digest": envelope["repository_identity"]["identity_digest"],
            "repository_head": mission["current_git_head"], "provider_readiness": readiness,
            "manual_mode_available": True, "native_mode_available": provider_id in PROVIDERS,
            "secrets_included": False, "credentials_included": False,
        },
        "machine_metadata": {"repository_root": mission["repository_root"], "required_for_grounding": True},
        "bounded_task_context": context["canonical_layers"],
        "context_manifest": context,
        "acceptance_contract": {"commands": envelope["acceptance_commands"], "results": "not_measured"},
        "authority_envelope": AUTHORITY, "allowed_paths": envelope["allowed_paths"],
        "forbidden_actions": FORBIDDEN_ACTIONS, "grounded_handoff": handoff,
        "factual_feedback": prior_feedback, "evidence_references": mission["evidence_references"],
        "response_schema": _response_schema(), "existing_builder_schema": builder_output_schema(),
        "output_instructions": {
            "format": "one JSON object only", "response_record_type": RESPONSE_TYPE,
            "digest": "SHA-256 of canonical JSON excluding result_digest",
            "return_via": f"./ai mission ingest {mission_id} <response.json|->",
            "provider_hint": _provider_overlay(provider_id, ready=readiness),
        },
        "canonical_digests": {
            "mission_digest": grounding_digest, "context_digest": context["canonical_digest"],
            "context_artifact_digest": context["artifact_digest"], "handoff_digest": handoff_digest,
        },
        "pack_digest": "",
    }
    pack["pack_digest"] = _digest(pack, "pack_digest")
    pack_path = _mission_dir(root, mission_id) / f"{pack_id}.json"
    _atomic_json(pack_path, pack)
    reference = {"path": pack_path.name, "record_type": PACK_TYPE, "digest": pack["pack_digest"]}
    mission["handoff_references"] = [item for item in mission["handoff_references"] if item["path"] != pack_path.name]
    mission["handoff_references"].append(reference)
    mission["selected_provider"] = provider_id
    mission["selected_model"] = model_id
    mission["milestone_plan"][0]["role"] = assigned_role
    mission = _save_mission(root, mission)
    return pack, mission


def render_pack_prompt(pack: dict[str, Any]) -> str:
    return model_instructions(pack["provider_id"]) + "\n\n## Model Session Pack\n\n```json\n" + _canonical(pack) + "\n```"


def _native_allowed_contents(
    root: Path, pack: dict[str, Any]
) -> tuple[dict[str, str], dict[str, Any]]:
    """Re-read the operator-declared allowed paths under the native budget.

    The relevant-context package clips file bodies to a shared character budget
    and reports truncation only in a sibling list the model never sees, so a
    native provider can silently receive a prefix of its own edit target. The
    allowed paths are re-read here under exactly the deny-glob, symlink and
    text policy the context layer enforces, and any remaining truncation is
    marked inline and enumerated in the returned projection.
    """
    contents: dict[str, str] = {}
    complete: list[str] = []
    truncated: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    remaining = NATIVE_ALLOWED_PATH_BUDGET_BYTES
    for path in sorted(set(pack.get("allowed_paths") or [])):
        if _context_path_denied(path):
            excluded.append({"path": path, "reason": "denied_path"})
            continue
        try:
            data = _context_safe_path(root, path).read_bytes()
        except (RelevantContextInputError, OSError):
            excluded.append({"path": path, "reason": "not_present_or_unsafe"})
            continue
        if b"\0" in data:
            excluded.append({"path": path, "reason": "binary"})
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeError:
            excluded.append({"path": path, "reason": "non_utf8"})
            continue
        limit = min(NATIVE_ALLOWED_PATH_MAX_BYTES, max(0, remaining))
        body = text if len(data) <= limit else _context_truncate(text, limit, len(text) + 1, len(text) + 1)
        remaining -= len(body.encode("utf-8"))
        if body == text:
            complete.append(path)
        else:
            marker = TRUNCATION_MARKER.format(
                path=path, included=len(body), total=len(text), omitted=len(text) - len(body)
            )
            truncated.append({
                "path": path, "included_characters": len(body), "total_characters": len(text),
                "omitted_characters": len(text) - len(body), "marker": marker,
                "reason": "native_budget",
            })
            body = body + ("" if body.endswith("\n") else "\n") + marker + "\n"
        contents[path] = body
    projection = {
        "policy": (
            "Allowed-path bodies are read directly from the repository under the native "
            "provider budget; any clipped body ends with an explicit "
            "[WORKBENCH-TRUNCATED ...] marker and is listed under truncated."
        ),
        "budget_bytes": NATIVE_ALLOWED_PATH_BUDGET_BYTES,
        "complete": complete,
        "truncated": truncated,
        "excluded": excluded,
    }
    return contents, projection


def _context_truncated_sources(pack: dict[str, Any]) -> list[Any]:
    manifest = pack.get("context_manifest") if isinstance(pack.get("context_manifest"), dict) else {}
    sources = manifest.get("truncated_sources")
    return sources if isinstance(sources, list) else []


def render_native_prompt(
    pack: dict[str, Any],
    *,
    provider: str,
    root: Path,
    pack_path: Path | None = None,
) -> str:
    """Render the native prompt for one provider without touching the pack.

    Providers in COMPACT_NATIVE_PROVIDERS receive the compact projection; every
    other native provider keeps the established full projection unchanged.
    """
    if provider in COMPACT_NATIVE_PROVIDERS:
        return render_compact_native_prompt(pack, provider=provider, root=root)
    return _render_full_native_projection(
        pack, provider=provider, root=root, pack_path=pack_path
    )


def _compact_native_control_block(
    pack: dict[str, Any], allowed_projection: dict[str, Any]
) -> dict[str, Any]:
    """Project exactly the fields a valid workbench_model_response needs.

    Deliberately omitted, because each is either duplicated elsewhere in this
    prompt or unusable for the response: the full pack, bounded_task_context and
    context_manifest (allowed bodies are projected once as raw text below);
    grounded_handoff (its digest is in canonical_digests and its feedback is
    projected once as factual_feedback); portable_metadata beyond
    repository_head; output_instructions.provider_hint (byte-identical to the
    provider overlay already rendered above); and the builder step schema for
    roles that may not return an executable proposal.
    """
    instructions = {
        key: value for key, value in pack["output_instructions"].items()
        if key != "provider_hint"
    }
    block: dict[str, Any] = {
        "schema_version": pack["schema_version"],
        "record_type": pack["record_type"],
        "pack_id": pack["pack_id"],
        "pack_digest": pack["pack_digest"],
        "mission_id": pack["mission_id"],
        "provider_id": pack["provider_id"],
        "model_id": pack["model_id"],
        "assigned_role": pack["assigned_role"],
        "repository_head": pack["portable_metadata"]["repository_head"],
        "goal": pack["goal"],
        "milestone": pack["milestone"],
        "authority_envelope": pack["authority_envelope"],
        "forbidden_actions": pack["forbidden_actions"],
        "allowed_paths": pack["allowed_paths"],
        "acceptance_contract": pack["acceptance_contract"],
        "canonical_digests": pack["canonical_digests"],
        "response_schema": pack["response_schema"],
        "output_instructions": instructions,
        "allowed_path_projection": allowed_projection,
        "truncated_sources": _context_truncated_sources(pack),
    }
    if pack["assigned_role"] in PROPOSAL_ROLES:
        block["existing_builder_schema"] = pack["existing_builder_schema"]
    if pack["factual_feedback"] is not None:
        block["factual_feedback"] = pack["factual_feedback"]
    return block


def render_compact_native_prompt(
    pack: dict[str, Any], *, provider: str, root: Path
) -> str:
    """Build a compact, directly actionable native prompt.

    The canonical Model Session Pack stays on disk unchanged as the audit
    authority. This prompt carries one small JSON control block with every
    response-critical field, then each allowed file body exactly once as raw
    text between explicit WORKBENCH-FILE delimiters, so no field is duplicated
    and nothing has to be searched for. Truncation stays explicit: a clipped
    body still ends with its [WORKBENCH-TRUNCATED ...] marker, its block header
    says complete=false, and it remains enumerated in allowed_path_projection.
    """
    allowed_contents, allowed_projection = _native_allowed_contents(root, pack)
    complete = set(allowed_projection["complete"])
    body = json.dumps(
        _compact_native_control_block(pack, allowed_projection),
        ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False,
    )
    blocks: list[str] = []
    for path, text in allowed_contents.items():
        blocks.append(
            FILE_BLOCK_BEGIN.format(
                path=path, characters=len(text),
                complete="true" if path in complete else "false",
            )
            + "\n" + text + ("" if text.endswith("\n") else "\n")
            + FILE_BLOCK_END.format(path=path)
        )
    files = "\n\n".join(blocks) if blocks else (
        "(no allowed path is projectable; see allowed_path_projection.excluded)"
    )
    return (
        model_instructions(provider).replace(PACK_SEARCH_DIRECTIVE, PROJECTION_DIRECTIVE, 1)
        + f"\n\n## Native {NATIVE_PROVIDER_LABELS.get(provider, provider)} delivery note\n\n"
        + "Every field required for a valid workbench_model_response is in the "
        + "mission control block below, and every allowed file body is projected "
        + "exactly once, verbatim, in the allowed file contents section. The "
        + "canonical Model Session Pack remains on disk for audit only: do not "
        + "open, search or re-read it, and do not look elsewhere for any field "
        + "projected here. A file block whose header says complete=false ends "
        + "with an explicit [WORKBENCH-TRUNCATED ...] marker; read-only tools may "
        + "be used to read exactly that repository path, and nothing else. Do not "
        + "narrate or plan. Reply with exactly one raw workbench_model_response "
        + "JSON object. result_digest may be 64 lowercase hex zeros.\n\n"
        + "## Mission control block\n\n```json\n"
        + body
        + "\n```\n\n## Allowed file contents (each allowed path appears exactly once)\n\n"
        + files
        + "\n"
    )


def _render_full_native_projection(
    pack: dict[str, Any],
    *,
    provider: str,
    root: Path,
    pack_path: Path | None = None,
) -> str:
    """Build a headless-friendly prompt that carries full pack identity.

    Live headless runtimes cancel or narrate when the full nested context pack
    is inlined as one prompt. The complete Model Session Pack remains the
    on-disk authority (pack_digest unchanged); this projection keeps every
    identity, digest, authority, path, acceptance and schema field required to
    emit a valid workbench_model_response, plus complete, explicitly
    truncation-marked allowed-path contents.
    """
    allowed_contents, allowed_projection = _native_allowed_contents(root, pack)
    # Only advertise the offloaded pack when the provider may actually read it.
    reachable = provider in NATIVE_READ_TOOL_PROVIDERS and pack_path is not None
    projection = {
        "schema_version": pack["schema_version"],
        "record_type": pack["record_type"],
        "pack_id": pack["pack_id"],
        "pack_digest": pack["pack_digest"],
        "mission_id": pack["mission_id"],
        "provider_id": pack["provider_id"],
        "model_id": pack["model_id"],
        "assigned_role": pack["assigned_role"],
        "goal": pack["goal"],
        "milestone": pack["milestone"],
        "portable_metadata": pack["portable_metadata"],
        "acceptance_contract": pack["acceptance_contract"],
        "authority_envelope": pack["authority_envelope"],
        "allowed_paths": pack["allowed_paths"],
        "forbidden_actions": pack["forbidden_actions"],
        "canonical_digests": pack["canonical_digests"],
        "grounded_handoff": pack["grounded_handoff"],
        "existing_builder_schema": pack["existing_builder_schema"],
        "response_schema": pack["response_schema"],
        "output_instructions": pack["output_instructions"],
        "full_pack_path": str(pack_path.name) if reachable else None,
        "allowed_path_contents": allowed_contents,
        "allowed_path_projection": allowed_projection,
        "truncated_sources": _context_truncated_sources(pack),
    }
    body = json.dumps(projection, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False)
    gap_note = (
        "Any allowed-path body that ends with a [WORKBENCH-TRUNCATED ...] marker is "
        "incomplete; read-only tools may be used to read exactly that file. "
        if reachable
        else "Every allowed-path body below is complete unless it ends with an explicit "
        "[WORKBENCH-TRUNCATED ...] marker; if a marker appears, report it as a blocker "
        "instead of guessing the omitted content. "
    )
    return (
        model_instructions(
            provider,
            readiness=(
                pack["portable_metadata"]["provider_readiness"]
                if provider == "gemini"
                else None
            ),
        )
        + f"\n\n## Native {NATIVE_PROVIDER_LABELS.get(provider, provider)} delivery note\n\n"
        + "The complete Model Session Pack is persisted on disk under the mission "
        + "directory and summarized below with every field required for a valid "
        + "response. Allowed file contents are inlined from the repository working "
        + "tree. " + gap_note
        + "Do not narrate or plan. Reply with exactly one raw "
        + "workbench_model_response JSON object. result_digest may be 64 lowercase "
        + "hex zeros.\n\n"
        + "## Model Session Pack (native projection)\n\n```json\n"
        + body
        + "\n```"
    )


def _load_latest_pack(root: Path, mission: dict[str, Any]) -> dict[str, Any]:
    if not mission["handoff_references"]:
        raise MissionError("No Model Session Pack exists for this mission.")
    reference = mission["handoff_references"][-1]
    pack = _read_json(_mission_dir(root, mission["mission_id"]) / reference["path"], "Model Session Pack")
    if pack.get("record_type") != PACK_TYPE or pack.get("pack_digest") != _digest(pack, "pack_digest"):
        raise MissionError("Model Session Pack is corrupt.")
    if pack["pack_digest"] != reference["digest"]:
        raise MissionError("Model Session Pack reference mismatch.")
    return pack


def _load_input(source: str) -> dict[str, Any]:
    try:
        text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
        value = json.loads(text, object_pairs_hook=_unique_pairs)
    except MissionError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise MissionError("Unable to load model response.") from exc
    if not isinstance(value, dict):
        raise MissionError("Model response must be one JSON object, not prose.")
    return value


def validate_model_response(value: Any, mission: dict[str, Any], pack: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]] | None]:
    response = _exact(value, RESPONSE_FIELDS, "Model response")
    if response["schema_version"] != SCHEMA_VERSION or response["record_type"] != RESPONSE_TYPE:
        raise MissionError("Unsupported model response contract.")
    if response["mission_id"] != mission["mission_id"]:
        raise MissionError("Model response mission ID mismatch.")
    if response["provider_id"] != pack["provider_id"]:
        raise MissionError("Model response provider/model identity mismatch.")
    if pack["model_id"] is None:
        reported_model = response["model_id"]
        if reported_model is not None and (
            not isinstance(reported_model, str) or not reported_model.strip() or len(reported_model) > 200
        ):
            raise MissionError("Model response provider/model identity mismatch.")
    elif response["model_id"] != pack["model_id"]:
        raise MissionError("Model response provider/model identity mismatch.")
    if response["role"] != pack["assigned_role"] or response["role"] not in ROLES:
        raise MissionError("Model response role mismatch.")
    if response["status"] not in RESPONSE_STATUSES:
        raise MissionError("Unsupported model response status.")
    if response["repository_head"] != mission["current_git_head"]:
        raise MissionError("Model response repository HEAD mismatch.")
    if response["context_digest"] != pack["canonical_digests"]["context_digest"]:
        raise MissionError("Model response context digest mismatch.")
    if response["handoff_digest"] != pack["canonical_digests"]["handoff_digest"]:
        raise MissionError("Model response handoff digest mismatch.")
    for field in ("mutation_authorized", "execution_authorized", "commit_authorized", "push_authorized", "merge_authorized"):
        if response[field] is not False:
            raise MissionError(f"Model response attempts authority expansion: {field}.")
    if response["result_digest"] != _digest(response, "result_digest") or HEX_DIGEST.fullmatch(response["result_digest"]) is None:
        raise MissionError("Model response digest is missing or invalid.")
    affected = response["affected_paths"]
    if not isinstance(affected, list) or affected != sorted(set(affected)) or any(not isinstance(item, str) for item in affected):
        raise MissionError("affected_paths must be a sorted unique string list.")
    if not set(affected).issubset(set(pack["allowed_paths"])):
        raise MissionError("Model response declares an undeclared path.")
    if not isinstance(response["assumptions"], list) or any(not isinstance(item, str) for item in response["assumptions"]):
        raise MissionError("assumptions must be a string list.")
    if response["uncertainty"] is not None and not isinstance(response["uncertainty"], str):
        raise MissionError("uncertainty must be a string or null.")
    if response["blocker"] is not None and not isinstance(response["blocker"], str):
        raise MissionError("blocker must be a string or null.")
    if response["requested_next_action"] not in {"ingest_proposal", "human_input", "policy_stop", "none"}:
        raise MissionError("Model requested an unsupported or authority-expanding next action.")
    if not isinstance(response["evidence_references"], list) or response["evidence_references"] != [item for item in response["evidence_references"] if item in mission["evidence_references"]]:
        raise MissionError("Model response invents evidence references.")
    actionable = response["status"] in {"proposal_ready", "correction_ready", "recovery_proposed"}
    if not actionable:
        if response["proposal"] is not None or affected or response["acceptance_mapping"] != {}:
            raise MissionError("Non-proposal status must not carry executable proposal data.")
        return json.loads(_canonical(response)), None
    if response["role"] not in {"builder", "recovery"}:
        raise MissionError("Only builder or recovery roles may return an executable proposal.")
    try:
        steps = _validate_proposal(response["proposal"])
    except WorkflowContractError as exc:
        raise MissionError(f"Malformed proposal: {exc}") from exc
    targets = sorted(item["target_file"] for item in steps)
    if targets != affected:
        raise MissionError("affected_paths must exactly match proposal targets.")
    mapping = response["acceptance_mapping"]
    task_ids = [item["task_id"] for item in steps]
    mapping_keys = frozenset(mapping) if isinstance(mapping, dict) else frozenset()
    if not isinstance(mapping, dict) or mapping_keys not in {frozenset(targets), frozenset(task_ids)}:
        raise MissionError("acceptance_mapping must cover every proposal step by exact path or task ID.")
    mapping_by_task = mapping_keys == frozenset(task_ids)
    allowed_commands = pack["acceptance_contract"]["commands"]
    for step in steps:
        declared = mapping[step["task_id"] if mapping_by_task else step["target_file"]]
        exact_command = step["acceptance_argv"]
        # Some structured-output clients naturally represent a path's command
        # list as a list of argv lists.  Accept the single-command spelling only;
        # canonical authority still comes exclusively from the approved pack.
        mapping_matches = declared == exact_command or declared == [exact_command]
        if exact_command not in allowed_commands or not mapping_matches:
            raise MissionError("Model response changes or invents the acceptance contract.")
    return json.loads(_canonical(response)), steps


def ingest_response(root: Path, mission_id: str, source: str) -> dict[str, Any]:
    mission = load_mission(root, mission_id)
    if mission["mission_state"] in TERMINAL_STATES:
        raise MissionPolicyStop("Terminal missions reject new model responses.")
    pack = _load_latest_pack(root, mission)
    try:
        response, steps = validate_model_response(_load_input(source), mission, pack)
    except MissionError as exc:
        message = str(exc)
        if "authority expansion" in message or "unsupported or authority-expanding" in message:
            mission["mission_state"] = "POLICY_STOP"
            mission["final_outcome"] = "MODEL_AUTHORITY_POLICY_STOP"
        elif "undeclared path" in message or "acceptance contract" in message:
            mission["mission_state"] = "APPROVAL_REQUIRED"
        mission["recovery_state"] = {
            "interrupted": False, "last_safe_state": "AWAITING_MODEL", "blocker": message,
        }
        _save_mission(root, mission)
        raise
    if mission["selected_model"] is None and response["model_id"] is not None:
        mission["selected_model"] = response["model_id"]
    response_path = _mission_dir(root, mission_id) / "model-response.json"
    _atomic_json(response_path, response)
    response_ref = {"path": response_path.name, "record_type": RESPONSE_TYPE, "digest": response["result_digest"]}
    if steps is None:
        mission["proposal_references"].append(response_ref)
        if response["status"] == "policy_stop":
            mission["mission_state"] = "POLICY_STOP"
            mission["final_outcome"] = "MODEL_POLICY_STOP"
        elif response["status"] == "blocked":
            mission["mission_state"] = "BLOCKED"
            mission["final_outcome"] = "MODEL_BLOCKED"
        else:
            mission["mission_state"] = "APPROVAL_REQUIRED"
        mission["recovery_state"]["blocker"] = response["blocker"]
        return _save_mission(root, mission)
    goal = {
        "schema_version": 1, "record_type": "bounded_workflow_goal",
        "workflow_id": "workflow-" + mission_id.split("-", 1)[1],
        "goal": mission["normalized_goal"], "repository_root": mission["repository_root"],
        "steps": steps,
    }
    try:
        workflow = build_bounded_workflow(goal, expected_status_short=mission["approval_envelope"]["starting_status_short"])
        _preflight_workflow(workflow, expected_status_short=mission["approval_envelope"]["starting_status_short"])
    except (
        WorkflowContractError, TaskSpecContractError, RepositoryBaselineError,
        PatchValidationError, TargetFilePolicyError, OSError,
    ) as exc:
        raise MissionError(f"Model proposal failed canonical preflight: {exc}") from exc
    proposal_artifact: dict[str, Any] = {
        "schema_version": 1, "record_type": PROPOSAL_TYPE, "mission_id": mission_id,
        "model_response_digest": response["result_digest"], "workflow": workflow,
        "artifact_digest": "",
    }
    proposal_artifact["artifact_digest"] = _digest(proposal_artifact, "artifact_digest")
    proposal_path = _mission_dir(root, mission_id) / "proposal.json"
    _atomic_json(proposal_path, proposal_artifact)
    mission["proposal_references"].append({
        "path": proposal_path.name, "record_type": PROPOSAL_TYPE,
        "digest": proposal_artifact["artifact_digest"],
    })
    mission["mission_state"] = "PROPOSAL_READY"
    mission["milestone_plan"][0]["state"] = "PROPOSAL_READY"
    mission["recovery_state"] = {"interrupted": False, "last_safe_state": "PROPOSAL_READY", "blocker": None}
    return _save_mission(root, mission)


def _load_proposal(root: Path, mission: dict[str, Any]) -> dict[str, Any]:
    if not mission["proposal_references"]:
        raise MissionError("Mission has no validated proposal.")
    reference = mission["proposal_references"][-1]
    artifact = _read_json(_mission_dir(root, mission["mission_id"]) / reference["path"], "mission proposal")
    _exact(artifact, {"schema_version", "record_type", "mission_id", "model_response_digest", "workflow", "artifact_digest"}, "Mission proposal")
    if artifact["record_type"] != PROPOSAL_TYPE or artifact["mission_id"] != mission["mission_id"]:
        raise MissionError("Mission proposal identity mismatch.")
    if artifact["artifact_digest"] != _digest(artifact, "artifact_digest") or artifact["artifact_digest"] != reference["digest"]:
        raise MissionError("Mission proposal digest mismatch.")
    return artifact


def pause_mission(root: Path, mission_id: str) -> dict[str, Any]:
    mission = load_mission(root, mission_id)
    if mission["mission_state"] in TERMINAL_STATES:
        raise MissionPolicyStop("Terminal missions cannot be paused.")
    if mission["mission_state"] != "PAUSED":
        mission["recovery_state"] = {"interrupted": False, "last_safe_state": mission["mission_state"], "blocker": "explicit human pause"}
        mission["mission_state"] = "PAUSED"
        mission["human_intervention_count"] += 1
    return _save_mission(root, mission)


def resume_mission(root: Path, mission_id: str) -> tuple[dict[str, Any], int]:
    mission = load_mission(root, mission_id)
    if mission["mission_state"] == "COMPLETED":
        return mission, EXIT_OK
    if mission["mission_state"] == "PAUSED":
        prior = mission["recovery_state"]["last_safe_state"]
        mission["mission_state"] = prior
        mission["recovery_state"] = {"interrupted": False, "last_safe_state": prior, "blocker": None}
        mission["continuation_counters"]["resumes"] += 1
        return _save_mission(root, mission), EXIT_OK
    if mission["mission_state"] not in EXECUTABLE_STATES:
        return mission, EXIT_POLICY if mission["mission_state"] in {"APPROVAL_REQUIRED", "POLICY_STOP"} else EXIT_ACCEPTANCE
    proposal = _load_proposal(root, mission)
    mission["mission_state"] = "EXECUTING"
    mission["milestone_plan"][0]["state"] = "EXECUTING"
    mission["recovery_state"] = {"interrupted": True, "last_safe_state": "PROPOSAL_READY", "blocker": None}
    mission["continuation_counters"]["resumes"] += 1
    mission = _save_mission(root, mission)
    expected_status = mission["approval_envelope"]["starting_status_short"]
    result, exit_code = run_workflow(proposal["workflow"], expected_status_short=expected_status)
    result["mission_id"] = mission_id
    result["result_digest"] = _digest(result)
    result_path = _mission_dir(root, mission_id) / "workflow-result.json"
    _atomic_json(result_path, result)
    acceptance_ref = {"path": result_path.name, "record_type": result["record_type"], "digest": result["result_digest"]}
    mission["acceptance_references"].append(acceptance_ref)
    evidence: list[dict[str, str]] = []
    proofs: list[dict[str, str]] = []
    for step in result.get("steps", []):
        if step.get("capsule_dir"):
            report_path = Path(step.get("report_path") or Path(step["capsule_dir"]) / "report.json")
            evidence.append({"path": step["capsule_dir"], "record_type": "task_capsule", "digest": _file_digest(report_path)})
        if step.get("proof_verification"):
            proof_path = Path(step.get("digest_path") or Path(step["capsule_dir"]) / "digest.md")
            proofs.append({"path": str(proof_path), "record_type": "task_proof", "digest": _file_digest(proof_path)})
    mission["evidence_references"] = evidence
    mission["proof_references"] = proofs
    feedback: dict[str, Any] = {
        "schema_version": 1, "record_type": FEEDBACK_TYPE, "mission_id": mission_id,
        "workflow_outcome": result["terminal_outcome"], "acceptance_passed": result["workflow_success"],
        "proof_status": result["proof_summary"]["verdict"], "blocker": None,
        "feedback_digest": "",
    }
    feedback["feedback_digest"] = _digest(feedback, "feedback_digest")
    feedback_path = _mission_dir(root, mission_id) / "feedback.json"
    _atomic_json(feedback_path, feedback)
    mission["feedback_references"].append({"path": feedback_path.name, "record_type": FEEDBACK_TYPE, "digest": feedback["feedback_digest"]})
    mission["recovery_state"] = {"interrupted": False, "last_safe_state": "EXECUTING", "blocker": None}
    if result["workflow_success"] and result["proof_summary"]["verdict"] in {"PASS", "NOT_REQUESTED"}:
        mission["mission_state"] = "COMPLETED"
        mission["milestone_plan"][0].update({"state": "COMPLETED", "accepted": True, "outcome": "DONE_SUCCESS"})
        mission["continuation_counters"]["completed_milestones"] = 1
        mission["final_outcome"] = "DONE_SUCCESS"
    elif result["terminal_outcome"] == "POLICY_STOP":
        mission["mission_state"] = "POLICY_STOP"
        mission["milestone_plan"][0]["state"] = "POLICY_STOP"
        mission["final_outcome"] = "POLICY_STOP"
    else:
        mission["mission_state"] = "ACCEPTANCE_FAILED"
        mission["milestone_plan"][0]["state"] = "ACCEPTANCE_FAILED"
        mission["final_outcome"] = "ACCEPTANCE_FAILED"
        mission["correction_counters"]["corrections"] += 1
    mission["current_git_head"] = capture_repository_baseline(root)["head"]
    return _save_mission(root, mission), exit_code


def mission_status(mission: dict[str, Any]) -> dict[str, Any]:
    blocker = mission["recovery_state"].get("blocker")
    pending = {
        "APPROVAL_REQUIRED": "human approval envelope",
        "AWAITING_MODEL": "Model Session Pack and structured model response",
        "PROPOSAL_READY": "mission resume for bounded Workbench execution",
        "PAUSED": "mission resume",
        "EXECUTING": "interruption-safe mission resume",
        "ACCEPTANCE_FAILED": "bounded correction or human input",
    }.get(mission["mission_state"], "none")
    return {
        "mission_id": mission["mission_id"], "goal": mission["original_goal"],
        "provider": mission["selected_provider"], "model": mission["selected_model"],
        "role": mission["milestone_plan"][0].get("role", "builder"), "current_milestone": mission["current_milestone"],
        "state": mission["mission_state"], "repository_head": mission["current_git_head"],
        "last_accepted_action": mission["final_outcome"] or "none", "pending_action": pending,
        "blocker": blocker, "approval_requirement": "required" if mission["mission_state"] == "APPROVAL_REQUIRED" else "none",
        "evidence_count": len(mission["evidence_references"]),
        "proof_status": "PASS" if mission["proof_references"] and mission["mission_state"] == "COMPLETED" else "unavailable",
    }


def _provider_readiness(provider: str, discovery_builder=build_discovery_report) -> dict[str, Any]:
    if provider not in PROVIDERS:
        return {
            "outcome": "MANUAL_ONLY",
            "runtime_identity": {
                "provider_id": provider, "display_name": provider,
                "runtime_kind": "manual", "runtime_version": None, "model_id": None,
            },
        }
    report = discovery_builder(Path(__file__).resolve().parent.parent, provider)
    item = report["providers"][0]
    return {"outcome": item["outcome"], "runtime_identity": item["runtime_identity"]}


def _latest_pack_path(root: Path, mission: dict[str, Any]) -> Path | None:
    if not mission["handoff_references"]:
        return None
    return (_mission_dir(root, mission["mission_id"]) / mission["handoff_references"][-1]["path"]).resolve()


def build_next_action(
    root: Path,
    mission_id: str | None = None,
    *,
    discovery_builder=build_discovery_report,
) -> dict[str, Any]:
    """Project one factual, copy/paste-ready operator action without executing it."""
    mission = load_mission(root, mission_id)
    state = mission["mission_state"]
    provider = mission["selected_provider"]
    facts = _provider_readiness(provider, discovery_builder)
    pack_path = _latest_pack_path(root, mission)
    response_path = (_mission_dir(root, mission["mission_id"]) / "provider-response.json").resolve()
    messages = {
        "APPROVAL_REQUIRED": "APPROVAL_REQUIRED: define exact allowed paths and acceptance commands.",
        "AWAITING_MODEL": "AWAITING_MODEL: create the pack and explicitly launch the selected provider or use manual mode.",
        "PROPOSAL_READY": "PROPOSAL_READY: resume to let Workbench validate, execute and prove the bounded change.",
        "PAUSED": "PAUSED: resume from the persisted factual state.",
        "EXECUTING": "EXECUTING: resume interruption-safe execution from the last safe state.",
        "ACCEPTANCE_FAILED": "ACCEPTANCE_FAILED: inspect factual feedback before one bounded correction.",
        "POLICY_STOP": "POLICY_STOP: human repair or new authority is required; no fallback is allowed.",
        "BLOCKED": "BLOCKED: factual human input is required; no fallback is allowed.",
        "COMPLETED": "DONE_SUCCESS: inspect the final factual mission report.",
    }
    awaiting_command = f"./ai mission provider-command {mission['mission_id']}"
    if (
        state == "AWAITING_MODEL"
        and provider in MANAGED_NATIVE_PROVIDERS
        and facts["outcome"] == "PASS"
    ):
        awaiting_command = f"./ai mission invoke {mission['mission_id']}"
    command = {
        "APPROVAL_REQUIRED": f"./ai mission approve {mission['mission_id']} --allow <path> --accept '<command>'",
        "AWAITING_MODEL": awaiting_command,
        "PROPOSAL_READY": f"./ai mission resume {mission['mission_id']}",
        "PAUSED": f"./ai mission resume {mission['mission_id']}",
        "EXECUTING": f"./ai mission resume {mission['mission_id']}",
        "ACCEPTANCE_FAILED": f"./ai mission model-pack {mission['mission_id']} --role recovery --format prompt",
        "COMPLETED": f"./ai mission report {mission['mission_id']}",
    }.get(state)
    value: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION, "record_type": NEXT_TYPE,
        "mission_id": mission["mission_id"], "mission_state": state,
        "selected_provider": provider, "selected_model": mission["selected_model"],
        "provider_readiness": facts["outcome"],
        "mode": "native" if provider in NATIVE_PROVIDERS and facts["outcome"] == "PASS" else "manual",
        "message": messages.get(state, f"{state}: no automatic action is defined."),
        "model_pack_path": str(pack_path) if pack_path else "unavailable",
        "expected_response_path": str(response_path), "next_command": command,
        "blocker": mission["recovery_state"].get("blocker"),
        "authority_restrictions": AUTHORITY, "automatic_fallback": False,
        "result_digest": "",
    }
    value["result_digest"] = _digest(value, "result_digest")
    return value


def build_provider_command(
    root: Path,
    mission_id: str | None = None,
    *,
    discovery_builder=build_discovery_report,
) -> dict[str, Any]:
    """Create/reuse a pack and project an explicit provider launch command."""
    mission = load_mission(root, mission_id)
    if mission["mission_state"] != "AWAITING_MODEL":
        raise MissionPolicyStop("Provider launch assistance requires AWAITING_MODEL state.")
    facts = _provider_readiness(mission["selected_provider"], discovery_builder)

    def cached_discovery(_root: Path, _provider: str) -> dict[str, Any]:
        return {"providers": [{"outcome": facts["outcome"]}]}

    pack, mission = build_model_pack(
        root, mission["mission_id"], provider=mission["selected_provider"],
        model=mission["selected_model"], role=mission["milestone_plan"][0].get("role", "builder"),
        discovery_builder=cached_discovery,
    )
    provider = mission["selected_provider"]
    pack_path = _latest_pack_path(root, mission)
    assert pack_path is not None
    response_path = (_mission_dir(root, mission["mission_id"]) / "provider-response.json").resolve()
    pack_command = (
        f"./ai mission model-pack {shlex.quote(mission['mission_id'])} "
        f"--provider {shlex.quote(provider)} --format prompt"
    )
    native = provider in NATIVE_PROVIDERS and facts["outcome"] == "PASS"
    if native and provider == "codex":
        launch_command = (
            pack_command
            + " | codex exec --ephemeral --sandbox read-only -C "
            + shlex.quote(mission["repository_root"])
            + " --output-last-message " + shlex.quote(str(response_path))
            + " -"
        )
        message = "Native Codex is ready. Run exactly this explicit read-only command; Workbench remains the only executor."
        next_command = f"./ai mission ingest {mission['mission_id']} {shlex.quote(str(response_path))}"
    elif native and provider == "claude":
        # permission-mode plan makes Claude Code apply its interactive Plan
        # Mode system prompt even under --print, so it sometimes refuses to
        # emit raw JSON and asks to call ExitPlanMode instead. The declared
        # --tools allowlist (no Bash/Edit/Write) is the actual safety
        # boundary here, so bypassPermissions is safe and avoids that ceremony.
        launch_command = (
            pack_command
            + " | claude --print --permission-mode bypassPermissions --no-session-persistence"
            + " --tools Read,Glob,Grep --strict-mcp-config | python3 -c "
            + shlex.quote(CLAUDE_DIGEST_PATCH_SCRIPT)
            + " > " + shlex.quote(str(response_path))
        )
        message = (
            "Native Claude Code is ready. Run exactly this explicit read-only command; Claude's "
            "restricted tool set never computes the result digest itself, so the local transport "
            "step recomputes it deterministically from Claude's own JSON. Workbench remains the "
            "only executor."
        )
        next_command = f"./ai mission ingest {mission['mission_id']} {shlex.quote(str(response_path))}"
    elif native and provider in MANAGED_NATIVE_PROVIDERS:
        # The outer provider JSON wraps the Workbench response in a text field;
        # extraction, digest recompute and secret-safe evidence belong to
        # Workbench invoke, which also keeps credentials out of argv.
        launch_command = f"./ai mission invoke {shlex.quote(mission['mission_id'])}"
        message = (
            f"Native {NATIVE_PROVIDER_LABELS[provider]} is ready. Run exactly this "
            "Workbench-managed headless invocation; Workbench extracts the outer JSON "
            "response text, recomputes result_digest, validates the response, and only "
            "then ingests. Manual prompt/file mode remains explicit. Workbench remains "
            "the only executor."
        )
        next_command = f"./ai mission resume {shlex.quote(mission['mission_id'])}"
    else:
        launch_command = pack_command
        message = (
            f"{facts['outcome']}: explicit manual mode for {provider}. Copy the generated prompt into the selected model, "
            f"save one JSON response at the expected path, then ingest it. No provider fallback occurred."
        )
        next_command = f"./ai mission ingest {mission['mission_id']} {shlex.quote(str(response_path))}"
    value: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION, "record_type": PROVIDER_COMMAND_TYPE,
        "mission_id": mission["mission_id"], "selected_provider": provider,
        "selected_model": mission["selected_model"], "provider_readiness": facts["outcome"],
        "runtime_identity": facts["runtime_identity"], "mode": "native" if native else "manual",
        "message": message, "model_pack_path": str(pack_path), "pack_digest": pack["pack_digest"],
        "expected_response_path": str(response_path), "provider_command": launch_command,
        "next_workbench_command": next_command,
        "authority_restrictions": AUTHORITY, "automatic_fallback": False,
        "result_digest": "",
    }
    value["result_digest"] = _digest(value, "result_digest")
    return value


def _recompute_result_digest(response: dict[str, Any]) -> dict[str, Any]:
    """Overwrite result_digest with the canonical SHA-256 of the response body."""
    body = dict(response)
    body.pop("result_digest", None)
    recomputed = dict(body)
    recomputed["result_digest"] = _digest(body)
    return recomputed


def _load_provider_invocation(root: Path, mission_id: str) -> dict[str, Any] | None:
    path = _mission_dir(root, mission_id) / "provider-invocation.json"
    if not path.is_file():
        return None
    try:
        value = _read_json(path, "provider invocation")
    except MissionError:
        return None
    if not isinstance(value, dict) or value.get("record_type") != INVOKE_TYPE:
        return None
    return value


def _write_provider_evidence(path: Path, stdout: bytes) -> None:
    """Persist redacted raw provider stdout as local-only failure evidence."""
    try:
        path.write_text(
            _secret_safe_text(stdout.decode("utf-8", errors="replace")), encoding="utf-8"
        )
        _restrict(path)
    except OSError:
        pass


def _provider_failure_details(
    outer: dict[str, Any] | None, *, exit_code: int, text_field: str
) -> dict[str, Any]:
    """Project the factual, thought-free failure evidence from an envelope."""
    details: dict[str, Any] = {"exit_code": exit_code}
    if not isinstance(outer, dict):
        return details
    for key, field in (("stop_reason", "stopReason"), ("turns", "num_turns"),
                       ("total_cost_usd", "total_cost_usd")):
        value = outer.get(field)
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            details[key] = value
    text = outer.get(text_field)
    if isinstance(text, str) and text.strip():
        details["provider_text_excerpt"] = _secret_safe_text(
            text, limit=MAX_PROVIDER_TEXT_EXCERPT_CHARS
        )
    return details


def _provider_failure_summary(details: dict[str, Any]) -> str:
    """Bounded operator-facing summary; provider thought is never included."""
    parts = [
        f"{key}={details[key]}"
        for key in ("stop_reason", "turns", "total_cost_usd")
        if key in details
    ]
    excerpt = details.get("provider_text_excerpt")
    if isinstance(excerpt, str) and excerpt:
        parts.append("provider_text=" + excerpt[:MAX_BLOCKER_EXCERPT_CHARS])
    return "" if not parts else " [" + "; ".join(parts) + "]"


def _missing_allowed_paths(root: Path, allowed: Any) -> list[str]:
    """Return declared allowed paths that are absent or unsafe on disk."""
    missing: list[str] = []
    for path in sorted(set(allowed if isinstance(allowed, list) else [])):
        candidate = root / path
        if candidate.is_symlink() or not candidate.is_file():
            missing.append(path)
    return missing


def _record_provider_failure(
    root: Path,
    mission: dict[str, Any],
    *,
    outcome: str,
    blocker: str,
    details: dict[str, Any] | None = None,
    argv: list[str] | None = None,
    stderr: bytes | None = None,
    metrics: dict[str, Any] | None = None,
) -> dict[str, Any]:
    mission_id = mission["mission_id"]
    mission_dir = _mission_dir(root, mission_id)
    blocker = _secret_safe_text(blocker, limit=MAX_PROVIDER_TEXT_EXCERPT_CHARS)
    # A failed invocation must stay reproducible and factual: keep the exact
    # argv, bounded redacted stderr and any real usage the provider reported,
    # instead of discarding them behind an empty metrics projection.
    artifact: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_type": INVOKE_TYPE,
        "mission_id": mission_id,
        "selected_provider": mission["selected_provider"],
        "selected_model": mission["selected_model"],
        "outcome": outcome,
        "blocker": blocker,
        "automatic_fallback": False,
        "authority_restrictions": AUTHORITY,
        "metrics": human_report_metrics(metrics or {}),
        "details": _secret_safe_value(details or {}),
        "result_digest": "",
    }
    if argv is not None:
        artifact["argv"] = _secret_safe_argv(argv)
    if stderr is not None:
        artifact["stderr_excerpt"] = _secret_safe_text(
            stderr.decode("utf-8", errors="replace"), limit=MAX_PROVIDER_STDERR_EXCERPT_CHARS
        )
    artifact["result_digest"] = _digest(artifact, "result_digest")
    _atomic_json(mission_dir / "provider-invocation.json", artifact)
    _restrict(mission_dir / "provider-invocation.json")
    if outcome == "NOT_READY":
        # Stay on selected provider; manual mode remains explicit.
        mission["recovery_state"] = {
            "interrupted": False,
            "last_safe_state": "AWAITING_MODEL",
            "blocker": blocker,
        }
    elif outcome in {"PROVIDER_FAILED", "RESPONSE_REJECTED", "INTERRUPTED"}:
        mission["mission_state"] = "AWAITING_MODEL" if outcome != "RESPONSE_REJECTED" else mission["mission_state"]
        if outcome == "RESPONSE_REJECTED" and (
            "authority expansion" in blocker or "unsupported or authority-expanding" in blocker
        ):
            mission["mission_state"] = "POLICY_STOP"
            mission["final_outcome"] = "MODEL_AUTHORITY_POLICY_STOP"
        elif outcome == "RESPONSE_REJECTED" and (
            "undeclared path" in blocker or "acceptance contract" in blocker
        ):
            mission["mission_state"] = "APPROVAL_REQUIRED"
        mission["recovery_state"] = {
            "interrupted": outcome == "INTERRUPTED",
            "last_safe_state": "AWAITING_MODEL",
            "blocker": blocker,
        }
    return _save_mission(root, mission), artifact


@contextmanager
def _native_provider_launch(
    provider: str,
    executable: str,
    *,
    prompt_path: Path,
    prompt_text: str,
    repository_root: str,
) -> Iterator[dict[str, Any]]:
    """Yield the exact provider-specific launch plan for one native turn.

    Grok Build reads the prompt from a file argument. Gemini CLI receives it on
    stdin inside an adapter-owned proposal-only policy runtime, because
    ``--prompt`` would place the whole pack projection in argv; its credential
    stays in the child environment and only the variable name is reported.
    """
    if provider == "grok":
        yield {
            "argv": grok_native_mission_argv(
                executable, prompt_file=prompt_path, repository_root=repository_root
            ),
            "input_text": None,
            "environment": None,
            "credential_env_var": None,
        }
        return
    with gemini_mission_runtime() as (policy_path, environment, credential_env_var):
        yield {
            "argv": gemini_native_mission_argv(executable, policy_path=policy_path),
            "input_text": prompt_text,
            "environment": environment,
            "credential_env_var": credential_env_var,
        }


def _parse_native_outer(provider: str, stdout: bytes) -> dict[str, Any]:
    if provider == "grok":
        return parse_grok_outer_response(stdout)
    return parse_gemini_outer_response(stdout)


def _extract_grok_inner_response(
    outer: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, str]]:
    """Extract one complete JSON object from Grok text, discarding prose.

    Grok occasionally prefixes or suffixes its otherwise valid Workbench JSON
    with narration.  That narration is never passed to validation or ingest.
    The scanner tracks JSON string and escape state so braces inside string
    values cannot terminate an object early.  Any second object, incomplete
    object, or complete-but-malformed candidate fails closed.
    """
    text = outer.get("text")
    if outer.get("stopReason") == "Cancelled" or not isinstance(text, str) or not text.strip():
        # Preserve the adapter's established cancellation/type/empty diagnostics.
        return parse_grok_inner_response(outer), {}

    candidates: list[tuple[int, int]] = []
    start: int | None = None
    depth = 0
    in_string = False
    escaped = False
    for index, character in enumerate(text):
        if start is None:
            if character == "{":
                start = index
                depth = 1
                in_string = False
                escaped = False
            continue
        if in_string:
            if escaped:
                escaped = False
            elif character == "\\":
                escaped = True
            elif character == '"':
                in_string = False
            continue
        if character == '"':
            in_string = True
        elif character == "{":
            depth += 1
        elif character == "}":
            depth -= 1
            if depth == 0:
                candidates.append((start, index + 1))
                start = None

    if start is not None:
        raise ProviderOutputError("Grok outer response text contains truncated JSON.")
    if not candidates:
        raise ProviderOutputError(
            "Grok outer response text is prose or contains no JSON object."
        )
    if len(candidates) != 1:
        raise ProviderOutputError(
            "Grok outer response text contains multiple top-level JSON objects."
        )

    object_start, object_end = candidates[0]
    candidate = text[object_start:object_end]
    sanitized_outer = dict(outer)
    sanitized_outer["text"] = candidate
    response = parse_grok_inner_response(sanitized_outer)

    diagnostics: dict[str, str] = {}
    prefix = text[:object_start].strip()
    suffix = text[object_end:].strip()
    if prefix:
        diagnostics["discarded_prefix_excerpt"] = _secret_safe_text(
            prefix, limit=MAX_DISCARDED_TEXT_EXCERPT_CHARS
        )
    if suffix:
        diagnostics["discarded_suffix_excerpt"] = _secret_safe_text(
            suffix, limit=MAX_DISCARDED_TEXT_EXCERPT_CHARS
        )
    # Keep only trusted JSON in the success evidence envelope.  Discarded text
    # survives solely as the bounded, redacted excerpts above.
    outer["text"] = candidate
    return response, diagnostics


def _parse_native_inner(
    provider: str, outer: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, str]]:
    if provider == "grok":
        return _extract_grok_inner_response(outer)
    return parse_gemini_inner_response(outer), {}


def _native_metrics(
    provider: str, outer: dict[str, Any], *, runtime_version: str | None
) -> dict[str, Any]:
    extract = extract_grok_metrics if provider == "grok" else extract_gemini_metrics
    return extract(outer, runtime_version=runtime_version, provider_invocation_count=1)


def invoke_native_provider(
    root: Path,
    mission_id: str | None = None,
    *,
    discovery_builder=build_discovery_report,
    process_runner=run_bounded_process,
    executable_resolver=None,
) -> dict[str, Any]:
    """Run exactly one native provider invocation for a ready mission provider.

    Implemented for the Workbench-managed native providers (Grok Build and
    Gemini CLI). Manual mode is never used as a silent fallback. Validation
    always precedes ingest. No commit/merge/push.
    """
    mission = load_mission(root, mission_id)
    if mission["mission_state"] != "AWAITING_MODEL":
        raise MissionPolicyStop("Native provider invoke requires AWAITING_MODEL state.")
    provider = mission["selected_provider"]
    if provider not in MANAGED_NATIVE_PROVIDERS:
        raise MissionPolicyStop(
            "Native mission invoke is implemented for grok and gemini only; "
            f"selected provider is {provider}. Use provider-command and explicit "
            "manual/native shell launch for other providers. No silent fallback occurred."
        )
    label = NATIVE_PROVIDER_LABELS[provider]
    health_store = default_provider_health_store(root)
    timeout_seconds = (
        MISSION_INVOCATION_TIMEOUT_SECONDS if provider == "grok" else GEMINI_MISSION_TIMEOUT_SECONDS
    )
    executable_source = GROK_EXECUTABLE_ENV if provider == "grok" else "PATH"
    facts = _provider_readiness(provider, discovery_builder)
    if facts["outcome"] != "PASS":
        _, artifact = _record_provider_failure(
            root, mission, outcome="NOT_READY",
            blocker=f"{label} runtime readiness is {facts['outcome']}; native invoke refused.",
            details={"provider_readiness": facts["outcome"]},
        )
        raise MissionPolicyStop(artifact["blocker"])

    resolver = executable_resolver or (
        resolve_grok_executable if provider == "grok" else resolve_gemini_executable
    )
    executable = resolver()
    if executable is None:
        _, artifact = _record_provider_failure(
            root, mission, outcome="NOT_READY",
            blocker=(
                f"{label} executable missing or unresolvable via {executable_source}; "
                "native invoke refused. No silent fallback occurred."
            ),
        )
        raise MissionPolicyStop(artifact["blocker"])

    # Both conditions that made the last live mission impossible are knowable
    # before any provider spend: refuse rather than pay for a doomed turn.
    missing = _missing_allowed_paths(root, mission["approval_envelope"]["allowed_paths"])
    if missing:
        _, artifact = _record_provider_failure(
            root, mission, outcome="NOT_READY",
            blocker=(
                "Declared allowed paths are absent or unsafe on disk: "
                + ", ".join(missing)
                + ". Native invoke refused before any provider invocation. "
                "No silent fallback occurred."
            ),
            details={"missing_allowed_paths": missing},
        )
        raise MissionPolicyStop(artifact["blocker"])

    def cached_discovery(_root: Path, _provider: str) -> dict[str, Any]:
        return {"providers": [{"outcome": facts["outcome"]}]}

    pack, mission = build_model_pack(
        root, mission["mission_id"], provider=mission["selected_provider"],
        model=mission["selected_model"], role=mission["milestone_plan"][0].get("role", "builder"),
        discovery_builder=cached_discovery,
    )
    mission_dir = _mission_dir(root, mission["mission_id"])
    prompt_path = mission_dir / "provider-prompt.txt"
    outer_path = mission_dir / "provider-outer-response.json"
    inner_path = mission_dir / "provider-response.json"
    invocation_path = mission_dir / "provider-invocation.json"
    pack_path = _latest_pack_path(root, mission)
    # Full pack remains on disk as the audit authority; the provider receives a
    # native projection that keeps every digest/identity field and inlines
    # complete allowed-file contents, with any residual truncation marked
    # inline. Compact providers get those contents exactly once as raw text.
    prompt_text = render_native_prompt(
        pack, provider=provider, root=root, pack_path=pack_path
    ) + "\n"
    prompt_path.write_text(prompt_text, encoding="utf-8")
    _restrict(prompt_path)
    runtime_version = None
    runtime_identity = facts.get("runtime_identity") or {}
    if isinstance(runtime_identity, dict):
        runtime_version = runtime_identity.get("runtime_version")
    # Prefer a fresh version line when the live executable can provide one.
    try:
        version_result = process_runner(
            [executable, "--version"],
            cwd=None,
            input_text=None,
            timeout_seconds=10,
            max_stdout_bytes=4096,
            max_stderr_bytes=4096,
        )
        if version_result.returncode == 0 and not version_result.stdout_truncated:
            try:
                runtime_version = version_result.stdout.decode("utf-8").strip().splitlines()[0][:256]
            except (UnicodeError, IndexError):
                pass
    except (OSError, subprocess.TimeoutExpired, ProviderProcessTimeoutError):
        pass

    argv: list[str] = []
    credential_env_var: str | None = None
    try:
        with _native_provider_launch(
            provider, executable,
            prompt_path=prompt_path, prompt_text=prompt_text,
            repository_root=mission["repository_root"],
        ) as launch:
            argv = launch["argv"]
            credential_env_var = launch["credential_env_var"]
            completed = process_runner(
                argv,
                cwd=Path(mission["repository_root"]),
                input_text=launch["input_text"],
                timeout_seconds=timeout_seconds,
                max_stdout_bytes=MAX_PROVIDER_STDOUT_BYTES,
                max_stderr_bytes=MAX_PROVIDER_STDERR_BYTES,
                env=launch["environment"],
            )
    except GeminiProposalPolicyError as exc:
        _, artifact = _record_provider_failure(
            root, mission, outcome="NOT_READY",
            blocker=(
                f"{label} proposal-only policy is not authoritative; native invoke "
                "refused. No silent fallback occurred."
            ),
        )
        raise MissionPolicyStop(artifact["blocker"]) from exc
    except subprocess.TimeoutExpired as exc:
        health_store.record(provider, "DEGRADED", ["provider_invocation_timeout"])
        _, artifact = _record_provider_failure(
            root, mission, outcome="PROVIDER_FAILED",
            blocker=f"{label} provider invocation timed out.",
            details={"timeout_seconds": timeout_seconds},
            argv=argv,
        )
        raise MissionError(artifact["blocker"]) from exc
    except ProviderProcessTimeoutError as exc:
        health_store.record(provider, "DEGRADED", ["provider_invocation_timeout"])
        _, artifact = _record_provider_failure(
            root, mission, outcome="PROVIDER_FAILED",
            blocker=f"{label} provider invocation timed out.",
            details={"timeout_seconds": timeout_seconds},
            argv=argv,
        )
        raise MissionError(artifact["blocker"]) from exc
    except KeyboardInterrupt as exc:
        _, artifact = _record_provider_failure(
            root, mission, outcome="INTERRUPTED",
            blocker=f"{label} provider invocation was interrupted.",
            argv=argv,
        )
        raise MissionPolicyStop(artifact["blocker"]) from exc
    except OSError as exc:
        _, artifact = _record_provider_failure(
            root, mission, outcome="PROVIDER_FAILED",
            blocker=f"Unable to invoke {label} executable.",
            argv=argv,
        )
        raise MissionError(artifact["blocker"]) from exc

    if completed.stdout_truncated:
        _, artifact = _record_provider_failure(
            root, mission, outcome="PROVIDER_FAILED",
            blocker=f"{label} provider stdout exceeded the capture limit.",
            details={"exit_code": completed.returncode},
            argv=argv, stderr=completed.stderr,
        )
        raise MissionError(artifact["blocker"])

    # A managed native runtime may return non-zero while still emitting a
    # machine-readable outer JSON envelope. Prefer parsing stdout; only treat
    # exit status as decisive when stdout is not usable outer JSON.
    text_field = "text" if provider == "grok" else "response"
    outer: dict[str, Any] | None = None
    transport_diagnostics: dict[str, str] = {}
    try:
        outer = _parse_native_outer(provider, completed.stdout)
        inner, transport_diagnostics = _parse_native_inner(provider, outer)
    except ProviderOutputError as exc:
        # The envelope usually explains the failure in the provider's own
        # words (a cancelled agent turn still bills tokens); preserve that
        # evidence, its usage and the exact argv instead of one generic string.
        _write_provider_evidence(outer_path, completed.stdout)
        failure_metrics = (
            {} if outer is None
            else _native_metrics(provider, outer, runtime_version=runtime_version)
        )
        details = _provider_failure_details(
            outer, exit_code=completed.returncode, text_field=text_field
        )
        summary = _provider_failure_summary(details)
        if completed.returncode != 0:
            _, artifact = _record_provider_failure(
                root, mission, outcome="PROVIDER_FAILED",
                blocker=(
                    f"{label} provider exited with code {completed.returncode} "
                    f"and produced no usable Workbench response ({exc}).{summary}"
                ),
                details=details, argv=argv, stderr=completed.stderr, metrics=failure_metrics,
            )
            raise MissionError(artifact["blocker"]) from exc
        _, artifact = _record_provider_failure(
            root, mission, outcome="RESPONSE_REJECTED",
            blocker=str(exc) + summary,
            details=details, argv=argv, stderr=completed.stderr, metrics=failure_metrics,
        )
        raise MissionError(artifact["blocker"]) from exc
    if completed.returncode != 0:
        # Usable JSON was produced despite non-zero exit; record exit code only.
        pass

    # Secret-safe local evidence: keep outer envelope including thought only
    # inside the mission evidence directory; never project thought into report.
    _atomic_json(outer_path, _secret_safe_value(outer))
    _restrict(outer_path)
    metrics = _native_metrics(provider, outer, runtime_version=runtime_version)
    # If the model self-reports identity in the response, prefer that factual value.
    patched = _recompute_result_digest(inner)
    _atomic_json(inner_path, patched)
    _restrict(inner_path)

    invocation: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_type": INVOKE_TYPE,
        "mission_id": mission["mission_id"],
        "selected_provider": provider,
        "selected_model": mission["selected_model"],
        "provider_readiness": facts["outcome"],
        "mode": "native",
        "outcome": "PASS",
        "argv": _secret_safe_argv(argv),
        "executable_configured_via": executable_source,
        # Variable name only: the credential value never enters any artifact.
        "credential_env_var": credential_env_var or "unavailable",
        "credential_source": "environment",
        "prompt_path": prompt_path.name,
        "outer_response_path": outer_path.name,
        "inner_response_path": inner_path.name,
        "pack_digest": pack["pack_digest"],
        "metrics": human_report_metrics(metrics),
        "automatic_fallback": False,
        "authority_restrictions": AUTHORITY,
        "result_digest": "",
    }
    if transport_diagnostics:
        invocation["diagnostics"] = transport_diagnostics
    invocation["result_digest"] = _digest(invocation, "result_digest")
    _atomic_json(invocation_path, invocation)
    _restrict(invocation_path)

    try:
        ingested = ingest_response(root, mission["mission_id"], str(inner_path))
    except MissionError as exc:
        mission_after = load_mission(root, mission["mission_id"], verify_live=False)
        invocation["outcome"] = "RESPONSE_REJECTED"
        invocation["blocker"] = _secret_safe_text(str(exc), limit=MAX_PROVIDER_TEXT_EXCERPT_CHARS)
        invocation["result_digest"] = ""
        invocation["result_digest"] = _digest(invocation, "result_digest")
        _atomic_json(invocation_path, invocation)
        _restrict(invocation_path)
        raise
    except MissionPolicyStop:
        raise

    health_store.record(provider, "READY", ["provider_invocation_succeeded"])

    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_type": INVOKE_TYPE,
        "mission_id": ingested["mission_id"],
        "selected_provider": ingested["selected_provider"],
        "selected_model": ingested["selected_model"],
        "mission_state": ingested["mission_state"],
        "mode": "native",
        "outcome": "PASS",
        "provider_readiness": facts["outcome"],
        "pack_digest": pack["pack_digest"],
        "response_digest": patched.get("result_digest"),
        "model_pack_path": str((_latest_pack_path(root, ingested) or Path()).resolve()) if _latest_pack_path(root, ingested) else "unavailable",
        "outer_response_path": str(outer_path.resolve()),
        "inner_response_path": str(inner_path.resolve()),
        "invocation_path": str(invocation_path.resolve()),
        "metrics": human_report_metrics(metrics),
        "next_workbench_command": f"./ai mission resume {ingested['mission_id']}",
        "authority_restrictions": AUTHORITY,
        "automatic_fallback": False,
        "result_digest": "",
    }
    result["result_digest"] = _digest(result, "result_digest")
    return result


def build_report(root: Path, mission_id: str) -> dict[str, Any]:
    mission = load_mission(root, mission_id)
    provider_history = []
    for reference in mission["handoff_references"]:
        pack = _read_json(_mission_dir(root, mission_id) / reference["path"], "Model Session Pack")
        identity = {"provider_id": pack["provider_id"], "model_id": pack["model_id"], "role": pack["assigned_role"]}
        if identity not in provider_history:
            provider_history.append(identity)
    invocation = _load_provider_invocation(root, mission_id)
    metrics: dict[str, Any] = {
        "provider_cost": "unavailable",
        "provider_tokens": "not_measured",
        "latency": "not_measured",
    }
    if invocation is not None:
        inv_metrics = invocation.get("metrics") if isinstance(invocation.get("metrics"), dict) else {}
        # Project factual provider metrics without thought or secret paths.
        metrics = {
            "provider_cost": inv_metrics.get("total_cost_usd", "unavailable"),
            "provider_tokens": {
                "input_tokens": inv_metrics.get("input_tokens", "not_measured"),
                "cache_read_input_tokens": inv_metrics.get("cache_read_input_tokens", "not_measured"),
                "output_tokens": inv_metrics.get("output_tokens", "not_measured"),
                "reasoning_tokens": inv_metrics.get("reasoning_tokens", "not_measured"),
                "total_tokens": inv_metrics.get("total_tokens", "not_measured"),
            },
            "latency": "not_measured",
            "provider_invocation": human_report_metrics(inv_metrics),
        }
        if "thought" in metrics:
            del metrics["thought"]
        if isinstance(metrics.get("provider_invocation"), dict):
            metrics["provider_invocation"].pop("thought", None)
    report: dict[str, Any] = {
        "schema_version": 1, "record_type": REPORT_TYPE, "mission_id": mission_id,
        "original_goal": mission["original_goal"], "provider_model_history": provider_history,
        "milestone_outcomes": mission["milestone_plan"],
        "accepted_changes": mission["approval_envelope"]["allowed_paths"] if mission["mission_state"] == "COMPLETED" else [],
        "acceptance_results": mission["acceptance_references"],
        "feedback_correction_outcomes": mission["feedback_references"],
        "recovery_outcomes": mission["recovery_state"],
        "human_interventions": mission["human_intervention_count"],
        "evidence": mission["evidence_references"], "proof": mission["proof_references"],
        "terminal_outcome": mission["final_outcome"] or "unavailable",
        "repository_start_head": mission["starting_git_head"], "repository_end_head": mission["current_git_head"],
        "metrics": metrics,
        "report_digest": "",
    }
    # Hard guarantee: never leak thought into portable/human report.
    serialized = _canonical(report)
    if '"thought"' in serialized:
        report = json.loads(serialized)
        def _strip_thought(value: Any) -> Any:
            if isinstance(value, dict):
                return {k: _strip_thought(v) for k, v in value.items() if k != "thought"}
            if isinstance(value, list):
                return [_strip_thought(item) for item in value]
            return value
        report = _strip_thought(report)
        assert isinstance(report, dict)
        report["report_digest"] = ""
    report["report_digest"] = _digest(report, "report_digest")
    _atomic_json(_mission_dir(root, mission_id) / "report.json", report)
    return report


def _print_status(status: dict[str, Any]) -> None:
    for key in (
        "mission_id", "goal", "provider", "model", "role", "current_milestone", "state",
        "repository_head", "last_accepted_action", "pending_action", "blocker",
        "approval_requirement", "evidence_count", "proof_status",
    ):
        print(f"{key}: {status[key]}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run provider-neutral Workbench missions.")
    sub = parser.add_subparsers(dest="command", required=True)
    start = sub.add_parser("start")
    start.add_argument("goal")
    start.add_argument("--provider", default="generic")
    start.add_argument("--model")
    start.add_argument("--role", choices=ROLES, default="builder")
    start.add_argument("--allow", action="append", default=[])
    start.add_argument("--accept", action="append", default=[])
    approve = sub.add_parser("approve")
    approve.add_argument("mission_id")
    approve.add_argument("--allow", action="append", required=True)
    approve.add_argument("--accept", action="append", required=True)
    status = sub.add_parser("status")
    status.add_argument("mission_id", nargs="?")
    status.add_argument("--json", action="store_true")
    next_action = sub.add_parser("next")
    next_action.add_argument("mission_id", nargs="?")
    next_action.add_argument("--json", action="store_true")
    provider_command = sub.add_parser("provider-command")
    provider_command.add_argument("mission_id", nargs="?")
    provider_command.add_argument("--json", action="store_true")
    invoke = sub.add_parser("invoke")
    invoke.add_argument("mission_id", nargs="?")
    invoke.add_argument("--json", action="store_true")
    resume = sub.add_parser("resume")
    resume.add_argument("mission_id")
    pause = sub.add_parser("pause")
    pause.add_argument("mission_id")
    report = sub.add_parser("report")
    report.add_argument("mission_id")
    instructions = sub.add_parser("instructions")
    instructions.add_argument("provider", nargs="?", default="generic")
    pack = sub.add_parser("model-pack")
    pack.add_argument("mission_id")
    pack.add_argument("--provider")
    pack.add_argument("--model")
    pack.add_argument("--role", choices=ROLES)
    pack.add_argument("--format", choices=FORMATS, default="json")
    ingest = sub.add_parser("ingest")
    ingest.add_argument("mission_id")
    ingest.add_argument("response")
    handoff = sub.add_parser("handoff")
    handoff.add_argument("mission_id")
    handoff.add_argument("--provider", required=True)
    handoff.add_argument("--model")
    handoff.add_argument("--format", choices=FORMATS, default="prompt")
    args = parser.parse_args(argv)
    root = Path.cwd().resolve()
    try:
        if args.command == "start":
            mission = start_mission(root, args.goal, provider=args.provider, model=args.model, role=args.role, allowed_paths=args.allow, acceptance=args.accept)
            print(_canonical(mission))
            return EXIT_OK if mission["mission_state"] != "POLICY_STOP" else EXIT_POLICY
        if args.command == "status":
            value = mission_status(load_mission(root, args.mission_id))
            print(_canonical(value) if args.json else _print_status(value) or "")
            return EXIT_OK
        if args.command == "next":
            value = build_next_action(root, args.mission_id)
            print(_canonical(value) if args.json else value["message"] + "\nnext_command: " + str(value["next_command"]))
            return EXIT_OK
        if args.command == "provider-command":
            value = build_provider_command(root, args.mission_id)
            if args.json:
                print(_canonical(value))
            else:
                for key in (
                    "selected_provider", "provider_readiness", "mode", "message",
                    "model_pack_path", "expected_response_path", "provider_command",
                    "next_workbench_command",
                ):
                    print(f"{key}: {value[key]}")
            return EXIT_OK
        if args.command == "invoke":
            value = invoke_native_provider(root, args.mission_id)
            if args.json:
                print(_canonical(value))
            else:
                for key in (
                    "selected_provider", "mode", "outcome", "mission_state",
                    "pack_digest", "response_digest", "metrics",
                    "next_workbench_command",
                ):
                    print(f"{key}: {value[key]}")
            return EXIT_OK
        if args.command == "approve":
            print(_canonical(approve_mission(root, args.mission_id, allowed_paths=args.allow, acceptance=args.accept)))
            return EXIT_OK
        if args.command == "resume":
            mission, code = resume_mission(root, args.mission_id)
            print(_canonical(mission))
            return code
        if args.command == "pause":
            print(_canonical(pause_mission(root, args.mission_id)))
            return EXIT_OK
        if args.command == "report":
            print(_canonical(build_report(root, args.mission_id)))
            return EXIT_OK
        if args.command == "instructions":
            print(model_instructions(args.provider))
            return EXIT_OK
        if args.command == "model-pack":
            value, _ = build_model_pack(root, args.mission_id, provider=args.provider, model=args.model, role=args.role)
            print(render_pack_prompt(value) if args.format == "prompt" else _canonical(value))
            return EXIT_OK
        if args.command == "ingest":
            print(_canonical(ingest_response(root, args.mission_id, args.response)))
            return EXIT_OK
        value, _ = build_model_pack(root, args.mission_id, provider=args.provider, model=args.model, role="handoff")
        print(render_pack_prompt(value) if args.format == "prompt" else _canonical(value))
        return EXIT_OK
    except MissionRepositoryDrift as exc:
        mission_id = getattr(args, "mission_id", None)
        if mission_id is None:
            try:
                mission_id = _resolve_id(root, None)
            except MissionError:
                mission_id = None
        if isinstance(mission_id, str):
            try:
                drifted = load_mission(root, mission_id, verify_live=False)
                if drifted["mission_state"] not in TERMINAL_STATES:
                    drifted["mission_state"] = "POLICY_STOP"
                    drifted["final_outcome"] = "REPOSITORY_DRIFT_POLICY_STOP"
                    drifted["recovery_state"] = {
                        "interrupted": False, "last_safe_state": drifted["recovery_state"].get("last_safe_state"),
                        "blocker": str(exc),
                    }
                    _save_mission(root, drifted)
            except (MissionError, OSError):
                pass
        print(f"POLICY_STOP: {exc}", file=sys.stderr)
        return EXIT_POLICY
    except MissionPolicyStop as exc:
        print(f"POLICY_STOP: {exc}", file=sys.stderr)
        return EXIT_POLICY
    except (MissionError, FusionContextError, WorkflowContractError, TaskSpecContractError, RepositoryBaselineError, OSError, UnicodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_INVALID
    except Exception as exc:
        print(f"INFRA_ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return EXIT_INFRA


if __name__ == "__main__":
    raise SystemExit(main())
