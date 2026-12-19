#!/usr/bin/env python3
"""Deterministic approval-bound goal-to-milestone controller for P17.1."""

from __future__ import annotations

import argparse
import json
import os
import re
import secrets
import sys
from pathlib import Path
from typing import Any

from ai_coding_agent_runtime import RUNTIME_ADAPTERS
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
    validate_acceptance_request,
)
from ai_provider_handoff import (
    ProviderHandoffError,
    build_handoff_packet,
    validate_handoff_packet,
)
from ai_provider_routing import ProviderRoutingError, validate_capability_route_decision
from ai_sessions import SESSION_PATTERN, _digest, repository_identity
from ai_task_runner import FULL_GIT_SHA_PATTERN, RepositoryBaselineError, capture_repository_baseline


SCHEMA_VERSION = 1
REQUEST_TYPE = "goal_milestone_request"
PLAN_TYPE = "goal_milestone_plan"
PROGRESS_TYPE = "goal_milestone_progress"
EVENT_TYPE = "goal_milestone_event"
STATUS_TYPE = "goal_milestone_status"
CONTROLLER_PATTERN = re.compile(r"^goal-[0-9a-f]{16}$")
MILESTONE_PATTERN = re.compile(r"^MILESTONE-[0-9]{3}$")
MAX_MILESTONES = 3
MAX_GOAL_CHARS = 4000
MAX_TITLE_CHARS = 200

CONTROLLER_STATES = {"CREATED", "MILESTONE_ACTIVE", "PAUSED", "ACCEPTED", "BLOCKED", "CANCELLED"}
TERMINAL_STATES = {"ACCEPTED", "BLOCKED", "CANCELLED"}
TERMINAL_OUTCOMES = {"GOAL_ACCEPTED", "GOAL_BLOCKED", "GOAL_CANCELLED"}
PAUSE_REASONS = {"AUTOMATIC_CONTINUATION_LIMIT_REACHED"}
FAILURE_REASONS = {
    "REPOSITORY_DRIFT",
    "MILESTONE_BLOCKED",
    "FUSION_RECOVERY_FAILED",
    "HANDOFF_INVALID",
    "PERSISTENCE_FAILED",
}
FORBIDDEN_KEYS = {
    "confidence", "cost", "token_use", "tokens", "usage", "quality_score",
    "risk_score", "security_rating", "latency_estimate", "price",
}
AUTHORITY = {
    "mode": "approved_coordination_only",
    "provider_output_authority": "proposal_only",
    "approval_expansion_authorized": False,
    "provider_fallback_authorized": False,
    "commit_authorized": False,
    "push_authorized": False,
}
STOP_FIELDS = {
    "repository_drift",
    "authority_expansion",
    "routing_failure",
    "handoff_failure",
    "milestone_failure",
    "continuation_budget_exhausted",
}
REQUEST_FIELDS = {
    "schema_version", "record_type", "goal", "milestones", "limits", "stop_conditions",
}
PLAN_FIELDS = REQUEST_FIELDS | {
    "repository", "repository_identity", "authority", "approval_digest", "artifact_digest",
}
MILESTONE_FIELDS = {"milestone_id", "title", "acceptance_request", "routing_decision"}
PROGRESS_FIELDS = {
    "schema_version", "record_type", "controller_id", "state", "terminal_outcome",
    "pause_reason", "failure_reason", "plan_digest", "current_milestone_index",
    "active_fusion_session_id", "counters", "effective_limits", "milestones",
    "repository", "last_handoff_digest", "artifact_digest",
}


class GoalControllerError(RuntimeError):
    """Base P17.1 controller error."""


class GoalControllerInputError(GoalControllerError, ValueError):
    """Malformed plan, approval, identifier, or persisted state."""


class GoalControllerInfrastructureError(GoalControllerError):
    """Controller persistence or child recovery infrastructure failure."""


def _canonical(value: Any) -> str:
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise GoalControllerInputError("Controller records must contain canonical JSON data.") from exc


def _exact(value: Any, fields: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        raise GoalControllerInputError(f"{label} fields must be exactly: {', '.join(sorted(fields))}.")
    return value


def _reject_forbidden(value: Any, path: str = "plan") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in FORBIDDEN_KEYS:
                raise GoalControllerInputError(f"Forbidden invented field: {path}.{key}.")
            _reject_forbidden(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_forbidden(item, f"{path}[{index}]")


def _read_json(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise GoalControllerInputError(f"Unable to load {label}.") from exc
    if not isinstance(value, dict):
        raise GoalControllerInputError(f"{label} must contain one JSON object.")
    return value


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary.write_text(_canonical(value) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        raise GoalControllerInfrastructureError(f"Unable to persist {path.name}.") from exc


def _load_input(source: str) -> dict[str, Any]:
    try:
        text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")

        def pairs(items: list[tuple[str, Any]]) -> dict[str, Any]:
            result: dict[str, Any] = {}
            for key, item in items:
                if key in result:
                    raise GoalControllerInputError(f"Duplicate JSON field: {key}.")
                result[key] = item
            return result

        value = json.loads(text, object_pairs_hook=pairs)
    except GoalControllerInputError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise GoalControllerInputError("Unable to load goal milestone input.") from exc
    if not isinstance(value, dict):
        raise GoalControllerInputError("Goal milestone input must be one JSON object.")
    return value


def _repository_facts(root: Path) -> dict[str, str]:
    baseline = capture_repository_baseline(root)
    return {
        "root": str(root.resolve()),
        "head": baseline["head"],
        "branch": _branch(root),
        "status_short": baseline["status_short"],
    }


def _validate_request(value: Any) -> dict[str, Any]:
    request = _exact(value, REQUEST_FIELDS, "Goal milestone request")
    _reject_forbidden(request)
    if request["schema_version"] != SCHEMA_VERSION or request["record_type"] != REQUEST_TYPE:
        raise GoalControllerInputError("Unsupported goal milestone request contract.")
    goal = request["goal"]
    if not isinstance(goal, str) or not goal.strip() or len(goal) > MAX_GOAL_CHARS:
        raise GoalControllerInputError("goal must contain 1-4000 characters.")
    milestones = request["milestones"]
    if not isinstance(milestones, list) or not 1 <= len(milestones) <= MAX_MILESTONES:
        raise GoalControllerInputError("milestones must contain 1-3 ordered items.")
    normalized_milestones: list[dict[str, Any]] = []
    for index, raw in enumerate(milestones, 1):
        item = _exact(raw, MILESTONE_FIELDS, f"milestones[{index - 1}]")
        expected_id = f"MILESTONE-{index:03d}"
        if item["milestone_id"] != expected_id or MILESTONE_PATTERN.fullmatch(expected_id) is None:
            raise GoalControllerInputError("Milestone IDs must be ordered MILESTONE-001..003.")
        title = item["title"]
        if not isinstance(title, str) or not title.strip() or len(title) > MAX_TITLE_CHARS:
            raise GoalControllerInputError("Milestone titles must contain 1-200 characters.")
        acceptance = validate_acceptance_request(item["acceptance_request"])
        if len(acceptance["goal"]) > 1024:
            raise GoalControllerInputError("Milestone goals must fit the grounded handoff limit of 1024 characters.")
        try:
            routing = validate_capability_route_decision(item["routing_decision"])
        except ProviderRoutingError as exc:
            raise GoalControllerInputError(f"Invalid milestone routing decision: {exc}") from exc
        provider_id = routing["selected_provider"]
        if routing["decision_outcome"] != "SELECTED" or provider_id not in RUNTIME_ADAPTERS:
            raise GoalControllerInputError("Every milestone requires one executable selected provider; no fallback is permitted.")
        if "planning" not in routing["required_capabilities"]:
            raise GoalControllerInputError("Milestone routing must require the benchmarked planning capability.")
        if not any(identity["provider_id"] == provider_id for identity in routing["provider_runtime_identities"]):
            raise GoalControllerInputError("Selected provider identity is absent from routing evidence.")
        normalized_milestones.append({
            "milestone_id": expected_id,
            "title": title.strip(),
            "acceptance_request": acceptance,
            "routing_decision": routing,
        })
    for index in range(1, len(normalized_milestones)):
        previous_provider = normalized_milestones[index - 1]["routing_decision"]["selected_provider"]
        current = normalized_milestones[index]["routing_decision"]
        if previous_provider != current["selected_provider"] and not any(
            identity["provider_id"] == previous_provider
            for identity in current["provider_runtime_identities"]
        ):
            raise GoalControllerInputError(
                "Cross-provider milestone routing must preserve the prior provider identity for handoff."
            )
    limits = _exact(request["limits"], {"max_milestones", "max_automatic_continuations"}, "limits")
    if limits["max_milestones"] != len(normalized_milestones):
        raise GoalControllerInputError("max_milestones must exactly equal the explicit milestone count.")
    automatic = limits["max_automatic_continuations"]
    if isinstance(automatic, bool) or not isinstance(automatic, int) or not 0 <= automatic <= len(normalized_milestones) - 1:
        raise GoalControllerInputError("max_automatic_continuations exceeds the explicit milestone plan.")
    stops = _exact(request["stop_conditions"], STOP_FIELDS, "stop_conditions")
    if any(item is not True for item in stops.values()):
        raise GoalControllerInputError("Every controller stop condition must be true.")
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": REQUEST_TYPE,
        "goal": goal.strip(),
        "milestones": normalized_milestones,
        "limits": {"max_milestones": len(normalized_milestones), "max_automatic_continuations": automatic},
        "stop_conditions": dict(stops),
    }


def compute_approval_digest(plan: dict[str, Any]) -> str:
    payload = dict(plan)
    payload.pop("approval_digest", None)
    payload.pop("artifact_digest", None)
    return _digest(payload, field="__none__")


def validate_plan(value: Any) -> dict[str, Any]:
    plan = _exact(value, PLAN_FIELDS, "Goal milestone plan")
    _reject_forbidden(plan)
    request = {key: plan[key] for key in REQUEST_FIELDS}
    request["record_type"] = REQUEST_TYPE
    normalized = _validate_request(request)
    repository = _exact(plan["repository"], {"root", "head", "branch", "status_short"}, "repository")
    if (
        not Path(repository["root"]).is_absolute()
        or not all(isinstance(repository[key], str) for key in repository)
        or FULL_GIT_SHA_PATTERN.fullmatch(repository["head"]) is None
        or not repository["branch"]
    ):
        raise GoalControllerInputError("Malformed repository grounding.")
    identity = plan["repository_identity"]
    if not isinstance(identity, dict) or set(identity) != {"root", "origin", "identity_digest"}:
        raise GoalControllerInputError("Malformed repository identity.")
    if plan["authority"] != AUTHORITY:
        raise GoalControllerInputError("Controller authority was expanded.")
    candidate = {**normalized, "record_type": PLAN_TYPE, "repository": repository, "repository_identity": identity,
                 "authority": dict(AUTHORITY), "approval_digest": plan["approval_digest"], "artifact_digest": plan["artifact_digest"]}
    if candidate["approval_digest"] != compute_approval_digest(candidate):
        raise GoalControllerInputError("Goal milestone approval digest mismatch.")
    if candidate["artifact_digest"] != _digest(candidate):
        raise GoalControllerInputError("Goal milestone artifact digest mismatch.")
    return json.loads(_canonical(candidate))


def build_plan(root: Path, raw: dict[str, Any]) -> dict[str, Any]:
    if raw.get("record_type") == PLAN_TYPE:
        return validate_plan(raw)
    request = _validate_request(raw)
    plan: dict[str, Any] = {
        **request,
        "record_type": PLAN_TYPE,
        "repository": _repository_facts(root),
        "repository_identity": repository_identity(root),
        "authority": dict(AUTHORITY),
        "approval_digest": "",
        "artifact_digest": "",
    }
    plan["approval_digest"] = compute_approval_digest(plan)
    plan["artifact_digest"] = _digest(plan)
    return validate_plan(plan)


def _controller_root(root: Path) -> Path:
    return root / ".workbench" / "goal-controllers"


def _directory(root: Path, controller_id: str) -> Path:
    if CONTROLLER_PATTERN.fullmatch(controller_id) is None:
        raise GoalControllerInputError("Invalid goal controller ID.")
    return _controller_root(root) / controller_id


def _new_progress(controller_id: str, plan: dict[str, Any]) -> dict[str, Any]:
    value: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_type": PROGRESS_TYPE,
        "controller_id": controller_id,
        "state": "CREATED",
        "terminal_outcome": None,
        "pause_reason": None,
        "failure_reason": None,
        "plan_digest": plan["artifact_digest"],
        "current_milestone_index": 0,
        "active_fusion_session_id": None,
        "counters": {"milestones_started": 0, "milestones_accepted": 0, "automatic_continuations": 0},
        "effective_limits": dict(plan["limits"]),
        "milestones": [
            {"milestone_id": item["milestone_id"], "provider_id": item["routing_decision"]["selected_provider"],
             "status": "PLANNED", "fusion_session_id": None, "failure_reason": None, "handoff_digest": None}
            for item in plan["milestones"]
        ],
        "repository": dict(plan["repository"]),
        "last_handoff_digest": None,
        "artifact_digest": "",
    }
    value["artifact_digest"] = _digest(value)
    return validate_progress(value)


def validate_progress(value: Any) -> dict[str, Any]:
    progress = _exact(value, PROGRESS_FIELDS, "Goal milestone progress")
    if progress["schema_version"] != SCHEMA_VERSION or progress["record_type"] != PROGRESS_TYPE:
        raise GoalControllerInputError("Unsupported goal milestone progress contract.")
    if CONTROLLER_PATTERN.fullmatch(progress["controller_id"]) is None or progress["state"] not in CONTROLLER_STATES:
        raise GoalControllerInputError("Malformed controller identity or state.")
    if progress["terminal_outcome"] is not None and progress["terminal_outcome"] not in TERMINAL_OUTCOMES:
        raise GoalControllerInputError("Malformed terminal outcome.")
    if progress["pause_reason"] is not None and progress["pause_reason"] not in PAUSE_REASONS:
        raise GoalControllerInputError("Malformed pause reason.")
    if progress["failure_reason"] is not None and progress["failure_reason"] not in FAILURE_REASONS:
        raise GoalControllerInputError("Malformed controller failure reason.")
    if progress["state"] in TERMINAL_STATES and progress["terminal_outcome"] is None:
        raise GoalControllerInputError("Terminal controller state requires an explicit outcome.")
    if progress["state"] not in TERMINAL_STATES and progress["terminal_outcome"] is not None:
        raise GoalControllerInputError("Non-terminal controller state cannot claim a terminal outcome.")
    if progress["state"] == "PAUSED" and progress["pause_reason"] is None:
        raise GoalControllerInputError("Paused controller requires an explicit reason.")
    if progress["state"] != "PAUSED" and progress["pause_reason"] is not None:
        raise GoalControllerInputError("Only a paused controller may carry a pause reason.")
    expected_outcome = {
        "ACCEPTED": "GOAL_ACCEPTED",
        "BLOCKED": "GOAL_BLOCKED",
        "CANCELLED": "GOAL_CANCELLED",
    }.get(progress["state"])
    if expected_outcome is not None and progress["terminal_outcome"] != expected_outcome:
        raise GoalControllerInputError("Controller state and terminal outcome disagree.")
    if (progress["state"] == "BLOCKED") != (progress["failure_reason"] is not None):
        raise GoalControllerInputError("Only a blocked controller may carry a failure reason.")
    limits = progress["effective_limits"]
    if not isinstance(limits, dict) or set(limits) != {"max_milestones", "max_automatic_continuations"}:
        raise GoalControllerInputError("Malformed controller limits.")
    milestones = progress["milestones"]
    if not isinstance(milestones, list) or len(milestones) != limits["max_milestones"]:
        raise GoalControllerInputError("Controller milestone progress conflicts with limits.")
    for index, item in enumerate(milestones, 1):
        _exact(item, {"milestone_id", "provider_id", "status", "fusion_session_id", "failure_reason", "handoff_digest"}, "milestone progress")
        if item["milestone_id"] != f"MILESTONE-{index:03d}" or item["status"] not in {"PLANNED", "ACTIVE", "ACCEPTED", "BLOCKED"}:
            raise GoalControllerInputError("Malformed milestone progress.")
        if item["provider_id"] not in RUNTIME_ADAPTERS:
            raise GoalControllerInputError("Malformed milestone provider identity.")
        if item["fusion_session_id"] is not None and SESSION_PATTERN.fullmatch(item["fusion_session_id"]) is None:
            raise GoalControllerInputError("Malformed child Fusion session identity.")
        if item["status"] in {"ACTIVE", "ACCEPTED"} and item["fusion_session_id"] is None:
            raise GoalControllerInputError("Started milestone is missing its child Fusion session identity.")
        if item["failure_reason"] is not None and (
            not isinstance(item["failure_reason"], str)
            or not item["failure_reason"]
            or len(item["failure_reason"]) > 240
        ):
            raise GoalControllerInputError("Malformed milestone failure reason.")
        if (item["status"] == "BLOCKED") != (item["failure_reason"] is not None):
            raise GoalControllerInputError("Milestone status and failure reason disagree.")
        if item["handoff_digest"] is not None and (
            not isinstance(item["handoff_digest"], str)
            or re.fullmatch(r"[0-9a-f]{64}", item["handoff_digest"]) is None
        ):
            raise GoalControllerInputError("Malformed milestone handoff digest.")
    counters = progress["counters"]
    if not isinstance(counters, dict) or set(counters) != {"milestones_started", "milestones_accepted", "automatic_continuations"}:
        raise GoalControllerInputError("Malformed controller counters.")
    if any(isinstance(item, bool) or not isinstance(item, int) or item < 0 for item in counters.values()):
        raise GoalControllerInputError("Controller counters must be non-negative integers.")
    if counters["milestones_started"] > limits["max_milestones"] or counters["automatic_continuations"] > limits["max_automatic_continuations"]:
        raise GoalControllerInputError("Controller counters exceed approved limits.")
    if counters["milestones_started"] != sum(item["fusion_session_id"] is not None for item in milestones):
        raise GoalControllerInputError("Milestone start counter conflicts with persisted child sessions.")
    if counters["milestones_accepted"] != sum(item["status"] == "ACCEPTED" for item in milestones):
        raise GoalControllerInputError("Milestone acceptance counter conflicts with persisted outcomes.")
    current = progress["current_milestone_index"]
    if isinstance(current, bool) or not isinstance(current, int) or not 0 <= current < len(milestones):
        raise GoalControllerInputError("Malformed current milestone index.")
    active = progress["active_fusion_session_id"]
    if active is not None and (
        SESSION_PATTERN.fullmatch(active) is None
        or active != milestones[current]["fusion_session_id"]
    ):
        raise GoalControllerInputError("Active child Fusion linkage is malformed.")
    repository = progress["repository"]
    if (
        not isinstance(repository, dict)
        or set(repository) != {"root", "head", "branch", "status_short"}
        or not Path(repository["root"]).is_absolute()
        or FULL_GIT_SHA_PATTERN.fullmatch(repository["head"]) is None
        or not isinstance(repository["branch"], str)
        or not repository["branch"]
        or not isinstance(repository["status_short"], str)
    ):
        raise GoalControllerInputError("Malformed controller repository checkpoint.")
    if progress["last_handoff_digest"] is not None and (
        not isinstance(progress["last_handoff_digest"], str)
        or re.fullmatch(r"[0-9a-f]{64}", progress["last_handoff_digest"]) is None
    ):
        raise GoalControllerInputError("Malformed last handoff digest.")
    if progress["state"] == "ACCEPTED" and any(item["status"] != "ACCEPTED" for item in milestones):
        raise GoalControllerInputError("Accepted controller contains an incomplete milestone.")
    if progress["artifact_digest"] != _digest(progress):
        raise GoalControllerInputError("Goal milestone progress digest mismatch.")
    return json.loads(_canonical(progress))


def _append_event(directory: Path, progress: dict[str, Any], event_type: str, reason: str) -> None:
    path = directory / "events.jsonl"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        event = {
            "schema_version": SCHEMA_VERSION,
            "record_type": EVENT_TYPE,
            "event_id": f"evt-{len(lines) + 1:06d}",
            "controller_id": progress["controller_id"],
            "state": progress["state"],
            "event_type": event_type,
            "reason": reason[:240],
            "artifact_digest": "",
        }
        event["artifact_digest"] = _digest(event)
        with path.open("a", encoding="utf-8") as stream:
            stream.write(_canonical(event) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
    except OSError as exc:
        raise GoalControllerInfrastructureError("Unable to append controller event.") from exc


def _save(directory: Path, progress: dict[str, Any]) -> None:
    progress["artifact_digest"] = _digest(progress)
    validate_progress(progress)
    _write_json(directory / "progress.json", progress)


def _create(root: Path, plan: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
    for _ in range(32):
        controller_id = "goal-" + secrets.token_hex(8)
        directory = _directory(root, controller_id)
        try:
            directory.mkdir(parents=True, exist_ok=False)
            break
        except FileExistsError:
            continue
    else:
        raise GoalControllerInfrastructureError("Unable to allocate a goal controller ID.")
    (directory / "handoffs").mkdir()
    (directory / "events.jsonl").touch(exist_ok=False)
    _write_json(directory / "plan.json", plan)
    progress = _new_progress(controller_id, plan)
    _append_event(directory, progress, "controller_created", "Approved ordered milestone plan persisted.")
    _save(directory, progress)
    return directory, progress


def _validate_events(directory: Path, progress: dict[str, Any]) -> None:
    try:
        lines = (directory / "events.jsonl").read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as exc:
        raise GoalControllerInputError("Unable to load controller events.") from exc
    if not lines:
        raise GoalControllerInputError("Controller event history is empty.")
    for number, line in enumerate(lines, 1):
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            raise GoalControllerInputError("Malformed controller event history.") from exc
        _exact(event, {"schema_version", "record_type", "event_id", "controller_id", "state", "event_type", "reason", "artifact_digest"}, "controller event")
        if (event["schema_version"] != SCHEMA_VERSION or event["record_type"] != EVENT_TYPE
                or event["event_id"] != f"evt-{number:06d}" or event["controller_id"] != progress["controller_id"]
                or event["state"] not in CONTROLLER_STATES or event["artifact_digest"] != _digest(event)):
            raise GoalControllerInputError("Malformed or tampered controller event history.")
    if lines and json.loads(lines[-1])["state"] != progress["state"]:
        raise GoalControllerInputError("Controller progress conflicts with event history.")


def load_controller(root: Path, controller_id: str) -> tuple[Path, dict[str, Any], dict[str, Any]]:
    directory = _directory(root, controller_id)
    expected = {"plan.json", "progress.json", "events.jsonl", "handoffs"}
    try:
        if {item.name for item in directory.iterdir()} != expected or not (directory / "handoffs").is_dir():
            raise GoalControllerInputError("Goal controller layout is corrupt.")
    except OSError as exc:
        raise GoalControllerInputError("Unknown goal controller.") from exc
    plan = validate_plan(_read_json(directory / "plan.json", "goal milestone plan"))
    if plan["repository_identity"] != repository_identity(root):
        raise GoalControllerInputError("Goal controller repository identity mismatch.")
    progress = validate_progress(_read_json(directory / "progress.json", "goal milestone progress"))
    if progress["controller_id"] != controller_id or progress["plan_digest"] != plan["artifact_digest"] or progress["effective_limits"] != plan["limits"]:
        raise GoalControllerInputError("Goal controller linkage mismatch.")
    _validate_events(directory, progress)
    for path in sorted((directory / "handoffs").glob("*.json")):
        validate_handoff_packet(_read_json(path, "grounded handoff packet"))
    return directory, plan, progress


def _same_repository(root: Path, expected: dict[str, Any]) -> bool:
    return _repository_facts(root) == expected


def _provider_identity(decision: dict[str, Any], provider_id: str) -> dict[str, Any]:
    for identity in decision["provider_runtime_identities"]:
        if identity["provider_id"] == provider_id:
            return identity
    raise ProviderHandoffError(f"provider_identity_missing:{provider_id}")


def _ensure_handoff(root: Path, directory: Path, plan: dict[str, Any], progress: dict[str, Any], index: int) -> None:
    if index == 0:
        return
    previous = plan["milestones"][index - 1]
    current = plan["milestones"][index]
    source_id = previous["routing_decision"]["selected_provider"]
    target_id = current["routing_decision"]["selected_provider"]
    if source_id == target_id:
        return
    child_id = progress["milestones"][index - 1]["fusion_session_id"]
    if child_id is None:
        raise ProviderHandoffError("previous_fusion_session_missing")
    _, _, _, child_progress = load_fusion_session(root, child_id)
    feedback = _load_feedback(_directory_for_fusion(root, child_id), child_progress)
    request = {
        "schema_version": 1,
        "record_type": "cross_model_handoff_request",
        "source_provider": _provider_identity(current["routing_decision"], source_id),
        "routing_decision": current["routing_decision"],
        "repository_root": str(root),
        "repository_head": progress["repository"]["head"],
        "goal": current["acceptance_request"]["goal"],
        "required_acceptance_criteria": [
            {"criterion_id": item["criterion_id"], "description": item["criterion_id"]}
            for item in current["acceptance_request"]["required_criteria"]
        ],
        "task_context": {"facts": [f"{previous['milestone_id']} is ACCEPTED.", f"Fusion session: {child_id}."]},
        "feedback_packet": feedback,
        "allowed_scope": current["acceptance_request"]["allowed_scope"],
    }
    packet = build_handoff_packet(request)
    path = directory / "handoffs" / f"{previous['milestone_id']}-to-{current['milestone_id']}.json"
    if path.exists():
        if validate_handoff_packet(_read_json(path, "grounded handoff packet")) != packet:
            raise ProviderHandoffError("persisted_handoff_mismatch")
    else:
        _write_json(path, packet)
    milestone_progress = progress["milestones"][index]
    milestone_progress["handoff_digest"] = packet["packet_digest"]
    progress["last_handoff_digest"] = packet["packet_digest"]


def _directory_for_fusion(root: Path, session_id: str) -> Path:
    return root / ".workbench" / "fusion" / session_id


def _reserve_milestone(root: Path, directory: Path, plan: dict[str, Any], progress: dict[str, Any]) -> None:
    index = progress["current_milestone_index"]
    item = progress["milestones"][index]
    _ensure_handoff(root, directory, plan, progress, index)
    if item["fusion_session_id"] is None:
        item["fusion_session_id"] = "session-" + secrets.token_hex(8)
    item["status"] = "ACTIVE"
    progress["active_fusion_session_id"] = item["fusion_session_id"]
    progress["state"] = "MILESTONE_ACTIVE"
    progress["pause_reason"] = None
    progress["counters"]["milestones_started"] += 1
    _append_event(directory, progress, "milestone_reserved", f"{item['milestone_id']} reserved before child creation.")
    _save(directory, progress)


def _block(directory: Path, progress: dict[str, Any], reason: str, detail: str) -> None:
    if progress["state"] in TERMINAL_STATES:
        return
    progress["state"] = "BLOCKED"
    progress["terminal_outcome"] = "GOAL_BLOCKED"
    progress["pause_reason"] = None
    progress["failure_reason"] = reason
    index = progress["current_milestone_index"]
    if 0 <= index < len(progress["milestones"]):
        progress["milestones"][index]["status"] = "BLOCKED"
        progress["milestones"][index]["failure_reason"] = detail[:240]
    _append_event(directory, progress, "controller_blocked", detail)
    _save(directory, progress)


def _drive(root: Path, directory: Path, plan: dict[str, Any], progress: dict[str, Any]) -> tuple[dict[str, Any], int]:
    while True:
        index = progress["current_milestone_index"]
        item = progress["milestones"][index]
        try:
            if item["status"] == "ACCEPTED":
                if index + 1 == len(progress["milestones"]):
                    progress["state"] = "ACCEPTED"
                    progress["terminal_outcome"] = "GOAL_ACCEPTED"
                    _append_event(directory, progress, "goal_accepted", "Every approved milestone is accepted.")
                    _save(directory, progress)
                    return progress, EXIT_SUCCESS
                progress["current_milestone_index"] = index + 1
                if progress["counters"]["automatic_continuations"] >= progress["effective_limits"]["max_automatic_continuations"]:
                    progress["state"] = "PAUSED"
                    progress["pause_reason"] = "AUTOMATIC_CONTINUATION_LIMIT_REACHED"
                    _append_event(directory, progress, "continuation_paused", "Approved automatic milestone continuation budget exhausted.")
                    _save(directory, progress)
                    return progress, EXIT_SUCCESS
                progress["counters"]["automatic_continuations"] += 1
                _append_event(directory, progress, "automatic_continuation", f"Continuing to MILESTONE-{index + 2:03d} inside the approved plan.")
                _save(directory, progress)
                continue
            if item["status"] == "PLANNED":
                if not _same_repository(root, progress["repository"]):
                    _block(directory, progress, "REPOSITORY_DRIFT", "Repository changed outside a persisted milestone checkpoint.")
                    return progress, EXIT_POLICY
                _reserve_milestone(root, directory, plan, progress)
                item = progress["milestones"][index]
            child_id = item["fusion_session_id"]
            if child_id is None:
                raise GoalControllerInfrastructureError("Reserved milestone has no child Fusion session ID.")
            fusion_directory = _directory_for_fusion(root, child_id)
            if not fusion_directory.exists():
                if not _same_repository(root, progress["repository"]):
                    _block(directory, progress, "REPOSITORY_DRIFT", "Repository changed before reserved child creation.")
                    return progress, EXIT_POLICY
                raw = plan["milestones"][index]["acceptance_request"]
                child_contract = build_acceptance_contract(root, raw)
                prepare_development(
                    root,
                    raw,
                    child_contract["approval_digest"],
                    provider_id=item["provider_id"],
                    session_id=child_id,
                )
            _, _, _, child_progress = load_fusion_session(root, child_id)
            child_code = EXIT_SUCCESS
            if child_progress["state"] not in FUSION_TERMINAL_STATES:
                child_progress, child_code = continue_development(root, child_id)
                _, _, _, child_progress = load_fusion_session(root, child_id)
            if child_progress["state"] != "ACCEPTED":
                detail = f"{item['milestone_id']} Fusion outcome {child_progress['state']}: {child_progress['stop_reason'] or 'unknown'}."
                _block(directory, progress, "MILESTONE_BLOCKED", detail)
                return progress, child_code if child_code != EXIT_SUCCESS else EXIT_POLICY
            item["status"] = "ACCEPTED"
            item["failure_reason"] = None
            progress["counters"]["milestones_accepted"] += 1
            progress["repository"] = dict(child_progress["repository"])
            progress["active_fusion_session_id"] = None
            _append_event(directory, progress, "milestone_accepted", f"{item['milestone_id']} accepted from canonical Fusion evidence.")
            _save(directory, progress)
            continue
        except ProviderHandoffError as exc:
            _block(directory, progress, "HANDOFF_INVALID", str(exc))
            return progress, EXIT_POLICY
        except (GoalControllerInfrastructureError, OSError) as exc:
            _block(directory, progress, "PERSISTENCE_FAILED", str(exc))
            return progress, EXIT_INFRA
        except Exception as exc:
            _block(directory, progress, "FUSION_RECOVERY_FAILED", f"{type(exc).__name__}: {str(exc)}")
            return progress, EXIT_INFRA


def start_controller(root: Path, raw: dict[str, Any], approval_digest: str) -> tuple[dict[str, Any], int]:
    plan = build_plan(root, raw)
    if not isinstance(approval_digest, str) or approval_digest != plan["approval_digest"]:
        raise GoalControllerInputError("Human-echoed approval digest does not match the goal milestone plan.")
    if not _same_repository(root, plan["repository"]):
        raise GoalControllerInputError("Repository changed after goal milestone approval preview.")
    directory, progress = _create(root, plan)
    return _drive(root, directory, plan, progress)


def resume_controller(root: Path, controller_id: str) -> tuple[dict[str, Any], int]:
    directory, plan, progress = load_controller(root, controller_id)
    if progress["state"] in TERMINAL_STATES:
        raise GoalControllerInputError("Terminal goal controllers cannot resume.")
    if progress["state"] == "PAUSED":
        if not _same_repository(root, progress["repository"]):
            _block(directory, progress, "REPOSITORY_DRIFT", "Repository changed while controller was paused.")
            return progress, EXIT_POLICY
        progress["state"] = "MILESTONE_ACTIVE"
        progress["pause_reason"] = None
        _append_event(directory, progress, "manual_continuation", "Human explicitly resumed after the automatic continuation limit.")
        _save(directory, progress)
    return _drive(root, directory, plan, progress)


def status_record(root: Path, controller_id: str) -> dict[str, Any]:
    _, plan, progress = load_controller(root, controller_id)
    record = {
        "schema_version": SCHEMA_VERSION,
        "record_type": STATUS_TYPE,
        "controller_id": controller_id,
        "state": progress["state"],
        "terminal_outcome": progress["terminal_outcome"],
        "pause_reason": progress["pause_reason"],
        "failure_reason": progress["failure_reason"],
        "plan_digest": plan["artifact_digest"],
        "approval_digest": plan["approval_digest"],
        "repository": progress["repository"],
        "counters": progress["counters"],
        "effective_limits": progress["effective_limits"],
        "milestones": progress["milestones"],
        "authority": plan["authority"],
        "artifact_digest": "",
    }
    record["artifact_digest"] = _digest(record)
    return record


def _emit_error(exc: BaseException) -> None:
    print(f"ERROR: {type(exc).__name__}: {str(exc).splitlines()[0][:500]}", file=sys.stderr)


def run_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Approval-bound P17.1 goal milestone controller.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    plan_parser = subparsers.add_parser("plan")
    plan_parser.add_argument("request")
    start_parser = subparsers.add_parser("start")
    start_parser.add_argument("plan")
    start_parser.add_argument("approval_digest")
    resume_parser = subparsers.add_parser("resume")
    resume_parser.add_argument("controller_id")
    status_parser = subparsers.add_parser("status")
    status_parser.add_argument("controller_id")
    args = parser.parse_args(argv)
    root = Path.cwd().resolve()
    try:
        if args.command == "plan":
            print(_canonical(build_plan(root, _load_input(args.request))))
            return EXIT_SUCCESS
        if args.command == "start":
            progress, code = start_controller(root, _load_input(args.plan), args.approval_digest)
            print(_canonical(status_record(root, progress["controller_id"])))
            return code
        if args.command == "resume":
            progress, code = resume_controller(root, args.controller_id)
            print(_canonical(status_record(root, progress["controller_id"])))
            return code
        print(_canonical(status_record(root, args.controller_id)))
        return EXIT_SUCCESS
    except (GoalControllerInputError, ProviderRoutingError, ProviderHandoffError, RepositoryBaselineError) as exc:
        _emit_error(exc)
        return EXIT_INVALID
    except GoalControllerInfrastructureError as exc:
        _emit_error(exc)
        return EXIT_INFRA


def main() -> None:
    raise SystemExit(run_cli())


if __name__ == "__main__":
    main()
