#!/usr/bin/env python3
"""Bounded three-role delivery workflows with grounded handoffs.

Fixed roles (order is mandatory):
  architect → builder → reviewer

Flow:
  grounded repository goal
  → architect (read-only structured plan)
  → digest-linked architect handoff
  → builder (canonical bounded workflow proposal)
  → existing proposal preview (no mutation)
  → human digest-bound approval (existing contract)
  → existing workflow runner
  → acceptance/proof per task
  → reviewer (proof-based verdict)
  → factual role-workflow evidence

This module coordinates. It does not add a second provider gateway,
workflow executor, approval system, TaskSpec runner, or proof verifier.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Mapping

from ai_agent_runner import _provider_edit_schema, _validate_proposal
from ai_proposal_approval import (
    APPROVAL_POLICY,
    APPROVAL_RECORD_TYPE,
    ProposalApprovalError,
    build_approval,
    build_preview,
    validate_preview,
)
from ai_provider_gateway import (
    CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
    CAPABILITY_REPOSITORY_ANSWER,
    CAPABILITY_REPOSITORY_PLAN,
    DEFAULT_PROVIDER_ID,
    ProviderContractError,
    ProviderGateway,
    ProviderGatewayError,
    default_provider_gateway,
    make_provider_invocation,
)
from ai_provider_routing import (
    AUTO_PROVIDER_ID,
    ProviderRoutingError,
    validate_routing_policy,
)
from ai_relevant_context import (
    ContextInputError,
    ContextPolicyStop,
    build_package,
    serialize_package,
)
from ai_task_runner import (
    RepositoryBaselineError,
    RepositoryIdentityError,
    capture_repository_baseline,
)
from ai_workflow_runner import (
    EXIT_EXECUTION_ERROR,
    EXIT_INVALID_INPUT,
    EXIT_POLICY_STOP,
    EXIT_STEP_FAILED,
    EXIT_SUCCESS,
    WorkflowContractError,
    build_bounded_workflow,
    run_workflow,
    validate_workflow,
)


SCHEMA_VERSION = 1
REQUEST_RECORD_TYPE = "workbench_role_workflow_request"
PREVIEW_RECORD_TYPE = "workbench_role_workflow_preview"
RESULT_RECORD_TYPE = "workbench_role_workflow_result"
ERROR_RECORD_TYPE = "workbench_role_workflow_error"
ARCHITECT_HANDOFF_TYPE = "workbench_architect_handoff"
BUILDER_HANDOFF_TYPE = "workbench_builder_handoff"
REVIEWER_HANDOFF_TYPE = "workbench_reviewer_handoff"

FIXED_ROLES = ("architect", "builder", "reviewer")
ROLE_ORDER = list(FIXED_ROLES)

MAX_RUN_ID_CHARS = 64
SAFE_RUN_ID = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
MAX_GOAL_CHARS = 4000
MAX_SUMMARY_CHARS = 4000
MAX_FINDING_CHARS = 2000
MAX_WORK_ITEMS = 3
MAX_ARTIFACT_BYTES = 512 * 1024
HEX_DIGEST_LENGTH = 64
EVIDENCE_RELATIVE_ROOT = Path(".workbench") / "role-workflows"

VERDICT_ACCEPTED = "accepted"
VERDICT_REJECTED = "rejected"
VERDICT_INCONCLUSIVE = "inconclusive"
ALLOWED_VERDICTS = frozenset(
    {VERDICT_ACCEPTED, VERDICT_REJECTED, VERDICT_INCONCLUSIVE}
)

# Preview-path states
STATE_RECEIVED = "RECEIVED"
STATE_VALIDATING = "VALIDATING"
STATE_GROUNDING = "GROUNDING"
STATE_ARCHITECTING = "ARCHITECTING"
STATE_BUILDING_PROPOSAL = "BUILDING_PROPOSAL"
STATE_PREVIEW_READY = "PREVIEW_READY"

# Run-path states
STATE_PREVIEW_VALIDATING = "PREVIEW_VALIDATING"
STATE_APPROVAL_VALIDATING = "APPROVAL_VALIDATING"
STATE_EXECUTING = "EXECUTING"
STATE_REVIEWING = "REVIEWING"
STATE_FINALIZING = "FINALIZING"
STATE_DONE_SUCCESS = "DONE_SUCCESS"
STATE_ACCEPTANCE_FAILED = "ACCEPTANCE_FAILED"
STATE_POLICY_STOP = "POLICY_STOP"
STATE_ABORTED = "ABORTED"
STATE_REVIEW_INCOMPLETE = "REVIEW_INCOMPLETE"

REVIEWER_STATUS_COMPLETE = "complete"
REVIEWER_STATUS_INCOMPLETE = "incomplete"

EXIT_ACCEPTANCE_FAILED = EXIT_STEP_FAILED  # 1
EXIT_INVALID = EXIT_INVALID_INPUT  # 2
EXIT_POLICY = EXIT_POLICY_STOP  # 3
EXIT_INFRA = EXIT_EXECUTION_ERROR  # 4

MAX_REVIEWER_FAILURE_MESSAGE_CHARS = 500

FORBIDDEN_AUTHORITY_KEYS = frozenset(
    {
        "url",
        "urls",
        "host",
        "hosts",
        "endpoint",
        "token",
        "tokens",
        "header",
        "headers",
        "authorization",
        "auth",
        "credential",
        "credentials",
        "api_key",
        "apikey",
        "apiKey",
        "secret",
        "password",
        "command",
        "commands",
        "cmd",
        "argv",
        "args",
        "executable",
        "executables",
        "shell",
        "cwd",
        "env",
        "environment",
        "subprocess",
        "network",
        "proxy",
        "http",
        "https",
        "gh_token",
        "github_token",
        "GH_TOKEN",
        "GITHUB_TOKEN",
        "module",
        "modules",
        "function",
        "functions",
        "python_module",
        "evidence_path",
        "evidence_paths",
        "retry",
        "retries",
        "retry_limit",
        "max_retries",
        "loop",
        "scheduler",
        "background",
    }
)

REQUEST_KEYS = frozenset(
    {
        "schema_version",
        "record_type",
        "run_id",
        "repository_root",
        "goal",
        "roles",
    }
)
ROLE_CONFIG_KEYS = frozenset({"provider", "routing_policy"})
ROLE_CONFIG_REQUIRED = frozenset({"provider"})

WorkflowRunner = Callable[..., tuple[dict[str, Any], int]]
ProviderCaller = Callable[..., dict[str, Any]]


class RoleWorkflowError(ValueError):
    """Malformed request, handoff, or preview/run contract failure (exit 2)."""


class RoleWorkflowPolicyError(RuntimeError):
    """Approval, HEAD drift, or policy stop (exit 3)."""


class RoleWorkflowInfrastructureError(RuntimeError):
    """Provider or local infrastructure failure (exit 4)."""

    def __init__(
        self,
        message: str,
        *,
        exit_code: int = EXIT_INFRA,
    ) -> None:
        super().__init__(message)
        self.exit_code = exit_code


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def digest_value(value: Any) -> str:
    """Return lowercase SHA-256 of canonical JSON."""
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, item in pairs:
        if key in result:
            raise RoleWorkflowError(f"Duplicate JSON field is not allowed: {key}.")
        result[key] = item
    return result


def load_json_strict(path_value: str) -> Any:
    """Load one JSON value from a path or stdin ('-'). Rejects duplicate keys."""
    if path_value == "-":
        text = sys.stdin.read()
        if not text.strip():
            raise RoleWorkflowError("stdin input must not be empty.")
        return json.loads(text, object_pairs_hook=_reject_duplicates)
    path = Path(path_value).expanduser()
    if not path.is_file():
        raise RoleWorkflowError(f"Input file does not exist: {path_value}")
    with path.open(encoding="utf-8") as source:
        return json.load(source, object_pairs_hook=_reject_duplicates)


def _assert_no_forbidden_keys(mapping: Mapping[str, Any], *, context: str) -> None:
    forbidden = sorted(set(mapping) & FORBIDDEN_AUTHORITY_KEYS)
    if forbidden:
        raise RoleWorkflowError(
            f"{context} contains forbidden authority keys: {forbidden}."
        )
    for key, value in mapping.items():
        if isinstance(value, dict):
            _assert_no_forbidden_keys(value, context=f"{context}.{key}")


def _exact_keys(
    value: Mapping[str, Any],
    *,
    required: set[str],
    allowed: set[str],
    context: str,
) -> None:
    keys = set(value)
    missing = sorted(required - keys)
    unknown = sorted(keys - allowed)
    if missing or unknown:
        parts: list[str] = []
        if missing:
            parts.append(f"missing required keys {missing}")
        if unknown:
            parts.append(f"unknown keys {unknown}")
        raise RoleWorkflowError(f"{context} is invalid: {'; '.join(parts)}.")


def _require_nonempty_str(value: Any, field: str, *, max_chars: int | None = None) -> str:
    if not isinstance(value, str) or not value.strip():
        raise RoleWorkflowError(f"{field} must be a non-empty string.")
    text = value.strip()
    if max_chars is not None and len(text) > max_chars:
        raise RoleWorkflowError(f"{field} exceeds the {max_chars}-character bound.")
    return text


def _validate_digest(value: Any, name: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != HEX_DIGEST_LENGTH
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise RoleWorkflowError(f"{name} must be a lowercase SHA-256 digest.")
    return value


def _validate_provider_config(value: Any, *, role: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RoleWorkflowError(f"roles.{role} must be an object.")
    _assert_no_forbidden_keys(value, context=f"roles.{role}")
    keys = set(value)
    if not ROLE_CONFIG_REQUIRED <= keys or not keys <= ROLE_CONFIG_KEYS:
        raise RoleWorkflowError(
            f"roles.{role} must contain provider and optional routing_policy only."
        )
    provider = value["provider"]
    if not isinstance(provider, str) or not provider.strip():
        raise RoleWorkflowError(f"roles.{role}.provider must be a non-empty string.")
    provider = provider.strip()
    result: dict[str, Any] = {"provider": provider}
    if provider == AUTO_PROVIDER_ID:
        if "routing_policy" not in value:
            raise RoleWorkflowError(
                f"roles.{role}: provider auto requires routing_policy."
            )
        try:
            result["routing_policy"] = validate_routing_policy(value["routing_policy"])
        except ProviderRoutingError as exc:
            raise RoleWorkflowError(
                f"roles.{role}.routing_policy is invalid: {exc}"
            ) from exc
    elif "routing_policy" in value:
        raise RoleWorkflowError(
            f"roles.{role}: routing_policy is allowed only when provider is auto."
        )
    return result


def validate_role_workflow_request(value: Any) -> dict[str, Any]:
    """Strict validation of one workbench_role_workflow_request."""
    if isinstance(value, list):
        raise RoleWorkflowError(
            "Role workflow request must be a single JSON object, not an array."
        )
    if not isinstance(value, dict):
        raise RoleWorkflowError("Role workflow request must be a JSON object.")

    _assert_no_forbidden_keys(value, context="request")
    _exact_keys(
        value,
        required=set(REQUEST_KEYS),
        allowed=set(REQUEST_KEYS),
        context="request",
    )

    schema_version = value["schema_version"]
    if type(schema_version) is not int or schema_version != SCHEMA_VERSION:
        raise RoleWorkflowError(
            f"schema_version must be the integer {SCHEMA_VERSION}."
        )

    record_type = value["record_type"]
    if not isinstance(record_type, str) or record_type != REQUEST_RECORD_TYPE:
        raise RoleWorkflowError(
            f'record_type must be "{REQUEST_RECORD_TYPE}".'
        )

    run_id = value["run_id"]
    if not isinstance(run_id, str) or not run_id:
        raise RoleWorkflowError("run_id must be a non-empty string.")
    if len(run_id) > MAX_RUN_ID_CHARS or SAFE_RUN_ID.fullmatch(run_id) is None:
        raise RoleWorkflowError(
            "run_id must match the safe identifier pattern "
            r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}."
        )

    repository_root = value["repository_root"]
    if not isinstance(repository_root, str) or not repository_root:
        raise RoleWorkflowError("repository_root must be a non-empty string.")
    root_path = Path(repository_root)
    if not root_path.is_absolute():
        raise RoleWorkflowError("repository_root must be an absolute path.")
    if not root_path.exists() or not root_path.is_dir():
        raise RoleWorkflowError(
            f"repository_root does not exist or is not a directory: {repository_root}"
        )

    goal = _require_nonempty_str(value["goal"], "goal", max_chars=MAX_GOAL_CHARS)

    roles = value["roles"]
    if not isinstance(roles, dict):
        raise RoleWorkflowError("roles must be a JSON object.")
    role_keys = set(roles)
    if role_keys != set(FIXED_ROLES):
        missing = sorted(set(FIXED_ROLES) - role_keys)
        unknown = sorted(role_keys - set(FIXED_ROLES))
        parts: list[str] = []
        if missing:
            parts.append(f"missing roles {missing}")
        if unknown:
            parts.append(f"unknown roles {unknown}")
        raise RoleWorkflowError(
            "roles must contain exactly architect, builder, and reviewer; "
            + "; ".join(parts)
            + "."
        )

    validated_roles: dict[str, Any] = {}
    for role in FIXED_ROLES:
        validated_roles[role] = _validate_provider_config(roles[role], role=role)

    # Confirm Git repository identity early (fail closed for non-Git roots).
    try:
        baseline = capture_repository_baseline(root_path)
    except (RepositoryIdentityError, RepositoryBaselineError) as exc:
        raise RoleWorkflowError(f"repository_root is not a valid Git repository: {exc}") from exc

    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": REQUEST_RECORD_TYPE,
        "run_id": run_id,
        "repository_root": str(Path(baseline["repository_root"]).resolve()),
        "goal": goal,
        "roles": validated_roles,
    }


def evidence_directory(workbench_root: Path, run_id: str) -> Path:
    return workbench_root.resolve() / EVIDENCE_RELATIVE_ROOT / run_id


def _create_evidence_dir(path: Path) -> None:
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    try:
        path.mkdir(mode=0o755, parents=False, exist_ok=False)
    except FileExistsError as exc:
        raise RoleWorkflowError(
            f"Duplicate run_id: evidence directory already exists at {path}."
        ) from exc


def _atomic_json_exclusive(path: Path, value: Any) -> None:
    if path.exists() or path.is_symlink():
        raise RoleWorkflowError(f"Evidence artifact already exists: {path.name}.")
    payload = _canonical_bytes(value) + b"\n"
    if len(payload) > MAX_ARTIFACT_BYTES:
        raise RoleWorkflowError("Evidence artifact exceeds configured size budget.")
    temporary = path.with_suffix(path.suffix + ".tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(temporary, flags, 0o644)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.replace(temporary, path)


def _atomic_text_exclusive(path: Path, text: str) -> None:
    if path.exists() or path.is_symlink():
        raise RoleWorkflowError(f"Evidence artifact already exists: {path.name}.")
    payload = text.encode("utf-8")
    if len(payload) > MAX_ARTIFACT_BYTES:
        raise RoleWorkflowError("Evidence artifact exceeds configured size budget.")
    temporary = path.with_suffix(path.suffix + ".tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(temporary, flags, 0o644)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.replace(temporary, path)


def _append_journal(path: Path, event: dict[str, Any]) -> None:
    line = _canonical_bytes(event).decode("utf-8") + "\n"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())


def _write_state(path: Path, state: dict[str, Any]) -> None:
    """Atomically replace state.json (allowed transition updates only)."""
    payload = _canonical_bytes(state) + b"\n"
    temporary = path.with_suffix(path.suffix + ".tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(temporary, flags, 0o644)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.replace(temporary, path)


def _git_ls_files(root: Path) -> list[str]:
    completed = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    if completed.returncode != 0:
        raise RoleWorkflowError("Unable to list tracked repository files for grounding.")
    return [path for path in completed.stdout.split("\0") if path]


def _seed_paths_for_goal(root: Path, goal: str) -> list[str]:
    """Select bounded seed paths for grounded context (existing surface)."""
    tracked = _git_ls_files(root)
    tracked_set = set(tracked)
    seeds: list[str] = []
    for memory_name in ("AGENTS.md", "ROADMAP.md", "STATE.md"):
        if memory_name in tracked_set:
            seeds.append(memory_name)
    mentioned: list[str] = []
    for path in tracked:
        if path in goal:
            mentioned.append(path)
    # Prefer longer paths first so nested paths win over basenames later.
    mentioned.sort(key=len, reverse=True)
    for path in mentioned:
        if path not in seeds:
            seeds.append(path)
    if not seeds:
        # Deterministic fallback: first few non-hidden tracked files.
        for path in tracked:
            if path.startswith("."):
                continue
            seeds.append(path)
            if len(seeds) >= 3:
                break
    if not seeds:
        raise RoleWorkflowError(
            "Unable to ground context: repository has no usable tracked seed paths."
        )
    return seeds[:8]


def build_grounded_context(
    request: dict[str, Any],
    *,
    repository_head: str,
) -> dict[str, Any]:
    """Build grounded context package linked to the normalized request."""
    root = Path(request["repository_root"])
    seeds = _seed_paths_for_goal(root, request["goal"])
    try:
        package = build_package(
            {
                "schema_version": 1,
                "record_type": "relevant_context_request",
                "repository_root": str(root),
                "seed_paths": seeds,
            }
        )
    except ContextInputError as exc:
        raise RoleWorkflowError(f"Grounded context request failed: {exc}") from exc
    except ContextPolicyStop as exc:
        raise RoleWorkflowPolicyError(f"Grounded context policy stop: {exc}") from exc

    if package["repository"]["head"] != repository_head:
        raise RoleWorkflowPolicyError(
            "REPO_DRIFT_DETECTED: context package HEAD does not match captured HEAD."
        )

    request_digest = digest_value(request)
    context_record = {
        "schema_version": SCHEMA_VERSION,
        "record_type": "workbench_role_workflow_context",
        "run_id": request["run_id"],
        "request_digest": request_digest,
        "repository_root": str(root),
        "repository_head": repository_head,
        "seed_paths": seeds,
        "package": package,
        "context_digest": "",
    }
    payload = {key: value for key, value in context_record.items() if key != "context_digest"}
    context_record["context_digest"] = digest_value(payload)
    return context_record


def _architect_output_schema() -> dict[str, Any]:
    work_item = {
        "type": "object",
        "additionalProperties": False,
        "required": ["summary", "target_hint", "acceptance_hint"],
        "properties": {
            "summary": {"type": "string", "minLength": 1},
            "target_hint": {"type": "string", "minLength": 1},
            "acceptance_hint": {"type": "string", "minLength": 1},
        },
    }
    return {
        "type": "object",
        "additionalProperties": False,
        "required": [
            "implementation_summary",
            "constraints",
            "acceptance_intent",
            "work_items",
        ],
        "properties": {
            "implementation_summary": {"type": "string", "minLength": 1},
            "constraints": {
                "type": "array",
                "minItems": 0,
                "maxItems": 16,
                "items": {"type": "string", "minLength": 1},
            },
            "acceptance_intent": {"type": "string", "minLength": 1},
            "work_items": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_WORK_ITEMS,
                "items": work_item,
            },
        },
    }


def _validate_architect_proposal(proposal: Any) -> dict[str, Any]:
    if not isinstance(proposal, dict):
        raise RoleWorkflowError("Architect provider output must be a JSON object.")
    expected = {
        "implementation_summary",
        "constraints",
        "acceptance_intent",
        "work_items",
    }
    if set(proposal) != expected:
        raise RoleWorkflowError(
            "Malformed architect output: fields must be exactly "
            + ", ".join(sorted(expected))
            + "."
        )
    summary = _require_nonempty_str(
        proposal["implementation_summary"],
        "implementation_summary",
        max_chars=MAX_SUMMARY_CHARS,
    )
    constraints = proposal["constraints"]
    if not isinstance(constraints, list) or len(constraints) > 16:
        raise RoleWorkflowError("architect constraints must be a list of at most 16 strings.")
    validated_constraints: list[str] = []
    for index, item in enumerate(constraints):
        validated_constraints.append(
            _require_nonempty_str(item, f"constraints[{index}]", max_chars=MAX_SUMMARY_CHARS)
        )
    acceptance_intent = _require_nonempty_str(
        proposal["acceptance_intent"],
        "acceptance_intent",
        max_chars=MAX_SUMMARY_CHARS,
    )
    work_items = proposal["work_items"]
    if not isinstance(work_items, list) or not 1 <= len(work_items) <= MAX_WORK_ITEMS:
        raise RoleWorkflowError(
            f"architect work_items must contain between 1 and {MAX_WORK_ITEMS} items."
        )
    validated_items: list[dict[str, str]] = []
    for index, item in enumerate(work_items):
        if not isinstance(item, dict):
            raise RoleWorkflowError(f"work_items[{index}] must be an object.")
        if set(item) != {"summary", "target_hint", "acceptance_hint"}:
            raise RoleWorkflowError(
                f"work_items[{index}] fields must be summary, target_hint, acceptance_hint."
            )
        validated_items.append(
            {
                "summary": _require_nonempty_str(
                    item["summary"], f"work_items[{index}].summary", max_chars=MAX_SUMMARY_CHARS
                ),
                "target_hint": _require_nonempty_str(
                    item["target_hint"],
                    f"work_items[{index}].target_hint",
                    max_chars=MAX_SUMMARY_CHARS,
                ),
                "acceptance_hint": _require_nonempty_str(
                    item["acceptance_hint"],
                    f"work_items[{index}].acceptance_hint",
                    max_chars=MAX_SUMMARY_CHARS,
                ),
            }
        )
    return {
        "implementation_summary": summary,
        "constraints": validated_constraints,
        "acceptance_intent": acceptance_intent,
        "work_items": validated_items,
    }


def _builder_output_schema() -> dict[str, Any]:
    # Flat Codex-compatible edit schema; local _validate_proposal canonicalizes.
    step = {
        "type": "object",
        "additionalProperties": False,
        "required": ["task_id", "target_file", "edit", "acceptance_argv", "verify_proof"],
        "properties": {
            "task_id": {"type": "string", "minLength": 1},
            "target_file": {"type": "string", "minLength": 1},
            "edit": _provider_edit_schema(),
            "acceptance_argv": {
                "type": "array",
                "minItems": 1,
                "maxItems": 16,
                "items": {"type": "string", "minLength": 1},
            },
            "verify_proof": {"type": "boolean"},
        },
    }
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["steps"],
        "properties": {
            "steps": {
                "type": "array",
                "minItems": 1,
                "maxItems": MAX_WORK_ITEMS,
                "items": step,
            }
        },
    }


def _reviewer_output_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["verdict", "findings", "acceptance_summary", "proof_summary"],
        "properties": {
            "verdict": {
                "type": "string",
                "enum": sorted(ALLOWED_VERDICTS),
            },
            "findings": {
                "type": "array",
                "maxItems": 32,
                "items": {"type": "string", "minLength": 1},
            },
            "acceptance_summary": {"type": "object"},
            "proof_summary": {"type": "object"},
        },
    }


def _invoke_role_provider(
    *,
    role: str,
    role_config: dict[str, Any],
    repository_root: Path,
    capability: str,
    prompt: str,
    output_schema: dict[str, Any],
    gateway: ProviderGateway,
) -> dict[str, Any]:
    provider_id = role_config["provider"]
    invocation = make_provider_invocation(
        provider_id=provider_id,
        requested_capability=capability,
        repository_root=repository_root,
        prompt=prompt,
        output_schema=output_schema,
    )
    try:
        if provider_id == AUTO_PROVIDER_ID:
            response = gateway.route_and_invoke(
                invocation, role_config["routing_policy"]
            )
        else:
            response = gateway.invoke(invocation)
    except ProviderGatewayError as exc:
        raise RoleWorkflowInfrastructureError(
            f"{role} provider invocation failed: {exc}"
        ) from exc
    return response


def run_architect(
    *,
    request: dict[str, Any],
    context: dict[str, Any],
    repository_head: str,
    gateway: ProviderGateway,
) -> dict[str, Any]:
    """Invoke the architect once and return a strict digest-linked handoff."""
    root = Path(request["repository_root"])
    role_config = request["roles"]["architect"]
    request_digest = digest_value(request)
    context_digest = context["context_digest"]
    prompt = (
        "You are the read-only architect role for Linux AI Workbench. "
        "Produce a strict structured implementation plan for the grounded goal. "
        "Do not mutate files, run commands, approve work, invent repository facts, "
        "or propose more than 3 ordered work items. Return only JSON matching the schema.\n\n"
        f"REPOSITORY_HEAD: {repository_head}\n"
        f"GOAL: {request['goal']}\n"
        f"REQUEST_DIGEST: {request_digest}\n"
        f"CONTEXT_DIGEST: {context_digest}\n"
        "GROUNDED_CONTEXT_PACKAGE:\n"
        f"{serialize_package(context['package']).strip()}\n"
        "SAFETY: Human remains in control. AI reasons. Workbench proves. "
        "No sudo, force push, credential access, or unbounded loops."
    )
    response = _invoke_role_provider(
        role="architect",
        role_config=role_config,
        repository_root=root,
        capability=CAPABILITY_REPOSITORY_PLAN,
        prompt=prompt,
        output_schema=_architect_output_schema(),
        gateway=gateway,
    )
    proposal = _validate_architect_proposal(response["proposal"])
    handoff = {
        "schema_version": SCHEMA_VERSION,
        "record_type": ARCHITECT_HANDOFF_TYPE,
        "run_id": request["run_id"],
        "role": "architect",
        "repository_root": str(root),
        "repository_head": repository_head,
        "context_digest": context_digest,
        "goal": request["goal"],
        "implementation_summary": proposal["implementation_summary"],
        "constraints": proposal["constraints"],
        "acceptance_intent": proposal["acceptance_intent"],
        "work_items": proposal["work_items"],
        "request_digest": request_digest,
        "provider_id": response["provider_id"],
        "provider_usage": _extract_usage(response),
    }
    handoff_digest = digest_value(handoff)
    return {
        "handoff": handoff,
        "handoff_digest": handoff_digest,
        "provider_id": response["provider_id"],
        "provider_usage": handoff["provider_usage"],
    }


def run_builder(
    *,
    request: dict[str, Any],
    context: dict[str, Any],
    architect: dict[str, Any],
    repository_head: str,
    gateway: ProviderGateway,
) -> dict[str, Any]:
    """Invoke the builder once and produce a canonical bounded workflow proposal."""
    root = Path(request["repository_root"])
    role_config = request["roles"]["builder"]
    request_digest = digest_value(request)
    architect_handoff = architect["handoff"]
    architect_digest = architect["handoff_digest"]
    if architect_digest != digest_value(architect_handoff):
        raise RoleWorkflowError("Architect handoff digest mismatch before builder.")
    if architect_handoff["repository_head"] != repository_head:
        raise RoleWorkflowPolicyError(
            "Architect handoff repository_head does not match live HEAD."
        )
    if architect_handoff["context_digest"] != context["context_digest"]:
        raise RoleWorkflowError("Architect handoff context_digest mismatch.")

    prompt = (
        "You are the builder role for Linux AI Workbench. Convert the validated "
        "architect handoff into 1-3 ordered TaskSpec-compatible steps. Do not execute, "
        "mutate, commit, or approve. Return only schema-compliant JSON.\n\n"
        f"REPOSITORY_HEAD: {repository_head}\n"
        f"GOAL: {request['goal']}\n"
        f"REQUEST_DIGEST: {request_digest}\n"
        f"CONTEXT_DIGEST: {context['context_digest']}\n"
        f"ARCHITECT_HANDOFF_DIGEST: {architect_digest}\n"
        "ARCHITECT_HANDOFF:\n"
        f"{json.dumps(architect_handoff, sort_keys=True, separators=(',', ':'))}\n"
        "GROUNDED_CONTEXT_PACKAGE:\n"
        f"{serialize_package(context['package']).strip()}\n"
        "Use exact_text_replace only for an existing regular text file. Use "
        "create_text_file only for a target proven absent. Every edit object must include "
        "exactly type, old_text, new_text, and content. For create_text_file emit "
        "type=create_text_file, old_text=\"\", new_text=\"\", and content=<complete "
        "non-empty file>. For exact_text_replace emit type=exact_text_replace, "
        "old_text=<non-empty exact source>, new_text=<replacement>, and content=\"\". "
        "Workbench locally validates and canonicalizes the edit before any preview or "
        "execution. Never emit fake placeholder old_text. Never emit BLOCKED task IDs as "
        "executable workflow steps. Fail closed through a real provider/workflow error "
        "when the requested work cannot be represented. Every proposed step still requires "
        "a unique task_id, one target_file, one edit, non-empty acceptance_argv, and "
        "verify_proof."
    )
    response = _invoke_role_provider(
        role="builder",
        role_config=role_config,
        repository_root=root,
        capability=CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
        prompt=prompt,
        output_schema=_builder_output_schema(),
        gateway=gateway,
    )
    try:
        steps = _validate_proposal(response["proposal"])
    except WorkflowContractError as exc:
        raise RoleWorkflowError(f"Malformed builder proposal: {exc}") from exc

    if not 1 <= len(steps) <= MAX_WORK_ITEMS:
        raise RoleWorkflowError("Builder proposal must remain within 1-3 steps.")

    goal_intent = {
        "schema_version": 1,
        "record_type": "bounded_workflow_goal",
        "workflow_id": f"ROLE-{request['run_id']}",
        "goal": request["goal"],
        "repository_root": str(root),
        "steps": steps,
    }
    try:
        workflow = build_bounded_workflow(goal_intent, expected_status_short="")
    except (WorkflowContractError, RepositoryBaselineError) as exc:
        raise RoleWorkflowError(f"Builder workflow construction failed: {exc}") from exc

    validate_workflow(workflow)
    # Snapshot so later preview embedding cannot alias-mutate handoff evidence.
    workflow_snapshot = json.loads(_canonical_bytes(workflow).decode("utf-8"))
    workflow_digest = digest_value(workflow_snapshot)
    provider_usage = _extract_usage(response)
    handoff = {
        "schema_version": SCHEMA_VERSION,
        "record_type": BUILDER_HANDOFF_TYPE,
        "run_id": request["run_id"],
        "role": "builder",
        "repository_root": str(root),
        "repository_head": repository_head,
        "request_digest": request_digest,
        "context_digest": context["context_digest"],
        "architect_handoff_digest": architect_digest,
        "workflow_digest": workflow_digest,
        "workflow": workflow_snapshot,
        "provider_id": response["provider_id"],
        "provider_usage": provider_usage,
    }
    return {
        "handoff": handoff,
        "handoff_digest": digest_value(handoff),
        "workflow": json.loads(_canonical_bytes(workflow_snapshot).decode("utf-8")),
        "workflow_digest": workflow_digest,
        "provider_id": response["provider_id"],
        "provider_usage": provider_usage,
    }


def _extract_usage(response: Mapping[str, Any]) -> dict[str, Any]:
    """Factual usage projection; missing usage is distinct from zero."""
    if "usage" in response and isinstance(response["usage"], dict):
        return {
            "available": True,
            "usage": dict(response["usage"]),
        }
    return {
        "available": False,
        "usage": None,
    }


def _aggregate_provider_usage(parts: list[dict[str, Any]]) -> dict[str, Any]:
    available_parts = [part for part in parts if part.get("available") is True]
    if not available_parts:
        return {"available": False, "usage": None, "roles_with_usage": 0}
    # Only aggregate fields present as numbers across available parts.
    totals: dict[str, float] = {}
    for part in available_parts:
        usage = part.get("usage") or {}
        if not isinstance(usage, dict):
            continue
        for key, value in usage.items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                totals[key] = totals.get(key, 0) + float(value)
    return {
        "available": True,
        "usage": totals,
        "roles_with_usage": len(available_parts),
    }


def _validate_approval_evidence(
    proposal_preview: dict[str, Any],
    approval: Any,
) -> dict[str, Any]:
    """Validate existing bounded_proposal_approval against the exact preview."""
    if not isinstance(approval, dict):
        raise RoleWorkflowPolicyError("Approval must be a JSON object.")
    _assert_no_forbidden_keys(approval, context="approval")
    expected_keys = {
        "schema_version",
        "record_type",
        "decision",
        "actor_type",
        "preview_digest",
        "workflow_digest",
        "workflow_id",
        "repository_baseline",
        "approved_ordered_scope",
        "approved_risk",
        "execution_policy",
        "artifact_digest",
    }
    if set(approval) != expected_keys:
        raise RoleWorkflowPolicyError(
            "Approval fields do not match the existing approval contract."
        )
    if approval["schema_version"] != 1:
        raise RoleWorkflowPolicyError("Unsupported approval schema_version.")
    if approval["record_type"] != APPROVAL_RECORD_TYPE:
        raise RoleWorkflowPolicyError("Unsupported approval record_type.")
    if approval["decision"] != "approved":
        raise RoleWorkflowPolicyError("Approval decision must be approved.")
    if approval["actor_type"] != "human":
        raise RoleWorkflowPolicyError("Approval actor_type must be human.")
    if approval["execution_policy"] != APPROVAL_POLICY:
        raise RoleWorkflowPolicyError("Approval execution_policy mismatch.")

    validated_preview = validate_preview(proposal_preview, check_live=True)
    if approval["preview_digest"] != validated_preview["artifact_digest"]:
        raise RoleWorkflowPolicyError(
            "Approval preview_digest does not match proposal preview."
        )
    if approval["workflow_digest"] != validated_preview["workflow_digest"]:
        raise RoleWorkflowPolicyError(
            "Approval workflow_digest does not match proposal preview."
        )
    if approval["workflow_id"] != validated_preview["workflow_id"]:
        raise RoleWorkflowPolicyError("Approval workflow_id mismatch.")
    if approval["repository_baseline"] != validated_preview["repository_baseline"]:
        raise RoleWorkflowPolicyError("Approval repository_baseline mismatch.")
    if approval["approved_ordered_scope"] != validated_preview["ordered_scope"]:
        raise RoleWorkflowPolicyError("Approval ordered scope mismatch.")
    if approval["approved_risk"] != validated_preview["risk"]:
        raise RoleWorkflowPolicyError("Approval risk mismatch.")

    # Recompute artifact digest the same way build_approval does.
    recomputed = {
        key: value for key, value in approval.items() if key != "artifact_digest"
    }
    expected_digest = digest_value(recomputed)
    if approval["artifact_digest"] != expected_digest:
        raise RoleWorkflowPolicyError("Approval artifact_digest mismatch.")

    # Cross-check by regenerating approval from preview + digest.
    regenerated = build_approval(
        validated_preview,
        validated_preview["artifact_digest"],
        expected_status_short=validated_preview["repository_baseline"]["status_short"],
    )
    if regenerated != approval:
        raise RoleWorkflowPolicyError(
            "Approval evidence does not match regenerated canonical approval."
        )
    return approval


def _validate_reviewer_proposal(proposal: Any) -> dict[str, Any]:
    if not isinstance(proposal, dict):
        raise RoleWorkflowError("Reviewer provider output must be a JSON object.")
    expected = {"verdict", "findings", "acceptance_summary", "proof_summary"}
    if set(proposal) != expected:
        raise RoleWorkflowError(
            "Malformed reviewer output: fields must be exactly "
            + ", ".join(sorted(expected))
            + "."
        )
    verdict = proposal["verdict"]
    if not isinstance(verdict, str) or verdict not in ALLOWED_VERDICTS:
        raise RoleWorkflowError(
            f"reviewer verdict must be one of {sorted(ALLOWED_VERDICTS)}."
        )
    findings = proposal["findings"]
    if not isinstance(findings, list) or len(findings) > 32:
        raise RoleWorkflowError("reviewer findings must be a list of at most 32 strings.")
    validated_findings: list[str] = []
    for index, item in enumerate(findings):
        validated_findings.append(
            _require_nonempty_str(item, f"findings[{index}]", max_chars=MAX_FINDING_CHARS)
        )
    acceptance_summary = proposal["acceptance_summary"]
    proof_summary = proposal["proof_summary"]
    if not isinstance(acceptance_summary, dict) or not isinstance(proof_summary, dict):
        raise RoleWorkflowError(
            "reviewer acceptance_summary and proof_summary must be objects."
        )
    return {
        "verdict": verdict,
        "findings": validated_findings,
        "acceptance_summary": acceptance_summary,
        "proof_summary": proof_summary,
    }


def _bounded_failure_message(exc: BaseException, *, max_chars: int = MAX_REVIEWER_FAILURE_MESSAGE_CHARS) -> str:
    """Return a short secret-safe failure message (no env, prompts, or stderr dumps)."""
    text = str(exc).strip().replace("\r", " ").replace("\n", " ")
    if not text:
        text = type(exc).__name__
    if len(text) > max_chars:
        text = text[: max_chars - 3] + "..."
    return text


def _proof_and_acceptance_facts(workflow_result: dict[str, Any]) -> dict[str, Any]:
    steps = workflow_result.get("steps") or []
    acceptance = []
    proofs = []
    missing_proof = False
    acceptance_failed = False
    for step in steps:
        if not isinstance(step, dict):
            continue
        task_success = bool(step.get("task_success"))
        if not task_success:
            acceptance_failed = True
        acceptance.append(
            {
                "step": step.get("step"),
                "task_id": step.get("task_id"),
                "task_success": task_success,
                "terminal_outcome": step.get("terminal_outcome"),
                "capsule_dir": step.get("capsule_dir"),
            }
        )
        verification = step.get("proof_verification")
        if verification is None:
            # Proof may be intentionally not requested; still record absence.
            missing_proof = True
            proofs.append(
                {
                    "step": step.get("step"),
                    "task_id": step.get("task_id"),
                    "proof_verification": None,
                    "capsule_dir": step.get("capsule_dir"),
                }
            )
        else:
            if not isinstance(verification, dict) or verification.get("verdict") != "PASS":
                missing_proof = True
            proofs.append(
                {
                    "step": step.get("step"),
                    "task_id": step.get("task_id"),
                    "proof_verification": verification,
                    "capsule_dir": step.get("capsule_dir"),
                }
            )
    proof_summary = workflow_result.get("proof_summary") or {}
    required = proof_summary.get("required_steps", 0)
    if isinstance(required, int) and required > 0:
        if proof_summary.get("verdict") != "PASS":
            missing_proof = True
    return {
        "acceptance": acceptance,
        "proofs": proofs,
        "acceptance_failed": acceptance_failed,
        "missing_proof": missing_proof,
        "workflow_success": bool(workflow_result.get("workflow_success")),
        "terminal_outcome": workflow_result.get("terminal_outcome"),
        "proof_summary": proof_summary,
    }


def run_reviewer(
    *,
    request: dict[str, Any],
    context: dict[str, Any],
    architect: dict[str, Any],
    builder: dict[str, Any],
    proposal_preview: dict[str, Any],
    approval: dict[str, Any],
    workflow_result: dict[str, Any],
    repository_head_before: str,
    repository_head_after: str,
    gateway: ProviderGateway,
) -> dict[str, Any]:
    """Invoke the reviewer once over factual artifacts; fail closed on inconsistency."""
    root = Path(request["repository_root"])
    role_config = request["roles"]["reviewer"]
    facts = _proof_and_acceptance_facts(workflow_result)
    reviewed_digests = {
        "request_digest": digest_value(request),
        "context_digest": context["context_digest"],
        "architect_handoff_digest": architect["handoff_digest"],
        "builder_handoff_digest": builder["handoff_digest"],
        "workflow_digest": builder["workflow_digest"],
        "proposal_preview_digest": proposal_preview["artifact_digest"],
        "approval_digest": approval["artifact_digest"],
        "workflow_result_digest": digest_value(workflow_result),
    }
    prompt = (
        "You are the read-only reviewer role for Linux AI Workbench. "
        "Consume only the factual plan, workflow result, acceptance and proof artifacts. "
        "Do not mutate, rerun, repair, or invent passing acceptance. "
        "Return only JSON matching the schema.\n\n"
        f"FACTS:\n{json.dumps({'facts': facts, 'reviewed_digests': reviewed_digests, 'repository_head_before': repository_head_before, 'repository_head_after': repository_head_after}, sort_keys=True, separators=(',', ':'))}\n"
        f"ARCHITECT_HANDOFF:\n{json.dumps(architect['handoff'], sort_keys=True, separators=(',', ':'))}\n"
        f"WORKFLOW_RESULT:\n{json.dumps(workflow_result, sort_keys=True, separators=(',', ':'))}\n"
    )
    response = _invoke_role_provider(
        role="reviewer",
        role_config=role_config,
        repository_root=root,
        capability=CAPABILITY_REPOSITORY_ANSWER,
        prompt=prompt,
        output_schema=_reviewer_output_schema(),
        gateway=gateway,
    )
    proposal = _validate_reviewer_proposal(response["proposal"])

    # Deterministic fail-closed gates: provider cannot invent success.
    if not facts["workflow_success"] and proposal["verdict"] == VERDICT_ACCEPTED:
        raise RoleWorkflowError(
            "Reviewer cannot accept a failed workflow execution."
        )
    if facts["acceptance_failed"] and proposal["verdict"] == VERDICT_ACCEPTED:
        raise RoleWorkflowError(
            "Reviewer cannot accept when task acceptance failed."
        )
    if facts["missing_proof"] and proposal["verdict"] == VERDICT_ACCEPTED:
        # Only when proof was required by aggregate summary.
        proof_summary = facts["proof_summary"]
        required = proof_summary.get("required_steps", 0)
        if isinstance(required, int) and required > 0:
            raise RoleWorkflowError(
                "Reviewer cannot accept when required proof is missing or not PASS."
            )

    provider_usage = _extract_usage(response)
    handoff = {
        "schema_version": SCHEMA_VERSION,
        "record_type": REVIEWER_HANDOFF_TYPE,
        "run_id": request["run_id"],
        "role": "reviewer",
        "verdict": proposal["verdict"],
        "findings": proposal["findings"],
        "acceptance_summary": proposal["acceptance_summary"],
        "proof_summary": proposal["proof_summary"],
        "reviewed_digests": reviewed_digests,
        "repository_head_before": repository_head_before,
        "repository_head_after": repository_head_after,
        "provider_id": response["provider_id"],
        "provider_usage": provider_usage,
    }
    return {
        "handoff": handoff,
        "handoff_digest": digest_value(handoff),
        "provider_id": response["provider_id"],
        "provider_usage": provider_usage,
    }


def preview_role_workflow(
    raw_request: Any,
    *,
    gateway: ProviderGateway | None = None,
    workbench_root: Path | None = None,
) -> tuple[dict[str, Any], int]:
    """Run architect + builder and produce a non-mutating role preview."""
    selected_gateway = gateway or default_provider_gateway()
    states: list[str] = [STATE_RECEIVED]
    request = validate_role_workflow_request(raw_request)
    states.append(STATE_VALIDATING)

    root = Path(request["repository_root"])
    evidence_root = (workbench_root or root).resolve()
    run_dir = evidence_directory(evidence_root, request["run_id"])
    _create_evidence_dir(run_dir)
    (run_dir / "architect").mkdir(mode=0o755)
    (run_dir / "builder").mkdir(mode=0o755)
    journal_path = run_dir / "journal.jsonl"
    state_path = run_dir / "state.json"

    def journal(event_type: str, **payload: Any) -> None:
        _append_journal(
            journal_path,
            {
                "event": event_type,
                "run_id": request["run_id"],
                **payload,
            },
        )

    def set_state(state: str, **extra: Any) -> None:
        states.append(state)
        record = {
            "schema_version": SCHEMA_VERSION,
            "record_type": "workbench_role_workflow_state",
            "run_id": request["run_id"],
            "state": state,
            "states": list(states),
            **extra,
        }
        _write_state(state_path, record)

    _atomic_json_exclusive(run_dir / "request.json", request)
    journal("request_received", request_digest=digest_value(request))
    set_state(STATE_VALIDATING)

    baseline = capture_repository_baseline(root)
    if baseline["dirty"]:
        raise RoleWorkflowPolicyError(
            "DIRTY_REPOSITORY_BASELINE: role workflow preview requires a clean worktree."
        )
    repository_head = baseline["head"]
    journal("head_captured", repository_head=repository_head)

    set_state(STATE_GROUNDING)
    context = build_grounded_context(request, repository_head=repository_head)
    _atomic_json_exclusive(run_dir / "context.json", context)
    journal("grounded", context_digest=context["context_digest"])

    # Capture pre-provider status for mutation detection.
    pre_status = capture_repository_baseline(root)["status_short"]

    set_state(STATE_ARCHITECTING)
    architect_input = {
        "request_digest": digest_value(request),
        "context_digest": context["context_digest"],
        "repository_head": repository_head,
        "goal": request["goal"],
    }
    _atomic_json_exclusive(run_dir / "architect" / "input.json", architect_input)
    architect = run_architect(
        request=request,
        context=context,
        repository_head=repository_head,
        gateway=selected_gateway,
    )
    _atomic_json_exclusive(run_dir / "architect" / "handoff.json", architect["handoff"])
    journal(
        "architect_complete",
        architect_handoff_digest=architect["handoff_digest"],
        provider_id=architect["provider_id"],
    )

    # Architect is read-only: refuse if worktree mutated.
    after_architect = capture_repository_baseline(root)
    if (
        after_architect["head"] != repository_head
        or after_architect["status_short"] != pre_status
    ):
        raise RoleWorkflowPolicyError(
            "REPO_DRIFT_DETECTED: repository changed during architect role."
        )

    set_state(STATE_BUILDING_PROPOSAL)
    builder_input = {
        "request_digest": digest_value(request),
        "context_digest": context["context_digest"],
        "architect_handoff_digest": architect["handoff_digest"],
        "repository_head": repository_head,
    }
    _atomic_json_exclusive(run_dir / "builder" / "input.json", builder_input)
    builder = run_builder(
        request=request,
        context=context,
        architect=architect,
        repository_head=repository_head,
        gateway=selected_gateway,
    )
    _atomic_json_exclusive(run_dir / "builder" / "handoff.json", builder["handoff"])
    journal(
        "builder_proposal_complete",
        builder_handoff_digest=builder["handoff_digest"],
        workflow_digest=builder["workflow_digest"],
        provider_id=builder["provider_id"],
    )

    after_builder = capture_repository_baseline(root)
    if (
        after_builder["head"] != repository_head
        or after_builder["status_short"] != pre_status
    ):
        raise RoleWorkflowPolicyError(
            "REPO_DRIFT_DETECTED: repository changed during builder proposal."
        )

    try:
        proposal_preview = build_preview(
            json.loads(_canonical_bytes(builder["workflow"]).decode("utf-8")),
            expected_status_short="",
        )
    except (ProposalApprovalError, WorkflowContractError, RepositoryBaselineError) as exc:
        raise RoleWorkflowError(f"Proposal preview failed: {exc}") from exc

    _atomic_json_exclusive(
        run_dir / "builder" / "proposal-preview.json", proposal_preview
    )
    journal(
        "proposal_preview_ready",
        proposal_preview_digest=proposal_preview["artifact_digest"],
    )

    # Final mutation check: preview must not mutate the repository.
    after_preview = capture_repository_baseline(root)
    if (
        after_preview["head"] != repository_head
        or after_preview["status_short"] != pre_status
    ):
        raise RoleWorkflowPolicyError(
            "REPO_DRIFT_DETECTED: repository changed during preview construction."
        )

    provider_calls = {
        "architect": 1,
        "builder": 1,
        "reviewer": 0,
        "total": 2,
        "maximum": 3,
    }
    usage = _aggregate_provider_usage(
        [architect["provider_usage"], builder["provider_usage"]]
    )

    preview = {
        "schema_version": SCHEMA_VERSION,
        "record_type": PREVIEW_RECORD_TYPE,
        "run_id": request["run_id"],
        "request": request,
        "request_digest": digest_value(request),
        "repository_root": str(root),
        "repository_head": repository_head,
        "context_digest": context["context_digest"],
        "role_order": list(ROLE_ORDER),
        "architect_handoff": architect["handoff"],
        "architect_handoff_digest": architect["handoff_digest"],
        "builder_handoff": builder["handoff"],
        "builder_handoff_digest": builder["handoff_digest"],
        "workflow_digest": builder["workflow_digest"],
        "proposal_preview": proposal_preview,
        "proposal_preview_digest": proposal_preview["artifact_digest"],
        "execution_policy": {
            "preview_only": True,
            "approval_required": True,
            "approval_granted": False,
            "auto_execute": False,
            "execution_performed": False,
            "architect_may_approve": False,
            "builder_may_approve": False,
            "reviewer_may_approve": False,
        },
        "provider_calls": provider_calls,
        "provider_usage": usage,
        "evidence_dir": str(run_dir),
        "state": STATE_PREVIEW_READY,
        "states": list(states) + [STATE_PREVIEW_READY],
        "artifact_digest": "",
    }
    digest_payload = {
        key: value for key, value in preview.items() if key != "artifact_digest"
    }
    preview["artifact_digest"] = digest_value(digest_payload)

    set_state(STATE_PREVIEW_READY, preview_digest=preview["artifact_digest"])
    # Persist a digest summary without overwriting exclusive request/context.
    digest_md = (
        "# Role workflow digest chain\n\n"
        f"- run_id: `{request['run_id']}`\n"
        f"- request_digest: `{preview['request_digest']}`\n"
        f"- context_digest: `{preview['context_digest']}`\n"
        f"- architect_handoff_digest: `{preview['architect_handoff_digest']}`\n"
        f"- builder_handoff_digest: `{preview['builder_handoff_digest']}`\n"
        f"- workflow_digest: `{preview['workflow_digest']}`\n"
        f"- proposal_preview_digest: `{preview['proposal_preview_digest']}`\n"
        f"- role_preview_digest: `{preview['artifact_digest']}`\n"
        f"- state: `{STATE_PREVIEW_READY}`\n"
    )
    _atomic_text_exclusive(run_dir / "digest.md", digest_md)
    journal("preview_ready", role_preview_digest=preview["artifact_digest"])
    return preview, EXIT_SUCCESS


def _revalidate_role_preview(preview: Any) -> dict[str, Any]:
    if not isinstance(preview, dict):
        raise RoleWorkflowError("Role workflow preview must be a JSON object.")
    required = {
        "schema_version",
        "record_type",
        "run_id",
        "request",
        "request_digest",
        "repository_root",
        "repository_head",
        "context_digest",
        "role_order",
        "architect_handoff",
        "architect_handoff_digest",
        "builder_handoff",
        "builder_handoff_digest",
        "workflow_digest",
        "proposal_preview",
        "proposal_preview_digest",
        "execution_policy",
        "provider_calls",
        "provider_usage",
        "evidence_dir",
        "state",
        "states",
        "artifact_digest",
    }
    if set(preview) != required:
        missing = sorted(required - set(preview))
        extra = sorted(set(preview) - required)
        raise RoleWorkflowError(
            f"Role preview fields mismatch; missing={missing}; extra={extra}."
        )
    if preview["schema_version"] != SCHEMA_VERSION:
        raise RoleWorkflowError("Unsupported role preview schema_version.")
    if preview["record_type"] != PREVIEW_RECORD_TYPE:
        raise RoleWorkflowError("Unsupported role preview record_type.")
    if preview["role_order"] != list(ROLE_ORDER):
        raise RoleWorkflowError("Role order must be architect → builder → reviewer.")
    if preview["state"] != STATE_PREVIEW_READY:
        raise RoleWorkflowError("Role preview is not in PREVIEW_READY state.")

    request = validate_role_workflow_request(preview["request"])
    if digest_value(request) != preview["request_digest"]:
        raise RoleWorkflowError("Role preview request_digest mismatch.")
    if request["run_id"] != preview["run_id"]:
        raise RoleWorkflowError("Role preview run_id mismatch.")
    if request["repository_root"] != preview["repository_root"]:
        raise RoleWorkflowError("Role preview repository_root mismatch.")

    architect = preview["architect_handoff"]
    if not isinstance(architect, dict) or architect.get("record_type") != ARCHITECT_HANDOFF_TYPE:
        raise RoleWorkflowError("Role preview architect handoff is malformed.")
    if digest_value(architect) != preview["architect_handoff_digest"]:
        raise RoleWorkflowError("Altered architect handoff detected.")
    if architect.get("request_digest") != preview["request_digest"]:
        raise RoleWorkflowError("Architect handoff request_digest linkage broken.")
    if architect.get("context_digest") != preview["context_digest"]:
        raise RoleWorkflowError("Architect handoff context_digest linkage broken.")
    if architect.get("repository_head") != preview["repository_head"]:
        raise RoleWorkflowError("Architect handoff repository_head mismatch.")

    builder = preview["builder_handoff"]
    if not isinstance(builder, dict) or builder.get("record_type") != BUILDER_HANDOFF_TYPE:
        raise RoleWorkflowError("Role preview builder handoff is malformed.")
    if digest_value(builder) != preview["builder_handoff_digest"]:
        raise RoleWorkflowError("Altered builder handoff detected.")
    if builder.get("architect_handoff_digest") != preview["architect_handoff_digest"]:
        raise RoleWorkflowError("Builder handoff architect digest linkage broken.")
    if builder.get("workflow_digest") != preview["workflow_digest"]:
        raise RoleWorkflowError("Builder handoff workflow_digest mismatch.")
    if builder.get("repository_head") != preview["repository_head"]:
        raise RoleWorkflowError("Builder handoff repository_head mismatch.")

    workflow = builder.get("workflow")
    if not isinstance(workflow, dict):
        raise RoleWorkflowError("Builder handoff workflow is missing.")
    validate_workflow(workflow)
    if digest_value(workflow) != preview["workflow_digest"]:
        raise RoleWorkflowError("Altered builder workflow detected.")

    proposal_preview = preview["proposal_preview"]
    try:
        validated_proposal_preview = validate_preview(proposal_preview, check_live=False)
    except (ProposalApprovalError, WorkflowContractError, RepositoryBaselineError) as exc:
        raise RoleWorkflowError(f"Embedded proposal preview is invalid: {exc}") from exc
    if validated_proposal_preview["artifact_digest"] != preview["proposal_preview_digest"]:
        raise RoleWorkflowError("Proposal preview digest linkage broken.")
    if validated_proposal_preview["workflow_digest"] != preview["workflow_digest"]:
        raise RoleWorkflowError("Proposal preview workflow_digest linkage broken.")
    if digest_value(validated_proposal_preview["workflow"]) != preview["workflow_digest"]:
        raise RoleWorkflowError("Proposal preview workflow content mismatch.")

    digest_payload = {
        key: value for key, value in preview.items() if key != "artifact_digest"
    }
    if digest_value(digest_payload) != preview["artifact_digest"]:
        raise RoleWorkflowError("Role preview artifact_digest mismatch.")

    return preview


def run_role_workflow(
    raw_preview: Any,
    raw_approval: Any,
    *,
    gateway: ProviderGateway | None = None,
    workflow_runner: WorkflowRunner | None = None,
    workbench_root: Path | None = None,
) -> tuple[dict[str, Any], int]:
    """Validate approval, execute the approved workflow once, then review."""
    selected_gateway = gateway or default_provider_gateway()
    runner = workflow_runner or run_workflow
    states: list[str] = [STATE_PREVIEW_VALIDATING]

    preview = _revalidate_role_preview(raw_preview)
    request = preview["request"]
    root = Path(request["repository_root"])
    evidence_root = (workbench_root or root).resolve()
    run_dir = Path(preview["evidence_dir"])
    if run_dir.resolve() != evidence_directory(evidence_root, request["run_id"]).resolve():
        # Allow exact path match under the repository or injected workbench root.
        expected = evidence_directory(evidence_root, request["run_id"])
        if not run_dir.is_dir():
            raise RoleWorkflowError(
                f"Role workflow evidence directory missing: {run_dir}"
            )
        # Still require the conventional relative layout name.
        if run_dir.name != request["run_id"]:
            raise RoleWorkflowError("Evidence directory run_id mismatch.")

    journal_path = run_dir / "journal.jsonl"
    state_path = run_dir / "state.json"
    (run_dir / "reviewer").mkdir(mode=0o755, exist_ok=True)

    def journal(event_type: str, **payload: Any) -> None:
        _append_journal(
            journal_path,
            {
                "event": event_type,
                "run_id": request["run_id"],
                **payload,
            },
        )

    def set_state(state: str, **extra: Any) -> None:
        states.append(state)
        record = {
            "schema_version": SCHEMA_VERSION,
            "record_type": "workbench_role_workflow_state",
            "run_id": request["run_id"],
            "state": state,
            "states": list(states),
            **extra,
        }
        _write_state(state_path, record)

    set_state(STATE_PREVIEW_VALIDATING)
    journal("preview_validating", role_preview_digest=preview["artifact_digest"])

    # Live HEAD must still match preview capture.
    live = capture_repository_baseline(root)
    if live["head"] != preview["repository_head"]:
        raise RoleWorkflowPolicyError(
            "REPO_DRIFT_DETECTED: repository HEAD changed since role preview."
        )

    set_state(STATE_APPROVAL_VALIDATING)
    if raw_approval is None:
        raise RoleWorkflowPolicyError("Approval is required before role workflow run.")
    try:
        approval = _validate_approval_evidence(preview["proposal_preview"], raw_approval)
    except ProposalApprovalError as exc:
        raise RoleWorkflowPolicyError(f"Approval validation failed: {exc}") from exc
    except RepositoryBaselineError as exc:
        raise RoleWorkflowPolicyError(str(exc)) from exc

    approval_path = run_dir / "builder" / "approval.json"
    if not approval_path.exists():
        _atomic_json_exclusive(approval_path, approval)
    else:
        # Fail closed if a different approval was already written.
        existing = json.loads(approval_path.read_text(encoding="utf-8"))
        if existing != approval:
            raise RoleWorkflowPolicyError(
                "Conflicting approval evidence already present for this run_id."
            )
    journal("approval_validated", approval_digest=approval["artifact_digest"])

    # Rebuild context linkage record from stored evidence when present.
    context_path = run_dir / "context.json"
    if not context_path.is_file():
        raise RoleWorkflowError("Missing context evidence for role workflow run.")
    context = json.loads(context_path.read_text(encoding="utf-8"))
    if context.get("context_digest") != preview["context_digest"]:
        raise RoleWorkflowError("Stored context digest does not match preview.")

    architect = {
        "handoff": preview["architect_handoff"],
        "handoff_digest": preview["architect_handoff_digest"],
    }
    builder = {
        "handoff": preview["builder_handoff"],
        "handoff_digest": preview["builder_handoff_digest"],
        "workflow": preview["builder_handoff"]["workflow"],
        "workflow_digest": preview["workflow_digest"],
    }

    set_state(STATE_EXECUTING)
    journal("executing", workflow_digest=preview["workflow_digest"])
    workflow = builder["workflow"]
    try:
        workflow_result, workflow_exit = runner(workflow)
    except RepositoryBaselineError as exc:
        raise RoleWorkflowPolicyError(str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 — map to infrastructure
        raise RoleWorkflowInfrastructureError(
            f"Workflow runner failed: {exc}"
        ) from exc

    _atomic_json_exclusive(
        run_dir / "builder" / "workflow-result.json", workflow_result
    )
    journal(
        "execution_complete",
        workflow_success=bool(workflow_result.get("workflow_success")),
        terminal_outcome=workflow_result.get("terminal_outcome"),
        workflow_exit=workflow_exit,
    )

    head_after = capture_repository_baseline(root)["head"]

    set_state(STATE_REVIEWING)
    reviewer_input = {
        "request_digest": preview["request_digest"],
        "context_digest": preview["context_digest"],
        "architect_handoff_digest": preview["architect_handoff_digest"],
        "builder_handoff_digest": preview["builder_handoff_digest"],
        "workflow_digest": preview["workflow_digest"],
        "proposal_preview_digest": preview["proposal_preview_digest"],
        "approval_digest": approval["artifact_digest"],
        "workflow_result_digest": digest_value(workflow_result),
        "repository_head_before": preview["repository_head"],
        "repository_head_after": head_after,
    }
    _atomic_json_exclusive(run_dir / "reviewer" / "input.json", reviewer_input)

    # Reviewer always runs so failures get a factual verdict path; if execution
    # already failed, reviewer still may not accept (enforced in run_reviewer).
    # When the optional reviewer provider fails after execution completed,
    # preserve all successful execution evidence and return a structured
    # partial-finalization result (never empty stdout / never roll back).
    try:
        reviewer = run_reviewer(
            request=request,
            context=context,
            architect=architect,
            builder=builder,
            proposal_preview=preview["proposal_preview"],
            approval=approval,
            workflow_result=workflow_result,
            repository_head_before=preview["repository_head"],
            repository_head_after=head_after,
            gateway=selected_gateway,
        )
    except RoleWorkflowInfrastructureError as exc:
        return _finalize_reviewer_infrastructure_failure(
            preview=preview,
            approval=approval,
            request=request,
            root=root,
            run_dir=run_dir,
            workflow_result=workflow_result,
            workflow_exit=workflow_exit,
            head_after=head_after,
            states=states,
            set_state=set_state,
            journal=journal,
            failure=exc,
        )

    _atomic_json_exclusive(run_dir / "reviewer" / "handoff.json", reviewer["handoff"])
    journal(
        "reviewer_complete",
        reviewer_handoff_digest=reviewer["handoff_digest"],
        verdict=reviewer["handoff"]["verdict"],
        provider_id=reviewer["provider_id"],
    )

    set_state(STATE_FINALIZING)
    provider_calls = {
        "architect": 1,
        "builder": 1,
        "reviewer": 1,
        "total": 3,
        "maximum": 3,
    }
    # Aggregate only factual role results available on this path.
    usage = _aggregate_provider_usage(
        [
            preview.get("provider_usage") or {"available": False, "usage": None},
            reviewer["provider_usage"],
        ]
    )

    workflow_success = bool(workflow_result.get("workflow_success"))
    reviewer_accepted = reviewer["handoff"]["verdict"] == VERDICT_ACCEPTED
    final_success = workflow_success and reviewer_accepted and workflow_exit == EXIT_SUCCESS

    if final_success:
        terminal_state = STATE_DONE_SUCCESS
        exit_code = EXIT_SUCCESS
    elif workflow_exit == EXIT_POLICY_STOP:
        terminal_state = STATE_POLICY_STOP
        exit_code = EXIT_POLICY
    elif not workflow_success or not reviewer_accepted:
        terminal_state = STATE_ACCEPTANCE_FAILED
        exit_code = EXIT_ACCEPTANCE_FAILED
    else:
        terminal_state = STATE_ABORTED
        exit_code = EXIT_INFRA

    digests = {
        "request_digest": preview["request_digest"],
        "context_digest": preview["context_digest"],
        "architect_handoff_digest": preview["architect_handoff_digest"],
        "builder_handoff_digest": preview["builder_handoff_digest"],
        "workflow_digest": preview["workflow_digest"],
        "proposal_preview_digest": preview["proposal_preview_digest"],
        "role_preview_digest": preview["artifact_digest"],
        "approval_digest": approval["artifact_digest"],
        "workflow_result_digest": digest_value(workflow_result),
        "reviewer_handoff_digest": reviewer["handoff_digest"],
    }

    result = {
        "schema_version": SCHEMA_VERSION,
        "record_type": RESULT_RECORD_TYPE,
        "run_id": request["run_id"],
        "success": final_success,
        "state": terminal_state,
        "states": list(states) + [terminal_state],
        "exit_code": exit_code,
        "repository_root": str(root),
        "repository_head_before": preview["repository_head"],
        "repository_head_after": head_after,
        "role_order": list(ROLE_ORDER),
        "workflow_success": workflow_success,
        "workflow_terminal_outcome": workflow_result.get("terminal_outcome"),
        "workflow_exit_code": workflow_exit,
        "execution_complete": True,
        "reviewer_status": REVIEWER_STATUS_COMPLETE,
        "reviewer_failure": None,
        "reviewer_verdict": reviewer["handoff"]["verdict"],
        "reviewer_findings": reviewer["handoff"]["findings"],
        "workflow_result": workflow_result,
        "architect_handoff_digest": digests["architect_handoff_digest"],
        "builder_handoff_digest": digests["builder_handoff_digest"],
        "reviewer_handoff_digest": digests["reviewer_handoff_digest"],
        "digests": digests,
        "provider_calls": provider_calls,
        "provider_usage": usage,
        "evidence_dir": str(run_dir),
        "step_capsules": [
            step.get("capsule_dir")
            for step in (workflow_result.get("steps") or [])
            if isinstance(step, dict) and step.get("capsule_dir")
        ],
        "artifact_digest": "",
    }
    digest_payload = {
        key: value for key, value in result.items() if key != "artifact_digest"
    }
    result["artifact_digest"] = digest_value(digest_payload)

    set_state(terminal_state, result_digest=result["artifact_digest"])
    _atomic_json_exclusive(run_dir / "result.json", result)
    _update_role_digest_md(
        run_dir=run_dir,
        digests=digests,
        result=result,
        terminal_state=terminal_state,
        final_success=final_success,
    )

    journal(
        "finalized",
        success=final_success,
        state=terminal_state,
        exit_code=exit_code,
        result_digest=result["artifact_digest"],
        reviewer_status=REVIEWER_STATUS_COMPLETE,
    )
    return result, exit_code


def _update_role_digest_md(
    *,
    run_dir: Path,
    digests: dict[str, Any],
    result: dict[str, Any],
    terminal_state: str,
    final_success: bool,
) -> None:
    """Append final digests to digest.md when not already finalized."""
    digest_path = run_dir / "digest.md"
    final_digest_md = (
        digest_path.read_text(encoding="utf-8")
        if digest_path.is_file()
        else "# Role workflow digest chain\n\n"
    )
    if "approval_digest" not in final_digest_md:
        reviewer_handoff = digests.get("reviewer_handoff_digest")
        final_digest_md = final_digest_md.rstrip() + (
            f"\n- approval_digest: `{digests['approval_digest']}`\n"
            f"- workflow_result_digest: `{digests['workflow_result_digest']}`\n"
            f"- reviewer_handoff_digest: `{reviewer_handoff}`\n"
            f"- result_digest: `{result['artifact_digest']}`\n"
            f"- final_state: `{terminal_state}`\n"
            f"- success: `{str(final_success).lower()}`\n"
        )
        temporary = digest_path.with_suffix(".md.tmp")
        temporary.write_text(final_digest_md, encoding="utf-8")
        os.replace(temporary, digest_path)


def _finalize_reviewer_infrastructure_failure(
    *,
    preview: dict[str, Any],
    approval: dict[str, Any],
    request: dict[str, Any],
    root: Path,
    run_dir: Path,
    workflow_result: dict[str, Any],
    workflow_exit: int,
    head_after: str,
    states: list[str],
    set_state: Callable[..., None],
    journal: Callable[..., None],
    failure: RoleWorkflowInfrastructureError,
) -> tuple[dict[str, Any], int]:
    """Preserve successful execution evidence when the optional reviewer fails.

    Does not re-run tasks, roll back product changes, or claim review success.
    Returns a non-empty structured result with EXIT_INFRA for compatibility.
    """
    message = _bounded_failure_message(failure)
    exit_code = getattr(failure, "exit_code", EXIT_INFRA)
    if not isinstance(exit_code, int):
        exit_code = EXIT_INFRA
    terminal_state = STATE_REVIEW_INCOMPLETE
    workflow_success = bool(workflow_result.get("workflow_success"))

    failure_record = {
        "schema_version": SCHEMA_VERSION,
        "record_type": "workbench_reviewer_failure",
        "run_id": request["run_id"],
        "category": "infrastructure",
        "exception_type": type(failure).__name__,
        "message": message,
        "reviewer_status": REVIEWER_STATUS_INCOMPLETE,
        "execution_complete": True,
        "workflow_success": workflow_success,
        "workflow_exit_code": workflow_exit,
        "workflow_result_digest": digest_value(workflow_result),
        "repository_head_before": preview["repository_head"],
        "repository_head_after": head_after,
    }
    failure_path = run_dir / "reviewer" / "failure.json"
    if not failure_path.exists():
        _atomic_json_exclusive(failure_path, failure_record)

    journal(
        "reviewer_incomplete",
        category="infrastructure",
        message=message,
        workflow_success=workflow_success,
        workflow_exit=workflow_exit,
    )

    set_state(STATE_FINALIZING)
    provider_calls = {
        "architect": 1,
        "builder": 1,
        "reviewer": 0,
        "total": 2,
        "maximum": 3,
    }
    usage = _aggregate_provider_usage(
        [preview.get("provider_usage") or {"available": False, "usage": None}]
    )
    digests = {
        "request_digest": preview["request_digest"],
        "context_digest": preview["context_digest"],
        "architect_handoff_digest": preview["architect_handoff_digest"],
        "builder_handoff_digest": preview["builder_handoff_digest"],
        "workflow_digest": preview["workflow_digest"],
        "proposal_preview_digest": preview["proposal_preview_digest"],
        "role_preview_digest": preview["artifact_digest"],
        "approval_digest": approval["artifact_digest"],
        "workflow_result_digest": digest_value(workflow_result),
        "reviewer_handoff_digest": None,
    }

    # Overall success requires a complete accepted review. Execution facts remain
    # truthful: workflow_success is independent of reviewer completeness.
    result = {
        "schema_version": SCHEMA_VERSION,
        "record_type": RESULT_RECORD_TYPE,
        "run_id": request["run_id"],
        "success": False,
        "state": terminal_state,
        "states": list(states) + [terminal_state],
        "exit_code": exit_code,
        "repository_root": str(root),
        "repository_head_before": preview["repository_head"],
        "repository_head_after": head_after,
        "role_order": list(ROLE_ORDER),
        "workflow_success": workflow_success,
        "workflow_terminal_outcome": workflow_result.get("terminal_outcome"),
        "workflow_exit_code": workflow_exit,
        "execution_complete": True,
        "reviewer_status": REVIEWER_STATUS_INCOMPLETE,
        "reviewer_failure": {
            "category": "infrastructure",
            "message": message,
        },
        "reviewer_verdict": None,
        "reviewer_findings": [],
        "workflow_result": workflow_result,
        "architect_handoff_digest": digests["architect_handoff_digest"],
        "builder_handoff_digest": digests["builder_handoff_digest"],
        "reviewer_handoff_digest": None,
        "digests": digests,
        "provider_calls": provider_calls,
        "provider_usage": usage,
        "evidence_dir": str(run_dir),
        "step_capsules": [
            step.get("capsule_dir")
            for step in (workflow_result.get("steps") or [])
            if isinstance(step, dict) and step.get("capsule_dir")
        ],
        "artifact_digest": "",
    }
    digest_payload = {
        key: value for key, value in result.items() if key != "artifact_digest"
    }
    result["artifact_digest"] = digest_value(digest_payload)

    set_state(terminal_state, result_digest=result["artifact_digest"])
    _atomic_json_exclusive(run_dir / "result.json", result)
    _update_role_digest_md(
        run_dir=run_dir,
        digests=digests,
        result=result,
        terminal_state=terminal_state,
        final_success=False,
    )
    journal(
        "finalized",
        success=False,
        state=terminal_state,
        exit_code=exit_code,
        result_digest=result["artifact_digest"],
        reviewer_status=REVIEWER_STATUS_INCOMPLETE,
    )
    return result, exit_code


def _error_record(category: str, exc: BaseException) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": ERROR_RECORD_TYPE,
        "error_category": category,
        "exception_type": type(exc).__name__,
        "message": str(exc),
    }


def _print_json(value: Any) -> None:
    sys.stdout.write(_canonical_bytes(value).decode("utf-8") + "\n")


def run_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ai_role_workflow",
        description="Bounded architect/builder/reviewer role workflows.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    preview_parser = sub.add_parser("preview", help="Produce a non-mutating role preview.")
    preview_parser.add_argument("request", help="Request JSON path or '-' for stdin.")

    run_parser = sub.add_parser(
        "run",
        help="Execute an approved role workflow preview.",
    )
    run_parser.add_argument("preview", help="Role preview JSON path or '-' for stdin.")
    run_parser.add_argument("approval", help="Approval JSON path or '-' for stdin.")

    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = exc.code
        if code is None:
            return EXIT_SUCCESS
        if isinstance(code, int):
            return code
        return EXIT_INVALID
    try:
        if args.command == "preview":
            raw = load_json_strict(args.request)
            result, code = preview_role_workflow(raw)
            _print_json(result)
            return code
        if args.command == "run":
            # When both inputs are '-', stdin cannot supply two documents.
            if args.preview == "-" and args.approval == "-":
                raise RoleWorkflowError(
                    "Cannot read both preview and approval from stdin; "
                    "provide at least one as a file path."
                )
            raw_preview = load_json_strict(args.preview)
            raw_approval = load_json_strict(args.approval)
            result, code = run_role_workflow(raw_preview, raw_approval)
            _print_json(result)
            return code
        raise RoleWorkflowError(f"Unknown command: {args.command}")
    except RoleWorkflowError as exc:
        print(_canonical_bytes(_error_record("invalid_input", exc)).decode("utf-8"), file=sys.stderr)
        return EXIT_INVALID
    except (RoleWorkflowPolicyError, RepositoryBaselineError) as exc:
        print(_canonical_bytes(_error_record("policy_stop", exc)).decode("utf-8"), file=sys.stderr)
        return EXIT_POLICY
    except RoleWorkflowInfrastructureError as exc:
        print(
            _canonical_bytes(_error_record("infrastructure", exc)).decode("utf-8"),
            file=sys.stderr,
        )
        return getattr(exc, "exit_code", EXIT_INFRA)
    except ProviderGatewayError as exc:
        print(
            _canonical_bytes(_error_record("provider_error", exc)).decode("utf-8"),
            file=sys.stderr,
        )
        return EXIT_INFRA
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        WorkflowContractError,
        ProposalApprovalError,
        ProviderContractError,
        ContextInputError,
    ) as exc:
        print(_canonical_bytes(_error_record("invalid_input", exc)).decode("utf-8"), file=sys.stderr)
        return EXIT_INVALID
    except ContextPolicyStop as exc:
        print(_canonical_bytes(_error_record("policy_stop", exc)).decode("utf-8"), file=sys.stderr)
        return EXIT_POLICY


def main(argv: list[str] | None = None) -> int:
    return run_cli(argv)


if __name__ == "__main__":
    raise SystemExit(main())
