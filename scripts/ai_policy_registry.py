#!/usr/bin/env python3
"""Strict deterministic registry for Workbench policy and risk classes."""

from __future__ import annotations

import json
import sys
from copy import deepcopy
from typing import Any


SCHEMA_VERSION = 1
RECORD_TYPE = "workbench_policy_registry"
LOOKUP_RECORD_TYPE = "workbench_policy_lookup"
MAX_REGISTRY_BYTES = 16 * 1024
RISK_IDS = ("low", "medium", "high")
POLICY_IDS = (
    "bounded_exact_text_replace_verified",
    "bounded_multi_scope_or_unverified",
    "protected_or_broad_mutation",
)
SUPPORTED_OPERATIONS = {"exact_text_replace", "unified_diff"}
ENTRY_AUTHORITY = {
    "registry_entry_only": True,
    "execution_authorized": False,
    "approval_bypass_allowed": False,
    "validation_bypass_allowed": False,
    "executor_consumes_registry": False,
}

CANONICAL_REGISTRY: dict[str, Any] = {
    "schema_version": SCHEMA_VERSION,
    "record_type": RECORD_TYPE,
    "risk_classes": [
        {"id": "low", "rank": 1, "description": "One verified bounded non-control exact replacement."},
        {"id": "medium", "rank": 2, "description": "Bounded multi-scope work or disabled proof verification."},
        {"id": "high", "rank": 3, "description": "Protected control surfaces or broader mutation capabilities."},
    ],
    "policies": [
        {
            "id": "bounded_exact_text_replace_verified",
            "risk_class": "low",
            "description": "One verified exact replacement on one non-control target.",
            "scope": {
                "max_workflow_steps": 1,
                "max_target_files": 1,
                "allowed_operation_types": ["exact_text_replace"],
                "proof_verification_required": True,
            },
            "authority": dict(ENTRY_AUTHORITY),
        },
        {
            "id": "bounded_multi_scope_or_unverified",
            "risk_class": "medium",
            "description": "Bounded multi-step or unverified-proof workflow without high-risk factors.",
            "scope": {
                "max_workflow_steps": 3,
                "max_target_files": 3,
                "allowed_operation_types": ["exact_text_replace"],
                "proof_verification_required": False,
            },
            "authority": dict(ENTRY_AUTHORITY),
        },
        {
            "id": "protected_or_broad_mutation",
            "risk_class": "high",
            "description": "Protected control surface or mutation broader than exact replacement.",
            "scope": {
                "max_workflow_steps": 3,
                "max_target_files": 3,
                "allowed_operation_types": ["exact_text_replace", "unified_diff"],
                "proof_verification_required": False,
            },
            "authority": dict(ENTRY_AUTHORITY),
        },
    ],
    "execution_policy": {
        "inspection_only": True,
        "human_authority_preserved": True,
        "provider_labels_authoritative": False,
        "execution_authorized": False,
        "approval_bypass_allowed": False,
        "validation_bypass_allowed": False,
        "acceptance_bypass_allowed": False,
        "proof_bypass_allowed": False,
        "auto_execute": False,
    },
}


class PolicyRegistryError(ValueError):
    """Raised when registry data or lookup input fails closed."""


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _exact_keys(value: Any, expected: set[str], name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise PolicyRegistryError(f"{name} must be an object.")
    if set(value) != expected:
        raise PolicyRegistryError(f"{name} must contain exactly: {', '.join(sorted(expected))}.")
    return value


def _string(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PolicyRegistryError(f"{name} must be a non-empty string.")
    return value


def _integer(value: Any, name: str, minimum: int, maximum: int) -> int:
    if type(value) is not int or not minimum <= value <= maximum:
        raise PolicyRegistryError(f"{name} must be an integer from {minimum} to {maximum}.")
    return value


def _boolean(value: Any, name: str) -> bool:
    if type(value) is not bool:
        raise PolicyRegistryError(f"{name} must be boolean.")
    return value


def validate_registry(registry: Any) -> dict[str, Any]:
    value = _exact_keys(
        registry,
        {"schema_version", "record_type", "risk_classes", "policies", "execution_policy"},
        "registry",
    )
    if type(value["schema_version"]) is not int or value["schema_version"] != SCHEMA_VERSION:
        raise PolicyRegistryError("Unsupported registry schema_version.")
    if value["record_type"] != RECORD_TYPE:
        raise PolicyRegistryError("Unsupported registry record_type.")
    risks = value["risk_classes"]
    if not isinstance(risks, list) or not risks:
        raise PolicyRegistryError("risk_classes must be a non-empty list.")
    risk_ids: set[str] = set()
    risk_ranks: set[int] = set()
    for index, risk in enumerate(risks, start=1):
        item = _exact_keys(risk, {"id", "rank", "description"}, f"risk_classes[{index}]")
        risk_id = _string(item["id"], f"risk_classes[{index}].id")
        rank = _integer(item["rank"], f"risk_classes[{index}].rank", 1, 3)
        _string(item["description"], f"risk_classes[{index}].description")
        if risk_id in risk_ids or rank in risk_ranks:
            raise PolicyRegistryError("Duplicate risk identifier or rank.")
        risk_ids.add(risk_id)
        risk_ranks.add(rank)
    if risk_ids != set(RISK_IDS):
        raise PolicyRegistryError("Registry must define exactly low, medium and high risk classes.")
    policies = value["policies"]
    if not isinstance(policies, list) or not policies:
        raise PolicyRegistryError("policies must be a non-empty list.")
    policy_ids: set[str] = set()
    for index, policy in enumerate(policies, start=1):
        item = _exact_keys(
            policy, {"id", "risk_class", "description", "scope", "authority"},
            f"policies[{index}]",
        )
        policy_id = _string(item["id"], f"policies[{index}].id")
        if policy_id in policy_ids:
            raise PolicyRegistryError("Duplicate policy identifier.")
        policy_ids.add(policy_id)
        risk_class = _string(item["risk_class"], f"policies[{index}].risk_class")
        if risk_class not in risk_ids:
            raise PolicyRegistryError(f"Unknown risk class: {risk_class}.")
        _string(item["description"], f"policies[{index}].description")
        scope = _exact_keys(
            item["scope"],
            {"max_workflow_steps", "max_target_files", "allowed_operation_types", "proof_verification_required"},
            f"policies[{index}].scope",
        )
        _integer(scope["max_workflow_steps"], f"policies[{index}].scope.max_workflow_steps", 1, 3)
        _integer(scope["max_target_files"], f"policies[{index}].scope.max_target_files", 1, 3)
        operations = scope["allowed_operation_types"]
        if (
            not isinstance(operations, list) or not operations
            or not all(isinstance(operation, str) for operation in operations)
            or len(set(operations)) != len(operations)
            or not set(operations) <= SUPPORTED_OPERATIONS
        ):
            raise PolicyRegistryError("allowed_operation_types must be a unique supported non-empty list.")
        _boolean(scope["proof_verification_required"], f"policies[{index}].scope.proof_verification_required")
        authority = _exact_keys(item["authority"], set(ENTRY_AUTHORITY), f"policies[{index}].authority")
        if authority != ENTRY_AUTHORITY:
            raise PolicyRegistryError("Policy entries must not grant authority or bypass controls.")
    if policy_ids != set(POLICY_IDS):
        raise PolicyRegistryError("Registry policy identifiers do not match the canonical set.")
    execution_policy = _exact_keys(
        value["execution_policy"],
        {"inspection_only", "human_authority_preserved", "provider_labels_authoritative",
         "execution_authorized", "approval_bypass_allowed", "validation_bypass_allowed",
         "acceptance_bypass_allowed", "proof_bypass_allowed", "auto_execute"},
        "execution_policy",
    )
    expected_policy = CANONICAL_REGISTRY["execution_policy"]
    for key, expected in expected_policy.items():
        _boolean(execution_policy[key], f"execution_policy.{key}")
        if execution_policy[key] is not expected:
            raise PolicyRegistryError("Registry execution policy must preserve bounded human authority.")
    if len(canonical_json(value).encode("utf-8")) > MAX_REGISTRY_BYTES:
        raise PolicyRegistryError("Registry exceeds the canonical byte budget.")
    return value


def load_canonical_registry() -> dict[str, Any]:
    registry = deepcopy(CANONICAL_REGISTRY)
    validate_registry(registry)
    return registry


def lookup_policy(policy_id: str) -> dict[str, Any]:
    _string(policy_id, "policy_id")
    value = load_canonical_registry()
    for policy in value["policies"]:
        if policy["id"] == policy_id:
            return {
                "schema_version": SCHEMA_VERSION,
                "record_type": LOOKUP_RECORD_TYPE,
                "policy": deepcopy(policy),
                "risk_class": deepcopy(next(risk for risk in value["risk_classes"] if risk["id"] == policy["risk_class"])),
                "execution_policy": deepcopy(value["execution_policy"]),
            }
    raise PolicyRegistryError(f"Unknown policy identifier: {policy_id}.")


def registered_risk_class(policy_id: str) -> str:
    return lookup_policy(policy_id)["risk_class"]["id"]


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        if args == ["list"]:
            output = load_canonical_registry()
        elif len(args) == 2 and args[0] == "lookup":
            output = lookup_policy(args[1])
        else:
            raise PolicyRegistryError("Usage: ai_policy_registry.py {list|lookup <policy-id>}")
    except PolicyRegistryError as exc:
        print(canonical_json({
            "schema_version": SCHEMA_VERSION,
            "record_type": "workbench_policy_registry_error",
            "error_category": "invalid_input",
            "exception_type": type(exc).__name__,
            "message": str(exc),
        }), file=sys.stderr)
        return 2
    print(canonical_json(output))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
