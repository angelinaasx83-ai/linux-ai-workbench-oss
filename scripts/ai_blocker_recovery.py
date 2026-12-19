#!/usr/bin/env python3
"""P17.2 blocker recovery and factual isolated-candidate selection."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from ai_bounded_operations import (
    BoundedOperationError,
    BoundedOperationInfrastructureError,
    default_create_worktree,
    derive_job_ownership,
)
from ai_coding_agent_runtime import RUNTIME_ADAPTERS, validate_runtime_result
from ai_fusion_session import (
    EXIT_INFRA,
    EXIT_INVALID,
    EXIT_POLICY,
    EXIT_SUCCESS,
    TERMINAL_STATES as FUSION_TERMINAL_STATES,
    _branch,
    _load_feedback,
    build_acceptance_contract,
    continue_development,
    load_fusion_session,
    prepare_development,
)
from ai_goal_controller import AUTHORITY as CONTROLLER_AUTHORITY
from ai_goal_controller import load_controller
from ai_provider_routing import ProviderRoutingError, validate_capability_route_decision
from ai_sessions import SESSION_PATTERN, _digest, repository_identity
from ai_task_runner import FULL_GIT_SHA_PATTERN, capture_repository_baseline, capture_worktree_changed_paths
from ai_task_verify import VERDICT_PASS


SCHEMA_VERSION = 1
REQUEST_TYPE = "blocker_recovery_request"
PLAN_TYPE = "blocker_recovery_plan"
PROGRESS_TYPE = "blocker_recovery_progress"
CANDIDATE_RESULT_TYPE = "isolated_candidate_result"
STATUS_TYPE = "blocker_recovery_status"
RECOVERY_PATTERN = re.compile(r"^recovery-[0-9a-f]{16}$")
CANDIDATE_PATTERN = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
HEX_DIGEST = re.compile(r"^[0-9a-f]{64}$")
MAX_CANDIDATES = 2

BLOCKER_CATEGORIES = {
    "INPUT",
    "POLICY_SCOPE",
    "REPOSITORY_DRIFT",
    "PROVIDER_AVAILABILITY_AUTHENTICATION",
    "PROVIDER_OUTPUT",
    "EXECUTION_INFRASTRUCTURE",
    "ACCEPTANCE",
    "REVIEW",
    "PRODUCT_DECISION",
}
RECOVERABLE_CATEGORIES = {
    "PROVIDER_AVAILABILITY_AUTHENTICATION",
    "PROVIDER_OUTPUT",
    "ACCEPTANCE",
    "REVIEW",
}
PROGRESS_STATES = {"CREATED", "EVALUATING", "SELECTED", "NO_SELECTION", "FAILED"}
TERMINAL_STATES = {"SELECTED", "NO_SELECTION", "FAILED"}
CANDIDATE_STATES = {"PLANNED", "RESERVED", "WORKTREE_READY", "EVALUATING", "COMPLETE", "FAILED"}
SELECTION_OUTCOMES = {"SELECTED", "NO_SELECTION", "NOT_EVALUATED"}
STOP_FIELDS = {
    "canonical_repository_changed",
    "approval_mismatch",
    "authority_expansion",
    "candidate_isolation_failure",
    "candidate_evidence_invalid",
    "candidate_budget_exhausted",
}
FORBIDDEN_KEYS = {
    "confidence",
    "quality",
    "quality_score",
    "cost_score",
    "token_score",
    "tokens",
    "risk_score",
    "security_score",
    "security_rating",
}
RECOVERY_AUTHORITY = {
    **CONTROLLER_AUTHORITY,
    "candidate_mutation_scope": "isolated_worktrees_only",
    "canonical_branch_mutation_authorized": False,
    "automatic_merge_authorized": False,
    "automatic_cleanup_authorized": False,
    "selection_application_authorized": False,
}

REQUEST_FIELDS = {
    "schema_version",
    "record_type",
    "recovery_id",
    "controller_id",
    "candidates",
    "limits",
    "stop_conditions",
}
PLAN_FIELDS = REQUEST_FIELDS | {
    "repository_identity",
    "canonical_checkpoint",
    "source",
    "blocker",
    "recovery_decision",
    "authority",
    "approval_digest",
    "artifact_digest",
}
PROGRESS_FIELDS = {
    "schema_version",
    "record_type",
    "recovery_id",
    "state",
    "terminal_reason",
    "plan_digest",
    "canonical_checkpoint",
    "current_candidate_index",
    "counters",
    "candidates",
    "selection",
    "artifact_digest",
}


class RecoveryError(RuntimeError):
    """Base P17.2 recovery error."""


class RecoveryInputError(RecoveryError, ValueError):
    """Recovery input or persisted evidence is invalid."""


class RecoveryPolicyStop(RecoveryError):
    """A recovery authority or repository boundary stopped evaluation."""


class RecoveryInfrastructureError(RecoveryError):
    """Recovery persistence, Git isolation, or child execution failed."""


def _canonical(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise RecoveryInputError("Recovery records must contain canonical JSON data.") from exc


def _exact(value: Any, fields: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        raise RecoveryInputError(f"{label} fields must be exactly: {', '.join(sorted(fields))}.")
    return value


def _reject_forbidden(value: Any, path: str = "recovery") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in FORBIDDEN_KEYS:
                raise RecoveryInputError(f"Forbidden invented field: {path}.{key}.")
            _reject_forbidden(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_forbidden(item, f"{path}[{index}]")


def _read_json(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RecoveryInputError(f"Unable to load {label}.") from exc
    if not isinstance(value, dict):
        raise RecoveryInputError(f"{label} must contain one JSON object.")
    return value


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary.write_text(_canonical(value) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        raise RecoveryInfrastructureError(f"Unable to persist {path.name}.") from exc


def _load_input(source: str) -> dict[str, Any]:
    def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, item in items:
            if key in result:
                raise RecoveryInputError(f"Duplicate JSON field: {key}.")
            result[key] = item
        return result

    try:
        text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
        value = json.loads(text, object_pairs_hook=pairs)
    except RecoveryInputError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RecoveryInputError("Unable to load blocker recovery input.") from exc
    if not isinstance(value, dict):
        raise RecoveryInputError("Blocker recovery input must be one JSON object.")
    return value


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(root), *args], text=True, capture_output=True, check=False)
    if result.returncode != 0:
        raise RecoveryInfrastructureError(result.stderr.strip() or f"git {' '.join(args)} failed")
    return result.stdout.strip()


def _canonical_checkpoint(root: Path) -> dict[str, str]:
    baseline = capture_repository_baseline(root)
    return {
        "root": str(root.resolve()),
        "head": baseline["head"],
        "branch": _branch(root),
        "status_short": baseline["status_short"],
    }


def _runtime_diagnostic(fusion_directory: Path, attempt_count: int) -> dict[str, Any] | None:
    if attempt_count < 1:
        return None
    path = fusion_directory / "results" / f"attempt-{attempt_count:06d}-runtime.json"
    if not path.is_file():
        return None
    wrapper = _read_json(path, "Fusion runtime result")
    result = wrapper.get("result")
    diagnostics = result.get("diagnostics") if isinstance(result, dict) else None
    return diagnostics if isinstance(diagnostics, dict) and diagnostics.get("available") is True else None


def classify_blocker(root: Path, controller_id: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Classify only persisted P17.1/Fusion facts; never infer a score."""
    _, goal_plan, goal_progress = load_controller(root, controller_id)
    if goal_progress["state"] != "BLOCKED":
        raise RecoveryInputError("Blocker recovery requires a terminal BLOCKED goal controller.")
    index = goal_progress["current_milestone_index"]
    milestone = goal_progress["milestones"][index]
    controller_reason = goal_progress["failure_reason"]
    source = {
        "controller_id": controller_id,
        "goal_plan_digest": goal_plan["artifact_digest"],
        "goal_approval_digest": goal_plan["approval_digest"],
        "goal_progress_digest": goal_progress["artifact_digest"],
        "milestone_id": milestone["milestone_id"],
        "milestone_index": index,
        "fusion_session_id": milestone["fusion_session_id"],
        "fusion_contract_digest": None,
        "fusion_progress_digest": None,
    }
    category = "INPUT"
    code = controller_reason
    detail = milestone["failure_reason"] or controller_reason
    evidence = [f"goal-progress:{goal_progress['artifact_digest']}"]
    if controller_reason == "REPOSITORY_DRIFT":
        category = "REPOSITORY_DRIFT"
    elif controller_reason in {"PERSISTENCE_FAILED", "FUSION_RECOVERY_FAILED"}:
        category = "EXECUTION_INFRASTRUCTURE"
    elif controller_reason == "HANDOFF_INVALID":
        category = "INPUT"
    elif controller_reason == "MILESTONE_BLOCKED" and milestone["fusion_session_id"] is not None:
        fusion_directory, contract, _, fusion_progress = load_fusion_session(root, milestone["fusion_session_id"])
        stop_reason = fusion_progress["stop_reason"]
        code = stop_reason or controller_reason
        source["fusion_contract_digest"] = contract["artifact_digest"]
        source["fusion_progress_digest"] = fusion_progress["artifact_digest"]
        evidence.append(f"fusion-progress:{fusion_progress['artifact_digest']}")
        if stop_reason in {"ENVELOPE_SCOPE_VIOLATION", "ENVELOPE_CLASS_VIOLATION", "ENVELOPE_BUDGET_EXHAUSTED"}:
            category = "POLICY_SCOPE"
        elif stop_reason in {"BASELINE_DRIFT", "STALE_CONTEXT", "DIGEST_MISMATCH"}:
            category = "REPOSITORY_DRIFT"
        elif stop_reason in {"PROOF_VERIFICATION_FAILED", "NO_PROGRESS"}:
            category = "ACCEPTANCE"
        elif stop_reason == "INVALID_PROVIDER_RESULT":
            diagnostic = _runtime_diagnostic(fusion_directory, fusion_progress["attempt_count"])
            if diagnostic is not None:
                evidence.append(
                    "runtime-diagnostic:"
                    + hashlib.sha256(_canonical(diagnostic).encode("utf-8")).hexdigest()
                )
            if diagnostic is not None and diagnostic.get("category") in {
                "ProviderNotReadyError",
                "ProviderUnavailableError",
            }:
                category = "PROVIDER_AVAILABILITY_AUTHENTICATION"
                detail = str(diagnostic.get("message") or detail)
            else:
                category = "PROVIDER_OUTPUT"
    blocker = {
        "category": category,
        "code": code,
        "detail": str(detail)[:500],
        "evidence": evidence,
    }
    return source, blocker


def _validate_request(value: Any) -> dict[str, Any]:
    request = _exact(value, REQUEST_FIELDS, "Blocker recovery request")
    _reject_forbidden(request)
    if request["schema_version"] != SCHEMA_VERSION or request["record_type"] != REQUEST_TYPE:
        raise RecoveryInputError("Unsupported blocker recovery request contract.")
    if not isinstance(request["recovery_id"], str) or RECOVERY_PATTERN.fullmatch(request["recovery_id"]) is None:
        raise RecoveryInputError("recovery_id must match recovery-<16 lowercase hex>.")
    controller_id = request["controller_id"]
    if not isinstance(controller_id, str) or not controller_id.startswith("goal-"):
        raise RecoveryInputError("controller_id must identify a goal controller.")
    candidates = request["candidates"]
    if not isinstance(candidates, list) or len(candidates) > MAX_CANDIDATES:
        raise RecoveryInputError("candidates must contain at most two explicit candidates.")
    normalized: list[dict[str, Any]] = []
    ids: set[str] = set()
    providers: set[str] = set()
    for index, raw in enumerate(candidates):
        item = _exact(raw, {"candidate_id", "routing_decision"}, f"candidates[{index}]")
        candidate_id = item["candidate_id"]
        if not isinstance(candidate_id, str) or CANDIDATE_PATTERN.fullmatch(candidate_id) is None:
            raise RecoveryInputError("candidate_id must be a bounded lowercase identifier.")
        try:
            routing = validate_capability_route_decision(item["routing_decision"])
        except ProviderRoutingError as exc:
            raise RecoveryInputError(f"Invalid candidate routing decision: {exc}") from exc
        provider_id = routing["selected_provider"]
        if routing["decision_outcome"] != "SELECTED" or provider_id not in RUNTIME_ADAPTERS:
            raise RecoveryInputError("Every candidate requires one explicitly selected executable provider.")
        if "planning" not in routing["required_capabilities"]:
            raise RecoveryInputError("Candidate routing must require benchmarked planning capability.")
        if candidate_id in ids or provider_id in providers:
            raise RecoveryInputError("Candidate and provider identities must be unique.")
        ids.add(candidate_id)
        providers.add(provider_id)
        normalized.append({"candidate_id": candidate_id, "provider_id": provider_id, "routing_decision": routing})
    if [item["candidate_id"] for item in normalized] != sorted(ids):
        raise RecoveryInputError("Candidates must be ordered by candidate_id for deterministic evaluation.")
    limits = _exact(request["limits"], {"max_candidates"}, "limits")
    if limits["max_candidates"] != len(normalized):
        raise RecoveryInputError("max_candidates must exactly equal the explicit candidate count.")
    stops = _exact(request["stop_conditions"], STOP_FIELDS, "stop_conditions")
    if any(item is not True for item in stops.values()):
        raise RecoveryInputError("Every recovery stop condition must be true.")
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": REQUEST_TYPE,
        "recovery_id": request["recovery_id"],
        "controller_id": controller_id,
        "candidates": normalized,
        "limits": {"max_candidates": len(normalized)},
        "stop_conditions": dict(stops),
    }


def compute_approval_digest(plan: dict[str, Any]) -> str:
    payload = {key: value for key, value in plan.items() if key not in {"approval_digest", "artifact_digest"}}
    return _digest(payload, field="__none__")


def validate_plan(value: Any) -> dict[str, Any]:
    plan = _exact(value, PLAN_FIELDS, "Blocker recovery plan")
    _reject_forbidden(plan)
    request = {key: plan[key] for key in REQUEST_FIELDS}
    request["record_type"] = REQUEST_TYPE
    request["candidates"] = [
        {"candidate_id": item.get("candidate_id"), "routing_decision": item.get("routing_decision")}
        if isinstance(item, dict)
        else item
        for item in request["candidates"]
    ]
    normalized = _validate_request(request)
    checkpoint = _exact(plan["canonical_checkpoint"], {"root", "head", "branch", "status_short"}, "canonical_checkpoint")
    if (
        not Path(checkpoint["root"]).is_absolute()
        or FULL_GIT_SHA_PATTERN.fullmatch(checkpoint["head"]) is None
        or not isinstance(checkpoint["branch"], str)
        or not checkpoint["branch"]
        or not isinstance(checkpoint["status_short"], str)
    ):
        raise RecoveryInputError("Malformed canonical repository checkpoint.")
    identity = plan["repository_identity"]
    if not isinstance(identity, dict) or set(identity) != {"root", "origin", "identity_digest"}:
        raise RecoveryInputError("Malformed recovery repository identity.")
    source = _exact(
        plan["source"],
        {
            "controller_id", "goal_plan_digest", "goal_approval_digest", "goal_progress_digest",
            "milestone_id", "milestone_index", "fusion_session_id", "fusion_contract_digest",
            "fusion_progress_digest",
        },
        "source",
    )
    blocker = _exact(plan["blocker"], {"category", "code", "detail", "evidence"}, "blocker")
    if blocker["category"] not in BLOCKER_CATEGORIES or not isinstance(blocker["evidence"], list):
        raise RecoveryInputError("Malformed blocker classification.")
    decision = _exact(
        plan["recovery_decision"],
        {"outcome", "reason", "candidate_evaluation_authorized"},
        "recovery_decision",
    )
    recoverable = blocker["category"] in RECOVERABLE_CATEGORIES
    candidate_authorized = recoverable and checkpoint["status_short"] == ""
    expected_outcome = "ISOLATED_CANDIDATES" if candidate_authorized else "ESCALATE_NO_RECOVERY"
    if (
        decision["outcome"] != expected_outcome
        or decision["candidate_evaluation_authorized"] is not candidate_authorized
        or (candidate_authorized and not normalized["candidates"])
        or (not candidate_authorized and normalized["candidates"])
    ):
        raise RecoveryInputError("Recovery decision conflicts with factual blocker classification.")
    if plan["authority"] != RECOVERY_AUTHORITY:
        raise RecoveryInputError("Recovery authority was expanded.")
    candidate_plans = []
    for item in normalized["candidates"]:
        ownership = derive_job_ownership(
            operation_id=normalized["recovery_id"],
            job_id=item["candidate_id"],
            base_head=checkpoint["head"],
            repository_root=Path(checkpoint["root"]),
        )
        candidate_plans.append({**item, "ownership": ownership})
    candidate = {
        **normalized,
        "record_type": PLAN_TYPE,
        "candidates": candidate_plans,
        "repository_identity": identity,
        "canonical_checkpoint": checkpoint,
        "source": source,
        "blocker": blocker,
        "recovery_decision": decision,
        "authority": dict(RECOVERY_AUTHORITY),
        "approval_digest": plan["approval_digest"],
        "artifact_digest": plan["artifact_digest"],
    }
    if candidate["approval_digest"] != compute_approval_digest(candidate):
        raise RecoveryInputError("Blocker recovery approval digest mismatch.")
    if candidate["artifact_digest"] != _digest(candidate):
        raise RecoveryInputError("Blocker recovery plan digest mismatch.")
    return json.loads(_canonical(candidate))


def build_plan(root: Path, raw: dict[str, Any]) -> dict[str, Any]:
    if raw.get("record_type") == PLAN_TYPE:
        return validate_plan(raw)
    request = _validate_request(raw)
    source, blocker = classify_blocker(root, request["controller_id"])
    recoverable = blocker["category"] in RECOVERABLE_CATEGORIES
    checkpoint = _canonical_checkpoint(root)
    candidate_authorized = recoverable and checkpoint["status_short"] == ""
    if candidate_authorized and not request["candidates"]:
        raise RecoveryInputError("This blocker permits recovery only through one or two explicit candidates.")
    if not candidate_authorized and request["candidates"]:
        raise RecoveryInputError(
            "This blocker requires explicit escalation; isolated candidates lack an exact clean HEAD base."
        )
    plan: dict[str, Any] = {
        **request,
        "record_type": PLAN_TYPE,
        "candidates": [
            {
                **item,
                "ownership": derive_job_ownership(
                    operation_id=request["recovery_id"],
                    job_id=item["candidate_id"],
                    base_head=checkpoint["head"],
                    repository_root=root,
                ),
            }
            for item in request["candidates"]
        ],
        "repository_identity": repository_identity(root),
        "canonical_checkpoint": checkpoint,
        "source": source,
        "blocker": blocker,
        "recovery_decision": {
            "outcome": "ISOLATED_CANDIDATES" if candidate_authorized else "ESCALATE_NO_RECOVERY",
            "reason": (
                "Persisted blocker facts permit bounded isolated candidate evaluation."
                if candidate_authorized
                else (
                    "Canonical worktree changes prevent reconstruction of an exact isolated candidate base."
                    if recoverable and checkpoint["status_short"]
                    else "Persisted blocker facts require human input or restoration outside recovery authority."
                )
            ),
            "candidate_evaluation_authorized": candidate_authorized,
        },
        "authority": dict(RECOVERY_AUTHORITY),
        "approval_digest": "",
        "artifact_digest": "",
    }
    plan["approval_digest"] = compute_approval_digest(plan)
    plan["artifact_digest"] = _digest(plan)
    return validate_plan(plan)


def _recovery_directory(root: Path, recovery_id: str) -> Path:
    if RECOVERY_PATTERN.fullmatch(recovery_id) is None:
        raise RecoveryInputError("Invalid recovery ID.")
    return root / ".workbench" / "recoveries" / recovery_id


def _new_progress(plan: dict[str, Any]) -> dict[str, Any]:
    progress = {
        "schema_version": SCHEMA_VERSION,
        "record_type": PROGRESS_TYPE,
        "recovery_id": plan["recovery_id"],
        "state": "CREATED",
        "terminal_reason": None,
        "plan_digest": plan["artifact_digest"],
        "canonical_checkpoint": dict(plan["canonical_checkpoint"]),
        "current_candidate_index": 0,
        "counters": {"candidates_started": 0, "candidates_completed": 0},
        "candidates": [
            {
                "candidate_id": item["candidate_id"],
                "provider_id": item["provider_id"],
                "status": "PLANNED",
                "fusion_session_id": None,
                "result_digest": None,
                "failure_reason": None,
            }
            for item in plan["candidates"]
        ],
        "selection": {"outcome": "NOT_EVALUATED", "selected_candidate_id": None, "reason": None},
        "artifact_digest": "",
    }
    progress["artifact_digest"] = _digest(progress)
    return validate_progress(progress)


def validate_progress(value: Any) -> dict[str, Any]:
    progress = _exact(value, PROGRESS_FIELDS, "Blocker recovery progress")
    if progress["schema_version"] != SCHEMA_VERSION or progress["record_type"] != PROGRESS_TYPE:
        raise RecoveryInputError("Unsupported blocker recovery progress contract.")
    if RECOVERY_PATTERN.fullmatch(progress["recovery_id"]) is None or progress["state"] not in PROGRESS_STATES:
        raise RecoveryInputError("Malformed recovery identity or state.")
    candidates = progress["candidates"]
    if not isinstance(candidates, list) or len(candidates) > MAX_CANDIDATES:
        raise RecoveryInputError("Malformed candidate progress.")
    for item in candidates:
        _exact(
            item,
            {"candidate_id", "provider_id", "status", "fusion_session_id", "result_digest", "failure_reason"},
            "candidate progress",
        )
        if item["status"] not in CANDIDATE_STATES:
            raise RecoveryInputError("Malformed candidate state.")
        if item["fusion_session_id"] is not None and SESSION_PATTERN.fullmatch(item["fusion_session_id"]) is None:
            raise RecoveryInputError("Malformed candidate Fusion session identity.")
        if item["result_digest"] is not None and HEX_DIGEST.fullmatch(item["result_digest"]) is None:
            raise RecoveryInputError("Malformed candidate result digest.")
        if (item["status"] == "FAILED") != (item["failure_reason"] is not None):
            raise RecoveryInputError("Candidate failure state and reason disagree.")
    counters = _exact(progress["counters"], {"candidates_started", "candidates_completed"}, "counters")
    if any(isinstance(item, bool) or not isinstance(item, int) or item < 0 for item in counters.values()):
        raise RecoveryInputError("Recovery counters must be non-negative integers.")
    if counters["candidates_started"] > len(candidates) or counters["candidates_completed"] > counters["candidates_started"]:
        raise RecoveryInputError("Recovery counters exceed the candidate budget.")
    selection = _exact(progress["selection"], {"outcome", "selected_candidate_id", "reason"}, "selection")
    if selection["outcome"] not in SELECTION_OUTCOMES:
        raise RecoveryInputError("Malformed selection outcome.")
    if progress["state"] == "SELECTED" and selection["outcome"] != "SELECTED":
        raise RecoveryInputError("Selected recovery lacks a selected result.")
    if progress["state"] == "NO_SELECTION" and selection["outcome"] != "NO_SELECTION":
        raise RecoveryInputError("No-selection recovery lacks an explicit no-selection result.")
    if progress["state"] not in TERMINAL_STATES and selection["outcome"] != "NOT_EVALUATED":
        raise RecoveryInputError("Non-terminal recovery cannot claim selection.")
    if progress["state"] in TERMINAL_STATES and not isinstance(progress["terminal_reason"], str):
        raise RecoveryInputError("Terminal recovery requires an explicit reason.")
    if progress["artifact_digest"] != _digest(progress):
        raise RecoveryInputError("Blocker recovery progress digest mismatch.")
    return json.loads(_canonical(progress))


def _save_progress(directory: Path, progress: dict[str, Any]) -> None:
    progress["artifact_digest"] = _digest(progress)
    validate_progress(progress)
    _write_json(directory / "progress.json", progress)


def _create(root: Path, plan: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
    directory = _recovery_directory(root, plan["recovery_id"])
    try:
        directory.mkdir(parents=True, exist_ok=False)
        (directory / "candidates").mkdir()
    except FileExistsError as exc:
        raise RecoveryInputError("Recovery ID already exists; use recovery resume.") from exc
    _write_json(directory / "plan.json", plan)
    progress = _new_progress(plan)
    _save_progress(directory, progress)
    return directory, progress


def load_recovery(root: Path, recovery_id: str) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    directory = _recovery_directory(root, recovery_id)
    try:
        if {item.name for item in directory.iterdir()} != {"plan.json", "progress.json", "candidates"}:
            raise RecoveryInputError("Recovery layout is corrupt.")
    except OSError as exc:
        raise RecoveryInputError("Unknown recovery ID.") from exc
    plan = validate_plan(_read_json(directory / "plan.json", "blocker recovery plan"))
    if plan["repository_identity"] != repository_identity(root):
        raise RecoveryInputError("Recovery repository identity mismatch.")
    progress = validate_progress(_read_json(directory / "progress.json", "blocker recovery progress"))
    if progress["recovery_id"] != recovery_id or progress["plan_digest"] != plan["artifact_digest"]:
        raise RecoveryInputError("Recovery plan/progress linkage mismatch.")
    for item in progress["candidates"]:
        path = directory / "candidates" / f"{item['candidate_id']}.json"
        if item["result_digest"] is not None:
            result = validate_candidate_result(_read_json(path, "isolated candidate result"))
            if result["artifact_digest"] != item["result_digest"]:
                raise RecoveryInputError("Candidate result linkage mismatch.")
        elif path.exists():
            validate_candidate_result(_read_json(path, "isolated candidate result"))
    return directory, plan, progress


def _assert_canonical_unchanged(root: Path, expected: dict[str, Any]) -> None:
    if _canonical_checkpoint(root) != expected:
        raise RecoveryPolicyStop("CANONICAL_REPOSITORY_CHANGED: candidate evaluation stopped without fallback.")


def _ensure_worktree(root: Path, candidate: dict[str, Any]) -> Path:
    ownership = candidate["ownership"]
    path = Path(ownership["worktree_path"])
    if not path.exists():
        default_create_worktree(root, ownership["branch"], ownership["worktree_path"], ownership["base_head"])
    baseline = capture_repository_baseline(path)
    if (
        baseline["head"] != ownership["base_head"]
        or _branch(path) != ownership["branch"]
        or Path(_git(path, "rev-parse", "--git-common-dir")).resolve() != (root / ".git").resolve()
    ):
        raise RecoveryPolicyStop("Candidate worktree ownership or base HEAD does not match the approved plan.")
    return path


def _diff_facts(worktree: Path, base_head: str) -> dict[str, Any]:
    changed_paths = capture_worktree_changed_paths(worktree)
    numstat_text = _git(worktree, "diff", "--numstat", base_head, "--")
    tracked: dict[str, tuple[int | None, int | None]] = {}
    for line in numstat_text.splitlines():
        parts = line.split("\t", 2)
        if len(parts) == 3:
            added = None if parts[0] == "-" else int(parts[0])
            deleted = None if parts[1] == "-" else int(parts[1])
            tracked[parts[2]] = (added, deleted)
    files = []
    snapshot = hashlib.sha256()
    for relative in changed_paths:
        path = worktree / relative
        if path.is_file():
            data = path.read_bytes()
            snapshot.update(relative.encode("utf-8") + b"\0file\0" + data)
        else:
            data = b""
            snapshot.update(relative.encode("utf-8") + b"\0deleted\0")
        if relative in tracked:
            added, deleted = tracked[relative]
        elif b"\0" in data:
            added, deleted = None, 0
        else:
            added, deleted = len(data.splitlines()), 0
        files.append(
            {
                "path": relative,
                "added_lines": added,
                "deleted_lines": deleted,
                "binary": added is None or deleted is None,
            }
        )
    return {"changed_paths": changed_paths, "files": files, "change_digest": snapshot.hexdigest()}


def _runtime_evidence(fusion_root: Path) -> list[dict[str, Any]]:
    evidence = []
    for path in sorted((fusion_root / "results").glob("attempt-*-runtime.json")):
        wrapper = _read_json(path, "candidate runtime evidence")
        result = validate_runtime_result(wrapper.get("result"))
        evidence.append(
            {
                "attempt_id": wrapper.get("attempt_id"),
                "status": result["status"],
                "elapsed_ms": result["elapsed_ms"],
                "usage": result["usage"],
                "cost": result["cost"],
                "diagnostics": result["diagnostics"],
                "runtime_result_digest": wrapper.get("artifact_digest"),
            }
        )
    return evidence


def _candidate_result(
    candidate: dict[str, Any],
    progress_item: dict[str, Any],
    worktree: Path | None,
    fusion_progress: dict[str, Any] | None,
    exit_code: int,
    failure_reason: str | None,
    approved_scope: list[str],
) -> dict[str, Any]:
    ownership = candidate["ownership"]
    changed = {"changed_paths": [], "files": [], "change_digest": hashlib.sha256(b"").hexdigest()}
    acceptance = {"available": False, "required": 0, "passed": 0, "all_passed": False}
    proof = {"available": False, "verdict": None, "checks_passed": 0, "checks_total": 0}
    counters = None
    evidence_references: list[str] = []
    runtime_evidence: list[dict[str, Any]] = []
    fusion_contract_digest = None
    state = "FAILED"
    stop_reason = failure_reason
    if worktree is not None:
        changed = _diff_facts(worktree, ownership["base_head"])
    if fusion_progress is not None:
        state = fusion_progress["state"]
        stop_reason = fusion_progress["stop_reason"] or failure_reason
        required = len(fusion_progress["satisfied_criteria"]) + len(fusion_progress["unsatisfied_criteria"])
        passed = len(fusion_progress["satisfied_criteria"])
        acceptance = {
            "available": True,
            "required": required,
            "passed": passed,
            "all_passed": required > 0 and passed == required,
        }
        proof = {
            "available": fusion_progress["proof"]["verdict"] is not None,
            **fusion_progress["proof"],
        }
        counters = fusion_progress["counters"]
        fusion_root = Path(ownership["worktree_path"]) / ".workbench" / "fusion" / progress_item["fusion_session_id"]
        _, fusion_contract, _, _ = load_fusion_session(
            Path(ownership["worktree_path"]), progress_item["fusion_session_id"]
        )
        fusion_contract_digest = fusion_contract["artifact_digest"]
        runtime_evidence = _runtime_evidence(fusion_root)
        evidence_references.append(str(fusion_root / "progress.json"))
        feedback_path = fusion_root / "results" / f"attempt-{fusion_progress['attempt_count']:06d}-feedback.json"
        if feedback_path.is_file():
            feedback = _load_feedback(fusion_root, fusion_progress)
            evidence_references.append(f"{feedback_path}#{feedback['packet_digest']}")
    result = {
        "schema_version": SCHEMA_VERSION,
        "record_type": CANDIDATE_RESULT_TYPE,
        "recovery_id": candidate["ownership"]["operation_id"],
        "candidate_id": candidate["candidate_id"],
        "provider_id": candidate["provider_id"],
        "base_head": ownership["base_head"],
        "branch": ownership["branch"],
        "worktree_path": ownership["worktree_path"],
        "fusion_session_id": progress_item["fusion_session_id"],
        "state": state,
        "stop_reason": stop_reason,
        "exit_code": exit_code,
        "acceptance": acceptance,
        "proof": proof,
        "contract_compliance": {
            "changed_paths_within_approved_scope": set(changed["changed_paths"]) <= set(approved_scope),
            "approved_scope": approved_scope,
            "fusion_contract_digest": fusion_contract_digest,
        },
        "changed_paths": changed["changed_paths"],
        "diff": {"files": changed["files"], "change_digest": changed["change_digest"]},
        "counters": counters,
        "runtime_evidence": runtime_evidence,
        "evidence_references": evidence_references,
        "authority": {
            "canonical_branch_mutated": False,
            "automatic_merge_performed": False,
            "automatic_cleanup_performed": False,
            "selection_applied": False,
        },
        "artifact_digest": "",
    }
    result["artifact_digest"] = _digest(result)
    return validate_candidate_result(result)


def validate_candidate_result(value: Any) -> dict[str, Any]:
    fields = {
        "schema_version", "record_type", "recovery_id", "candidate_id", "provider_id", "base_head",
        "branch", "worktree_path", "fusion_session_id", "state", "stop_reason", "exit_code",
        "acceptance", "proof", "contract_compliance", "changed_paths", "diff", "counters",
        "runtime_evidence", "evidence_references",
        "authority", "artifact_digest",
    }
    result = _exact(value, fields, "Isolated candidate result")
    _reject_forbidden(result)
    if result["schema_version"] != SCHEMA_VERSION or result["record_type"] != CANDIDATE_RESULT_TYPE:
        raise RecoveryInputError("Unsupported isolated candidate result contract.")
    if result["state"] not in FUSION_TERMINAL_STATES | {"FAILED"}:
        raise RecoveryInputError("Candidate result must be explicitly terminal.")
    if not isinstance(result["exit_code"], int) or isinstance(result["exit_code"], bool):
        raise RecoveryInputError("Candidate result exit_code must be an integer.")
    if result["authority"] != {
        "canonical_branch_mutated": False,
        "automatic_merge_performed": False,
        "automatic_cleanup_performed": False,
        "selection_applied": False,
    }:
        raise RecoveryInputError("Candidate result authority facts were expanded.")
    compliance = _exact(
        result["contract_compliance"],
        {"changed_paths_within_approved_scope", "approved_scope", "fusion_contract_digest"},
        "contract_compliance",
    )
    if not isinstance(compliance["changed_paths_within_approved_scope"], bool):
        raise RecoveryInputError("Candidate contract compliance must be factual boolean evidence.")
    if not isinstance(result["runtime_evidence"], list):
        raise RecoveryInputError("Candidate runtime evidence must be an array.")
    for observation in result["runtime_evidence"]:
        _exact(
            observation,
            {"attempt_id", "status", "elapsed_ms", "usage", "cost", "diagnostics", "runtime_result_digest"},
            "runtime evidence",
        )
        if (
            not isinstance(observation["attempt_id"], str)
            or observation["status"] not in {"succeeded", "failed"}
            or isinstance(observation["elapsed_ms"], bool)
            or not isinstance(observation["elapsed_ms"], int)
            or observation["elapsed_ms"] < 0
            or not isinstance(observation["usage"], dict)
            or not isinstance(observation["cost"], dict)
            or not isinstance(observation["diagnostics"], dict)
            or not isinstance(observation["runtime_result_digest"], str)
            or HEX_DIGEST.fullmatch(observation["runtime_result_digest"]) is None
        ):
            raise RecoveryInputError("Malformed factual candidate runtime evidence.")
    if result["state"] == "ACCEPTED" and not isinstance(result["counters"], dict):
        raise RecoveryInputError("Accepted candidate result requires factual Fusion counters.")
    if result["artifact_digest"] != _digest(result):
        raise RecoveryInputError("Candidate result digest mismatch.")
    return json.loads(_canonical(result))


def select_candidate(results: list[dict[str, Any]]) -> dict[str, Any]:
    validated = [validate_candidate_result(item) for item in results]
    eligible = [
        item for item in validated
        if item["state"] == "ACCEPTED"
        and item["acceptance"]["available"] is True
        and item["acceptance"]["all_passed"] is True
        and item["proof"]["available"] is True
        and item["proof"]["verdict"] == VERDICT_PASS
        and item["contract_compliance"]["changed_paths_within_approved_scope"] is True
    ]
    eligible.sort(key=lambda item: item["candidate_id"])
    if not eligible:
        return {"outcome": "NO_SELECTION", "selected_candidate_id": None, "reason": "NO_FACTUALLY_ACCEPTED_CANDIDATE"}
    if len(eligible) == 1:
        return {"outcome": "SELECTED", "selected_candidate_id": eligible[0]["candidate_id"], "reason": "ONLY_FACTUALLY_ACCEPTED_CANDIDATE"}
    if len({item["diff"]["change_digest"] for item in eligible}) == 1:
        eligible.sort(
            key=lambda item: (
                item["counters"].get("correction_attempts", 0),
                sum(observation["elapsed_ms"] for observation in item["runtime_evidence"]),
                item["candidate_id"],
            )
        )
        return {
            "outcome": "SELECTED",
            "selected_candidate_id": eligible[0]["candidate_id"],
            "reason": "IDENTICAL_ACCEPTED_CHANGE_FACTUAL_CORRECTION_LATENCY_ID_ORDER",
        }
    return {"outcome": "NO_SELECTION", "selected_candidate_id": None, "reason": "HUMAN_DECISION_REQUIRED_FOR_DISTINCT_ACCEPTED_CHANGES"}


def _find_candidate(plan: dict[str, Any], candidate_id: str) -> dict[str, Any]:
    return next(item for item in plan["candidates"] if item["candidate_id"] == candidate_id)


def _evaluate_candidate(
    root: Path,
    directory: Path,
    plan: dict[str, Any],
    progress: dict[str, Any],
    index: int,
) -> None:
    item = progress["candidates"][index]
    candidate = _find_candidate(plan, item["candidate_id"])
    result_path = directory / "candidates" / f"{item['candidate_id']}.json"
    if result_path.is_file():
        result = validate_candidate_result(_read_json(result_path, "isolated candidate result"))
        item["status"] = "FAILED" if result["state"] == "FAILED" else "COMPLETE"
        item["failure_reason"] = result["stop_reason"] if item["status"] == "FAILED" else None
        item["result_digest"] = result["artifact_digest"]
        progress["counters"]["candidates_completed"] += 1
        _save_progress(directory, progress)
        return
    if item["status"] == "PLANNED":
        item["status"] = "RESERVED"
        item["fusion_session_id"] = "session-" + hashlib.sha256(
            f"{plan['artifact_digest']}:{item['candidate_id']}".encode("utf-8")
        ).hexdigest()[:16]
        progress["state"] = "EVALUATING"
        progress["counters"]["candidates_started"] += 1
        _save_progress(directory, progress)
    worktree: Path | None = None
    fusion_progress: dict[str, Any] | None = None
    exit_code = EXIT_INFRA
    failure_reason: str | None = None
    _, goal_plan, _ = load_controller(root, plan["controller_id"])
    acceptance_request = goal_plan["milestones"][plan["source"]["milestone_index"]]["acceptance_request"]
    _assert_canonical_unchanged(root, progress["canonical_checkpoint"])
    worktree = _ensure_worktree(root, candidate)
    if item["status"] == "RESERVED":
        item["status"] = "WORKTREE_READY"
        _save_progress(directory, progress)
    session_id = item["fusion_session_id"]
    if session_id is None:
        raise RecoveryInfrastructureError("Candidate Fusion session was not reserved.")
    fusion_directory = worktree / ".workbench" / "fusion" / session_id
    if not fusion_directory.exists():
        contract = build_acceptance_contract(worktree, acceptance_request)
        prepare_development(
            worktree,
            acceptance_request,
            contract["approval_digest"],
            provider_id=candidate["provider_id"],
            session_id=session_id,
        )
    item["status"] = "EVALUATING"
    _save_progress(directory, progress)
    _, _, _, fusion_progress = load_fusion_session(worktree, session_id)
    if fusion_progress["state"] not in FUSION_TERMINAL_STATES:
        fusion_progress, exit_code = continue_development(worktree, session_id)
        _, _, _, fusion_progress = load_fusion_session(worktree, session_id)
    else:
        exit_code = EXIT_SUCCESS if fusion_progress["state"] == "ACCEPTED" else EXIT_POLICY
    _assert_canonical_unchanged(root, progress["canonical_checkpoint"])
    result = _candidate_result(
        candidate,
        item,
        worktree,
        fusion_progress,
        exit_code,
        failure_reason,
        acceptance_request["allowed_scope"],
    )
    _write_json(result_path, result)
    item["status"] = "FAILED" if result["state"] == "FAILED" else "COMPLETE"
    item["failure_reason"] = result["stop_reason"] if item["status"] == "FAILED" else None
    item["result_digest"] = result["artifact_digest"]
    progress["counters"]["candidates_completed"] += 1
    _save_progress(directory, progress)


def _terminal_failure(directory: Path, progress: dict[str, Any], reason: str) -> tuple[dict[str, Any], int]:
    progress["state"] = "FAILED"
    progress["terminal_reason"] = reason[:500]
    progress["selection"] = {"outcome": "NOT_EVALUATED", "selected_candidate_id": None, "reason": reason[:500]}
    _save_progress(directory, progress)
    return progress, EXIT_POLICY


def _drive(root: Path, directory: Path, plan: dict[str, Any], progress: dict[str, Any]) -> tuple[dict[str, Any], int]:
    try:
        _assert_canonical_unchanged(root, progress["canonical_checkpoint"])
        if plan["recovery_decision"]["outcome"] == "ESCALATE_NO_RECOVERY":
            progress["state"] = "NO_SELECTION"
            progress["terminal_reason"] = "BLOCKER_REQUIRES_HUMAN_ESCALATION"
            progress["selection"] = {
                "outcome": "NO_SELECTION",
                "selected_candidate_id": None,
                "reason": "BLOCKER_REQUIRES_HUMAN_ESCALATION",
            }
            _save_progress(directory, progress)
            return progress, EXIT_POLICY
        while progress["current_candidate_index"] < len(progress["candidates"]):
            index = progress["current_candidate_index"]
            item = progress["candidates"][index]
            if item["status"] not in {"COMPLETE", "FAILED"}:
                _evaluate_candidate(root, directory, plan, progress, index)
            progress["current_candidate_index"] += 1
            _save_progress(directory, progress)
        _assert_canonical_unchanged(root, progress["canonical_checkpoint"])
        results = [
            validate_candidate_result(
                _read_json(directory / "candidates" / f"{item['candidate_id']}.json", "isolated candidate result")
            )
            for item in progress["candidates"]
        ]
        selection = select_candidate(results)
        progress["selection"] = selection
        progress["state"] = selection["outcome"]
        progress["terminal_reason"] = selection["reason"]
        _save_progress(directory, progress)
        return progress, EXIT_SUCCESS if progress["state"] == "SELECTED" else EXIT_POLICY
    except RecoveryPolicyStop as exc:
        return _terminal_failure(directory, progress, str(exc))
    except (RecoveryInfrastructureError, BoundedOperationError, OSError) as exc:
        progress, _ = _terminal_failure(directory, progress, f"{type(exc).__name__}: {str(exc)}")
        return progress, EXIT_INFRA
    except Exception as exc:
        progress, _ = _terminal_failure(directory, progress, f"{type(exc).__name__}: {str(exc)}")
        return progress, EXIT_INFRA


def start_recovery(root: Path, raw: dict[str, Any], approval_digest: str) -> tuple[dict[str, Any], int]:
    plan = build_plan(root, raw)
    if not isinstance(approval_digest, str) or approval_digest != plan["approval_digest"]:
        raise RecoveryInputError("Human-echoed approval digest does not match the blocker recovery plan.")
    if _canonical_checkpoint(root) != plan["canonical_checkpoint"]:
        raise RecoveryPolicyStop("Canonical repository changed after blocker recovery approval preview.")
    _, _, goal_progress = load_controller(root, plan["controller_id"])
    if goal_progress["artifact_digest"] != plan["source"]["goal_progress_digest"]:
        raise RecoveryPolicyStop("Source goal controller changed after blocker recovery planning.")
    directory, progress = _create(root, plan)
    return _drive(root, directory, plan, progress)


def resume_recovery(root: Path, recovery_id: str) -> tuple[dict[str, Any], int]:
    directory, plan, progress = load_recovery(root, recovery_id)
    if progress["state"] in TERMINAL_STATES:
        raise RecoveryInputError("Terminal blocker recoveries cannot resume.")
    _, _, goal_progress = load_controller(root, plan["controller_id"])
    if goal_progress["artifact_digest"] != plan["source"]["goal_progress_digest"]:
        return _terminal_failure(directory, progress, "SOURCE_GOAL_CONTROLLER_CHANGED")
    return _drive(root, directory, plan, progress)


def status_record(root: Path, recovery_id: str) -> dict[str, Any]:
    directory, plan, progress = load_recovery(root, recovery_id)
    results = []
    for item in progress["candidates"]:
        path = directory / "candidates" / f"{item['candidate_id']}.json"
        if path.is_file():
            result = validate_candidate_result(_read_json(path, "isolated candidate result"))
            results.append(
                {
                    "candidate_id": result["candidate_id"],
                    "state": result["state"],
                    "acceptance": result["acceptance"],
                    "proof": result["proof"],
                    "contract_compliance": result["contract_compliance"],
                    "changed_paths": result["changed_paths"],
                    "diff": result["diff"],
                    "counters": result["counters"],
                    "runtime_evidence": result["runtime_evidence"],
                    "result_digest": result["artifact_digest"],
                }
            )
    record = {
        "schema_version": SCHEMA_VERSION,
        "record_type": STATUS_TYPE,
        "recovery_id": recovery_id,
        "state": progress["state"],
        "terminal_reason": progress["terminal_reason"],
        "blocker": plan["blocker"],
        "recovery_decision": plan["recovery_decision"],
        "canonical_checkpoint": progress["canonical_checkpoint"],
        "counters": progress["counters"],
        "candidates": progress["candidates"],
        "results": results,
        "selection": progress["selection"],
        "authority": plan["authority"],
        "approval_digest": plan["approval_digest"],
        "artifact_digest": "",
    }
    record["artifact_digest"] = _digest(record)
    return record


def _emit_error(exc: BaseException) -> None:
    print(f"ERROR: {type(exc).__name__}: {str(exc).splitlines()[0][:500]}", file=sys.stderr)


def run_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="P17.2 blocker recovery and isolated candidate selection.")
    commands = parser.add_subparsers(dest="command", required=True)
    plan_parser = commands.add_parser("plan")
    plan_parser.add_argument("request")
    run_parser = commands.add_parser("run")
    run_parser.add_argument("plan")
    run_parser.add_argument("approval_digest")
    resume_parser = commands.add_parser("resume")
    resume_parser.add_argument("recovery_id")
    status_parser = commands.add_parser("status")
    status_parser.add_argument("recovery_id")
    args = parser.parse_args(argv)
    root = Path.cwd().resolve()
    try:
        if args.command == "plan":
            print(_canonical(build_plan(root, _load_input(args.request))))
            return EXIT_SUCCESS
        if args.command == "run":
            progress, code = start_recovery(root, _load_input(args.plan), args.approval_digest)
            print(_canonical(status_record(root, progress["recovery_id"])))
            return code
        if args.command == "resume":
            progress, code = resume_recovery(root, args.recovery_id)
            print(_canonical(status_record(root, progress["recovery_id"])))
            return code
        print(_canonical(status_record(root, args.recovery_id)))
        return EXIT_SUCCESS
    except (RecoveryInputError, ProviderRoutingError) as exc:
        _emit_error(exc)
        return EXIT_INVALID
    except RecoveryPolicyStop as exc:
        _emit_error(exc)
        return EXIT_POLICY
    except (RecoveryInfrastructureError, BoundedOperationInfrastructureError) as exc:
        _emit_error(exc)
        return EXIT_INFRA


def main() -> None:
    raise SystemExit(run_cli())


if __name__ == "__main__":
    main()
