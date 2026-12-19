#!/usr/bin/env python3
"""Bounded operational coordination over isolated workflows.

Coordinates 2–3 canonical bounded workflows under explicit concurrency budgets,
digest-bound human approval, optional execution-window timing, isolated
branch/worktree ownership, factual acceptance/proof via the existing workflow
runner, and non-mutating conflict-readiness analysis.

This module coordinates existing capabilities. It is not a second workflow
executor, TaskSpec runner, worktree manager, approval system, proof verifier,
scheduler, daemon, swarm, or automatic merge engine.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import threading
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from ai_proposal_approval import (
    APPROVAL_POLICY,
    APPROVAL_RECORD_TYPE,
    PREVIEW_POLICY,
    ProposalApprovalError,
    _edit_summary,
    classify_risk,
)
from ai_task_runner import (
    RepositoryBaselineError,
    TaskSpecContractError,
    capture_repository_baseline,
    capture_worktree_changed_paths,
)
from ai_workflow_runner import (
    EXIT_EXECUTION_ERROR,
    EXIT_INVALID_INPUT,
    EXIT_POLICY_STOP,
    EXIT_STEP_FAILED,
    EXIT_SUCCESS,
    WorkflowContractError,
    run_workflow,
    validate_workflow,
)


SCHEMA_VERSION = 1
REQUEST_RECORD_TYPE = "workbench_bounded_operation_request"
PLAN_RECORD_TYPE = "workbench_bounded_operation_plan"
PREVIEW_RECORD_TYPE = "workbench_bounded_operation_preview"
RESULT_RECORD_TYPE = "workbench_bounded_operation_result"
STATE_RECORD_TYPE = "workbench_bounded_operation_state"
ERROR_RECORD_TYPE = "workbench_bounded_operation_error"
OWNERSHIP_RECORD_TYPE = "workbench_bounded_operation_job_ownership"

HARD_CONCURRENCY_CEILING = 2
MIN_JOBS = 2
MAX_JOBS = 3
MAX_OPERATION_ID_CHARS = 64
SAFE_ID = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
HEX_DIGEST_LENGTH = 64
MAX_ARTIFACT_BYTES = 512 * 1024
MAX_WINDOW_DURATION = timedelta(hours=24)
EVIDENCE_RELATIVE_ROOT = Path(".workbench") / "operations"
RFC3339_UTC = re.compile(
    r"\A\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z\Z"
)

# Preview-path states
STATE_RECEIVED = "RECEIVED"
STATE_VALIDATING = "VALIDATING"
STATE_PLANNING = "PLANNING"
STATE_PREVIEW_READY = "PREVIEW_READY"

# Run-path states
STATE_PREVIEW_VALIDATING = "PREVIEW_VALIDATING"
STATE_APPROVAL_VALIDATING = "APPROVAL_VALIDATING"
STATE_TIMING_VALIDATING = "TIMING_VALIDATING"
STATE_ISOLATING = "ISOLATING"
STATE_EXECUTING = "EXECUTING"
STATE_ANALYZING_CONFLICT_READINESS = "ANALYZING_CONFLICT_READINESS"
STATE_FINALIZING = "FINALIZING"
STATE_DONE_SUCCESS = "DONE_SUCCESS"
STATE_ACCEPTANCE_FAILED = "ACCEPTANCE_FAILED"
STATE_POLICY_STOP = "POLICY_STOP"
STATE_ABORTED = "ABORTED"

EXIT_ACCEPTANCE_FAILED = EXIT_STEP_FAILED  # 1
EXIT_INVALID = EXIT_INVALID_INPUT  # 2
EXIT_POLICY = EXIT_POLICY_STOP  # 3
EXIT_INFRA = EXIT_EXECUTION_ERROR  # 4

JOB_STATUS_SUCCEEDED = "succeeded"
JOB_STATUS_ACCEPTANCE_FAILED = "acceptance_failed"
JOB_STATUS_POLICY_STOP = "policy_stop"
JOB_STATUS_INFRASTRUCTURE_FAILED = "infrastructure_failed"
JOB_STATUS_NOT_STARTED = "not_started_due_to_prior_failure"

READINESS_READY = "ready_for_human_integration_review"
READINESS_PATH_OVERLAP = "actual_path_overlap_review_required"
READINESS_EXEC_FAILURE = "execution_failure_review_required"
READINESS_INCONCLUSIVE = "analysis_inconclusive"

RISK_RANK = {"low": 0, "medium": 1, "high": 2}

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
        "cron",
        "crontab",
        "recurrence",
        "recurring",
        "schedule",
        "daemon",
        "systemd",
        "timer",
        "merge",
        "auto_merge",
        "automatic_merge",
        "cleanup",
        "auto_cleanup",
        "automatic_cleanup",
        "force",
        "force_push",
        "rebase",
        "cherry_pick",
        "cherry-pick",
        # Caller-owned isolation surfaces (blocked at request/job exact-key
        # boundaries; not scanned inside lawful baseline/ownership records).
        "branch_name",
        "worktree_path",
        "worktree_paths",
    }
)

# Explicit caller isolation fields rejected on request/job objects only.
CALLER_ISOLATION_KEYS = frozenset(
    {
        "branch",
        "branches",
        "branch_name",
        "worktree",
        "worktrees",
        "worktree_path",
        "worktree_paths",
    }
)

REQUEST_KEYS = frozenset(
    {
        "schema_version",
        "record_type",
        "operation_id",
        "repository_root",
        "max_concurrency",
        "timing",
        "jobs",
    }
)
JOB_KEYS = frozenset({"job_id", "workflow"})
TIMING_IMMEDIATE_KEYS = frozenset({"mode"})
TIMING_WINDOW_KEYS = frozenset({"mode", "not_before", "expires_at"})

WorkflowRunner = Callable[..., tuple[dict[str, Any], int]]
WorktreeCreator = Callable[[Path, str, str, str], None]
ClockFn = Callable[[], datetime]


class BoundedOperationError(ValueError):
    """Malformed request, preview, or contract failure (exit 2)."""


class BoundedOperationPolicyError(RuntimeError):
    """Approval, timing, HEAD drift, or declared-overlap stop (exit 3)."""


class BoundedOperationInfrastructureError(RuntimeError):
    """Isolation or execution infrastructure failure (exit 4)."""


# ---------------------------------------------------------------------------
# Canonical JSON / digests / evidence helpers
# ---------------------------------------------------------------------------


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
            raise BoundedOperationError(f"Duplicate JSON field is not allowed: {key}.")
        result[key] = item
    return result


def load_json_strict(path_value: str) -> Any:
    """Load one JSON value from a path or stdin ('-'). Rejects duplicate keys."""
    if path_value == "-":
        text = sys.stdin.read()
        if not text.strip():
            raise BoundedOperationError("stdin input must not be empty.")
        return json.loads(text, object_pairs_hook=_reject_duplicates)
    path = Path(path_value).expanduser()
    if not path.is_file():
        raise BoundedOperationError(f"Input file does not exist: {path_value}")
    with path.open(encoding="utf-8") as source:
        return json.load(source, object_pairs_hook=_reject_duplicates)


def _assert_no_forbidden_keys(
    mapping: Mapping[str, Any],
    *,
    context: str,
    skip_keys: set[str] | None = None,
) -> None:
    """Reject smuggled authority keys; optionally skip subtrees (e.g. workflows).

    Canonical TaskSpec/workflow trees are validated by existing exact-key
    contracts and may lawfully contain fields such as acceptance argv.
    """
    skip = skip_keys or set()
    forbidden = sorted(set(mapping) & FORBIDDEN_AUTHORITY_KEYS)
    if forbidden:
        raise BoundedOperationError(
            f"{context} contains forbidden authority keys: {forbidden}."
        )
    for key, value in mapping.items():
        if key in skip:
            continue
        if isinstance(value, dict):
            _assert_no_forbidden_keys(value, context=f"{context}.{key}")
        elif isinstance(value, list):
            for index, item in enumerate(value):
                if isinstance(item, dict):
                    _assert_no_forbidden_keys(
                        item, context=f"{context}.{key}[{index}]"
                    )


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
        raise BoundedOperationError(f"{context} is invalid: {'; '.join(parts)}.")


def _require_safe_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not SAFE_ID.fullmatch(value) or value in {".", ".."}:
        raise BoundedOperationError(
            f"{field} must be a bounded safe identifier "
            f"(1–64 chars, alphanumeric/._-)."
        )
    return value


def _require_absolute_existing_git_root(value: Any) -> Path:
    if not isinstance(value, str) or not value:
        raise BoundedOperationError("repository_root must be a non-empty string.")
    path = Path(value)
    if not path.is_absolute():
        raise BoundedOperationError("repository_root must be an absolute path.")
    resolved = path.resolve()
    if not resolved.is_dir():
        raise BoundedOperationError(f"repository_root does not exist: {value}")
    try:
        baseline = capture_repository_baseline(resolved)
    except (RepositoryBaselineError, OSError, ValueError) as exc:
        raise BoundedOperationError(
            f"repository_root is not a valid Git repository: {exc}"
        ) from exc
    if baseline.get("repository_root") != str(resolved):
        raise BoundedOperationError(
            "repository_root must resolve to the Git repository top-level."
        )
    return resolved


def _validate_digest(value: Any, name: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != HEX_DIGEST_LENGTH
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise BoundedOperationError(f"{name} must be a lowercase SHA-256 digest.")
    return value


def evidence_directory(workbench_root: Path, operation_id: str) -> Path:
    return workbench_root.resolve() / EVIDENCE_RELATIVE_ROOT / operation_id


def _create_evidence_dir(path: Path) -> None:
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    try:
        path.mkdir(mode=0o755, parents=False, exist_ok=False)
    except FileExistsError as exc:
        raise BoundedOperationError(
            f"Duplicate operation_id: evidence directory already exists at {path}."
        ) from exc


def _atomic_json_exclusive(path: Path, value: Any) -> None:
    if path.exists() or path.is_symlink():
        raise BoundedOperationError(f"Evidence artifact already exists: {path.name}.")
    payload = _canonical_bytes(value) + b"\n"
    if len(payload) > MAX_ARTIFACT_BYTES:
        raise BoundedOperationError("Evidence artifact exceeds configured size budget.")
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
        raise BoundedOperationError(f"Evidence artifact already exists: {path.name}.")
    payload = text.encode("utf-8")
    if len(payload) > MAX_ARTIFACT_BYTES:
        raise BoundedOperationError("Evidence artifact exceeds configured size budget.")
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


# ---------------------------------------------------------------------------
# Timing
# ---------------------------------------------------------------------------


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def format_utc(value: datetime) -> str:
    if value.tzinfo is None:
        raise BoundedOperationError("Timestamp must be timezone-aware.")
    return (
        value.astimezone(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def parse_utc_rfc3339(value: Any, *, field: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise BoundedOperationError(f"{field} must be a non-empty UTC RFC3339 string.")
    if not RFC3339_UTC.fullmatch(value):
        raise BoundedOperationError(
            f"{field} must be exact UTC RFC3339 ending with Z "
            f"(no local timezone offsets)."
        )
    try:
        if "." in value:
            parsed = datetime.fromisoformat(value[:-1] + "+00:00")
        else:
            parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise BoundedOperationError(f"{field} is not a valid UTC RFC3339 timestamp.") from exc
    if parsed.tzinfo is None:
        raise BoundedOperationError(f"{field} must include an explicit UTC timezone.")
    return parsed.astimezone(timezone.utc)


def validate_timing(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise BoundedOperationError("timing must be an object.")
    _assert_no_forbidden_keys(value, context="timing")
    mode = value.get("mode")
    if mode == "immediate":
        _exact_keys(
            value,
            required=set(TIMING_IMMEDIATE_KEYS),
            allowed=set(TIMING_IMMEDIATE_KEYS),
            context="timing",
        )
        return {"mode": "immediate"}
    if mode == "window":
        _exact_keys(
            value,
            required=set(TIMING_WINDOW_KEYS),
            allowed=set(TIMING_WINDOW_KEYS),
            context="timing",
        )
        not_before = parse_utc_rfc3339(value["not_before"], field="timing.not_before")
        expires_at = parse_utc_rfc3339(value["expires_at"], field="timing.expires_at")
        if not_before >= expires_at:
            raise BoundedOperationError(
                "timing.not_before must be strictly earlier than timing.expires_at."
            )
        if expires_at - not_before > MAX_WINDOW_DURATION:
            raise BoundedOperationError(
                "timing window duration must not exceed 24 hours."
            )
        return {
            "mode": "window",
            "not_before": format_utc(not_before),
            "expires_at": format_utc(expires_at),
        }
    raise BoundedOperationError("timing.mode must be 'immediate' or 'window'.")


def evaluate_timing_gate(
    timing: dict[str, Any], *, now: datetime
) -> tuple[bool, str | None]:
    """Return (allowed, policy_message)."""
    if timing["mode"] == "immediate":
        return True, None
    not_before = parse_utc_rfc3339(timing["not_before"], field="timing.not_before")
    expires_at = parse_utc_rfc3339(timing["expires_at"], field="timing.expires_at")
    current = now.astimezone(timezone.utc)
    if current < not_before:
        return False, (
            f"TIMING_GATE: current time {format_utc(current)} is before "
            f"not_before {timing['not_before']}."
        )
    if current > expires_at:
        return False, (
            f"TIMING_GATE: current time {format_utc(current)} is after "
            f"expires_at {timing['expires_at']}."
        )
    return True, None


# ---------------------------------------------------------------------------
# Request validation
# ---------------------------------------------------------------------------


def _workflow_repository_root(workflow: dict[str, Any]) -> str:
    return str(
        Path(workflow["steps"][0]["task_spec"]["repository"]["root"])
        .expanduser()
        .resolve()
    )


def _workflow_created_from_head(workflow: dict[str, Any]) -> str:
    return workflow["steps"][0]["task_spec"]["repository"]["created_from_head"]


def _workflow_declared_targets(workflow: dict[str, Any]) -> list[str]:
    return [step["task_spec"]["target_file"] for step in workflow["steps"]]


def _workflow_task_ids(workflow: dict[str, Any]) -> list[str]:
    return [step["task_spec"]["task_id"] for step in workflow["steps"]]


def validate_operation_request(value: Any) -> dict[str, Any]:
    """Strict validation of one workbench_bounded_operation_request."""
    if isinstance(value, list):
        raise BoundedOperationError(
            "Operation request must be a single JSON object, not an array."
        )
    if not isinstance(value, dict):
        raise BoundedOperationError("Operation request must be a JSON object.")

    _assert_no_forbidden_keys(value, context="request", skip_keys={"jobs"})
    isolation_smuggled = sorted(set(value) & CALLER_ISOLATION_KEYS)
    if isolation_smuggled:
        raise BoundedOperationError(
            f"request contains forbidden caller isolation keys: {isolation_smuggled}."
        )
    _exact_keys(
        value,
        required=set(REQUEST_KEYS),
        allowed=set(REQUEST_KEYS),
        context="request",
    )

    schema_version = value["schema_version"]
    if type(schema_version) is not int or schema_version != SCHEMA_VERSION:
        raise BoundedOperationError("Unsupported operation request schema_version.")
    if value["record_type"] != REQUEST_RECORD_TYPE:
        raise BoundedOperationError("Unsupported operation request record_type.")

    operation_id = _require_safe_id(value["operation_id"], "operation_id")
    repository_root = _require_absolute_existing_git_root(value["repository_root"])

    max_concurrency = value["max_concurrency"]
    if type(max_concurrency) is bool or type(max_concurrency) is not int:
        raise BoundedOperationError(
            "max_concurrency must be a real integer (bool rejected)."
        )
    if max_concurrency < 1:
        raise BoundedOperationError("max_concurrency must be at least 1.")
    if max_concurrency > HARD_CONCURRENCY_CEILING:
        raise BoundedOperationError(
            f"max_concurrency must not exceed the hard ceiling "
            f"of {HARD_CONCURRENCY_CEILING}."
        )

    timing = validate_timing(value["timing"])

    jobs = value["jobs"]
    if not isinstance(jobs, list) or not MIN_JOBS <= len(jobs) <= MAX_JOBS:
        raise BoundedOperationError(
            f"Operation request must contain exactly {MIN_JOBS} or {MAX_JOBS} jobs."
        )
    if max_concurrency > len(jobs):
        raise BoundedOperationError(
            "max_concurrency cannot exceed the number of jobs."
        )

    job_ids: set[str] = set()
    workflow_ids: set[str] = set()
    task_ids: set[str] = set()
    declared_targets: dict[str, str] = {}
    normalized_jobs: list[dict[str, Any]] = []

    for index, job in enumerate(jobs, start=1):
        context = f"jobs[{index}]"
        if not isinstance(job, dict):
            raise BoundedOperationError(f"{context} must be an object.")
        # Job may only carry job_id + workflow; skip deep-scan of workflow body.
        _assert_no_forbidden_keys(job, context=context, skip_keys={"workflow"})
        isolation_smuggled = sorted(set(job) & CALLER_ISOLATION_KEYS)
        if isolation_smuggled:
            raise BoundedOperationError(
                f"{context} contains forbidden caller isolation keys: "
                f"{isolation_smuggled}."
            )
        _exact_keys(
            job,
            required=set(JOB_KEYS),
            allowed=set(JOB_KEYS),
            context=context,
        )
        job_id = _require_safe_id(job["job_id"], f"{context}.job_id")
        if job_id in job_ids:
            raise BoundedOperationError("job_id values must be unique across the operation.")
        job_ids.add(job_id)

        workflow = job["workflow"]
        if not isinstance(workflow, dict):
            raise BoundedOperationError(f"{context}.workflow must be an object.")
        # Canonical workflow/TaskSpec exact-key validators reject unknown keys.
        # Still reject smuggled scheduler/merge/branch authority at workflow root.
        workflow_root_forbidden = sorted(
            set(workflow) & FORBIDDEN_AUTHORITY_KEYS
        )
        if workflow_root_forbidden:
            raise BoundedOperationError(
                f"{context}.workflow contains forbidden authority keys: "
                f"{workflow_root_forbidden}."
            )
        try:
            # Integer schema_version enforcement before validate_workflow.
            if type(workflow.get("schema_version")) is not int:
                raise WorkflowContractError("Workflow schema_version must be an integer.")
            steps = workflow.get("steps")
            if isinstance(steps, list):
                for step_index, step in enumerate(steps, start=1):
                    if isinstance(step, dict) and isinstance(step.get("task_spec"), dict):
                        if type(step["task_spec"].get("schema_version")) is not int:
                            raise WorkflowContractError(
                                f"Workflow step {step_index} TaskSpec schema_version "
                                "must be an integer."
                            )
            validate_workflow(workflow)
        except (WorkflowContractError, TaskSpecContractError) as exc:
            raise BoundedOperationError(
                f"{context}.workflow is not a canonical bounded workflow: {exc}"
            ) from exc

        workflow_id = workflow["workflow_id"]
        if not isinstance(workflow_id, str) or not workflow_id:
            raise BoundedOperationError(f"{context}.workflow.workflow_id is invalid.")
        if workflow_id in workflow_ids:
            raise BoundedOperationError(
                "workflow_id values must be unique across the operation."
            )
        workflow_ids.add(workflow_id)

        wf_root = _workflow_repository_root(workflow)
        if wf_root != str(repository_root):
            raise BoundedOperationError(
                f"{context}.workflow repository root must match operation "
                f"repository_root exactly."
            )

        for task_id in _workflow_task_ids(workflow):
            if task_id in task_ids:
                raise BoundedOperationError(
                    "TaskSpec task_id values must be unique across the whole operation."
                )
            task_ids.add(task_id)

        for target in _workflow_declared_targets(workflow):
            if target.startswith(".workbench/operations/"):
                raise BoundedOperationPolicyError(
                    f"{context} targets operation evidence path {target!r}."
                )
            if target in declared_targets:
                raise BoundedOperationPolicyError(
                    f"Declared target-path overlap: {target!r} is owned by both "
                    f"{declared_targets[target]!r} and {job_id!r}."
                )
            declared_targets[target] = job_id

        normalized_jobs.append(
            {
                "job_id": job_id,
                "workflow": json.loads(_canonical_bytes(workflow).decode("utf-8")),
            }
        )

    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": REQUEST_RECORD_TYPE,
        "operation_id": operation_id,
        "repository_root": str(repository_root),
        "max_concurrency": max_concurrency,
        "timing": timing,
        "jobs": normalized_jobs,
    }


# ---------------------------------------------------------------------------
# Isolation ownership (deterministic, caller cannot supply branch/worktree)
# ---------------------------------------------------------------------------


def derive_job_ownership(
    *,
    operation_id: str,
    job_id: str,
    base_head: str,
    repository_root: Path,
) -> dict[str, Any]:
    """Derive deterministic isolated branch/worktree ownership for one job."""
    branch = f"operations/{operation_id}/{job_id}"
    worktree_root = (
        repository_root.parent / f".{repository_root.name}-worktrees" / operation_id
    )
    worktree_path = worktree_root / job_id
    ownership = {
        "schema_version": SCHEMA_VERSION,
        "record_type": OWNERSHIP_RECORD_TYPE,
        "operation_id": operation_id,
        "job_id": job_id,
        "base_head": base_head,
        "branch": branch,
        "worktree_path": str(worktree_path),
        "worktree_root": str(worktree_root),
        "main_checkout_used": False,
        "automatic_cleanup": False,
        "automatic_merge": False,
    }
    ownership["ownership_digest"] = digest_value(
        {key: value for key, value in ownership.items() if key != "ownership_digest"}
    )
    return ownership


def _git(repository: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", *arguments],
        cwd=repository,
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise BoundedOperationInfrastructureError(
            result.stderr.strip() or f"git {' '.join(arguments)} failed"
        )
    return result.stdout.strip()


def _branch_exists(repository: Path, branch: str) -> bool:
    result = subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
        cwd=repository,
        check=False,
    )
    return result.returncode == 0


def default_create_worktree(
    repository: Path, branch: str, worktree_path: str, base_head: str
) -> None:
    path = Path(worktree_path)
    if path.exists() or path.is_symlink():
        raise BoundedOperationPolicyError(
            f"Pre-existing worktree path conflicts with ownership: {worktree_path}"
        )
    if _branch_exists(repository, branch):
        raise BoundedOperationPolicyError(
            f"Pre-existing branch conflicts with ownership: {branch}"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        _git(repository, "worktree", "add", "-b", branch, worktree_path, base_head)
    except BoundedOperationInfrastructureError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise BoundedOperationInfrastructureError(
            f"Unable to create isolated worktree: {exc}"
        ) from exc


def _rewrite_workflow_for_worktree(
    workflow: dict[str, Any], *, worktree_path: Path, base_head: str
) -> dict[str, Any]:
    rewritten = json.loads(_canonical_bytes(workflow).decode("utf-8"))
    root = str(worktree_path.resolve())
    for step in rewritten["steps"]:
        step["task_spec"]["repository"]["root"] = root
        step["task_spec"]["repository"]["created_from_head"] = base_head
    validate_workflow(rewritten)
    return rewritten


# ---------------------------------------------------------------------------
# Planning / preview
# ---------------------------------------------------------------------------


def _ordered_scope_for_operation(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    scope: list[dict[str, Any]] = []
    step_number = 0
    for job in jobs:
        workflow = job["workflow"]
        for step in workflow["steps"]:
            step_number += 1
            task = step["task_spec"]
            scope.append(
                {
                    "step": step_number,
                    "job_id": job["job_id"],
                    "task_id": task["task_id"],
                    "workflow_id": workflow["workflow_id"],
                    "target_path": task["target_file"],
                    "operation_type": task["edit"]["type"],
                    "verify_proof": step["verify_proof"],
                    "edit_summary": _edit_summary(task["edit"]),
                }
            )
    return scope


def _approval_ordered_scope(jobs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Scope shape compatible with existing bounded_proposal_approval."""
    scope: list[dict[str, Any]] = []
    step_number = 0
    for job in jobs:
        for step in job["workflow"]["steps"]:
            step_number += 1
            task = step["task_spec"]
            scope.append(
                {
                    "step": step_number,
                    "task_id": task["task_id"],
                    "target_path": task["target_file"],
                    "operation_type": task["edit"]["type"],
                    "verify_proof": step["verify_proof"],
                    "edit_summary": _edit_summary(task["edit"]),
                }
            )
    return scope


def _aggregate_risk(jobs: list[dict[str, Any]]) -> dict[str, Any]:
    factors: list[str] = []
    highest = "low"
    for job in jobs:
        risk = classify_risk(job["workflow"])
        if RISK_RANK.get(risk["level"], 0) > RISK_RANK.get(highest, 0):
            highest = risk["level"]
        for factor in risk["factors"]:
            factors.append(f"job {job['job_id']}: {factor}")
    if len(jobs) > 1:
        factors.append(f"operation coordinates {len(jobs)} isolated workflows")
    return {
        "level": highest,
        "factors": factors,
        "deterministic_classification_performed": True,
    }


def _build_plan(
    request: dict[str, Any],
    *,
    base_head: str,
) -> dict[str, Any]:
    jobs_plan: list[dict[str, Any]] = []
    for job in request["jobs"]:
        ownership = derive_job_ownership(
            operation_id=request["operation_id"],
            job_id=job["job_id"],
            base_head=base_head,
            repository_root=Path(request["repository_root"]),
        )
        workflow = job["workflow"]
        jobs_plan.append(
            {
                "job_id": job["job_id"],
                "workflow_id": workflow["workflow_id"],
                "workflow_digest": digest_value(workflow),
                "declared_targets": _workflow_declared_targets(workflow),
                "task_ids": _workflow_task_ids(workflow),
                "ownership": ownership,
            }
        )
    plan = {
        "schema_version": SCHEMA_VERSION,
        "record_type": PLAN_RECORD_TYPE,
        "operation_id": request["operation_id"],
        "repository_root": request["repository_root"],
        "base_head": base_head,
        "max_concurrency": request["max_concurrency"],
        "hard_concurrency_ceiling": HARD_CONCURRENCY_CEILING,
        "timing": request["timing"],
        "jobs": jobs_plan,
        "declared_path_overlap": False,
        "automatic_merge": False,
        "automatic_cleanup": False,
        "caller_branch_names_accepted": False,
        "caller_worktree_paths_accepted": False,
    }
    plan["operation_plan_digest"] = digest_value(
        {key: value for key, value in plan.items() if key != "operation_plan_digest"}
    )
    return plan


def _render_operation_preview(
    *,
    operation_id: str,
    request_digest: str,
    plan: dict[str, Any],
    baseline: dict[str, Any],
    scope: list[dict[str, Any]],
    risk: dict[str, Any],
    preview_digest: str,
) -> str:
    lines = [
        "== Bounded operation preview ==",
        f"operation_id={operation_id}",
        f"request_digest={request_digest}",
        f"operation_plan_digest={plan['operation_plan_digest']}",
        f"repository_root={baseline['repository_root']}",
        f"base_head={baseline['created_from_head']}",
        f"branch={baseline['branch']}",
        f"worktree_clean={str(baseline['clean']).lower()}",
        f"max_concurrency={plan['max_concurrency']}",
        f"hard_concurrency_ceiling={HARD_CONCURRENCY_CEILING}",
        f"timing_mode={plan['timing']['mode']}",
        f"jobs_total={len(plan['jobs'])}",
        f"declared_path_overlap={str(plan['declared_path_overlap']).lower()}",
        "automatic_merge=false",
        "automatic_cleanup=false",
    ]
    if plan["timing"]["mode"] == "window":
        lines.append(f"not_before={plan['timing']['not_before']}")
        lines.append(f"expires_at={plan['timing']['expires_at']}")
    for index, job in enumerate(plan["jobs"], start=1):
        ownership = job["ownership"]
        lines.extend(
            [
                f"job[{index}].job_id={job['job_id']}",
                f"job[{index}].workflow_id={job['workflow_id']}",
                f"job[{index}].workflow_digest={job['workflow_digest']}",
                f"job[{index}].branch={ownership['branch']}",
                f"job[{index}].worktree={ownership['worktree_path']}",
                f"job[{index}].targets={','.join(job['declared_targets'])}",
            ]
        )
    for item in scope:
        summary = item["edit_summary"]
        lines.extend(
            [
                f"step[{item['step']}].job_id={item['job_id']}",
                f"step[{item['step']}].task_id={item['task_id']}",
                f"step[{item['step']}].target={item['target_path']}",
                f"step[{item['step']}].operation={item['operation_type']}",
                (
                    f"step[{item['step']}].verify_proof="
                    f"{str(item['verify_proof']).lower()}"
                ),
                (
                    f"step[{item['step']}].old={summary['old_text_preview']!r} "
                    f"length={summary['old_text_length']} "
                    f"sha256={summary['old_text_sha256']}"
                ),
                (
                    f"step[{item['step']}].new={summary['new_text_preview']!r} "
                    f"length={summary['new_text_length']} "
                    f"sha256={summary['new_text_sha256']}"
                ),
            ]
        )
    lines.append(f"risk_level={risk['level']}")
    lines.extend(
        f"risk_factor[{index}]={factor}"
        for index, factor in enumerate(risk["factors"], 1)
    )
    lines.extend(
        [
            f"preview_digest={preview_digest}",
            "proposal does not equal approval",
            "approval does not equal execution",
            "no execution has occurred",
            "no automatic merge",
            "no automatic cleanup",
        ]
    )
    return "\n".join(lines)


def _git_branch(repository_root: Path) -> str:
    result = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
        cwd=repository_root,
        text=True,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise RepositoryBaselineError("Unable to read current Git branch.")
    return result.stdout.strip()


def _live_baseline(repository_root: Path) -> dict[str, Any]:
    baseline = capture_repository_baseline(repository_root)
    if baseline["status_short"]:
        raise RepositoryBaselineError(
            "DIRTY_REPOSITORY_BASELINE: bounded operation requires a clean worktree."
        )
    return {
        "repository_root": str(repository_root.resolve()),
        "created_from_head": baseline["head"],
        "branch": _git_branch(repository_root),
        "clean": True,
        "status_short": "",
    }


def build_operation_plan_and_preview(
    raw_request: Any,
    *,
    workbench_root: Path | None = None,
) -> tuple[dict[str, Any], dict[str, Any], int]:
    """Validate request, build plan, emit mutation-free preview + evidence."""
    states: list[str] = [STATE_RECEIVED]
    request = validate_operation_request(raw_request)
    states.append(STATE_VALIDATING)

    root = Path(request["repository_root"])
    evidence_root = (workbench_root or root).resolve()
    run_dir = evidence_directory(evidence_root, request["operation_id"])
    _create_evidence_dir(run_dir)
    (run_dir / "jobs").mkdir(mode=0o755)
    journal_path = run_dir / "journal.jsonl"
    state_path = run_dir / "state.json"

    def journal(event_type: str, **payload: Any) -> None:
        _append_journal(
            journal_path,
            {
                "event": event_type,
                "operation_id": request["operation_id"],
                **payload,
            },
        )

    def set_state(state: str, **extra: Any) -> None:
        states.append(state)
        record = {
            "schema_version": SCHEMA_VERSION,
            "record_type": STATE_RECORD_TYPE,
            "operation_id": request["operation_id"],
            "state": state,
            "states": list(states),
            **extra,
        }
        _write_state(state_path, record)

    _atomic_json_exclusive(run_dir / "request.json", request)
    request_digest = digest_value(request)
    journal("request_received", request_digest=request_digest)
    set_state(STATE_VALIDATING)

    # Capture HEAD and validate every workflow against that exact HEAD.
    baseline = _live_baseline(root)
    base_head = baseline["created_from_head"]
    for job in request["jobs"]:
        head = _workflow_created_from_head(job["workflow"])
        if head != base_head:
            raise BoundedOperationPolicyError(
                f"Job {job['job_id']}: workflow created_from_head does not match "
                f"live repository HEAD."
            )
    journal("head_captured", base_head=base_head)

    set_state(STATE_PLANNING)
    plan = _build_plan(request, base_head=base_head)
    # Fail closed if any ownership path already exists (preview still mutation-free).
    for job in plan["jobs"]:
        ownership = job["ownership"]
        if Path(ownership["worktree_path"]).exists():
            raise BoundedOperationPolicyError(
                f"Pre-existing worktree path for job {job['job_id']}: "
                f"{ownership['worktree_path']}"
            )
        if _branch_exists(root, ownership["branch"]):
            raise BoundedOperationPolicyError(
                f"Pre-existing branch for job {job['job_id']}: {ownership['branch']}"
            )

    _atomic_json_exclusive(run_dir / "plan.json", plan)
    journal("plan_ready", operation_plan_digest=plan["operation_plan_digest"])

    ordered_scope = _ordered_scope_for_operation(request["jobs"])
    approval_scope = _approval_ordered_scope(request["jobs"])
    risk = _aggregate_risk(request["jobs"])

    DIGEST_PLACEHOLDER = "<canonical-preview-digest>"
    preview: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_type": PREVIEW_RECORD_TYPE,
        "operation_id": request["operation_id"],
        "request": request,
        "request_digest": request_digest,
        "plan": plan,
        "operation_plan_digest": plan["operation_plan_digest"],
        "repository_root": str(root),
        "base_head": base_head,
        "repository_baseline": baseline,
        "ordered_scope": ordered_scope,
        "approval_ordered_scope": approval_scope,
        "workflow_digests": {
            job["job_id"]: job["workflow_digest"] for job in plan["jobs"]
        },
        "risk": risk,
        "timing": request["timing"],
        "max_concurrency": request["max_concurrency"],
        "hard_concurrency_ceiling": HARD_CONCURRENCY_CEILING,
        "declared_path_overlap": False,
        "human_preview": "",
        "execution_policy": {
            **dict(PREVIEW_POLICY),
            "automatic_merge": False,
            "automatic_cleanup": False,
            "max_concurrency": request["max_concurrency"],
            "hard_concurrency_ceiling": HARD_CONCURRENCY_CEILING,
        },
        "evidence_dir": str(run_dir),
        "state": STATE_PREVIEW_READY,
        "states": list(states) + [STATE_PREVIEW_READY],
        # Compatibility aliases for existing approval field mapping
        "workflow_id": request["operation_id"],
        "workflow_digest": plan["operation_plan_digest"],
        "artifact_digest": DIGEST_PLACEHOLDER,
    }
    preview["human_preview"] = _render_operation_preview(
        operation_id=request["operation_id"],
        request_digest=request_digest,
        plan=plan,
        baseline=baseline,
        scope=ordered_scope,
        risk=risk,
        preview_digest=DIGEST_PLACEHOLDER,
    )
    digest_payload = {
        key: value for key, value in preview.items() if key != "artifact_digest"
    }
    # Placeholder substitution for stable self-digesting human_preview.
    digest_payload["human_preview"] = preview["human_preview"].replace(
        f"preview_digest={DIGEST_PLACEHOLDER}",
        f"preview_digest={DIGEST_PLACEHOLDER}",
        1,
    )
    preview["artifact_digest"] = digest_value(digest_payload)
    preview["human_preview"] = _render_operation_preview(
        operation_id=request["operation_id"],
        request_digest=request_digest,
        plan=plan,
        baseline=baseline,
        scope=ordered_scope,
        risk=risk,
        preview_digest=preview["artifact_digest"],
    )

    # Final mutation check: preview must not create branches/worktrees or dirty main.
    after = capture_repository_baseline(root)
    if after["head"] != base_head or after["status_short"]:
        raise BoundedOperationPolicyError(
            "REPO_DRIFT_DETECTED: repository changed during operation preview."
        )
    for job in plan["jobs"]:
        if Path(job["ownership"]["worktree_path"]).exists():
            raise BoundedOperationPolicyError(
                "Preview created a worktree path (forbidden)."
            )
        if _branch_exists(root, job["ownership"]["branch"]):
            raise BoundedOperationPolicyError(
                "Preview created a branch (forbidden)."
            )

    set_state(STATE_PREVIEW_READY, preview_digest=preview["artifact_digest"])
    _atomic_json_exclusive(run_dir / "preview.json", preview)
    digest_md = (
        "# Bounded operation digest chain\n\n"
        f"- operation_id: `{request['operation_id']}`\n"
        f"- request_digest: `{request_digest}`\n"
        f"- operation_plan_digest: `{plan['operation_plan_digest']}`\n"
        f"- base_head: `{base_head}`\n"
        f"- preview_digest: `{preview['artifact_digest']}`\n"
        f"- state: `{STATE_PREVIEW_READY}`\n"
    )
    for job in plan["jobs"]:
        digest_md += (
            f"- job `{job['job_id']}` workflow_digest: `{job['workflow_digest']}`\n"
            f"- job `{job['job_id']}` ownership_digest: "
            f"`{job['ownership']['ownership_digest']}`\n"
        )
    _atomic_text_exclusive(run_dir / "digest.md", digest_md)
    journal("preview_ready", preview_digest=preview["artifact_digest"])
    return preview, plan, EXIT_SUCCESS


# ---------------------------------------------------------------------------
# Approval binding (reused by ai_proposal_approval generalization)
# ---------------------------------------------------------------------------


def prepare_operation_approval_binding(preview: Any) -> dict[str, Any]:
    """Validate an operation preview and return fields for bounded_proposal_approval."""
    validated = revalidate_operation_preview(preview, check_live=True)
    return {
        "artifact_digest": validated["artifact_digest"],
        "operation_id": validated["operation_id"],
        "operation_plan_digest": validated["operation_plan_digest"],
        "repository_baseline": validated["repository_baseline"],
        "ordered_scope": validated["approval_ordered_scope"],
        "risk": validated["risk"],
    }


def revalidate_operation_preview(
    preview: Any, *, check_live: bool = True
) -> dict[str, Any]:
    if not isinstance(preview, dict):
        raise BoundedOperationError("Operation preview must be a JSON object.")
    required = {
        "schema_version",
        "record_type",
        "operation_id",
        "request",
        "request_digest",
        "plan",
        "operation_plan_digest",
        "repository_root",
        "base_head",
        "repository_baseline",
        "ordered_scope",
        "approval_ordered_scope",
        "workflow_digests",
        "risk",
        "timing",
        "max_concurrency",
        "hard_concurrency_ceiling",
        "declared_path_overlap",
        "human_preview",
        "execution_policy",
        "evidence_dir",
        "state",
        "states",
        "workflow_id",
        "workflow_digest",
        "artifact_digest",
    }
    if set(preview) != required:
        missing = sorted(required - set(preview))
        extra = sorted(set(preview) - required)
        raise BoundedOperationError(
            f"Operation preview fields mismatch; missing={missing}; extra={extra}."
        )
    if preview["schema_version"] != SCHEMA_VERSION:
        raise BoundedOperationError("Unsupported operation preview schema_version.")
    if preview["record_type"] != PREVIEW_RECORD_TYPE:
        raise BoundedOperationError("Unsupported operation preview record_type.")
    if preview["state"] != STATE_PREVIEW_READY:
        raise BoundedOperationError("Operation preview is not in PREVIEW_READY state.")
    if preview["hard_concurrency_ceiling"] != HARD_CONCURRENCY_CEILING:
        raise BoundedOperationError("Hard concurrency ceiling mismatch.")
    if preview["declared_path_overlap"] is not False:
        raise BoundedOperationError("Preview declared_path_overlap must be false.")

    request = validate_operation_request(preview["request"])
    if digest_value(request) != preview["request_digest"]:
        raise BoundedOperationError("Operation preview request_digest mismatch.")
    if request["operation_id"] != preview["operation_id"]:
        raise BoundedOperationError("Operation preview operation_id mismatch.")
    if request["repository_root"] != preview["repository_root"]:
        raise BoundedOperationError("Operation preview repository_root mismatch.")
    if request["max_concurrency"] != preview["max_concurrency"]:
        raise BoundedOperationError("Operation preview max_concurrency mismatch.")
    if request["timing"] != preview["timing"]:
        raise BoundedOperationError("Operation preview timing mismatch.")

    expected_plan = _build_plan(request, base_head=preview["base_head"])
    if expected_plan != preview["plan"]:
        raise BoundedOperationError("Operation plan was tampered.")
    if preview["operation_plan_digest"] != expected_plan["operation_plan_digest"]:
        raise BoundedOperationError("operation_plan_digest mismatch.")
    if preview["workflow_id"] != preview["operation_id"]:
        raise BoundedOperationError("workflow_id compatibility alias mismatch.")
    if preview["workflow_digest"] != preview["operation_plan_digest"]:
        raise BoundedOperationError("workflow_digest compatibility alias mismatch.")

    expected_scope = _ordered_scope_for_operation(request["jobs"])
    if preview["ordered_scope"] != expected_scope:
        raise BoundedOperationError("Operation ordered_scope was tampered.")
    expected_approval_scope = _approval_ordered_scope(request["jobs"])
    if preview["approval_ordered_scope"] != expected_approval_scope:
        raise BoundedOperationError("Approval ordered_scope was tampered.")
    expected_risk = _aggregate_risk(request["jobs"])
    if preview["risk"] != expected_risk:
        raise BoundedOperationError("Operation risk classification was tampered.")

    for job in expected_plan["jobs"]:
        if preview["workflow_digests"].get(job["job_id"]) != job["workflow_digest"]:
            raise BoundedOperationError("workflow_digests map was tampered.")

    _validate_digest(preview["artifact_digest"], "artifact_digest")
    DIGEST_PLACEHOLDER = "<canonical-preview-digest>"
    digest_payload = {
        key: value for key, value in preview.items() if key != "artifact_digest"
    }
    digest_payload["human_preview"] = _render_operation_preview(
        operation_id=preview["operation_id"],
        request_digest=preview["request_digest"],
        plan=preview["plan"],
        baseline=preview["repository_baseline"],
        scope=preview["ordered_scope"],
        risk=preview["risk"],
        preview_digest=DIGEST_PLACEHOLDER,
    )
    if digest_value(digest_payload) != preview["artifact_digest"]:
        raise BoundedOperationError("Operation preview artifact_digest mismatch.")
    expected_text = _render_operation_preview(
        operation_id=preview["operation_id"],
        request_digest=preview["request_digest"],
        plan=preview["plan"],
        baseline=preview["repository_baseline"],
        scope=preview["ordered_scope"],
        risk=preview["risk"],
        preview_digest=preview["artifact_digest"],
    )
    if preview["human_preview"] != expected_text:
        raise BoundedOperationError("Operation human_preview was tampered.")

    if check_live:
        live = _live_baseline(Path(preview["repository_root"]))
        if live["created_from_head"] != preview["base_head"]:
            raise RepositoryBaselineError(
                "REPO_DRIFT_DETECTED: repository HEAD changed since operation preview."
            )
        if live != preview["repository_baseline"]:
            # Branch rename or cleanliness change is also drift.
            if live["created_from_head"] != preview["repository_baseline"]["created_from_head"]:
                raise RepositoryBaselineError(
                    "REPO_DRIFT_DETECTED: repository HEAD changed since operation preview."
                )
            if live["status_short"] != preview["repository_baseline"]["status_short"]:
                raise RepositoryBaselineError(
                    "DIRTY_REPOSITORY_BASELINE: repository status changed since preview."
                )
    return preview


def validate_operation_approval(
    preview: dict[str, Any], approval: Any
) -> dict[str, Any]:
    """Validate bounded_proposal_approval against an operation preview."""
    if not isinstance(approval, dict):
        raise BoundedOperationPolicyError("Approval must be a JSON object.")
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
        raise BoundedOperationPolicyError(
            "Approval fields do not match the existing approval contract."
        )
    if approval["schema_version"] != SCHEMA_VERSION:
        raise BoundedOperationPolicyError("Unsupported approval schema_version.")
    if approval["record_type"] != APPROVAL_RECORD_TYPE:
        raise BoundedOperationPolicyError("Unsupported approval record_type.")
    if approval["decision"] != "approved":
        raise BoundedOperationPolicyError("Approval decision must be approved.")
    if approval["actor_type"] != "human":
        raise BoundedOperationPolicyError("Approval actor_type must be human.")
    if approval["execution_policy"] != APPROVAL_POLICY:
        raise BoundedOperationPolicyError("Approval execution_policy mismatch.")

    validated_preview = revalidate_operation_preview(preview, check_live=True)
    if approval["preview_digest"] != validated_preview["artifact_digest"]:
        raise BoundedOperationPolicyError(
            "Approval preview_digest does not match operation preview."
        )
    if approval["workflow_digest"] != validated_preview["operation_plan_digest"]:
        raise BoundedOperationPolicyError(
            "Approval workflow_digest does not match operation plan digest."
        )
    if approval["workflow_id"] != validated_preview["operation_id"]:
        raise BoundedOperationPolicyError("Approval workflow_id/operation_id mismatch.")
    if approval["repository_baseline"] != validated_preview["repository_baseline"]:
        raise BoundedOperationPolicyError("Approval repository_baseline mismatch.")
    if approval["approved_ordered_scope"] != validated_preview["approval_ordered_scope"]:
        raise BoundedOperationPolicyError("Approval ordered scope mismatch.")
    if approval["approved_risk"] != validated_preview["risk"]:
        raise BoundedOperationPolicyError("Approval risk mismatch.")

    recomputed = {
        key: value for key, value in approval.items() if key != "artifact_digest"
    }
    if approval["artifact_digest"] != digest_value(recomputed):
        raise BoundedOperationPolicyError("Approval artifact_digest mismatch.")
    return approval


# ---------------------------------------------------------------------------
# Execution + conflict readiness
# ---------------------------------------------------------------------------


def _classify_job_status(workflow_result: dict[str, Any] | None, exit_code: int) -> str:
    if workflow_result is None:
        return JOB_STATUS_INFRASTRUCTURE_FAILED
    if exit_code == EXIT_SUCCESS and workflow_result.get("workflow_success"):
        return JOB_STATUS_SUCCEEDED
    if exit_code == EXIT_POLICY_STOP:
        return JOB_STATUS_POLICY_STOP
    if exit_code == EXIT_EXECUTION_ERROR:
        return JOB_STATUS_INFRASTRUCTURE_FAILED
    return JOB_STATUS_ACCEPTANCE_FAILED


def _run_one_job(
    *,
    job: dict[str, Any],
    ownership: dict[str, Any],
    base_head: str,
    repository_root: Path,
    runner: WorkflowRunner,
    worktree_creator: WorktreeCreator,
    isolated: bool,
) -> dict[str, Any]:
    """Create isolation (if needed) and invoke existing run_workflow once."""
    worktree_path = Path(ownership["worktree_path"])
    branch = ownership["branch"]
    if isolated:
        worktree_creator(repository_root, branch, str(worktree_path), base_head)
    rewritten = _rewrite_workflow_for_worktree(
        job["workflow"], worktree_path=worktree_path, base_head=base_head
    )
    try:
        workflow_result, exit_code = runner(rewritten)
    except RepositoryBaselineError as exc:
        return {
            "job_id": job["job_id"],
            "status": JOB_STATUS_POLICY_STOP,
            "exit_code": EXIT_POLICY,
            "workflow_result": None,
            "error_type": type(exc).__name__,
            "message": str(exc),
            "ownership": ownership,
            "workflow_digest": digest_value(job["workflow"]),
            "rewritten_workflow_digest": digest_value(rewritten),
            "started": True,
            "main_checkout_used": False,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "job_id": job["job_id"],
            "status": JOB_STATUS_INFRASTRUCTURE_FAILED,
            "exit_code": EXIT_INFRA,
            "workflow_result": None,
            "error_type": type(exc).__name__,
            "message": str(exc),
            "ownership": ownership,
            "workflow_digest": digest_value(job["workflow"]),
            "rewritten_workflow_digest": digest_value(rewritten),
            "started": True,
            "main_checkout_used": False,
        }

    resulting_head = None
    changed_paths: list[str] | None = None
    try:
        resulting_head = _git(worktree_path, "rev-parse", "HEAD")
        changed_paths = capture_worktree_changed_paths(worktree_path)
    except Exception:  # noqa: BLE001
        resulting_head = resulting_head or None
        changed_paths = None

    status = _classify_job_status(workflow_result, exit_code)
    capsules = [
        step.get("capsule_dir")
        for step in (workflow_result or {}).get("steps", [])
        if isinstance(step, dict) and step.get("capsule_dir")
    ]
    return {
        "job_id": job["job_id"],
        "status": status,
        "exit_code": exit_code,
        "workflow_result": workflow_result,
        "workflow_id": job["workflow"]["workflow_id"],
        "workflow_digest": digest_value(job["workflow"]),
        "rewritten_workflow_digest": digest_value(rewritten),
        "ownership": ownership,
        "resulting_head": resulting_head,
        "changed_paths": changed_paths,
        "workflow_capsule_refs": capsules,
        "started": True,
        "main_checkout_used": False,
        "automatic_branch_deletion": False,
        "automatic_worktree_deletion": False,
        "automatic_merge": False,
        "automatic_cleanup": False,
    }


def _execute_jobs_bounded(
    *,
    jobs: list[dict[str, Any]],
    plan_jobs: list[dict[str, Any]],
    max_concurrency: int,
    base_head: str,
    repository_root: Path,
    runner: WorkflowRunner,
    worktree_creator: WorktreeCreator,
) -> tuple[list[dict[str, Any]], int]:
    """Execute jobs with concurrency ceiling and fail-closed launch policy."""
    ownership_by_id = {item["job_id"]: item["ownership"] for item in plan_jobs}
    job_by_id = {item["job_id"]: item for item in jobs}
    queue = [item["job_id"] for item in jobs]
    results: dict[str, dict[str, Any]] = {}
    stop_launching = False
    maximum_observed = 0
    active: dict[Future[dict[str, Any]], str] = {}
    # Isolation is created per-job just before start (not for never-started jobs).
    lock = threading.Lock()

    def launch(job_id: str) -> dict[str, Any]:
        return _run_one_job(
            job=job_by_id[job_id],
            ownership=ownership_by_id[job_id],
            base_head=base_head,
            repository_root=repository_root,
            runner=runner,
            worktree_creator=worktree_creator,
            isolated=True,
        )

    with ThreadPoolExecutor(max_workers=max_concurrency) as executor:
        while queue or active:
            while not stop_launching and queue and len(active) < max_concurrency:
                job_id = queue.pop(0)
                future = executor.submit(launch, job_id)
                active[future] = job_id
                with lock:
                    maximum_observed = max(maximum_observed, len(active))

            if not active:
                break

            done, _ = wait(list(active.keys()), return_when=FIRST_COMPLETED)
            for future in done:
                job_id = active.pop(future)
                try:
                    job_result = future.result()
                except Exception as exc:  # noqa: BLE001
                    job_result = {
                        "job_id": job_id,
                        "status": JOB_STATUS_INFRASTRUCTURE_FAILED,
                        "exit_code": EXIT_INFRA,
                        "workflow_result": None,
                        "error_type": type(exc).__name__,
                        "message": str(exc),
                        "ownership": ownership_by_id[job_id],
                        "started": True,
                        "main_checkout_used": False,
                    }
                results[job_id] = job_result
                if job_result["status"] != JOB_STATUS_SUCCEEDED:
                    stop_launching = True

    for job_id in queue:
        results[job_id] = {
            "job_id": job_id,
            "status": JOB_STATUS_NOT_STARTED,
            "exit_code": None,
            "workflow_result": None,
            "ownership": ownership_by_id[job_id],
            "started": False,
            "main_checkout_used": False,
            "message": "not_started_due_to_prior_failure",
            "automatic_branch_deletion": False,
            "automatic_worktree_deletion": False,
            "automatic_merge": False,
            "automatic_cleanup": False,
        }

    ordered = [results[item["job_id"]] for item in jobs]
    return ordered, maximum_observed


def _analyze_conflict_readiness(
    job_results: list[dict[str, Any]], *, base_head: str
) -> dict[str, Any]:
    """Non-mutating factual integration readiness analysis."""
    pairwise: list[dict[str, Any]] = []
    successful = [
        item for item in job_results if item.get("status") == JOB_STATUS_SUCCEEDED
    ]
    any_failure = any(
        item.get("status") != JOB_STATUS_SUCCEEDED for item in job_results
    )

    path_sets: dict[str, set[str] | None] = {}
    for item in job_results:
        paths = item.get("changed_paths")
        if paths is None:
            path_sets[item["job_id"]] = None
        else:
            path_sets[item["job_id"]] = set(paths)

    actual_overlap = False
    inconclusive = False
    for index, left in enumerate(successful):
        for right in successful[index + 1 :]:
            left_paths = path_sets.get(left["job_id"])
            right_paths = path_sets.get(right["job_id"])
            if left_paths is None or right_paths is None:
                inconclusive = True
                pairwise.append(
                    {
                        "job_a": left["job_id"],
                        "job_b": right["job_id"],
                        "actual_path_overlap": None,
                        "overlapping_paths": [],
                        "analysis": "inconclusive_missing_changed_paths",
                    }
                )
                continue
            overlap = sorted(left_paths & right_paths)
            if overlap:
                actual_overlap = True
            pairwise.append(
                {
                    "job_a": left["job_id"],
                    "job_b": right["job_id"],
                    "actual_path_overlap": bool(overlap),
                    "overlapping_paths": overlap,
                    "analysis": (
                        "actual_path_overlap"
                        if overlap
                        else "no_actual_path_overlap"
                    ),
                }
            )

    # Missing ownership / HEAD facts for successful jobs also make analysis inconclusive.
    for item in successful:
        ownership = item.get("ownership") or {}
        if not ownership.get("branch") or not ownership.get("worktree_path"):
            inconclusive = True
        if item.get("resulting_head") is None:
            inconclusive = True
        if item.get("changed_paths") is None:
            inconclusive = True
        if ownership.get("base_head") != base_head:
            inconclusive = True

    if any_failure:
        readiness = READINESS_EXEC_FAILURE
    elif inconclusive:
        readiness = READINESS_INCONCLUSIVE
    elif actual_overlap:
        readiness = READINESS_PATH_OVERLAP
    elif successful and len(successful) == len(job_results):
        readiness = READINESS_READY
    else:
        readiness = READINESS_INCONCLUSIVE

    per_job_facts = []
    for item in job_results:
        ownership = item.get("ownership") or {}
        per_job_facts.append(
            {
                "job_id": item["job_id"],
                "status": item.get("status"),
                "branch": ownership.get("branch"),
                "worktree_path": ownership.get("worktree_path"),
                "base_head": ownership.get("base_head") or base_head,
                "resulting_head": item.get("resulting_head"),
                "changed_paths": item.get("changed_paths"),
                "workflow_status": (item.get("workflow_result") or {}).get(
                    "terminal_outcome"
                ),
                "workflow_success": (item.get("workflow_result") or {}).get(
                    "workflow_success"
                ),
                "workflow_capsule_refs": item.get("workflow_capsule_refs"),
            }
        )

    return {
        "integration_readiness": readiness,
        "actual_path_overlap": actual_overlap if not inconclusive else None,
        "merge_safe": None,  # never claimed
        "merge_safe_claimed": False,
        "automatic_merge_performed": False,
        "pairwise": pairwise,
        "jobs": per_job_facts,
        "analysis_only": True,
        "mutated_main": False,
        "created_merge_commit": False,
    }


def run_bounded_operation(
    raw_preview: Any,
    raw_approval: Any,
    *,
    workflow_runner: WorkflowRunner | None = None,
    worktree_creator: WorktreeCreator | None = None,
    clock: ClockFn | None = None,
    workbench_root: Path | None = None,
) -> tuple[dict[str, Any], int]:
    """Validate approval/timing/HEAD, isolate, execute, analyze, emit result."""
    runner = workflow_runner or run_workflow
    creator = worktree_creator or default_create_worktree
    now_fn = clock or utc_now
    states: list[str] = [STATE_PREVIEW_VALIDATING]

    try:
        preview = revalidate_operation_preview(raw_preview, check_live=True)
    except RepositoryBaselineError as exc:
        raise BoundedOperationPolicyError(str(exc)) from exc
    request = preview["request"]
    root = Path(request["repository_root"])
    run_dir = Path(preview["evidence_dir"])
    expected_dir = evidence_directory(
        (workbench_root or root).resolve(), request["operation_id"]
    )
    if not run_dir.is_dir():
        raise BoundedOperationError(f"Evidence directory missing: {run_dir}")
    if run_dir.name != request["operation_id"]:
        raise BoundedOperationError("Evidence directory operation_id mismatch.")
    # Prefer conventional path; allow exact evidence_dir from preview when present.
    if run_dir.resolve() != expected_dir.resolve() and workbench_root is None:
        # Still accept preview evidence_dir if it exists under .workbench/operations.
        if EVIDENCE_RELATIVE_ROOT.as_posix() not in run_dir.resolve().as_posix():
            raise BoundedOperationError("Evidence directory layout is non-canonical.")

    journal_path = run_dir / "journal.jsonl"
    state_path = run_dir / "state.json"
    jobs_dir = run_dir / "jobs"
    jobs_dir.mkdir(mode=0o755, exist_ok=True)

    def journal(event_type: str, **payload: Any) -> None:
        _append_journal(
            journal_path,
            {
                "event": event_type,
                "operation_id": request["operation_id"],
                **payload,
            },
        )

    def set_state(state: str, **extra: Any) -> None:
        states.append(state)
        record = {
            "schema_version": SCHEMA_VERSION,
            "record_type": STATE_RECORD_TYPE,
            "operation_id": request["operation_id"],
            "state": state,
            "states": list(states),
            **extra,
        }
        _write_state(state_path, record)

    set_state(STATE_PREVIEW_VALIDATING)
    journal("preview_validating", preview_digest=preview["artifact_digest"])

    live = capture_repository_baseline(root)
    if live["head"] != preview["base_head"]:
        raise BoundedOperationPolicyError(
            "REPO_DRIFT_DETECTED: repository HEAD changed since operation preview."
        )
    if live["status_short"]:
        raise BoundedOperationPolicyError(
            "DIRTY_REPOSITORY_BASELINE: main worktree is dirty before operation run."
        )

    set_state(STATE_APPROVAL_VALIDATING)
    if raw_approval is None:
        raise BoundedOperationPolicyError(
            "Approval is required before bounded operation run."
        )
    try:
        approval = validate_operation_approval(preview, raw_approval)
    except ProposalApprovalError as exc:
        raise BoundedOperationPolicyError(f"Approval validation failed: {exc}") from exc
    except RepositoryBaselineError as exc:
        raise BoundedOperationPolicyError(str(exc)) from exc

    approval_path = run_dir / "approval.json"
    if not approval_path.exists():
        _atomic_json_exclusive(approval_path, approval)
    else:
        existing = json.loads(approval_path.read_text(encoding="utf-8"))
        if existing != approval:
            raise BoundedOperationPolicyError(
                "Conflicting approval evidence already present for this operation_id."
            )
    journal("approval_validated", approval_digest=approval["artifact_digest"])

    set_state(STATE_TIMING_VALIDATING)
    now = now_fn()
    allowed, timing_message = evaluate_timing_gate(preview["timing"], now=now)
    journal(
        "timing_checked",
        now=format_utc(now.astimezone(timezone.utc)),
        timing=preview["timing"],
        allowed=allowed,
    )
    if not allowed:
        raise BoundedOperationPolicyError(timing_message or "TIMING_GATE: blocked.")

    set_state(STATE_ISOLATING)
    journal("isolating")
    # Ownership conflicts checked again immediately before creation.
    for job in preview["plan"]["jobs"]:
        ownership = job["ownership"]
        if Path(ownership["worktree_path"]).exists():
            raise BoundedOperationPolicyError(
                f"Pre-existing worktree path for job {job['job_id']}."
            )
        if _branch_exists(root, ownership["branch"]):
            raise BoundedOperationPolicyError(
                f"Pre-existing branch for job {job['job_id']}."
            )
        job_dir = jobs_dir / job["job_id"]
        job_dir.mkdir(mode=0o755, exist_ok=True)
        ownership_path = job_dir / "ownership.json"
        if not ownership_path.exists():
            _atomic_json_exclusive(ownership_path, ownership)

    set_state(STATE_EXECUTING)
    journal(
        "executing",
        max_concurrency=request["max_concurrency"],
        jobs_total=len(request["jobs"]),
    )
    job_results, maximum_observed = _execute_jobs_bounded(
        jobs=request["jobs"],
        plan_jobs=preview["plan"]["jobs"],
        max_concurrency=request["max_concurrency"],
        base_head=preview["base_head"],
        repository_root=root,
        runner=runner,
        worktree_creator=creator,
    )
    journal(
        "execution_wave_complete",
        maximum_observed_concurrency=maximum_observed,
        jobs_started=sum(1 for item in job_results if item.get("started")),
    )

    # Persist per-job results and references.
    for item in job_results:
        job_dir = jobs_dir / item["job_id"]
        job_dir.mkdir(mode=0o755, exist_ok=True)
        result_path = job_dir / "result.json"
        if not result_path.exists():
            _atomic_json_exclusive(result_path, item)
        if item.get("workflow_result") is not None:
            ref = {
                "job_id": item["job_id"],
                "workflow_id": item.get("workflow_id"),
                "workflow_digest": item.get("workflow_digest"),
                "workflow_capsule_refs": item.get("workflow_capsule_refs"),
                "workflow_terminal_outcome": (item.get("workflow_result") or {}).get(
                    "terminal_outcome"
                ),
            }
            ref_path = job_dir / "workflow-reference.json"
            if not ref_path.exists():
                _atomic_json_exclusive(ref_path, ref)
        if item.get("changed_paths") is not None:
            paths_path = job_dir / "changed-paths.json"
            if not paths_path.exists():
                _atomic_json_exclusive(
                    paths_path,
                    {
                        "job_id": item["job_id"],
                        "base_head": preview["base_head"],
                        "resulting_head": item.get("resulting_head"),
                        "changed_paths": item.get("changed_paths"),
                    },
                )

    set_state(STATE_ANALYZING_CONFLICT_READINESS)
    readiness = _analyze_conflict_readiness(
        job_results, base_head=preview["base_head"]
    )
    journal(
        "conflict_readiness",
        integration_readiness=readiness["integration_readiness"],
        actual_path_overlap=readiness["actual_path_overlap"],
    )

    set_state(STATE_FINALIZING)
    jobs_started = sum(1 for item in job_results if item.get("started"))
    jobs_succeeded = sum(
        1 for item in job_results if item.get("status") == JOB_STATUS_SUCCEEDED
    )
    jobs_failed = sum(
        1
        for item in job_results
        if item.get("started") and item.get("status") != JOB_STATUS_SUCCEEDED
    )
    jobs_not_started = sum(
        1 for item in job_results if item.get("status") == JOB_STATUS_NOT_STARTED
    )

    # Main checkout must remain unmutated by isolation/execution.
    main_after = capture_repository_baseline(root)
    main_mutated = (
        main_after["head"] != preview["base_head"] or bool(main_after["status_short"])
    )

    if jobs_failed == 0 and jobs_not_started == 0 and jobs_succeeded == len(job_results):
        terminal_state = STATE_DONE_SUCCESS
        exit_code = EXIT_SUCCESS
        status = "succeeded"
    elif any(
        item.get("status") == JOB_STATUS_INFRASTRUCTURE_FAILED for item in job_results
    ):
        terminal_state = STATE_ABORTED
        exit_code = EXIT_INFRA
        status = "infrastructure_failed"
    elif any(item.get("status") == JOB_STATUS_POLICY_STOP for item in job_results):
        terminal_state = STATE_POLICY_STOP
        exit_code = EXIT_POLICY
        status = "policy_stop"
    else:
        terminal_state = STATE_ACCEPTANCE_FAILED
        exit_code = EXIT_ACCEPTANCE_FAILED
        status = "acceptance_failed"

    retained = [
        {
            "job_id": item["job_id"],
            "branch": (item.get("ownership") or {}).get("branch"),
            "worktree_path": (item.get("ownership") or {}).get("worktree_path"),
            "retained": True,
            "automatic_deletion": False,
        }
        for item in job_results
        if item.get("started")
    ]

    result = {
        "schema_version": SCHEMA_VERSION,
        "record_type": RESULT_RECORD_TYPE,
        "operation_id": request["operation_id"],
        "status": status,
        "exit_code": exit_code,
        "state": terminal_state,
        "states": list(states) + [terminal_state],
        "repository_root": str(root),
        "base_head": preview["base_head"],
        "request_digest": preview["request_digest"],
        "operation_plan_digest": preview["operation_plan_digest"],
        "preview_digest": preview["artifact_digest"],
        "approval_digest": approval["artifact_digest"],
        "approval_preview_digest": approval["preview_digest"],
        "timing": preview["timing"],
        "timing_evaluated_at": format_utc(now.astimezone(timezone.utc)),
        "max_concurrency": request["max_concurrency"],
        "hard_concurrency_ceiling": HARD_CONCURRENCY_CEILING,
        "jobs_total": len(job_results),
        "jobs_started": jobs_started,
        "jobs_succeeded": jobs_succeeded,
        "jobs_failed": jobs_failed,
        "jobs_not_started": jobs_not_started,
        "maximum_observed_concurrency": maximum_observed,
        "jobs": job_results,
        "retained_isolation": retained,
        "conflict_readiness": readiness,
        "integration_readiness": readiness["integration_readiness"],
        "declared_path_overlap": False,
        "actual_path_overlap": readiness["actual_path_overlap"],
        "merge_safe_claimed": False,
        "automatic_merge": False,
        "automatic_cleanup": False,
        "main_checkout_mutated": main_mutated,
        "evidence_dir": str(run_dir),
        "artifact_digest": "",
    }
    result["artifact_digest"] = digest_value(
        {key: value for key, value in result.items() if key != "artifact_digest"}
    )

    set_state(terminal_state, result_digest=result["artifact_digest"])
    result_path = run_dir / "result.json"
    if not result_path.exists():
        _atomic_json_exclusive(result_path, result)
    else:
        # Fail closed on silent overwrite of a different result.
        existing = json.loads(result_path.read_text(encoding="utf-8"))
        if existing != result:
            raise BoundedOperationError(
                "Result artifact already exists with different content."
            )

    digest_path = run_dir / "digest.md"
    if digest_path.is_file():
        extra = (
            f"\n- approval_digest: `{approval['artifact_digest']}`\n"
            f"- result_digest: `{result['artifact_digest']}`\n"
            f"- final_state: `{terminal_state}`\n"
            f"- status: `{status}`\n"
            f"- integration_readiness: `{readiness['integration_readiness']}`\n"
            f"- automatic_merge: `false`\n"
            f"- automatic_cleanup: `false`\n"
        )
        temporary = digest_path.with_suffix(".md.tmp")
        temporary.write_text(
            digest_path.read_text(encoding="utf-8").rstrip() + extra,
            encoding="utf-8",
        )
        os.replace(temporary, digest_path)

    journal(
        "finalized",
        status=status,
        state=terminal_state,
        exit_code=exit_code,
        result_digest=result["artifact_digest"],
    )
    return result, exit_code


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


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
        prog="ai_bounded_operations",
        description=(
            "Preview or run bounded multi-workflow operations with isolation, "
            "digest-bound approval, optional timing window, and conflict readiness."
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    preview_parser = sub.add_parser(
        "preview", help="Validate request and emit a mutation-free operation preview."
    )
    preview_parser.add_argument("request", help="Request JSON path or '-' for stdin.")

    run_parser = sub.add_parser(
        "run",
        help="Run an approved operation preview under concurrency and timing gates.",
    )
    run_parser.add_argument("preview", help="Preview JSON path or '-' for stdin.")
    run_parser.add_argument("approval", help="Approval JSON path or '-' for stdin.")

    args = parser.parse_args(argv)
    try:
        if args.command == "preview":
            raw = load_json_strict(args.request)
            preview, _plan, code = build_operation_plan_and_preview(raw)
            _print_json(preview)
            return code
        raw_preview = load_json_strict(args.preview)
        raw_approval = load_json_strict(args.approval)
        result, code = run_bounded_operation(raw_preview, raw_approval)
        _print_json(result)
        return code
    except BoundedOperationPolicyError as exc:
        print(
            json.dumps(_error_record("policy_stop", exc), sort_keys=True),
            file=sys.stderr,
        )
        return EXIT_POLICY
    except RepositoryBaselineError as exc:
        print(
            json.dumps(_error_record("policy_stop", exc), sort_keys=True),
            file=sys.stderr,
        )
        return EXIT_POLICY
    except BoundedOperationInfrastructureError as exc:
        print(
            json.dumps(_error_record("infrastructure", exc), sort_keys=True),
            file=sys.stderr,
        )
        return EXIT_INFRA
    except (
        BoundedOperationError,
        WorkflowContractError,
        TaskSpecContractError,
        ProposalApprovalError,
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        ValueError,
    ) as exc:
        print(
            json.dumps(_error_record("invalid_input", exc), sort_keys=True),
            file=sys.stderr,
        )
        return EXIT_INVALID


def main(argv: list[str] | None = None) -> int:
    return run_cli(argv)


if __name__ == "__main__":
    raise SystemExit(main())
