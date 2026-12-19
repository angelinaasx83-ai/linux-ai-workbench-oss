#!/usr/bin/env python3
"""Thin execution-bearing Fusion projection over canonical repository sessions."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any

from ai_agent_runner import _preflight_workflow, _validate_proposal
from ai_coding_agent_runtime import (
    CodexCodingAgentRuntimeAdapter,
    RuntimeContractError,
    UnknownProviderError,
    runtime_adapter,
    validate_runtime_request,
    validate_runtime_result,
)
from ai_context_compiler import (
    FusionContextError,
    FusionContextPolicyStop,
    builder_output_schema,
    compile_task_context,
    validate_context_manifest,
    validate_live_sources,
)
from ai_fusion_feedback import (
    FusionFeedbackError,
    build_feedback_packet,
    project_feedback_for_provider,
    validate_feedback_packet,
)
from ai_provider_gateway import CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL, ProviderGatewayError
from ai_sessions import (
    SESSION_PATTERN,
    SessionError,
    _digest,
    create_session,
    load_session,
    repository_identity,
)
from ai_task_runner import (
    CRITERION_ID_PATTERN,
    FULL_GIT_SHA_PATTERN,
    LOCAL_BUDGET_CEILINGS,
    RESERVED_MEMORY_TARGET_FILES,
    RepositoryBaselineError,
    TaskSpecContractError,
    calculate_effective_budgets,
    capture_repository_baseline,
    capture_worktree_changed_paths,
    validate_task_spec_contract,
)
from ai_task_verify import VERDICT_PASS
from ai_workflow_runner import (
    EXIT_EXECUTION_ERROR,
    EXIT_INVALID_INPUT,
    EXIT_POLICY_STOP,
    EXIT_STEP_FAILED,
    EXIT_SUCCESS,
    MAX_WORKFLOW_STEPS,
    WorkflowContractError,
    build_bounded_workflow,
    run_workflow,
    validate_workflow,
)


SCHEMA_VERSION = 1
CONTRACT_TYPE = "fusion_acceptance_contract"
REQUEST_TYPE = "fusion_acceptance_request"
PROGRESS_TYPE = "fusion_progress"
BASELINE_TYPE = "fusion_baseline"
EVENT_TYPE = "fusion_event"
RUNTIME_REQUEST_TYPE = "fusion_runtime_request"
RUNTIME_RESULT_TYPE = "fusion_runtime_result"
WORKFLOW_PLAN_TYPE = "fusion_workflow_plan"
WORKFLOW_RESULT_TYPE = "fusion_workflow_execution"
STATUS_TYPE = "fusion_status"
MAX_GOAL_CHARS = 4000
MAX_SCOPE_PATHS = 8
MAX_REQUIRED_CRITERIA = 8
HEX_DIGEST = re.compile(r"^[0-9a-f]{64}$")

EXIT_ACCEPTANCE_FAILURE = 1
EXIT_INVALID = 2
EXIT_POLICY = 3
EXIT_INFRA = 4

FUSION_STATES = {
    "CREATED",
    "GROUNDED",
    "MODEL_ACTIVE",
    "PREVIEW_READY",
    "APPROVED",
    "EXECUTING",
    "FEEDBACK_READY",
    "CONTINUING",
    "ACCEPTED",
    "BLOCKED",
    "CANCELLED",
}
TERMINAL_STATES = {"ACCEPTED", "BLOCKED", "CANCELLED"}
FUSION_STATE_TRANSITIONS = {
    "CREATED": {"GROUNDED", "BLOCKED", "CANCELLED"},
    "GROUNDED": {"MODEL_ACTIVE", "BLOCKED", "CANCELLED"},
    "MODEL_ACTIVE": {"PREVIEW_READY", "BLOCKED", "CANCELLED"},
    "PREVIEW_READY": {"APPROVED", "BLOCKED", "CANCELLED"},
    "APPROVED": {"EXECUTING", "BLOCKED", "CANCELLED"},
    "EXECUTING": {"FEEDBACK_READY", "BLOCKED", "CANCELLED"},
    "FEEDBACK_READY": {"CONTINUING", "ACCEPTED", "BLOCKED", "CANCELLED"},
    "CONTINUING": {"MODEL_ACTIVE", "BLOCKED", "CANCELLED"},
    "ACCEPTED": set(),
    "BLOCKED": set(),
    "CANCELLED": set(),
}
COUNTER_NAMES = (
    "initial_provider_calls",
    "automatic_continuations",
    "correction_attempts",
    "taskspec_executions",
    "workflow_steps",
    "acceptance_command_executions",
)
AGGREGATE_CEILINGS = {
    "max_provider_calls_total": 3,
    "max_automatic_continuations": 1,
    "max_correction_attempts": 1,
    "max_taskspec_executions": 6,
    "max_workflow_steps_total": 6,
    "max_acceptance_commands": 6,
}
AGGREGATE_FIELDS = set(AGGREGATE_CEILINGS)
STOP_REASONS = {
    "ENVELOPE_SCOPE_VIOLATION",
    "ENVELOPE_CLASS_VIOLATION",
    "ENVELOPE_BUDGET_EXHAUSTED",
    "BASELINE_DRIFT",
    "DIGEST_MISMATCH",
    "STALE_CONTEXT",
    "INVALID_PROVIDER_RESULT",
    "PROOF_VERIFICATION_FAILED",
    "NO_PROGRESS",
}
STOP_CONDITION_FIELDS = {
    "envelope_scope_violation",
    "envelope_class_violation",
    "envelope_budget_exhausted",
    "baseline_drift",
    "digest_mismatch",
    "stale_context",
    "invalid_provider_result",
    "proof_verification_failed",
    "no_progress",
}
SUPPORTED_EDIT_TYPES = {"unified_diff", "exact_text_replace", "create_text_file"}
SYSTEM_CRITERION_IDS = [
    "SYSTEM-AC-001",
    "SYSTEM-AC-002",
    "SYSTEM-AC-003",
    "SYSTEM-AC-004",
    "SYSTEM-AC-005",
]
REQUEST_FIELDS = {
    "schema_version",
    "record_type",
    "goal",
    "allowed_scope",
    "permitted_classes",
    "required_criteria",
    "aggregate_limits",
    "proof_requirements",
    "stop_conditions",
    "test_only",
}
CONTRACT_FIELDS = REQUEST_FIELDS - {"record_type"} | {
    "record_type",
    "baseline",
    "approval_digest",
    "artifact_digest",
}
BASELINE_FIELDS = {"root", "head", "branch", "status_short"}
PROGRESS_FIELDS = {
    "schema_version",
    "record_type",
    "session_id",
    "state",
    "stop_reason",
    "contract_digest",
    "baseline_digest",
    "latest_context_id",
    "context_count",
    "attempt_count",
    "pending_call_kind",
    "counters",
    "effective_limits",
    "provider",
    "workflows_total",
    "workflows_completed",
    "changed_files",
    "satisfied_criteria",
    "unsatisfied_criteria",
    "last_outcome",
    "last_feedback_digest",
    "tests",
    "proof",
    "risk_signals",
    "digests",
    "repository",
    "artifact_digest",
}


class FusionError(RuntimeError):
    """Base Fusion error."""


class FusionInputError(FusionError, ValueError):
    """Invalid CLI input or corrupt Fusion projection."""


class FusionPolicyStop(FusionError):
    """Fail-closed policy or approval-envelope stop."""

    def __init__(self, reason: str, message: str, exit_code: int = EXIT_POLICY) -> None:
        if reason not in STOP_REASONS:
            raise ValueError("Fusion policy stop requires a canonical reason.")
        super().__init__(message)
        self.reason = reason
        self.exit_code = exit_code


class FusionInfrastructureError(FusionError):
    """Execution or persistence infrastructure failure."""


def _canonical(value: Any) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise FusionInputError("Fusion records must contain canonical JSON data.") from exc


def _exact(value: Any, fields: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        raise FusionInputError(
            f"{label} fields must be exactly: {', '.join(sorted(fields))}."
        )
    return value


def _integer(value: Any, label: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= maximum:
        raise FusionInputError(f"{label} must be an integer in {minimum}..{maximum}.")
    return value


def _read_json(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise FusionInputError(f"Unable to load {label}.") from exc
    if not isinstance(value, dict):
        raise FusionInputError(f"{label} must contain one JSON object.")
    return value


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary.write_text(_canonical(value) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        raise FusionInfrastructureError(f"Unable to persist {path.name}.") from exc


def _write_text(path: Path, value: str) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary.write_text(value, encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        raise FusionInfrastructureError(f"Unable to persist {path.name}.") from exc


def _load_input(source: str) -> dict[str, Any]:
    try:
        text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
        pairs: list[tuple[str, Any]] = []

        def object_pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
            result: dict[str, Any] = {}
            for key, item in items:
                if key in result:
                    raise FusionInputError(f"Duplicate JSON field: {key}.")
                result[key] = item
            pairs.extend(items)
            return result

        value = json.loads(text, object_pairs_hook=object_pairs)
    except FusionInputError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise FusionInputError("Unable to load acceptance contract input.") from exc
    if not isinstance(value, dict):
        raise FusionInputError("Acceptance contract input must be one JSON object.")
    return value


def _branch(root: Path) -> str:
    completed = subprocess.run(
        ["git", "-C", str(root), "branch", "--show-current"],
        text=True,
        capture_output=True,
        check=False,
    )
    branch = completed.stdout.strip()
    if completed.returncode != 0 or not branch:
        raise FusionPolicyStop("BASELINE_DRIFT", "Live Git branch is unavailable.")
    return branch


def _safe_scope_path(value: Any) -> str:
    if not isinstance(value, str) or not value or "\0" in value or "\\" in value:
        raise FusionInputError("allowed_scope entries must be safe relative POSIX paths.")
    path = PurePosixPath(value)
    parts = value.split("/")
    if (
        path.is_absolute()
        or path.as_posix() != value
        or any(part in {"", ".", ".."} or part.startswith(".") for part in parts)
        or value in RESERVED_MEMORY_TARGET_FILES
    ):
        raise FusionInputError("allowed_scope contains a forbidden or non-canonical path.")
    return value


def _is_test_path(value: str) -> bool:
    path = PurePosixPath(value)
    return (
        "tests" in path.parts
        or path.name.startswith("test_")
        or path.name.endswith("_test.py")
    )


def _validate_human_fields(value: dict[str, Any], *, request: bool) -> dict[str, Any]:
    expected = REQUEST_FIELDS if request else CONTRACT_FIELDS
    _exact(value, expected, "Fusion acceptance request" if request else "Fusion acceptance contract")
    if value["schema_version"] != SCHEMA_VERSION:
        raise FusionInputError("Unsupported Fusion acceptance schema version.")
    expected_type = REQUEST_TYPE if request else CONTRACT_TYPE
    if value["record_type"] != expected_type:
        raise FusionInputError(f"record_type must equal {expected_type}.")
    goal = value["goal"]
    if not isinstance(goal, str) or not goal.strip() or len(goal) > MAX_GOAL_CHARS:
        raise FusionInputError("goal must contain 1-4000 characters.")
    scope = value["allowed_scope"]
    if not isinstance(scope, list) or not 1 <= len(scope) <= MAX_SCOPE_PATHS:
        raise FusionInputError("allowed_scope must contain 1-8 paths.")
    normalized = [_safe_scope_path(item) for item in scope]
    if normalized != sorted(set(normalized), key=lambda item: item.encode("utf-8")):
        raise FusionInputError("allowed_scope must be unique and UTF-8 byte sorted.")

    classes = _exact(value["permitted_classes"], {"edit_types", "workflow_max_steps"}, "permitted_classes")
    edit_types = classes["edit_types"]
    if (
        not isinstance(edit_types, list)
        or not edit_types
        or edit_types != sorted(set(edit_types))
        or not set(edit_types).issubset(SUPPORTED_EDIT_TYPES)
    ):
        raise FusionInputError("permitted edit types must be a sorted TaskSpec-supported subset.")
    _integer(classes["workflow_max_steps"], "workflow_max_steps", 1, MAX_WORKFLOW_STEPS)

    criteria = value["required_criteria"]
    if not isinstance(criteria, list) or not 1 <= len(criteria) <= MAX_REQUIRED_CRITERIA:
        raise FusionInputError("required_criteria must contain 1-8 command-exit facts.")
    criterion_ids: set[str] = set()
    for index, criterion in enumerate(criteria):
        _exact(
            criterion,
            {"criterion_id", "argv", "expected_exit_code"},
            f"required_criteria[{index}]",
        )
        criterion_id = criterion["criterion_id"]
        if (
            not isinstance(criterion_id, str)
            or CRITERION_ID_PATTERN.fullmatch(criterion_id) is None
            or criterion_id in criterion_ids
        ):
            raise FusionInputError("Required criterion IDs must be unique canonical IDs.")
        criterion_ids.add(criterion_id)
        argv = criterion["argv"]
        if (
            not isinstance(argv, list)
            or not 1 <= len(argv) <= 16
            or any(not isinstance(item, str) or not item for item in argv)
        ):
            raise FusionInputError("Required criterion argv must contain 1-16 non-empty strings.")
        if criterion["expected_exit_code"] != 0:
            raise FusionInputError("P15.2 required criteria must use the existing expected exit 0 constructor.")

    limits = _exact(value["aggregate_limits"], AGGREGATE_FIELDS, "aggregate_limits")
    _integer(limits["max_provider_calls_total"], "max_provider_calls_total", 1, 3)
    _integer(limits["max_automatic_continuations"], "max_automatic_continuations", 0, 3)
    _integer(limits["max_correction_attempts"], "max_correction_attempts", 0, 1)
    _integer(limits["max_taskspec_executions"], "max_taskspec_executions", 1, 6)
    _integer(limits["max_workflow_steps_total"], "max_workflow_steps_total", 1, 6)
    _integer(limits["max_acceptance_commands"], "max_acceptance_commands", 1, 6)

    proof = _exact(
        value["proof_requirements"],
        {"verify_proof", "required_verdict", "required_system_criteria"},
        "proof_requirements",
    )
    if (
        proof["verify_proof"] is not True
        or proof["required_verdict"] != VERDICT_PASS
        or proof["required_system_criteria"] != SYSTEM_CRITERION_IDS
    ):
        raise FusionInputError("P15.2 requires verifier PASS and SYSTEM-AC-001..005.")
    stops = _exact(value["stop_conditions"], STOP_CONDITION_FIELDS, "stop_conditions")
    if any(item is not True for item in stops.values()):
        raise FusionInputError("Every P15.2 stop condition must be true.")
    if not isinstance(value["test_only"], bool):
        raise FusionInputError("test_only must be boolean.")
    if value["test_only"] and any(not _is_test_path(path) for path in normalized):
        raise FusionInputError("test_only requires every approved path to be a test path.")
    return value


def compute_approval_digest(contract: dict[str, Any]) -> str:
    payload = dict(contract)
    payload.pop("approval_digest", None)
    payload.pop("artifact_digest", None)
    return _digest(payload, field="__none__")


def validate_acceptance_request(value: Any) -> dict[str, Any]:
    """Validate and canonicalize one human-authored Fusion milestone envelope."""
    return json.loads(_canonical(_validate_human_fields(value, request=True)))


def validate_acceptance_contract(value: Any) -> dict[str, Any]:
    contract = _validate_human_fields(value, request=False)
    baseline = _exact(contract["baseline"], BASELINE_FIELDS, "baseline")
    if (
        not isinstance(baseline["root"], str)
        or not Path(baseline["root"]).is_absolute()
        or not isinstance(baseline["branch"], str)
        or not baseline["branch"]
        or not isinstance(baseline["status_short"], str)
        or not isinstance(baseline["head"], str)
        or FULL_GIT_SHA_PATTERN.fullmatch(baseline["head"]) is None
    ):
        raise FusionInputError("Malformed canonical baseline.")
    if contract["approval_digest"] != compute_approval_digest(contract):
        raise FusionInputError("Approval digest mismatch.")
    if contract["artifact_digest"] != _digest(contract):
        raise FusionInputError("Acceptance contract artifact digest mismatch.")
    return json.loads(_canonical(contract))


def build_acceptance_contract(repository_root: Path, raw: dict[str, Any]) -> dict[str, Any]:
    if raw.get("record_type") == CONTRACT_TYPE:
        validated = validate_acceptance_contract(raw)
        human = {
            key: validated[key]
            for key in REQUEST_FIELDS
            if key not in {"record_type"}
        }
        human["record_type"] = REQUEST_TYPE
    else:
        human = _validate_human_fields(raw, request=True)
    root = repository_root.resolve()
    baseline = capture_repository_baseline(root)
    contract: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_type": CONTRACT_TYPE,
        "goal": human["goal"].strip(),
        "baseline": {
            "root": str(root),
            "head": baseline["head"],
            "branch": _branch(root),
            "status_short": baseline["status_short"],
        },
        "allowed_scope": list(human["allowed_scope"]),
        "permitted_classes": json.loads(_canonical(human["permitted_classes"])),
        "required_criteria": json.loads(_canonical(human["required_criteria"])),
        "aggregate_limits": json.loads(_canonical(human["aggregate_limits"])),
        "proof_requirements": json.loads(_canonical(human["proof_requirements"])),
        "stop_conditions": json.loads(_canonical(human["stop_conditions"])),
        "test_only": human["test_only"],
        "approval_digest": "",
        "artifact_digest": "",
    }
    contract["approval_digest"] = compute_approval_digest(contract)
    contract["artifact_digest"] = _digest(contract)
    return validate_acceptance_contract(contract)


def effective_aggregate_limits(contract: dict[str, Any]) -> dict[str, int]:
    requested = contract["aggregate_limits"]
    return {
        key: min(requested[key], ceiling)
        for key, ceiling in AGGREGATE_CEILINGS.items()
    }


def _fusion_root(root: Path) -> Path:
    return root / ".workbench" / "fusion"


def _fusion_dir(root: Path, session_id: str) -> Path:
    if SESSION_PATTERN.fullmatch(session_id) is None:
        raise FusionInputError("Invalid repository session ID.")
    return _fusion_root(root) / session_id


def _baseline_record(session_id: str, contract: dict[str, Any], root: Path) -> dict[str, Any]:
    record = {
        "schema_version": SCHEMA_VERSION,
        "record_type": BASELINE_TYPE,
        "session_id": session_id,
        "repository": contract["baseline"],
        "repository_identity": repository_identity(root),
        "contract_digest": contract["artifact_digest"],
        "artifact_digest": "",
    }
    record["artifact_digest"] = _digest(record)
    return record


def _initial_progress(
    session_id: str,
    contract: dict[str, Any],
    baseline: dict[str, Any],
    provider_id: str,
) -> dict[str, Any]:
    progress: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_type": PROGRESS_TYPE,
        "session_id": session_id,
        "state": "CREATED",
        "stop_reason": None,
        "contract_digest": contract["artifact_digest"],
        "baseline_digest": baseline["artifact_digest"],
        "latest_context_id": None,
        "context_count": 0,
        "attempt_count": 0,
        "pending_call_kind": "initial",
        "counters": {name: 0 for name in COUNTER_NAMES},
        "effective_limits": effective_aggregate_limits(contract),
        "provider": {"provider_id": provider_id, "runtime_kind": None},
        "workflows_total": 0,
        "workflows_completed": 0,
        "changed_files": [],
        "satisfied_criteria": [],
        "unsatisfied_criteria": [item["criterion_id"] for item in contract["required_criteria"]],
        "last_outcome": None,
        "last_feedback_digest": None,
        "tests": [],
        "proof": {"verdict": None, "checks_passed": 0, "checks_total": 0},
        "risk_signals": [],
        "digests": {"canonical": None, "projection": None, "output": None},
        "repository": dict(contract["baseline"]),
        "artifact_digest": "",
    }
    progress["artifact_digest"] = _digest(progress)
    return validate_progress(progress)


def validate_progress(value: Any) -> dict[str, Any]:
    progress = _exact(value, PROGRESS_FIELDS, "Fusion progress")
    if progress["schema_version"] != SCHEMA_VERSION or progress["record_type"] != PROGRESS_TYPE:
        raise FusionInputError("Unsupported Fusion progress contract.")
    if SESSION_PATTERN.fullmatch(progress["session_id"]) is None:
        raise FusionInputError("Malformed progress session ID.")
    if progress["state"] not in FUSION_STATES:
        raise FusionInputError("Malformed Fusion state.")
    if progress["stop_reason"] is not None and progress["stop_reason"] not in STOP_REASONS:
        raise FusionInputError("Malformed Fusion stop reason.")
    if set(progress["counters"]) != set(COUNTER_NAMES) or any(
        isinstance(item, bool) or not isinstance(item, int) or item < 0
        for item in progress["counters"].values()
    ):
        raise FusionInputError("Malformed Fusion counters.")
    if set(progress["effective_limits"]) != AGGREGATE_FIELDS:
        raise FusionInputError("Malformed effective aggregate limits.")
    if progress["pending_call_kind"] not in {None, "initial", "continuation", "correction"}:
        raise FusionInputError("Malformed pending provider call kind.")
    if progress["artifact_digest"] != _digest(progress):
        raise FusionInputError("Fusion progress artifact digest mismatch.")
    return json.loads(_canonical(progress))


def _event_digest(event: dict[str, Any]) -> str:
    return _digest(event)


def _append_event(directory: Path, progress: dict[str, Any], event_type: str, reason: str) -> None:
    path = directory / "events.jsonl"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise FusionInfrastructureError("Unable to read Fusion events.") from exc
    number = len(lines) + 1
    event = {
        "schema_version": SCHEMA_VERSION,
        "record_type": EVENT_TYPE,
        "event_id": f"evt-{number:06d}",
        "session_id": progress["session_id"],
        "parent_event_id": None if number == 1 else f"evt-{number - 1:06d}",
        "state": progress["state"],
        "event_type": event_type,
        "reason": reason[:240],
        "artifact_digest": "",
    }
    event["artifact_digest"] = _event_digest(event)
    try:
        with path.open("a", encoding="utf-8") as stream:
            stream.write(_canonical(event) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as exc:
        raise FusionInfrastructureError("Unable to append Fusion event.") from exc


def _validate_events(directory: Path, session_id: str, state: str) -> list[dict[str, Any]]:
    path = directory / "events.jsonl"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise FusionInputError("Unable to load Fusion events.") from exc
    if not lines:
        raise FusionInputError("Fusion event history must not be empty.")
    events: list[dict[str, Any]] = []
    expected_fields = {
        "schema_version", "record_type", "event_id", "session_id", "parent_event_id",
        "state", "event_type", "reason", "artifact_digest",
    }
    for number, line in enumerate(lines, 1):
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            raise FusionInputError("Malformed Fusion event history.") from exc
        _exact(event, expected_fields, "Fusion event")
        if (
            event["schema_version"] != SCHEMA_VERSION
            or event["record_type"] != EVENT_TYPE
            or event["event_id"] != f"evt-{number:06d}"
            or event["session_id"] != session_id
            or event["parent_event_id"] != (None if number == 1 else f"evt-{number - 1:06d}")
            or event["state"] not in FUSION_STATES
            or event["artifact_digest"] != _event_digest(event)
        ):
            raise FusionInputError("Malformed or tampered Fusion event history.")
        events.append(event)
    if events[-1]["state"] != state:
        raise FusionInputError("Fusion progress conflicts with event history.")
    return events


def render_acceptance_digest(contract: dict[str, Any], progress: dict[str, Any]) -> str:
    goal = " ".join(contract["goal"].split())[:100]
    state = f"{progress['state']} ({progress['stop_reason'] or '-'})"
    counters = progress["counters"]
    limits = progress["effective_limits"]
    changed = progress["changed_files"]
    changed_value = "none" if not changed else f"{len(changed)} file(s): " + ", ".join(changed)
    tests = progress["tests"]
    if tests:
        test_value = "; ".join(
            f"{item['criterion_id']} exit {item['actual_exit_code']}/{item['expected_exit_code']} "
            f"({item['execution_status']})"
            for item in tests
        )
    else:
        test_value = "none"
    proof = progress["proof"]
    provider = progress["provider"]
    provider_identity = provider["provider_id"] or "none"
    runtime_kind = provider["runtime_kind"] or "none"
    risks = ", ".join(progress["risk_signals"]) if progress["risk_signals"] else "none"
    digests = progress["digests"]
    short = lambda value: "none" if value is None else value[:12]
    if progress["state"] == "ACCEPTED":
        human_action = "NONE"
    elif progress["state"] == "BLOCKED":
        human_action = (
            "APPROVE_NEW_SCOPE"
            if progress["stop_reason"] in {
                "ENVELOPE_SCOPE_VIOLATION", "ENVELOPE_CLASS_VIOLATION",
                "ENVELOPE_BUDGET_EXHAUSTED", "BASELINE_DRIFT", "DIGEST_MISMATCH",
            }
            else "REVIEW_FAILURE"
        )
    else:
        human_action = "CONTINUE"
    next_command = (
        f"./ai develop goal .workbench/fusion/{progress['session_id']}/goal.json"
        if progress["state"] == "BLOCKED"
        else f"./ai develop status {progress['session_id']}"
        if progress["state"] in {"ACCEPTED", "CANCELLED"}
        else f"./ai develop continue {progress['session_id']}"
    )
    lines = [
        f"Goal: {goal}",
        f"State: {state}",
        f"Steps: workflows {progress['workflows_completed']}/{progress['workflows_total']} · "
        f"tasks {counters['taskspec_executions']}/{limits['max_taskspec_executions']} · "
        f"steps {counters['workflow_steps']}/{limits['max_workflow_steps_total']}",
        f"Provider: {provider_identity}/{runtime_kind} · initial {counters['initial_provider_calls']}/1 · "
        f"continuations {counters['automatic_continuations']}/{limits['max_automatic_continuations']} · "
        f"corrections {counters['correction_attempts']}/{limits['max_correction_attempts']}",
        f"Changed: {changed_value}",
        f"Tests: {test_value}",
        f"Proof: verifier {proof['verdict'] or 'none'} · checks {proof['checks_passed']}/{proof['checks_total']}",
        "Proven: " + (", ".join(progress["satisfied_criteria"]) or "none"),
        "Not proven: " + (", ".join(progress["unsatisfied_criteria"]) or "none"),
        f"Risk signals: {risks}",
        f"Digests: ctx {short(digests['canonical'])} · proj {short(digests['projection'])} · out {short(digests['output'])}",
        f"Human action: {human_action}",
        f"Next command: {next_command}",
    ]
    if len(lines) != 13:
        raise AssertionError("Fusion digest must contain exactly 13 lines.")
    return "\n".join(lines) + "\n"


def _save_progress(directory: Path, contract: dict[str, Any], progress: dict[str, Any]) -> None:
    progress["artifact_digest"] = _digest(progress)
    validate_progress(progress)
    _write_json(directory / "progress.json", progress)
    _write_text(directory / "digest.md", render_acceptance_digest(contract, progress))


def transition_fusion_state(
    directory: Path,
    contract: dict[str, Any],
    progress: dict[str, Any],
    new_state: str,
    *,
    event_type: str,
    reason: str,
) -> None:
    current = progress["state"]
    if new_state not in FUSION_STATE_TRANSITIONS[current]:
        raise FusionInputError(f"Illegal Fusion state transition: {current} -> {new_state}.")
    progress["state"] = new_state
    _append_event(directory, progress, event_type, reason)
    _save_progress(directory, contract, progress)


def create_fusion_session(root: Path, session: dict[str, Any], contract: dict[str, Any]) -> dict[str, Any]:
    load_session(root, session["session_id"])
    directory = _fusion_dir(root, session["session_id"])
    try:
        directory.mkdir(parents=True, exist_ok=False)
        (directory / "context").mkdir()
        (directory / "results").mkdir()
        (directory / "events.jsonl").touch(exist_ok=False)
    except OSError as exc:
        raise FusionInfrastructureError("Unable to create Fusion projection layout.") from exc
    baseline = _baseline_record(session["session_id"], contract, root)
    provider_id = session["provider_preference"] or "codex"
    try:
        runtime_adapter(provider_id)
    except UnknownProviderError as exc:
        raise FusionInputError(str(exc)) from exc
    progress = _initial_progress(session["session_id"], contract, baseline, provider_id)
    _write_json(directory / "goal.json", contract)
    _write_json(directory / "baseline.json", baseline)
    _append_event(directory, progress, "fusion_created", "Human-approved Fusion projection created.")
    _save_progress(directory, contract, progress)
    return progress


def _validate_baseline_record(value: Any, root: Path, session_id: str, contract: dict[str, Any]) -> dict[str, Any]:
    fields = {
        "schema_version", "record_type", "session_id", "repository",
        "repository_identity", "contract_digest", "artifact_digest",
    }
    record = _exact(value, fields, "Fusion baseline")
    if (
        record["schema_version"] != SCHEMA_VERSION
        or record["record_type"] != BASELINE_TYPE
        or record["session_id"] != session_id
        or record["repository"] != contract["baseline"]
        or record["repository_identity"] != repository_identity(root)
        or record["contract_digest"] != contract["artifact_digest"]
        or record["artifact_digest"] != _digest(record)
    ):
        raise FusionInputError("Malformed or tampered Fusion baseline.")
    return record


def _validate_wrapper(value: dict[str, Any], session_id: str) -> None:
    if value.get("session_id") != session_id or value.get("artifact_digest") != _digest(value):
        raise FusionInputError("Malformed or tampered Fusion result wrapper.")
    record_type = value.get("record_type")
    if record_type == RUNTIME_REQUEST_TYPE:
        _exact(value, {"schema_version", "record_type", "session_id", "attempt_id", "request", "artifact_digest"}, "runtime request wrapper")
        validate_runtime_request(value["request"])
    elif record_type == RUNTIME_RESULT_TYPE:
        _exact(value, {"schema_version", "record_type", "session_id", "attempt_id", "result", "artifact_digest"}, "runtime result wrapper")
        validate_runtime_result(value["result"])
    elif record_type == WORKFLOW_PLAN_TYPE:
        _exact(value, {"schema_version", "record_type", "session_id", "attempt_id", "workflow", "artifact_digest"}, "workflow plan wrapper")
        validate_workflow(value["workflow"])
    elif record_type == WORKFLOW_RESULT_TYPE:
        _exact(value, {"schema_version", "record_type", "session_id", "attempt_id", "workflow", "result", "exit_code", "artifact_digest"}, "workflow execution wrapper")
        validate_workflow(value["workflow"])
    elif record_type == "fusion_feedback_packet":
        validate_feedback_packet(value)
    else:
        raise FusionInputError("Unknown Fusion result record type.")


def load_fusion_session(root: Path, session_id: str) -> tuple[Path, dict[str, Any], dict[str, Any], dict[str, Any]]:
    try:
        load_session(root, session_id)
    except SessionError as exc:
        raise FusionInputError(str(exc)) from exc
    directory = _fusion_dir(root, session_id)
    expected = {"goal.json", "baseline.json", "context", "events.jsonl", "progress.json", "results", "digest.md"}
    try:
        actual = {item.name for item in directory.iterdir()}
    except OSError as exc:
        raise FusionInputError("Unknown Fusion session.") from exc
    if actual != expected or not (directory / "context").is_dir() or not (directory / "results").is_dir():
        raise FusionInputError("Fusion projection layout is corrupt.")
    contract = validate_acceptance_contract(_read_json(directory / "goal.json", "Fusion goal"))
    baseline = _validate_baseline_record(
        _read_json(directory / "baseline.json", "Fusion baseline"), root, session_id, contract
    )
    progress = validate_progress(_read_json(directory / "progress.json", "Fusion progress"))
    if (
        progress["session_id"] != session_id
        or progress["contract_digest"] != contract["artifact_digest"]
        or progress["baseline_digest"] != baseline["artifact_digest"]
        or progress["effective_limits"] != effective_aggregate_limits(contract)
    ):
        raise FusionInputError("Fusion progress linkage mismatch.")
    _validate_events(directory, session_id, progress["state"])
    try:
        manifests: dict[str, dict[str, Any]] = {}
        for path in sorted((directory / "context").glob("*.json")):
            manifest = validate_context_manifest(_read_json(path, "Fusion context manifest"))
            if manifest["session_id"] != session_id or path.stem != manifest["compilation_id"]:
                raise FusionInputError("Fusion context manifest linkage mismatch.")
            manifests[path.stem] = manifest
        if progress["latest_context_id"] is not None and progress["latest_context_id"] not in manifests:
            raise FusionInputError("Latest Fusion context manifest is missing.")
        for path in sorted((directory / "results").glob("*.json")):
            _validate_wrapper(_read_json(path, "Fusion result"), session_id)
    except (
        FusionContextError,
        FusionFeedbackError,
        RuntimeContractError,
        WorkflowContractError,
        TaskSpecContractError,
    ) as exc:
        raise FusionInputError("Fusion session contains a corrupt persisted artifact.") from exc
    digest_text = render_acceptance_digest(contract, progress)
    try:
        stored_digest = (directory / "digest.md").read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise FusionInputError("Unable to load Fusion digest.") from exc
    if stored_digest != digest_text:
        raise FusionInputError("Fusion acceptance digest mismatch.")
    return directory, contract, baseline, progress


def increment_counter(progress: dict[str, Any], name: str, amount: int = 1) -> None:
    if name not in COUNTER_NAMES or isinstance(amount, bool) or not isinstance(amount, int) or amount < 0:
        raise FusionInputError("Invalid Fusion counter increment.")
    limits = progress["effective_limits"]
    limit_by_counter = {
        "automatic_continuations": "max_automatic_continuations",
        "correction_attempts": "max_correction_attempts",
        "taskspec_executions": "max_taskspec_executions",
        "workflow_steps": "max_workflow_steps_total",
        "acceptance_command_executions": "max_acceptance_commands",
    }
    if name in limit_by_counter and progress["counters"][name] + amount > limits[limit_by_counter[name]]:
        raise FusionPolicyStop("ENVELOPE_BUDGET_EXHAUSTED", f"Counter exhausted: {name}.")
    if name in {"initial_provider_calls", "automatic_continuations", "correction_attempts"}:
        provider_total = sum(
            progress["counters"][item]
            for item in ("initial_provider_calls", "automatic_continuations", "correction_attempts")
        )
        if provider_total + amount > limits["max_provider_calls_total"]:
            raise FusionPolicyStop("ENVELOPE_BUDGET_EXHAUSTED", "Total provider-call budget exhausted.")
        if name == "initial_provider_calls" and progress["counters"][name] + amount > 1:
            raise FusionPolicyStop("ENVELOPE_BUDGET_EXHAUSTED", "Initial provider call already consumed.")
    progress["counters"][name] += amount


def _check_execution_capacity(progress: dict[str, Any], step_count: int) -> None:
    counters = progress["counters"]
    limits = progress["effective_limits"]
    checks = (
        ("taskspec_executions", "max_taskspec_executions"),
        ("workflow_steps", "max_workflow_steps_total"),
        ("acceptance_command_executions", "max_acceptance_commands"),
    )
    for counter_name, limit_name in checks:
        if counters[counter_name] + step_count > limits[limit_name]:
            raise FusionPolicyStop("ENVELOPE_BUDGET_EXHAUSTED", f"Insufficient {counter_name} budget.")


def _gate_one(steps: list[dict[str, Any]], contract: dict[str, Any]) -> None:
    if len(steps) > contract["permitted_classes"]["workflow_max_steps"]:
        raise FusionPolicyStop("ENVELOPE_CLASS_VIOLATION", "Proposed workflow exceeds the approved step class.")
    approved_scope = set(contract["allowed_scope"])
    edit_types = set(contract["permitted_classes"]["edit_types"])
    required_commands = {
        (tuple(item["argv"]), item["expected_exit_code"])
        for item in contract["required_criteria"]
    }
    for step in steps:
        if step["target_file"] not in approved_scope:
            raise FusionPolicyStop("ENVELOPE_SCOPE_VIOLATION", f"Target is outside approved scope: {step['target_file']}.")
        if step["edit"]["type"] not in edit_types:
            raise FusionPolicyStop("ENVELOPE_CLASS_VIOLATION", "Proposed edit type is not approved.")
        if (tuple(step["acceptance_argv"]), 0) not in required_commands:
            raise FusionPolicyStop("ENVELOPE_CLASS_VIOLATION", "Proposed acceptance command is not human-approved.")
        if step["verify_proof"] is not True:
            raise FusionPolicyStop("ENVELOPE_CLASS_VIOLATION", "Proof verification cannot be disabled.")


def validate_five_gates(
    *,
    repository_root: Path,
    session_id: str,
    attempt_id: str,
    proposal: Any,
    contract: dict[str, Any],
    progress: dict[str, Any],
) -> dict[str, Any]:
    try:
        steps = _validate_proposal(proposal)
    except WorkflowContractError as exc:
        raise FusionPolicyStop("INVALID_PROVIDER_RESULT", str(exc)) from exc
    # GATE 1: approval envelope and digest-linked human authority.
    if contract["approval_digest"] != compute_approval_digest(contract):
        raise FusionPolicyStop("DIGEST_MISMATCH", "Approval envelope digest changed.")
    _gate_one(steps, contract)
    # GATE 2: independent aggregate counters.
    _check_execution_capacity(progress, len(steps))
    goal = {
        "schema_version": 1,
        "record_type": "bounded_workflow_goal",
        "workflow_id": f"FUSION-{session_id[8:]}-{attempt_id}",
        "goal": contract["goal"],
        "repository_root": str(repository_root),
        "steps": steps,
    }
    try:
        workflow = build_bounded_workflow(
            goal, expected_status_short=progress["repository"]["status_short"]
        )
        # GATE 3: canonical Workflow validation.
        validate_workflow(workflow)
        # GATE 4: explicit canonical TaskSpec validation.
        for step in workflow["steps"]:
            validate_task_spec_contract(step["task_spec"])
        # GATE 5: existing local effective-budget clamp.
        for step in workflow["steps"]:
            effective = calculate_effective_budgets(step["task_spec"])
            if any(effective[key] > LOCAL_BUDGET_CEILINGS[key] for key in effective if key != "max_lines_changed"):
                raise FusionInputError("Effective TaskSpec budgets widened a local ceiling.")
        _preflight_workflow(
            workflow,
            expected_status_short=progress["repository"]["status_short"],
            expected_changed_paths=capture_worktree_changed_paths(repository_root),
        )
    except RepositoryBaselineError as exc:
        raise FusionPolicyStop("BASELINE_DRIFT", str(exc)) from exc
    except (WorkflowContractError, TaskSpecContractError) as exc:
        raise FusionPolicyStop("INVALID_PROVIDER_RESULT", str(exc)) from exc
    except FusionInputError:
        raise
    except Exception as exc:
        if type(exc).__module__ == "ai_task_runner":
            raise FusionPolicyStop("INVALID_PROVIDER_RESULT", str(exc)) from exc
        raise
    return workflow


def _wrapper(record_type: str, session_id: str, attempt_id: str, **facts: Any) -> dict[str, Any]:
    value = {
        "schema_version": SCHEMA_VERSION,
        "record_type": record_type,
        "session_id": session_id,
        "attempt_id": attempt_id,
        **facts,
        "artifact_digest": "",
    }
    value["artifact_digest"] = _digest(value)
    return value


def _latest_manifest(directory: Path, progress: dict[str, Any]) -> dict[str, Any] | None:
    context_id = progress["latest_context_id"]
    if context_id is None:
        return None
    return validate_context_manifest(_read_json(directory / "context" / f"{context_id}.json", "context manifest"))


def _compile(
    root: Path,
    directory: Path,
    contract: dict[str, Any],
    progress: dict[str, Any],
    relation: str,
    feedback: dict[str, Any] | None,
) -> dict[str, Any]:
    parent = _latest_manifest(directory, progress)
    compilation_id = f"compilation-{progress['context_count'] + 1:06d}"
    projection = None if feedback is None else project_feedback_for_provider(feedback)
    manifest = compile_task_context(
        repository_root=root,
        session_id=progress["session_id"],
        compilation_id=compilation_id,
        contract=contract,
        progress=progress,
        expected_status_short=progress["repository"]["status_short"],
        relation=relation,
        parent_manifest=parent,
        feedback_projection=projection,
        feedback_packet=feedback,
    )
    _write_json(directory / "context" / f"{compilation_id}.json", manifest)
    progress["latest_context_id"] = compilation_id
    progress["context_count"] += 1
    progress["digests"]["canonical"] = manifest["canonical_digest"]
    progress["digests"]["projection"] = manifest["projection_digest"]
    return manifest


def _invoke_provider(
    root: Path,
    directory: Path,
    contract: dict[str, Any],
    progress: dict[str, Any],
    manifest: dict[str, Any],
    call_kind: str,
) -> dict[str, Any]:
    counter = {
        "initial": "initial_provider_calls",
        "continuation": "automatic_continuations",
        "correction": "correction_attempts",
    }[call_kind]
    increment_counter(progress, counter)
    progress["attempt_count"] += 1
    attempt_id = f"attempt-{progress['attempt_count']:06d}"
    progress["pending_call_kind"] = None
    transition_fusion_state(
        directory, contract, progress, "MODEL_ACTIVE",
        event_type="provider_started", reason=f"Fresh full-rehydrate {call_kind} provider call started.",
    )
    request = validate_runtime_request(
        {
            "schema_version": 1,
            "record_type": "coding_agent_runtime_request",
            "provider_id": progress["provider"]["provider_id"],
            "requested_capability": CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
            "repository_root": str(root),
            "prompt": manifest["provider_projection"],
            "output_schema": builder_output_schema(),
            "context_digest": manifest["projection_digest"],
            "input_artifact_digest": manifest["artifact_digest"],
            "authority": {
                "mode": "proposal_only",
                "allowed_paths": contract["allowed_scope"],
                "mutation_authorized": False,
                "execution_authorized": False,
            },
        }
    )
    request_record = _wrapper(
        RUNTIME_REQUEST_TYPE, progress["session_id"], attempt_id, request=request
    )
    _write_json(directory / "results" / f"{attempt_id}-request.json", request_record)
    try:
        result = runtime_adapter(progress["provider"]["provider_id"]).start(request)
        result = validate_runtime_result(result)
    except (RuntimeContractError, ProviderGatewayError) as exc:
        raise FusionPolicyStop("INVALID_PROVIDER_RESULT", str(exc), EXIT_INFRA) from exc
    result_record = _wrapper(
        RUNTIME_RESULT_TYPE, progress["session_id"], attempt_id, result=result
    )
    _write_json(directory / "results" / f"{attempt_id}-runtime.json", result_record)
    progress["provider"] = {
        "provider_id": result["provider"]["provider_id"],
        "runtime_kind": result["provider"]["runtime_kind"],
    }
    progress["digests"]["output"] = result["output_artifact_digest"]
    if result["status"] != "succeeded":
        raise FusionPolicyStop("INVALID_PROVIDER_RESULT", "Provider did not return a proposal.", EXIT_INFRA)
    transition_fusion_state(
        directory, contract, progress, "PREVIEW_READY",
        event_type="provider_completed", reason="Proposal-only provider result validated and persisted.",
    )
    return {"attempt_id": attempt_id, "result": result}


def _persist_plan(directory: Path, progress: dict[str, Any], attempt_id: str, workflow: dict[str, Any]) -> None:
    record = _wrapper(
        WORKFLOW_PLAN_TYPE, progress["session_id"], attempt_id, workflow=workflow
    )
    _write_json(directory / "results" / f"{attempt_id}-plan.json", record)


def _execute(
    root: Path,
    directory: Path,
    contract: dict[str, Any],
    progress: dict[str, Any],
    manifest: dict[str, Any],
    attempt_id: str,
    runtime_result: dict[str, Any],
    workflow: dict[str, Any],
) -> tuple[dict[str, Any], int]:
    validate_live_sources(root, manifest)
    transition_fusion_state(
        directory, contract, progress, "APPROVED",
        event_type="gates_passed", reason="Approval envelope and all five validation gates passed.",
    )
    transition_fusion_state(
        directory, contract, progress, "EXECUTING",
        event_type="workflow_started", reason="Canonical bounded Workflow execution started.",
    )
    result, exit_code = run_workflow(
        workflow,
        expected_status_short=progress["repository"]["status_short"],
        expected_changed_paths=capture_worktree_changed_paths(root),
    )
    execution_record = _wrapper(
        WORKFLOW_RESULT_TYPE,
        progress["session_id"],
        attempt_id,
        workflow=workflow,
        result=result,
        exit_code=exit_code,
    )
    _write_json(directory / "results" / f"{attempt_id}-workflow.json", execution_record)
    actual_steps = result["steps_completed"]
    acceptance_count = sum(
        isinstance(step.get("report_path"), str) for step in result["steps"]
    )
    increment_counter(progress, "taskspec_executions", actual_steps)
    increment_counter(progress, "workflow_steps", actual_steps)
    increment_counter(progress, "acceptance_command_executions", acceptance_count)
    progress["workflows_total"] += 1
    progress["workflows_completed"] += 1
    current = capture_repository_baseline(root)
    progress["repository"] = {
        "root": str(root),
        "head": current["head"],
        "branch": _branch(root),
        "status_short": current["status_short"],
    }
    prior_feedback = [
        validate_feedback_packet(_read_json(path, "prior feedback packet"))
        for path in sorted((directory / "results").glob("*-feedback.json"))
    ]
    feedback = build_feedback_packet(
        repository_root=root,
        session_id=progress["session_id"],
        attempt_id=attempt_id,
        workflow_result=result,
        contract=contract,
        context_manifest=manifest,
        runtime_result=runtime_result,
        prior_packets=prior_feedback,
    )
    _write_json(directory / "results" / f"{attempt_id}-feedback.json", feedback)
    progress["changed_files"] = feedback["changed_files"]
    progress["satisfied_criteria"] = [
        item["criterion_id"] for item in feedback["required_criteria"] if item["satisfied"]
    ]
    progress["unsatisfied_criteria"] = [
        item["criterion_id"] for item in feedback["required_criteria"] if not item["satisfied"]
    ]
    progress["last_outcome"] = result["terminal_outcome"]
    progress["last_feedback_digest"] = feedback["packet_digest"]
    progress["tests"] = [
        {
            "criterion_id": item["criterion_id"],
            "execution_status": item["execution_status"],
            "actual_exit_code": item["actual_exit_code"],
            "expected_exit_code": item["expected_exit_code"],
        }
        for item in feedback["required_criteria"]
        if item["execution_status"] is not None
    ]
    progress["proof"] = {
        "verdict": feedback["verifier"]["verdict"],
        "checks_passed": feedback["verifier"]["checks_passed"],
        "checks_total": feedback["verifier"]["checks_total"],
    }
    progress["risk_signals"] = feedback["risk_signals"]
    transition_fusion_state(
        directory, contract, progress, "FEEDBACK_READY",
        event_type="feedback_ready", reason="Factual execution and verifier feedback packet persisted.",
    )
    return feedback, exit_code


def _decide(
    directory: Path,
    contract: dict[str, Any],
    progress: dict[str, Any],
    feedback: dict[str, Any],
    workflow_exit: int,
) -> tuple[str | None, int | None]:
    if (
        not progress["unsatisfied_criteria"]
        and feedback["verifier"]["verdict"] == VERDICT_PASS
    ):
        transition_fusion_state(
            directory, contract, progress, "ACCEPTED",
            event_type="accepted", reason="All human-required criteria and verifier proof passed.",
        )
        return None, EXIT_SUCCESS
    if feedback["verifier"]["verdict"] != VERDICT_PASS and workflow_exit == EXIT_STEP_FAILED and feedback["outcome"]["terminal_outcome"] == "PROOF_VERIFICATION_FAILED":
        raise FusionPolicyStop(
            "PROOF_VERIFICATION_FAILED", "Verifier proof did not pass.", EXIT_ACCEPTANCE_FAILURE
        )
    if workflow_exit == EXIT_SUCCESS and progress["unsatisfied_criteria"]:
        if progress["counters"]["automatic_continuations"] >= progress["effective_limits"]["max_automatic_continuations"]:
            raise FusionPolicyStop("ENVELOPE_BUDGET_EXHAUSTED", "Automatic continuation budget exhausted.")
        progress["pending_call_kind"] = "continuation"
        transition_fusion_state(
            directory, contract, progress, "CONTINUING",
            event_type="continuation_selected", reason="Required criteria remain after a successful Workflow.",
        )
        return "continuation", None
    if workflow_exit == EXIT_STEP_FAILED:
        if progress["counters"]["correction_attempts"] >= progress["effective_limits"]["max_correction_attempts"]:
            raise FusionPolicyStop("ENVELOPE_BUDGET_EXHAUSTED", "Correction budget exhausted.", EXIT_ACCEPTANCE_FAILURE)
        progress["pending_call_kind"] = "correction"
        transition_fusion_state(
            directory, contract, progress, "CONTINUING",
            event_type="correction_selected", reason="Execution failure has one bounded correction opportunity.",
        )
        return "correction", None
    if workflow_exit == EXIT_POLICY_STOP:
        raise FusionPolicyStop("INVALID_PROVIDER_RESULT", "Canonical Workflow stopped on policy.")
    if workflow_exit == EXIT_EXECUTION_ERROR:
        raise FusionInfrastructureError("Canonical Workflow execution infrastructure failed.")
    raise FusionPolicyStop("NO_PROGRESS", "No deterministic closed-loop progress path remains.", EXIT_ACCEPTANCE_FAILURE)


def _block(
    directory: Path,
    contract: dict[str, Any],
    progress: dict[str, Any],
    reason: str,
    message: str,
) -> None:
    if progress["state"] in TERMINAL_STATES:
        return
    progress["stop_reason"] = reason
    transition_fusion_state(
        directory, contract, progress, "BLOCKED",
        event_type="blocked", reason=message,
    )


def _validate_live_repository(root: Path, progress: dict[str, Any]) -> None:
    current = capture_repository_baseline(root)
    if (
        current["head"] != progress["repository"]["head"]
        or current["status_short"] != progress["repository"]["status_short"]
        or _branch(root) != progress["repository"]["branch"]
    ):
        raise FusionPolicyStop("BASELINE_DRIFT", "Live repository facts changed since the last Fusion checkpoint.")


def _validate_feedback_targets(root: Path, feedback: dict[str, Any]) -> set[str]:
    expected_paths = set(feedback["changed_files"])
    recorded_paths: set[str] = set()
    for report in feedback["task_reports"]:
        relative = report["target_file"]
        recorded_paths.add(relative)
        path = root / relative
        expected_sha = report["target_sha256_after"]
        actual_sha = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        if actual_sha != expected_sha:
            raise FusionPolicyStop(
                "STALE_CONTEXT", f"Task-owned target changed after feedback: {relative}."
            )
    if not recorded_paths.issubset(expected_paths):
        raise FusionInputError("Feedback target hashes conflict with changed-file evidence.")
    return recorded_paths


def _run_loop(
    root: Path,
    directory: Path,
    contract: dict[str, Any],
    progress: dict[str, Any],
    *,
    initial_relation: str,
    initial_feedback: dict[str, Any] | None = None,
) -> int:
    feedback = initial_feedback
    relation = initial_relation
    call_kind = progress["pending_call_kind"] or "initial"
    while True:
        previous = _latest_manifest(directory, progress)
        manifest = _compile(root, directory, contract, progress, relation, feedback)
        if progress["state"] == "CREATED":
            transition_fusion_state(
                directory, contract, progress, "GROUNDED",
                event_type="context_compiled", reason="Full four-layer context compiled.",
            )
        elif progress["state"] != "CONTINUING":
            raise FusionInputError("Context compilation started from an invalid Fusion state.")
        if (
            previous is not None
            and relation in {"continuation", "correction"}
            and manifest["canonical_digest"] == previous["canonical_digest"]
        ):
            raise FusionPolicyStop("NO_PROGRESS", "Canonical context did not change.")
        exchange = _invoke_provider(
            root, directory, contract, progress, manifest, call_kind
        )
        workflow = validate_five_gates(
            repository_root=root,
            session_id=progress["session_id"],
            attempt_id=exchange["attempt_id"],
            proposal=exchange["result"]["proposal"],
            contract=contract,
            progress=progress,
        )
        _persist_plan(directory, progress, exchange["attempt_id"], workflow)
        feedback, workflow_exit = _execute(
            root,
            directory,
            contract,
            progress,
            manifest,
            exchange["attempt_id"],
            exchange["result"],
            workflow,
        )
        next_kind, terminal_exit = _decide(
            directory, contract, progress, feedback, workflow_exit
        )
        if terminal_exit is not None:
            return terminal_exit
        call_kind = next_kind or "continuation"
        relation = call_kind


def prepare_development(
    root: Path,
    raw: dict[str, Any],
    approval_digest: str,
    *,
    provider_id: str = "codex",
    session_id: str | None = None,
) -> dict[str, Any]:
    contract = build_acceptance_contract(root, raw)
    if not isinstance(approval_digest, str) or approval_digest != contract["approval_digest"]:
        raise FusionInputError("Human-echoed approval digest does not match the live approval envelope.")
    try:
        runtime_adapter(provider_id)
    except UnknownProviderError as exc:
        raise FusionInputError(str(exc)) from exc
    session_path = (
        root / ".workbench" / "sessions" / session_id / "session.json"
        if session_id is not None
        else None
    )
    if session_path is not None and session_path.is_file():
        session, turns = load_session(root, session_id)
        if (
            turns
            or session["title"] != contract["goal"][:500]
            or session["provider_preference"] != provider_id
            or session["creation_head"] != contract["baseline"]["head"]
        ):
            raise FusionInputError("Reserved repository session conflicts with the Fusion milestone.")
    else:
        session = create_session(
            root,
            title=contract["goal"][:500],
            provider=provider_id,
            session_id=session_id,
        )
    if session["creation_head"] != contract["baseline"]["head"]:
        raise FusionPolicyStop("BASELINE_DRIFT", "Repository changed before session creation.")
    return create_fusion_session(root, session, contract)


def start_development(
    root: Path,
    raw: dict[str, Any],
    approval_digest: str,
    *,
    provider_id: str = "codex",
    session_id: str | None = None,
) -> tuple[dict[str, Any], int]:
    progress = prepare_development(
        root,
        raw,
        approval_digest,
        provider_id=provider_id,
        session_id=session_id,
    )
    directory, contract, _, progress = load_fusion_session(root, progress["session_id"])
    try:
        code = _run_loop(
            root, directory, contract, progress, initial_relation="initial"
        )
    except FusionPolicyStop as exc:
        _block(directory, contract, progress, exc.reason, str(exc))
        code = exc.exit_code
    except FusionContextPolicyStop as exc:
        reason = "STALE_CONTEXT" if str(exc).startswith("STALE_CONTEXT") else "BASELINE_DRIFT"
        _block(directory, contract, progress, reason, str(exc))
        code = EXIT_POLICY
    except (FusionContextError, FusionFeedbackError, RuntimeContractError, WorkflowContractError, TaskSpecContractError) as exc:
        _block(directory, contract, progress, "INVALID_PROVIDER_RESULT", str(exc))
        code = EXIT_POLICY
    except Exception as exc:
        _block(directory, contract, progress, "INVALID_PROVIDER_RESULT", str(exc))
        code = EXIT_INFRA
    return progress, code


def _load_attempt_result(directory: Path, progress: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    attempt_id = f"attempt-{progress['attempt_count']:06d}"
    wrapper = _read_json(directory / "results" / f"{attempt_id}-runtime.json", "runtime result")
    _validate_wrapper(wrapper, progress["session_id"])
    return attempt_id, wrapper["result"]


def _load_workflow_result(directory: Path, progress: dict[str, Any]) -> tuple[dict[str, Any], int]:
    attempt_id = f"attempt-{progress['attempt_count']:06d}"
    wrapper = _read_json(
        directory / "results" / f"{attempt_id}-workflow.json",
        "workflow result",
    )
    _validate_wrapper(wrapper, progress["session_id"])
    exit_code = wrapper.get("exit_code")
    if (
        wrapper.get("record_type") != WORKFLOW_RESULT_TYPE
        or wrapper.get("attempt_id") != attempt_id
        or isinstance(exit_code, bool)
        or exit_code not in {
            EXIT_SUCCESS,
            EXIT_STEP_FAILED,
            EXIT_POLICY_STOP,
            EXIT_EXECUTION_ERROR,
        }
    ):
        raise FusionInputError("Workflow result does not match the current Fusion attempt.")
    return wrapper["result"], exit_code


def _load_feedback(directory: Path, progress: dict[str, Any]) -> dict[str, Any]:
    attempt_id = f"attempt-{progress['attempt_count']:06d}"
    return validate_feedback_packet(
        _read_json(directory / "results" / f"{attempt_id}-feedback.json", "feedback packet")
    )


def continue_development(root: Path, session_id: str) -> tuple[dict[str, Any], int]:
    directory, contract, _, progress = load_fusion_session(root, session_id)
    if progress["state"] in TERMINAL_STATES:
        raise FusionInputError("Terminal Fusion sessions cannot continue.")
    try:
        _validate_live_repository(root, progress)
        latest = _latest_manifest(directory, progress)
        recovery_feedback = (
            _load_feedback(directory, progress)
            if progress["state"] in {"FEEDBACK_READY", "CONTINUING"}
            else None
        )
        if latest is not None:
            if recovery_feedback is None:
                validate_live_sources(root, latest)
            else:
                recorded_targets = _validate_feedback_targets(root, recovery_feedback)
                validate_live_sources(
                    root,
                    latest,
                    expected_changed_paths=recorded_targets,
                )
        state = progress["state"]
        if state == "CREATED":
            code = _run_loop(root, directory, contract, progress, initial_relation="initial")
        elif state == "GROUNDED":
            if latest is None or progress["counters"]["initial_provider_calls"] != 0:
                raise FusionPolicyStop("STALE_CONTEXT", "Interrupted grounding cannot be resumed safely.")
            exchange = _invoke_provider(root, directory, contract, progress, latest, "initial")
            workflow = validate_five_gates(
                repository_root=root, session_id=session_id, attempt_id=exchange["attempt_id"],
                proposal=exchange["result"]["proposal"], contract=contract, progress=progress,
            )
            _persist_plan(directory, progress, exchange["attempt_id"], workflow)
            feedback, workflow_exit = _execute(
                root, directory, contract, progress, latest, exchange["attempt_id"], exchange["result"], workflow
            )
            _, terminal = _decide(directory, contract, progress, feedback, workflow_exit)
            code = terminal if terminal is not None else _run_loop(
                root, directory, contract, progress, initial_relation="rehydrate", initial_feedback=feedback
            )
        elif state == "MODEL_ACTIVE":
            try:
                attempt_id, result = _load_attempt_result(directory, progress)
            except FusionInputError as exc:
                raise FusionPolicyStop("INVALID_PROVIDER_RESULT", "Interrupted provider call has no valid result.") from exc
            transition_fusion_state(
                directory, contract, progress, "PREVIEW_READY",
                event_type="provider_recovered", reason="Persisted provider result recovered after interruption.",
            )
            workflow = validate_five_gates(
                repository_root=root, session_id=session_id, attempt_id=attempt_id,
                proposal=result["proposal"], contract=contract, progress=progress,
            )
            _persist_plan(directory, progress, attempt_id, workflow)
            feedback, workflow_exit = _execute(
                root, directory, contract, progress, latest, attempt_id, result, workflow
            )
            _, terminal = _decide(directory, contract, progress, feedback, workflow_exit)
            code = terminal if terminal is not None else _run_loop(
                root, directory, contract, progress, initial_relation="rehydrate", initial_feedback=feedback
            )
        elif state == "PREVIEW_READY":
            attempt_id, result = _load_attempt_result(directory, progress)
            workflow = validate_five_gates(
                repository_root=root, session_id=session_id, attempt_id=attempt_id,
                proposal=result["proposal"], contract=contract, progress=progress,
            )
            _persist_plan(directory, progress, attempt_id, workflow)
            feedback, workflow_exit = _execute(
                root, directory, contract, progress, latest, attempt_id, result, workflow
            )
            _, terminal = _decide(directory, contract, progress, feedback, workflow_exit)
            code = terminal if terminal is not None else _run_loop(
                root, directory, contract, progress, initial_relation="rehydrate", initial_feedback=feedback
            )
        elif state == "FEEDBACK_READY":
            feedback = recovery_feedback or _load_feedback(directory, progress)
            _, workflow_exit = _load_workflow_result(directory, progress)
            _, terminal = _decide(directory, contract, progress, feedback, workflow_exit)
            code = terminal if terminal is not None else _run_loop(
                root, directory, contract, progress, initial_relation="rehydrate", initial_feedback=feedback
            )
        elif state == "CONTINUING":
            feedback = recovery_feedback or _load_feedback(directory, progress)
            code = _run_loop(
                root, directory, contract, progress, initial_relation="rehydrate", initial_feedback=feedback
            )
        elif state == "APPROVED":
            raise FusionPolicyStop("STALE_CONTEXT", "Approved interrupted execution lacks a safe execution checkpoint.")
        else:
            raise FusionPolicyStop("STALE_CONTEXT", "Interrupted execution cannot be resumed without exact evidence.")
    except FusionPolicyStop as exc:
        _block(directory, contract, progress, exc.reason, str(exc))
        code = exc.exit_code
    except FusionContextPolicyStop as exc:
        reason = "STALE_CONTEXT" if str(exc).startswith("STALE_CONTEXT") else "BASELINE_DRIFT"
        _block(directory, contract, progress, reason, str(exc))
        code = EXIT_POLICY
    except Exception as exc:
        _block(directory, contract, progress, "INVALID_PROVIDER_RESULT", str(exc))
        code = EXIT_INFRA
    return progress, code


def status_record(root: Path, session_id: str) -> dict[str, Any]:
    _, contract, baseline, progress = load_fusion_session(root, session_id)
    record = {
        "schema_version": SCHEMA_VERSION,
        "record_type": STATUS_TYPE,
        "session_id": session_id,
        "state": progress["state"],
        "stop_reason": progress["stop_reason"],
        "contract_digest": contract["artifact_digest"],
        "baseline_digest": baseline["artifact_digest"],
        "progress_digest": progress["artifact_digest"],
        "counters": progress["counters"],
        "effective_limits": progress["effective_limits"],
        "satisfied_criteria": progress["satisfied_criteria"],
        "unsatisfied_criteria": progress["unsatisfied_criteria"],
        "digest": render_acceptance_digest(contract, progress),
        "artifact_digest": "",
    }
    record["artifact_digest"] = _digest(record)
    return record


def _emit_error(exc: BaseException) -> None:
    print(f"ERROR: {type(exc).__name__}: {str(exc).splitlines()[0][:500]}", file=sys.stderr)


def run_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bounded Linux AI Workbench Fusion development.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    goal = subparsers.add_parser("goal")
    goal.add_argument("contract")
    start = subparsers.add_parser("start")
    start.add_argument("contract")
    start.add_argument("approval_digest")
    continuation = subparsers.add_parser("continue")
    continuation.add_argument("session_id")
    status = subparsers.add_parser("status")
    status.add_argument("session_id")
    status.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    root = Path.cwd().resolve()
    try:
        if args.command == "goal":
            contract = build_acceptance_contract(root, _load_input(args.contract))
            print(_canonical(contract))
            return EXIT_SUCCESS
        if args.command == "start":
            progress, code = start_development(
                root, _load_input(args.contract), args.approval_digest
            )
            directory, contract, _, loaded = load_fusion_session(root, progress["session_id"])
            del directory
            print(render_acceptance_digest(contract, loaded), end="")
            return code
        if args.command == "continue":
            progress, code = continue_development(root, args.session_id)
            _, contract, _, loaded = load_fusion_session(root, progress["session_id"])
            print(render_acceptance_digest(contract, loaded), end="")
            return code
        record = status_record(root, args.session_id)
        print(_canonical(record) if args.json else record["digest"], end="\n" if args.json else "")
        return EXIT_SUCCESS
    except (FusionInputError, SessionError, OSError, UnicodeError, json.JSONDecodeError) as exc:
        _emit_error(exc)
        return EXIT_INVALID
    except FusionPolicyStop as exc:
        _emit_error(exc)
        return exc.exit_code
    except (FusionInfrastructureError, RepositoryBaselineError) as exc:
        _emit_error(exc)
        return EXIT_INFRA


def main() -> None:
    raise SystemExit(run_cli())


if __name__ == "__main__":
    main()
