#!/usr/bin/env python3
"""Read-only trusted low-risk workflow profile inspection and matching."""

from __future__ import annotations

import hashlib
import json
import sys
from copy import deepcopy
from pathlib import Path
from typing import Any

from ai_policy_registry import PolicyRegistryError, lookup_policy
from ai_proposal_approval import (
    _ordered_scope,
    _validate_canonical_workflow,
    _validated_live_baseline,
    classify_risk,
)
from ai_task_runner import RepositoryBaselineError
from ai_workflow_runner import WorkflowContractError


SCHEMA_VERSION = 1
REGISTRY_RECORD_TYPE = "trusted_workflow_profile_registry"
PROFILE_RECORD_TYPE = "trusted_low_risk_workflow_profile"
INSPECTION_RECORD_TYPE = "trusted_workflow_profile_inspection"
MATCH_RECORD_TYPE = "trusted_workflow_profile_match"
PROFILE_ID = "trusted_single_exact_replace_verified"
POLICY_ID = "bounded_exact_text_replace_verified"
MAX_ARTIFACT_BYTES = 64 * 1024
AUTHORITY = {
    "matching_evidence_only": True,
    "approval_granted": False,
    "execution_authorized": False,
    "execution_performed": False,
    "currently_consumed_by_executor": False,
    "provider_labels_authoritative": False,
    "preview_bypass_allowed": False,
    "approval_bypass_allowed": False,
    "acceptance_bypass_allowed": False,
    "proof_bypass_allowed": False,
}
CONTROL_SURFACES = [
    "top_level_ai", "scripts", "project_memory", "executor", "execution",
    "policy", "provider", "identity", "approval", "proof", "acceptance",
]
CANONICAL_PROFILE = {
    "schema_version": SCHEMA_VERSION,
    "record_type": PROFILE_RECORD_TYPE,
    "profile_id": PROFILE_ID,
    "policy_id": POLICY_ID,
    "risk_class": "low",
    "workflow_shape": {
        "max_workflow_steps": 1,
        "max_target_files": 1,
        "allowed_operation_types": ["exact_text_replace"],
        "proof_verification_required": True,
        "clean_worktree_required": True,
    },
    "budgets": {
        "max_files_changed": 1,
        "max_lines_changed": 40,
        "max_commands": 1,
        "max_retries": 0,
        "timeout_seconds": 120,
    },
    "excluded_control_surfaces": list(CONTROL_SURFACES),
    "authority": dict(AUTHORITY),
}
CANONICAL_PROFILE_REGISTRY = {
    "schema_version": SCHEMA_VERSION,
    "record_type": REGISTRY_RECORD_TYPE,
    "profiles": [CANONICAL_PROFILE],
}


class WorkflowProfileError(ValueError):
    """Raised when profile data or selection fails closed."""


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _exact_keys(value: Any, expected: set[str], name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise WorkflowProfileError(f"{name} must be an object.")
    if set(value) != expected:
        raise WorkflowProfileError(f"{name} must contain exactly: {', '.join(sorted(expected))}.")
    return value


def _integer(value: Any, name: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise WorkflowProfileError(f"{name} must be an integer from {minimum} to {maximum}.")
    return value


def _boolean(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise WorkflowProfileError(f"{name} must be boolean.")
    return value


def validate_profile(profile: Any) -> dict[str, Any]:
    value = _exact_keys(
        profile,
        {"schema_version", "record_type", "profile_id", "policy_id", "risk_class",
         "workflow_shape", "budgets", "excluded_control_surfaces", "authority"},
        "profile",
    )
    if type(value["schema_version"]) is not int or value["schema_version"] != SCHEMA_VERSION:
        raise WorkflowProfileError("Unsupported profile schema_version.")
    if value["record_type"] != PROFILE_RECORD_TYPE:
        raise WorkflowProfileError("Unsupported profile record_type.")
    for field in ("profile_id", "policy_id", "risk_class"):
        if not isinstance(value[field], str) or not value[field]:
            raise WorkflowProfileError(f"profile.{field} must be a non-empty string.")
    try:
        policy = lookup_policy(value["policy_id"])
    except PolicyRegistryError as exc:
        raise WorkflowProfileError(f"Unknown profile policy linkage: {value['policy_id']}.") from exc
    if policy["risk_class"]["id"] != "low" or value["risk_class"] != policy["risk_class"]["id"]:
        raise WorkflowProfileError("Trusted profile must link to its exact registered low risk class.")
    shape = _exact_keys(
        value["workflow_shape"],
        {"max_workflow_steps", "max_target_files", "allowed_operation_types",
         "proof_verification_required", "clean_worktree_required"},
        "profile.workflow_shape",
    )
    _integer(shape["max_workflow_steps"], "profile.workflow_shape.max_workflow_steps", 1, 1)
    _integer(shape["max_target_files"], "profile.workflow_shape.max_target_files", 1, 1)
    if shape["allowed_operation_types"] != ["exact_text_replace"]:
        raise WorkflowProfileError("Trusted profile allows only exact_text_replace.")
    if _boolean(shape["proof_verification_required"], "profile.workflow_shape.proof_verification_required") is not True:
        raise WorkflowProfileError("Trusted profile requires proof verification.")
    if _boolean(shape["clean_worktree_required"], "profile.workflow_shape.clean_worktree_required") is not True:
        raise WorkflowProfileError("Trusted profile requires a clean worktree.")
    registered_scope = policy["policy"]["scope"]
    if (
        shape["max_workflow_steps"] != registered_scope["max_workflow_steps"]
        or shape["max_target_files"] != registered_scope["max_target_files"]
        or shape["allowed_operation_types"] != registered_scope["allowed_operation_types"]
        or shape["proof_verification_required"] is not registered_scope["proof_verification_required"]
    ):
        raise WorkflowProfileError("Profile workflow shape does not match its registered policy scope.")
    budgets = _exact_keys(
        value["budgets"],
        {"max_files_changed", "max_lines_changed", "max_commands", "max_retries", "timeout_seconds"},
        "profile.budgets",
    )
    _integer(budgets["max_files_changed"], "profile.budgets.max_files_changed", 1, 1)
    _integer(budgets["max_lines_changed"], "profile.budgets.max_lines_changed", 1, 40)
    _integer(budgets["max_commands"], "profile.budgets.max_commands", 1, 1)
    _integer(budgets["max_retries"], "profile.budgets.max_retries", 0, 0)
    _integer(budgets["timeout_seconds"], "profile.budgets.timeout_seconds", 1, 120)
    surfaces = value["excluded_control_surfaces"]
    if surfaces != CONTROL_SURFACES:
        raise WorkflowProfileError("Profile excluded control surfaces do not match the canonical boundary.")
    authority = _exact_keys(value["authority"], set(AUTHORITY), "profile.authority")
    for key, expected in AUTHORITY.items():
        _boolean(authority[key], f"profile.authority.{key}")
        if authority[key] is not expected:
            raise WorkflowProfileError("Profile must not grant approval, execution or bypass authority.")
    return value


def validate_profile_registry(registry: Any) -> dict[str, Any]:
    value = _exact_keys(registry, {"schema_version", "record_type", "profiles"}, "profile registry")
    if type(value["schema_version"]) is not int or value["schema_version"] != SCHEMA_VERSION:
        raise WorkflowProfileError("Unsupported profile registry schema_version.")
    if value["record_type"] != REGISTRY_RECORD_TYPE:
        raise WorkflowProfileError("Unsupported profile registry record_type.")
    if not isinstance(value["profiles"], list) or not value["profiles"]:
        raise WorkflowProfileError("Profile registry profiles must be a non-empty list.")
    identifiers: set[str] = set()
    for profile in value["profiles"]:
        validated = validate_profile(profile)
        if validated["profile_id"] in identifiers:
            raise WorkflowProfileError("Duplicate profile identifier.")
        identifiers.add(validated["profile_id"])
    if identifiers != {PROFILE_ID}:
        raise WorkflowProfileError("Profile registry identifiers do not match the canonical set.")
    return value


def load_profiles() -> dict[str, Any]:
    registry = deepcopy(CANONICAL_PROFILE_REGISTRY)
    validate_profile_registry(registry)
    return registry


def inspect_profile(profile_id: str) -> dict[str, Any]:
    registry = load_profiles()
    for profile in registry["profiles"]:
        if profile["profile_id"] == profile_id:
            return {
                "schema_version": SCHEMA_VERSION,
                "record_type": INSPECTION_RECORD_TYPE,
                "profile": profile,
                "registered_policy": lookup_policy(profile["policy_id"]),
                "authority": dict(AUTHORITY),
            }
    raise WorkflowProfileError(f"Unknown profile identifier: {profile_id}.")


def _control_surface_matches(task: dict[str, Any]) -> dict[str, bool]:
    target = task["target_file"]
    identity_text = " ".join((target, task["goal"], task["task_id"])).lower()
    return {
        "top_level_ai": target == "ai",
        "scripts": target.startswith("scripts/"),
        "project_memory": target in {"AGENTS.md", "ROADMAP.md", "STATE.md"},
        "executor": "executor" in identity_text,
        "execution": "execution" in identity_text,
        "policy": "policy" in identity_text,
        "provider": "provider" in identity_text,
        "identity": "identity" in identity_text,
        "approval": "approval" in identity_text,
        "proof": "proof" in identity_text,
        "acceptance": "acceptance" in identity_text,
    }


def _check(code: str, actual: Any, expected: Any) -> dict[str, Any]:
    return {"code": code, "passed": actual == expected, "actual": actual, "expected": expected}


def match_profile(profile_id: str, workflow: dict[str, Any]) -> dict[str, Any]:
    inspection = inspect_profile(profile_id)
    profile = inspection["profile"]
    _validate_canonical_workflow(workflow)
    baseline = _validated_live_baseline(workflow)
    policy_risk = inspection["registered_policy"]["risk_class"]["id"]
    calculated_risk = classify_risk(workflow)["level"]
    steps = workflow["steps"]
    targets = [step["task_spec"]["target_file"] for step in steps]
    operations = [step["task_spec"]["edit"]["type"] for step in steps]
    proofs = [step["verify_proof"] for step in steps]
    control_matches = [_control_surface_matches(step["task_spec"]) for step in steps]
    budgets_within_profile = all(
        all(task_budget[key] <= profile["budgets"][key] for key in profile["budgets"])
        for task_budget in (step["task_spec"]["budgets"] for step in steps)
    )
    checks = [
        _check("registered_policy_is_low", policy_risk, "low"),
        _check("calculated_risk_is_low", calculated_risk, "low"),
        _check("one_workflow_step", len(steps), 1),
        _check("one_target_file", len(set(targets)), 1),
        _check("exact_text_replace_only", operations, ["exact_text_replace"]),
        _check("proof_verification_enabled", proofs, [True]),
        _check("task_budgets_within_profile", budgets_within_profile, True),
        _check("repository_root_exact", baseline["repository_root"], workflow["steps"][0]["task_spec"]["repository"]["root"]),
        _check("repository_head_exact", baseline["created_from_head"], workflow["steps"][0]["task_spec"]["repository"]["created_from_head"]),
        _check("worktree_clean", baseline["clean"], True),
    ]
    checks[6:6] = [
        _check(
            f"excluded_control_surface_{surface}",
            any(matches[surface] for matches in control_matches),
            False,
        )
        for surface in profile["excluded_control_surfaces"]
    ]
    reason_codes = [check["code"] for check in checks if not check["passed"]]
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_type": MATCH_RECORD_TYPE,
        "profile_id": profile["profile_id"],
        "policy_id": profile["policy_id"],
        "risk_class": profile["risk_class"],
        "workflow_id": workflow["workflow_id"],
        "workflow_digest": _digest(workflow),
        "repository_baseline": baseline,
        "ordered_scope": _ordered_scope(workflow),
        "matched": not reason_codes,
        "reason_codes": reason_codes,
        "checks": checks,
        "authority": dict(AUTHORITY),
    }
    record["artifact_digest"] = _digest(record)
    if len(_canonical_bytes(record)) > MAX_ARTIFACT_BYTES:
        raise WorkflowProfileError("Profile matching artifact exceeds its byte budget.")
    return record


def _load_workflow(path_value: str) -> Any:
    if path_value == "-":
        text = sys.stdin.read()
        if not text.strip():
            raise WorkflowProfileError("Workflow stdin input must not be empty.")
        return json.loads(text)
    with Path(path_value).expanduser().resolve().open("r", encoding="utf-8") as source:
        return json.load(source)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if args == ["list"]:
            output = load_profiles()
        elif len(args) == 2 and args[0] == "inspect":
            output = inspect_profile(args[1])
        elif len(args) == 3 and args[0] == "match":
            workflow = _load_workflow(args[2])
            if not isinstance(workflow, dict):
                raise WorkflowProfileError("Workflow input must be an object.")
            output = match_profile(args[1], workflow)
        else:
            raise WorkflowProfileError("Usage: ai_workflow_profile.py {list|inspect <profile-id>|match <profile-id> <workflow.json|->}")
    except (OSError, UnicodeError, json.JSONDecodeError, WorkflowProfileError,
            WorkflowContractError, PolicyRegistryError, RepositoryBaselineError) as exc:
        policy_stop = isinstance(exc, RepositoryBaselineError)
        print(json.dumps({
            "schema_version": SCHEMA_VERSION,
            "record_type": "trusted_workflow_profile_error",
            "error_category": "policy_stop" if policy_stop else "invalid_input",
            "exception_type": type(exc).__name__,
            "message": str(exc),
        }, sort_keys=True, separators=(",", ":")), file=sys.stderr)
        return 3 if policy_stop else 2
    print(_canonical_bytes(output).decode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
