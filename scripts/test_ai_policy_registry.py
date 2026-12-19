#!/usr/bin/env python3
"""Focused behavioral tests for the canonical policy registry."""

from __future__ import annotations

import json
import subprocess
from copy import deepcopy
from pathlib import Path

from ai_policy_registry import (
    CANONICAL_REGISTRY,
    PolicyRegistryError,
    canonical_json,
    load_canonical_registry,
    lookup_policy,
    registered_risk_class,
    validate_registry,
)


ROOT = Path(__file__).resolve().parent.parent


def rejected(callable_value, message: str) -> None:
    try:
        callable_value()
    except PolicyRegistryError as exc:
        assert message in str(exc), str(exc)
    else:
        raise AssertionError("expected fail-closed registry rejection")


def test_valid_canonical_registry_loading() -> None:
    registry = load_canonical_registry()
    assert registry == CANONICAL_REGISTRY
    assert registry is not CANONICAL_REGISTRY
    validate_registry(registry)


def test_deterministic_lookup_and_repeated_output() -> None:
    first = lookup_policy("bounded_exact_text_replace_verified")
    second = lookup_policy("bounded_exact_text_replace_verified")
    assert first == second
    assert canonical_json(first) == canonical_json(second)


def test_registered_low_medium_high_risk_classes() -> None:
    assert registered_risk_class("bounded_exact_text_replace_verified") == "low"
    assert registered_risk_class("bounded_multi_scope_or_unverified") == "medium"
    assert registered_risk_class("protected_or_broad_mutation") == "high"


def test_unknown_policy_rejected() -> None:
    rejected(lambda: lookup_policy("provider_claimed_safe"), "Unknown policy identifier")


def test_unknown_risk_class_rejected() -> None:
    registry = deepcopy(CANONICAL_REGISTRY)
    registry["policies"][0]["risk_class"] = "provider_safe"
    rejected(lambda: validate_registry(registry), "Unknown risk class")


def test_duplicate_identifiers_rejected() -> None:
    registry = deepcopy(CANONICAL_REGISTRY)
    registry["policies"][1]["id"] = registry["policies"][0]["id"]
    rejected(lambda: validate_registry(registry), "Duplicate policy identifier")
    registry = deepcopy(CANONICAL_REGISTRY)
    registry["risk_classes"][1]["id"] = registry["risk_classes"][0]["id"]
    rejected(lambda: validate_registry(registry), "Duplicate risk identifier")


def test_malformed_and_unsupported_schema_rejected() -> None:
    registry = deepcopy(CANONICAL_REGISTRY)
    registry["extra"] = True
    rejected(lambda: validate_registry(registry), "must contain exactly")
    registry = deepcopy(CANONICAL_REGISTRY)
    registry["schema_version"] = 2
    rejected(lambda: validate_registry(registry), "Unsupported registry schema_version")


def test_boolean_rejected_where_exact_integer_required() -> None:
    registry = deepcopy(CANONICAL_REGISTRY)
    registry["schema_version"] = True
    rejected(lambda: validate_registry(registry), "Unsupported registry schema_version")
    registry = deepcopy(CANONICAL_REGISTRY)
    registry["risk_classes"][0]["rank"] = True
    rejected(lambda: validate_registry(registry), "must be an integer")
    registry = deepcopy(CANONICAL_REGISTRY)
    registry["policies"][0]["scope"]["max_workflow_steps"] = True
    rejected(lambda: validate_registry(registry), "must be an integer")


def test_provider_labels_never_become_authority() -> None:
    provider_proposal = {"policy_id": "provider_policy", "risk_class": "low"}
    canonical = lookup_policy("protected_or_broad_mutation")
    assert provider_proposal["risk_class"] != canonical["risk_class"]["id"]
    assert canonical["risk_class"]["id"] == "high"
    rejected(lambda: lookup_policy(provider_proposal["policy_id"]), "Unknown policy identifier")


def test_registry_entries_never_grant_execution_or_bypass() -> None:
    registry = load_canonical_registry()
    for policy in registry["policies"]:
        assert policy["authority"]["execution_authorized"] is False
        assert policy["authority"]["approval_bypass_allowed"] is False
        assert policy["authority"]["validation_bypass_allowed"] is False
        assert policy["authority"]["executor_consumes_registry"] is False
    assert registry["execution_policy"]["auto_execute"] is False
    tampered = deepcopy(registry)
    tampered["policies"][0]["authority"]["execution_authorized"] = True
    rejected(lambda: validate_registry(tampered), "must not grant authority")


def test_cli_list_lookup_unknown_and_usage() -> None:
    first = subprocess.run([str(ROOT / "ai"), "policy", "list"], cwd=ROOT, text=True, capture_output=True, check=False)
    second = subprocess.run([str(ROOT / "ai"), "policy", "list"], cwd=ROOT, text=True, capture_output=True, check=False)
    assert first.returncode == second.returncode == 0
    assert first.stdout == second.stdout
    assert json.loads(first.stdout) == load_canonical_registry()
    lookup = subprocess.run(
        [str(ROOT / "ai"), "policy", "lookup", "bounded_multi_scope_or_unverified"],
        cwd=ROOT, text=True, capture_output=True, check=False,
    )
    assert lookup.returncode == 0
    assert json.loads(lookup.stdout)["risk_class"]["id"] == "medium"
    unknown = subprocess.run(
        [str(ROOT / "ai"), "policy", "lookup", "unknown"],
        cwd=ROOT, text=True, capture_output=True, check=False,
    )
    assert unknown.returncode == 2 and unknown.stdout == ""
    usage = subprocess.run([str(ROOT / "ai"), "policy"], cwd=ROOT, text=True, capture_output=True, check=False)
    assert usage.returncode == 2 and "Usage:" in usage.stderr


def test_inspection_operations_create_no_repository_or_workbench_evidence() -> None:
    status_before = subprocess.run(
        ["git", "status", "--porcelain=v1", "--untracked-files=all"],
        cwd=ROOT, text=True, capture_output=True, check=True,
    ).stdout
    workbench = ROOT / ".workbench"
    evidence_before = sorted(str(path.relative_to(ROOT)) for path in workbench.rglob("*") if path.is_file()) if workbench.exists() else []
    load_canonical_registry()
    lookup_policy("bounded_exact_text_replace_verified")
    result = subprocess.run([str(ROOT / "ai"), "policy", "list"], cwd=ROOT, text=True, capture_output=True, check=False)
    assert result.returncode == 0
    status_after = subprocess.run(
        ["git", "status", "--porcelain=v1", "--untracked-files=all"],
        cwd=ROOT, text=True, capture_output=True, check=True,
    ).stdout
    evidence_after = sorted(str(path.relative_to(ROOT)) for path in workbench.rglob("*") if path.is_file()) if workbench.exists() else []
    assert status_before == status_after
    assert evidence_before == evidence_after


def main() -> None:
    tests = [
        test_valid_canonical_registry_loading,
        test_deterministic_lookup_and_repeated_output,
        test_registered_low_medium_high_risk_classes,
        test_unknown_policy_rejected,
        test_unknown_risk_class_rejected,
        test_duplicate_identifiers_rejected,
        test_malformed_and_unsupported_schema_rejected,
        test_boolean_rejected_where_exact_integer_required,
        test_provider_labels_never_become_authority,
        test_registry_entries_never_grant_execution_or_bypass,
        test_cli_list_lookup_unknown_and_usage,
        test_inspection_operations_create_no_repository_or_workbench_evidence,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} policy registry tests passed.")


if __name__ == "__main__":
    main()
