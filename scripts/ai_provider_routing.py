#!/usr/bin/env python3
"""Deterministic selection-only routing for registered providers."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from functools import cmp_to_key
from pathlib import Path
from typing import Any

from ai_coding_agent_runtime import RUNTIME_CONFIGURATION
from ai_provider_gateway import ProviderContractError, ProviderGateway, default_provider_gateway
from ai_provider_runtime import default_provider_health_store


AUTO_PROVIDER_ID = "auto"
_POLICY_FIELDS = {"privacy", "cost", "quota"}
_PRIVACY_VALUES = {"local_only", "cloud_allowed"}
_COST_VALUES = {"free_only", "prefer_free", "paid_allowed"}
_QUOTA_VALUES = {"unmetered_only", "allow_unknown"}

PROVIDER_ROUTING_PROFILES: dict[str, dict[str, str]] = {
    "ollama": {"locality": "local", "cost_class": "free_local", "quota_state": "unmetered"},
    "codex": {"locality": "cloud", "cost_class": "external", "quota_state": "unknown"},
    "claude": {"locality": "cloud", "cost_class": "external", "quota_state": "unknown"},
}

_SELECTION_ORDERS = {
    "free_only": ("ollama",),
    "prefer_free": ("ollama", "codex", "claude"),
    "paid_allowed": ("codex", "claude", "ollama"),
}

ROUTE_REQUEST_FIELDS = {
    "schema_version",
    "record_type",
    "requested_capability",
    "routing_policy",
}
ROUTE_REQUEST_OPTIONAL_FIELDS = {"benchmark_result_path"}

CAPABILITY_ROUTE_REQUEST_TYPE = "capability_routing_request"
CAPABILITY_ROUTE_DECISION_TYPE = "capability_routing_decision"
CAPABILITY_ROUTE_FIELDS = {
    "schema_version",
    "record_type",
    "routing_intent",
    "required_capabilities",
    "candidate_provider_ids",
    "repository_root",
    "repository_head",
    "benchmark_request",
    "benchmark_result",
    "benchmark_result_digest",
}
CAPABILITY_ROUTE_OPTIONAL_FIELDS = {"preference_order"}
CAPABILITY_ROUTE_OUTCOMES = {
    "SELECTED",
    "NO_ELIGIBLE_PROVIDER",
    "INVALID_EVIDENCE",
}
MANDATORY_ROUTE_CAPABILITIES = frozenset({"proposal_only", "runtime_readiness"})
MAX_ROUTE_CANDIDATES = 8
MAX_REQUIRED_CAPABILITIES = 16
MAX_REASONS_PER_CANDIDATE = 16
MAX_REASON_CHARS = 128
MAX_RULE_TRACE_STEPS = 64
MAX_RULE_TRACE_CHARS = 160
_IDENTIFIER = re.compile(r"\A[a-z][a-z0-9_.-]*\Z")
_HEX_DIGEST = re.compile(r"\A[0-9a-f]{64}\Z")
_GIT_HEAD = re.compile(r"\A[0-9a-f]{40,64}\Z")

CAPABILITY_DECISION_FIELDS = {
    "schema_version",
    "record_type",
    "decision_outcome",
    "routing_intent",
    "required_capabilities",
    "selected_provider",
    "eligible_candidates",
    "rejected_candidates",
    "provider_runtime_identities",
    "evidence_digest",
    "request_digest",
    "result_digest",
    "rule_trace",
    "authority",
}
CAPABILITY_AUTHORITY = {
    "mode": "advisory_selection_only",
    "provider_invocation_authorized": False,
    "workflow_execution_authorized": False,
    "repository_mutation_authorized": False,
    "approval_expansion_authorized": False,
    "provider_output_authority": "proposal_only",
}


class ProviderRoutingError(ProviderContractError):
    """Raised when explicit routing policy cannot select one provider."""


class CapabilityEvidenceError(ProviderRoutingError):
    """Raised internally with a stable reason for invalid capability evidence."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ProviderRoutingError("Routing data must contain canonical JSON values.") from exc


def _canonical_digest(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _route_identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
        raise ProviderRoutingError(f"{label} must be a canonical identifier.")
    return value


def _route_identifier_list(
    value: Any,
    *,
    label: str,
    maximum: int,
    sort_result: bool,
) -> list[str]:
    if (
        not isinstance(value, list)
        or not value
        or len(value) > maximum
        or any(not isinstance(item, str) or _IDENTIFIER.fullmatch(item) is None for item in value)
        or len(value) != len(set(value))
    ):
        raise ProviderRoutingError(
            f"{label} must contain 1-{maximum} unique canonical identifiers."
        )
    result = list(value)
    return sorted(result) if sort_result else result


def validate_capability_route_request(value: Any) -> dict[str, Any]:
    """Validate the versioned P16.2B capability-routing request envelope."""
    if not isinstance(value, dict):
        raise ProviderRoutingError("Capability route request must be an object.")
    keys = set(value)
    allowed = CAPABILITY_ROUTE_FIELDS | CAPABILITY_ROUTE_OPTIONAL_FIELDS
    if not CAPABILITY_ROUTE_FIELDS <= keys or not keys <= allowed:
        raise ProviderRoutingError(
            "Capability route request fields are invalid or incomplete."
        )
    if value["schema_version"] != 1 or value["record_type"] != CAPABILITY_ROUTE_REQUEST_TYPE:
        raise ProviderRoutingError("Unsupported capability route request contract.")
    intent = _route_identifier(value["routing_intent"], "routing_intent")
    required = _route_identifier_list(
        value["required_capabilities"],
        label="required_capabilities",
        maximum=MAX_REQUIRED_CAPABILITIES,
        sort_result=True,
    )
    candidates = _route_identifier_list(
        value["candidate_provider_ids"],
        label="candidate_provider_ids",
        maximum=MAX_ROUTE_CANDIDATES,
        sort_result=True,
    )
    root = value["repository_root"]
    if not isinstance(root, str) or not root or not Path(root).is_absolute():
        raise ProviderRoutingError("repository_root must be an absolute path.")
    head = value["repository_head"]
    if not isinstance(head, str) or _GIT_HEAD.fullmatch(head) is None:
        raise ProviderRoutingError("repository_head must be a lowercase Git object ID.")
    if not isinstance(value["benchmark_request"], dict):
        raise ProviderRoutingError("benchmark_request must be an object.")
    if not isinstance(value["benchmark_result"], dict):
        raise ProviderRoutingError("benchmark_result must be an object.")
    evidence_digest = value["benchmark_result_digest"]
    if not isinstance(evidence_digest, str) or _HEX_DIGEST.fullmatch(evidence_digest) is None:
        raise ProviderRoutingError(
            "benchmark_result_digest must be a lowercase SHA-256 digest."
        )
    preference = value.get("preference_order")
    if preference is not None:
        preference = _route_identifier_list(
            preference,
            label="preference_order",
            maximum=MAX_ROUTE_CANDIDATES,
            sort_result=False,
        )
        if set(preference) != set(candidates):
            raise ProviderRoutingError(
                "preference_order must contain exactly the candidate_provider_ids."
            )
    # Canonicalize embedded JSON without treating it as trusted benchmark evidence yet.
    benchmark_request = json.loads(_canonical_json(value["benchmark_request"]))
    benchmark_result = json.loads(_canonical_json(value["benchmark_result"]))
    normalized: dict[str, Any] = {
        "schema_version": 1,
        "record_type": CAPABILITY_ROUTE_REQUEST_TYPE,
        "routing_intent": intent,
        "required_capabilities": required,
        "candidate_provider_ids": candidates,
        "repository_root": str(Path(root).resolve()),
        "repository_head": head,
        "benchmark_request": benchmark_request,
        "benchmark_result": benchmark_result,
        "benchmark_result_digest": evidence_digest,
    }
    if preference is not None:
        normalized["preference_order"] = preference
    return normalized


def compute_capability_route_request_digest(value: Any) -> str:
    return _canonical_digest(validate_capability_route_request(value))


def compute_capability_benchmark_result_digest(value: Any) -> str:
    """Return the canonical digest used to bind one benchmark result to routing."""
    return _canonical_digest(value)


def validate_routing_policy(value: Any) -> dict[str, str]:
    """Validate the exact canonical auto-routing policy."""
    if not isinstance(value, dict) or set(value) != _POLICY_FIELDS:
        raise ProviderRoutingError(
            "routing_policy must contain exactly: cost, privacy, quota."
        )
    privacy, cost, quota = value["privacy"], value["cost"], value["quota"]
    if not isinstance(privacy, str) or privacy not in _PRIVACY_VALUES:
        raise ProviderRoutingError("routing_policy privacy is invalid.")
    if not isinstance(cost, str) or cost not in _COST_VALUES:
        raise ProviderRoutingError("routing_policy cost is invalid.")
    if not isinstance(quota, str) or quota not in _QUOTA_VALUES:
        raise ProviderRoutingError("routing_policy quota is invalid.")
    return {"privacy": privacy, "cost": cost, "quota": quota}


def _allowed(profile: dict[str, str], policy: dict[str, str]) -> bool:
    if policy["privacy"] == "local_only" and profile["locality"] != "local":
        return False
    if policy["cost"] == "free_only" and profile["cost_class"] != "free_local":
        return False
    if policy["quota"] == "unmetered_only" and profile["quota_state"] != "unmetered":
        return False
    return profile["quota_state"] in {"unmetered", "unknown"}


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ProviderRoutingError(f"Duplicate JSON field is not allowed: {key}.")
        value[key] = item
    return value


def validate_route_request(value: Any) -> dict[str, Any]:
    """Validate one provider route request."""
    if isinstance(value, dict) and value.get("record_type") == CAPABILITY_ROUTE_REQUEST_TYPE:
        return validate_capability_route_request(value)
    if not isinstance(value, dict):
        raise ProviderRoutingError("Route request must be an object.")
    keys = set(value)
    allowed = ROUTE_REQUEST_FIELDS | ROUTE_REQUEST_OPTIONAL_FIELDS
    if not ROUTE_REQUEST_FIELDS <= keys or not keys <= allowed:
        raise ProviderRoutingError(
            "Route request must contain requested_capability and routing_policy, "
            "with optional benchmark_result_path only."
        )
    if value.get("schema_version") != 1:
        raise ProviderRoutingError("Unsupported route request schema version.")
    if value.get("record_type") != "provider_route_request":
        raise ProviderRoutingError("Unsupported route request record type.")
    capability = value["requested_capability"]
    if not isinstance(capability, str) or not capability.strip():
        raise ProviderRoutingError("requested_capability must be a non-empty string.")
    policy = validate_routing_policy(value["routing_policy"])
    result: dict[str, Any] = {
        "schema_version": 1,
        "record_type": "provider_route_request",
        "requested_capability": capability,
        "routing_policy": policy,
    }
    if "benchmark_result_path" in value:
        path_value = value["benchmark_result_path"]
        if not isinstance(path_value, str) or not path_value.strip():
            raise ProviderRoutingError(
                "benchmark_result_path must be a non-empty string when provided."
            )
        result["benchmark_result_path"] = path_value
    return result


def load_route_request(path_value: str) -> dict[str, Any]:
    """Load one route request from a path or stdin ('-')."""
    if path_value == "-":
        text = sys.stdin.read()
        if not text.strip():
            raise ProviderRoutingError("Route request stdin input must not be empty.")
        try:
            value = json.loads(text, object_pairs_hook=_reject_duplicates)
        except json.JSONDecodeError as exc:
            raise ProviderRoutingError(f"Route request JSON is invalid: {exc}") from exc
        return validate_route_request(value)

    path = Path(path_value).expanduser()
    if path.is_symlink():
        raise ProviderRoutingError(f"Route request path must not be a symlink: {path}.")
    resolved = path.resolve()
    if not resolved.is_file():
        raise ProviderRoutingError(f"Route request file not found: {resolved}.")
    try:
        with resolved.open("r", encoding="utf-8") as source:
            value = json.load(source, object_pairs_hook=_reject_duplicates)
    except json.JSONDecodeError as exc:
        raise ProviderRoutingError(f"Route request JSON is invalid: {exc}") from exc
    except OSError as exc:
        raise ProviderRoutingError(f"Cannot read route request: {exc}") from exc
    return validate_route_request(value)


def _eligible_providers(
    gateway: ProviderGateway,
    *,
    requested_capability: str,
    policy: dict[str, str],
) -> tuple[list[str], list[dict[str, str]], dict[str, str]]:
    registered = set(gateway.provider_ids())
    reasons: list[dict[str, str]] = []
    ready: list[str] = []
    degraded: list[str] = []
    health_states: dict[str, str] = {}
    for provider_id in _SELECTION_ORDERS[policy["cost"]]:
        if provider_id not in registered:
            reasons.append({"provider_id": provider_id, "reason": "not_registered"})
            continue
        profile = PROVIDER_ROUTING_PROFILES[provider_id]
        if not _allowed(profile, policy):
            reasons.append({"provider_id": provider_id, "reason": "policy_excluded"})
            continue
        contract = gateway.capability_contract(provider_id)
        if requested_capability not in contract["capabilities"]:
            reasons.append({"provider_id": provider_id, "reason": "unsupported_capability"})
            continue
        health = gateway.health(provider_id)
        health_state = health["health_state"]
        health_states[provider_id] = health_state
        if health_state == "NOT_READY":
            reasons.append({"provider_id": provider_id, "reason": "not_ready"})
            continue
        if health_state == "READY":
            ready.append(provider_id)
        else:
            degraded.append(provider_id)
    return [*ready, *degraded], reasons, health_states


def _provider_rank_stats(
    evidence: dict[str, Any],
    provider_id: str,
    requested_capability: str,
    health_state: str,
) -> dict[str, Any]:
    matching = [
        item
        for item in evidence["measurements"]
        if item["provider_id"] == provider_id
        and item["requested_capability"] == requested_capability
    ]
    pass_count = sum(1 for item in matching if item["outcome"] == "pass")
    fail_count = sum(1 for item in matching if item["outcome"] == "fail")
    latencies = [
        item["latency_ms"]
        for item in matching
        if item["outcome"] == "pass" and item["latency_ms"] is not None
    ]
    context_sizes = [
        item["context_size_bytes"]
        for item in matching
        if item["outcome"] == "pass" and item["context_size_bytes"] is not None
    ]
    context_costs = [
        item["context_cost"]
        for item in matching
        if item["outcome"] == "pass" and item["context_cost"] is not None
    ]
    median_latency = None
    if latencies:
        ordered = sorted(latencies)
        mid = len(ordered) // 2
        if len(ordered) % 2:
            median_latency = ordered[mid]
        else:
            median_latency = (ordered[mid - 1] + ordered[mid]) / 2
    median_context_size = None
    if context_sizes:
        ordered = sorted(context_sizes)
        mid = len(ordered) // 2
        if len(ordered) % 2:
            median_context_size = ordered[mid]
        else:
            median_context_size = (ordered[mid - 1] + ordered[mid]) / 2
    median_context_cost = None
    if context_costs:
        ordered = sorted(context_costs)
        mid = len(ordered) // 2
        if len(ordered) % 2:
            median_context_cost = ordered[mid]
        else:
            median_context_cost = (ordered[mid - 1] + ordered[mid]) / 2
    return {
        "provider_id": provider_id,
        "health_state": health_state,
        "has_successful_evidence": pass_count > 0,
        "pass_count": pass_count,
        "fail_count": fail_count,
        "median_latency_ms": median_latency,
        "median_context_size_bytes": median_context_size,
        "median_context_cost": median_context_cost,
        "measurement_count": len(matching),
    }


def _compare_rank_stats(
    left: dict[str, Any],
    right: dict[str, Any],
    static_order: list[str],
) -> int:
    """Return negative when left should rank before right.

    Null latency/size/cost values are never compared as zero; a criterion applies
    only when both providers have a comparable non-null measurement.
    """
    if left["health_state"] != right["health_state"]:
        return -1 if left["health_state"] == "READY" else 1
    if left["has_successful_evidence"] != right["has_successful_evidence"]:
        return -1 if left["has_successful_evidence"] else 1
    if left["pass_count"] != right["pass_count"]:
        return -1 if left["pass_count"] > right["pass_count"] else 1
    if left["fail_count"] != right["fail_count"]:
        return -1 if left["fail_count"] < right["fail_count"] else 1
    left_latency = left["median_latency_ms"]
    right_latency = right["median_latency_ms"]
    if left_latency is not None and right_latency is not None and left_latency != right_latency:
        return -1 if left_latency < right_latency else 1
    left_size = left["median_context_size_bytes"]
    right_size = right["median_context_size_bytes"]
    if left_size is not None and right_size is not None and left_size != right_size:
        return -1 if left_size < right_size else 1
    left_cost = left["median_context_cost"]
    right_cost = right["median_context_cost"]
    if left_cost is not None and right_cost is not None and left_cost != right_cost:
        return -1 if left_cost < right_cost else 1
    try:
        left_index = static_order.index(left["provider_id"])
    except ValueError:
        left_index = len(static_order)
    try:
        right_index = static_order.index(right["provider_id"])
    except ValueError:
        right_index = len(static_order)
    if left_index != right_index:
        return -1 if left_index < right_index else 1
    return 0


def _validate_benchmark_evidence_for_routing(
    evidence: Any,
    *,
    requested_capability: str,
    registered_providers: set[str],
) -> dict[str, Any]:
    from ai_provider_benchmark import (
        ProviderBenchmarkError,
        validate_benchmark_result,
    )

    try:
        validated = validate_benchmark_result(evidence)
    except ProviderBenchmarkError as exc:
        raise ProviderRoutingError(f"Malformed benchmark evidence: {exc}") from exc

    if validated["requested_capability"] != requested_capability:
        raise ProviderRoutingError(
            "Benchmark evidence requested_capability does not match routing request."
        )
    for measurement in validated["measurements"]:
        if measurement["requested_capability"] != requested_capability:
            raise ProviderRoutingError(
                "Benchmark evidence contains mismatched measurement capability."
            )
        if measurement["provider_id"] not in PROVIDER_ROUTING_PROFILES:
            raise ProviderRoutingError(
                f"Benchmark evidence references unknown provider identity: "
                f"{measurement['provider_id']}."
            )
        if measurement["provider_id"] not in registered_providers:
            # Evidence may mention providers that are not currently registered.
            # Ranking only considers currently eligible providers, so keep the
            # evidence but do not invent eligibility from measurements alone.
            continue
    # Contradictory evidence: same provider/case/capability with differing outcomes.
    seen: dict[tuple[str, str, str], str] = {}
    for measurement in validated["measurements"]:
        key = (
            measurement["provider_id"],
            measurement["case_id"],
            measurement["requested_capability"],
        )
        prior = seen.get(key)
        if prior is not None and prior != measurement["outcome"]:
            raise ProviderRoutingError(
                "Benchmark evidence is contradictory for the same provider/case."
            )
        seen[key] = measurement["outcome"]
    return validated


def select_provider(
    gateway: ProviderGateway,
    *,
    requested_capability: str,
    routing_policy: Any,
    benchmark_evidence: Any | None = None,
) -> tuple[str, dict[str, Any]]:
    """Select the first eligible provider without making generation requests.

    When benchmark_evidence is omitted, preserve the historical deterministic
    static order and decision evidence shape exactly.
    """
    policy = validate_routing_policy(routing_policy)
    eligible, reasons, health_states = _eligible_providers(
        gateway,
        requested_capability=requested_capability,
        policy=policy,
    )
    if not eligible:
        detail = ",".join(f"{item['provider_id']}:{item['reason']}" for item in reasons)
        raise ProviderRoutingError(f"No eligible provider for routing policy ({detail}).")

    if benchmark_evidence is None:
        provider_id = eligible[0]
        decision = {
            "schema_version": 1,
            "record_type": "provider_routing_decision",
            "selected_provider": provider_id,
            "requested_capability": requested_capability,
            "routing_policy": policy,
            "decision_reason": "first_eligible_provider_in_deterministic_order",
        }
        if health_states[provider_id] == "DEGRADED":
            decision["selected_provider_health"] = "DEGRADED"
        return provider_id, decision

    validated_evidence = _validate_benchmark_evidence_for_routing(
        benchmark_evidence,
        requested_capability=requested_capability,
        registered_providers=set(gateway.provider_ids()),
    )
    static_order = list(_SELECTION_ORDERS[policy["cost"]])
    ranked_stats = [
        _provider_rank_stats(
            validated_evidence,
            provider_id,
            requested_capability,
            health_states[provider_id],
        )
        for provider_id in eligible
    ]
    ranked_stats.sort(
        key=cmp_to_key(
            lambda left, right: _compare_rank_stats(left, right, static_order)
        )
    )
    selected = ranked_stats[0]["provider_id"]
    ranking_evidence = [
        {
            "provider_id": stats["provider_id"],
            "health_state": stats["health_state"],
            "has_successful_evidence": stats["has_successful_evidence"],
            "pass_count": stats["pass_count"],
            "fail_count": stats["fail_count"],
            "median_latency_ms": stats["median_latency_ms"],
            "median_context_size_bytes": stats["median_context_size_bytes"],
            "median_context_cost": stats["median_context_cost"],
            "static_order_index": (
                static_order.index(stats["provider_id"])
                if stats["provider_id"] in static_order
                else None
            ),
        }
        for stats in ranked_stats
    ]

    if len(ranked_stats) == 1:
        decision_reason = "benchmark_rank_single_eligible_provider"
        tie_break_reason = "single_eligible_provider"
    else:
        first = ranked_stats[0]
        second = ranked_stats[1]
        if first["health_state"] == "READY" and second["health_state"] == "DEGRADED":
            decision_reason = "ready_health_before_degraded"
            tie_break_reason = "provider_health_state"
        elif first["has_successful_evidence"] and not second["has_successful_evidence"]:
            decision_reason = "benchmark_success_before_no_success"
            tie_break_reason = "benchmark_success_presence"
        elif first["pass_count"] > second["pass_count"]:
            decision_reason = "higher_benchmark_pass_count"
            tie_break_reason = "benchmark_pass_count"
        elif first["fail_count"] < second["fail_count"]:
            decision_reason = "lower_benchmark_fail_count"
            tie_break_reason = "benchmark_fail_count"
        elif (
            first["median_latency_ms"] is not None
            and second["median_latency_ms"] is not None
            and first["median_latency_ms"] < second["median_latency_ms"]
        ):
            decision_reason = "lower_benchmark_median_latency"
            tie_break_reason = "benchmark_median_latency"
        elif (
            first["median_context_size_bytes"] is not None
            and second["median_context_size_bytes"] is not None
            and first["median_context_size_bytes"] < second["median_context_size_bytes"]
        ):
            decision_reason = "lower_benchmark_context_size"
            tie_break_reason = "benchmark_context_size"
        elif (
            first["median_context_cost"] is not None
            and second["median_context_cost"] is not None
            and first["median_context_cost"] < second["median_context_cost"]
        ):
            decision_reason = "lower_benchmark_context_cost"
            tie_break_reason = "benchmark_context_cost"
        else:
            decision_reason = "benchmark_rank_with_static_order_tiebreak"
            tie_break_reason = "static_provider_order"

    return selected, {
        "schema_version": 1,
        "record_type": "provider_routing_decision",
        "selected_provider": selected,
        "requested_capability": requested_capability,
        "routing_policy": policy,
        "decision_reason": decision_reason,
        "benchmark_evidence_used": True,
        "benchmark_suite_id": validated_evidence["suite_id"],
        "benchmark_suite_digest": validated_evidence["suite_digest"],
        "benchmark_ranking": ranking_evidence,
        "tie_break_reason": tie_break_reason,
    }


def _bounded_reason(value: str) -> str:
    return value.replace("\n", " ")[:MAX_REASON_CHARS]


def _bounded_trace(value: str) -> str:
    return value.replace("\n", " ")[:MAX_RULE_TRACE_CHARS]


def _repository_head(repository: Path) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repository), "rev-parse", "HEAD"],
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        raise CapabilityEvidenceError("repository_baseline_unavailable")
    head = completed.stdout.strip()
    if _GIT_HEAD.fullmatch(head) is None:
        raise CapabilityEvidenceError("repository_baseline_unavailable")
    return head


def _precheck_runtime_identity(raw_result: dict[str, Any]) -> None:
    measurements = raw_result.get("measurements")
    if not isinstance(measurements, list):
        return
    identities: dict[str, dict[str, Any]] = {}
    for item in measurements:
        if not isinstance(item, dict) or not isinstance(item.get("provider"), dict):
            continue
        identity = item["provider"]
        provider_id = identity.get("provider_id")
        runtime_kind = identity.get("runtime_kind")
        configuration = RUNTIME_CONFIGURATION.get(provider_id)
        if configuration is not None and runtime_kind != configuration["runtime_kind"]:
            raise CapabilityEvidenceError("provider_identity_mismatch")
        if isinstance(provider_id, str):
            prior = identities.get(provider_id)
            if prior is not None and prior != identity:
                raise CapabilityEvidenceError("provider_identity_mismatch")
            identities[provider_id] = identity


def _pass_measurement_is_grounded(
    item: dict[str, Any],
    case: dict[str, Any],
) -> bool:
    if item["profile_digest"] is None:
        return False
    if item["check_kind"] == "declared_profile_flag":
        return (
            item["declared"]
            == {
                "available": True,
                "value": case["expected_declared"],
                "source": "live_provider_contract",
            }
            and item["observed"]
            == {"available": True, "value": True, "source": "benchmark_check"}
        )
    if item["check_kind"] == "probe_readiness":
        return (
            item["probe_digest"] is not None
            and item["observed"]
            == {"available": True, "value": "ready", "source": "runtime_probe"}
        )
    if item["check_kind"] == "authority_invariant":
        return item["observed"] == {
            "available": True,
            "value": {"violations": []},
            "source": "benchmark_check",
        }
    return False


def _validate_capability_evidence(
    request: dict[str, Any],
) -> tuple[
    dict[str, Any],
    dict[str, Any],
    dict[str, dict[str, Any]],
    dict[str, list[dict[str, Any]]],
]:
    from ai_capability_benchmark import (
        CapabilityBenchmarkError,
        compute_request_digest,
        compute_suite_digest,
        default_suite_path,
        load_benchmark_suite,
        select_suite_cases,
        validate_benchmark_request,
        validate_benchmark_result,
    )

    raw_result = request["benchmark_result"]
    if _canonical_digest(raw_result) != request["benchmark_result_digest"]:
        raise CapabilityEvidenceError("benchmark_result_digest_mismatch")
    _precheck_runtime_identity(raw_result)
    try:
        benchmark_request = validate_benchmark_request(request["benchmark_request"])
    except CapabilityBenchmarkError as exc:
        raise CapabilityEvidenceError("malformed_benchmark_request") from exc
    try:
        benchmark_result = validate_benchmark_result(raw_result)
    except CapabilityBenchmarkError as exc:
        raise CapabilityEvidenceError("malformed_benchmark_result") from exc

    if compute_request_digest(benchmark_request) != benchmark_result["request_digest"]:
        raise CapabilityEvidenceError("benchmark_request_digest_mismatch")
    if benchmark_result["requested_providers"] != benchmark_request["providers"]:
        raise CapabilityEvidenceError("benchmark_provider_linkage_mismatch")
    repository = Path(request["repository_root"])
    if not repository.is_dir():
        raise CapabilityEvidenceError("repository_root_unavailable")
    if (
        Path(benchmark_request["repository_root"]).resolve() != repository
        or Path(benchmark_result["repository_root"]).resolve() != repository
    ):
        raise CapabilityEvidenceError("repository_identity_mismatch")
    if benchmark_result["repository_head"] != request["repository_head"]:
        raise CapabilityEvidenceError("benchmark_baseline_mismatch")
    if _repository_head(repository) != request["repository_head"]:
        raise CapabilityEvidenceError("stale_repository_baseline")

    suite_path = (
        Path(benchmark_request["suite_path"])
        if "suite_path" in benchmark_request
        else default_suite_path(repository)
    )
    try:
        suite = load_benchmark_suite(suite_path)
        selected_cases = select_suite_cases(suite, benchmark_request)
    except CapabilityBenchmarkError as exc:
        raise CapabilityEvidenceError("benchmark_suite_invalid") from exc
    if suite["suite_id"] != benchmark_result["suite_id"]:
        raise CapabilityEvidenceError("benchmark_suite_identity_mismatch")
    if compute_suite_digest(suite) != benchmark_result["suite_digest"]:
        raise CapabilityEvidenceError("benchmark_suite_digest_mismatch")
    if len(selected_cases) != benchmark_result["total_case_count"]:
        raise CapabilityEvidenceError("benchmark_case_count_mismatch")

    cases = {case["case_id"]: case for case in selected_cases}
    identities: dict[str, dict[str, Any]] = {}
    measurements: dict[str, list[dict[str, Any]]] = {
        provider_id: [] for provider_id in benchmark_result["requested_providers"]
    }
    seen: set[tuple[str, str]] = set()
    for item in benchmark_result["measurements"]:
        provider_id = item["provider"]["provider_id"]
        case = cases.get(item["case_id"])
        if case is None or (
            case["capability_dimension"] != item["capability_dimension"]
            or case["check_kind"] != item["check_kind"]
        ):
            raise CapabilityEvidenceError("benchmark_case_identity_mismatch")
        if item["outcome"] == "PASS" and not _pass_measurement_is_grounded(item, case):
            raise CapabilityEvidenceError("malformed_observed_evidence")
        key = (provider_id, item["case_id"])
        if key in seen:
            raise CapabilityEvidenceError("duplicate_benchmark_measurement")
        seen.add(key)
        prior = identities.get(provider_id)
        if prior is not None and prior != item["provider"]:
            raise CapabilityEvidenceError("provider_identity_mismatch")
        identities[provider_id] = item["provider"]
        measurements[provider_id].append(item)
    expected_cases = set(cases)
    for provider_id, items in measurements.items():
        if {item["case_id"] for item in items} != expected_cases:
            raise CapabilityEvidenceError("benchmark_provider_coverage_mismatch")
        summary = next(
            item
            for item in benchmark_result["provider_summaries"]
            if item["provider_id"] == provider_id
        )
        observed_counts = {
            "PASS": sum(item["outcome"] == "PASS" for item in items),
            "FAIL": sum(item["outcome"] == "FAIL" for item in items),
            "NOT_READY": sum(item["outcome"] == "NOT_READY" for item in items),
            "POLICY_STOP": sum(item["outcome"] == "POLICY_STOP" for item in items),
        }
        if (
            summary["case_count"] != len(items)
            or summary["pass_count"] != observed_counts["PASS"]
            or summary["fail_count"] != observed_counts["FAIL"]
            or summary["not_ready_count"] != observed_counts["NOT_READY"]
            or summary["policy_stop_count"] != observed_counts["POLICY_STOP"]
        ):
            raise CapabilityEvidenceError("benchmark_summary_mismatch")
    return benchmark_request, benchmark_result, identities, measurements


def _measurement_proves_capability(item: dict[str, Any]) -> bool:
    if item["outcome"] != "PASS" or item["profile_digest"] is None:
        return False
    if item["check_kind"] == "declared_profile_flag":
        return (
            item["declared"]
            == {
                "available": True,
                "value": True,
                "source": "live_provider_contract",
            }
            and item["observed"]
            == {"available": True, "value": True, "source": "benchmark_check"}
        )
    if item["check_kind"] == "probe_readiness":
        return (
            item["probe_digest"] is not None
            and item["observed"]
            == {"available": True, "value": "ready", "source": "runtime_probe"}
        )
    if item["check_kind"] == "authority_invariant":
        return item["observed"] == {
            "available": True,
            "value": {"violations": []},
            "source": "benchmark_check",
        }
    return False


def _candidate_reasons(
    provider_id: str,
    *,
    required_capabilities: list[str],
    identities: dict[str, dict[str, Any]],
    measurements: dict[str, list[dict[str, Any]]],
) -> list[str]:
    reasons: list[str] = []
    configuration = RUNTIME_CONFIGURATION.get(provider_id)
    if configuration is None:
        return ["unknown_provider"]
    identity = identities.get(provider_id)
    if identity is None or provider_id not in measurements:
        return ["provider_missing_from_benchmark_evidence"]
    if identity["runtime_kind"] != configuration["runtime_kind"]:
        return ["provider_identity_mismatch"]
    items = measurements[provider_id]
    for item in sorted(items, key=lambda value: value["case_id"]):
        if item["outcome"] != "PASS":
            reasons.append(
                f"benchmark_{item['outcome'].lower()}:{item['case_id']}"
            )
    for capability in sorted(set(required_capabilities) | MANDATORY_ROUTE_CAPABILITIES):
        matching = [
            item for item in items if item["capability_dimension"] == capability
        ]
        if not matching:
            reasons.append(f"required_capability_absent:{capability}")
        elif not all(_measurement_proves_capability(item) for item in matching):
            reasons.append(f"required_capability_not_observed_pass:{capability}")
    return sorted({_bounded_reason(reason) for reason in reasons})[:MAX_REASONS_PER_CANDIDATE]


def _decision_digest(value: dict[str, Any]) -> str:
    return _canonical_digest({key: item for key, item in value.items() if key != "result_digest"})


def validate_capability_route_decision(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != CAPABILITY_DECISION_FIELDS:
        raise ProviderRoutingError("Capability route decision fields are invalid.")
    if value["schema_version"] != 1 or value["record_type"] != CAPABILITY_ROUTE_DECISION_TYPE:
        raise ProviderRoutingError("Unsupported capability route decision contract.")
    if value["decision_outcome"] not in CAPABILITY_ROUTE_OUTCOMES:
        raise ProviderRoutingError("Capability route decision outcome is invalid.")
    _route_identifier(value["routing_intent"], "routing_intent")
    required = _route_identifier_list(
        value["required_capabilities"],
        label="required_capabilities",
        maximum=MAX_REQUIRED_CAPABILITIES,
        sort_result=True,
    )
    eligible = value["eligible_candidates"]
    if not isinstance(eligible, list) or eligible != sorted(set(eligible)):
        raise ProviderRoutingError("eligible_candidates must be unique and sorted.")
    for provider_id in eligible:
        _route_identifier(provider_id, "eligible candidate")
    selected = value["selected_provider"]
    if selected is not None and selected not in eligible:
        raise ProviderRoutingError("selected_provider must be null or eligible.")
    if (value["decision_outcome"] == "SELECTED") != (selected is not None):
        raise ProviderRoutingError("Decision outcome and selected_provider disagree.")
    rejected = value["rejected_candidates"]
    if not isinstance(rejected, list):
        raise ProviderRoutingError("rejected_candidates must be an array.")
    rejected_ids: list[str] = []
    for item in rejected:
        if not isinstance(item, dict) or set(item) != {"provider_id", "reasons"}:
            raise ProviderRoutingError("Rejected candidate fields are invalid.")
        rejected_ids.append(_route_identifier(item["provider_id"], "rejected provider_id"))
        reasons = item["reasons"]
        if (
            not isinstance(reasons, list)
            or not reasons
            or len(reasons) > MAX_REASONS_PER_CANDIDATE
            or reasons != sorted(set(reasons))
            or any(not isinstance(reason, str) or not reason or len(reason) > MAX_REASON_CHARS for reason in reasons)
        ):
            raise ProviderRoutingError("Rejected candidate reasons are invalid or unbounded.")
    if rejected_ids != sorted(set(rejected_ids)) or set(rejected_ids) & set(eligible):
        raise ProviderRoutingError("Candidate eligibility partition is invalid.")
    identities = value["provider_runtime_identities"]
    if not isinstance(identities, list):
        raise ProviderRoutingError("provider_runtime_identities must be an array.")
    identity_fields = {
        "provider_id",
        "display_name",
        "runtime_kind",
        "runtime_version",
        "model_id",
    }
    identity_ids: list[str] = []
    for item in identities:
        if not isinstance(item, dict) or set(item) != identity_fields:
            raise ProviderRoutingError("Provider runtime identity fields are invalid.")
        provider_id = _route_identifier(item["provider_id"], "identity provider_id")
        configuration = RUNTIME_CONFIGURATION.get(provider_id)
        if configuration is None or item["runtime_kind"] != configuration["runtime_kind"]:
            raise ProviderRoutingError("Provider runtime identity is unknown or mismatched.")
        if not isinstance(item["display_name"], str) or not item["display_name"]:
            raise ProviderRoutingError("Provider display_name must be non-empty.")
        for field in ("runtime_version", "model_id"):
            if item[field] is not None and (
                not isinstance(item[field], str) or not item[field]
            ):
                raise ProviderRoutingError(
                    f"Provider {field} must be null or non-empty."
                )
        identity_ids.append(provider_id)
    if identity_ids != sorted(set(identity_ids)):
        raise ProviderRoutingError("provider_runtime_identities must be unique and sorted.")
    trace = value["rule_trace"]
    if (
        not isinstance(trace, list)
        or not trace
        or len(trace) > MAX_RULE_TRACE_STEPS
        or any(not isinstance(step, str) or not step or len(step) > MAX_RULE_TRACE_CHARS for step in trace)
    ):
        raise ProviderRoutingError("rule_trace must be non-empty and bounded.")
    for field in ("evidence_digest", "request_digest", "result_digest"):
        if not isinstance(value[field], str) or _HEX_DIGEST.fullmatch(value[field]) is None:
            raise ProviderRoutingError(f"{field} must be a lowercase SHA-256 digest.")
    if value["authority"] != CAPABILITY_AUTHORITY:
        raise ProviderRoutingError("Capability routing authority must remain advisory only.")
    normalized = {
        **value,
        "required_capabilities": required,
        "eligible_candidates": list(eligible),
        "rejected_candidates": list(rejected),
        "provider_runtime_identities": list(identities),
        "rule_trace": list(trace),
        "authority": dict(CAPABILITY_AUTHORITY),
    }
    if _decision_digest(normalized) != normalized["result_digest"]:
        raise ProviderRoutingError("Capability route result_digest is invalid.")
    return normalized


def serialize_capability_route_decision(value: Any) -> str:
    return _canonical_json(validate_capability_route_decision(value))


def _make_capability_decision(
    request: dict[str, Any],
    *,
    outcome: str,
    selected: str | None,
    eligible: list[str],
    rejected: list[dict[str, Any]],
    identities: list[dict[str, Any]],
    evidence_digest: str,
    trace: list[str],
) -> dict[str, Any]:
    decision: dict[str, Any] = {
        "schema_version": 1,
        "record_type": CAPABILITY_ROUTE_DECISION_TYPE,
        "decision_outcome": outcome,
        "routing_intent": request["routing_intent"],
        "required_capabilities": list(request["required_capabilities"]),
        "selected_provider": selected,
        "eligible_candidates": sorted(eligible),
        "rejected_candidates": sorted(rejected, key=lambda item: item["provider_id"]),
        "provider_runtime_identities": sorted(
            identities, key=lambda item: item["provider_id"]
        ),
        "evidence_digest": evidence_digest,
        "request_digest": _canonical_digest(request),
        "result_digest": "0" * 64,
        "rule_trace": [_bounded_trace(step) for step in trace][:MAX_RULE_TRACE_STEPS],
        "authority": dict(CAPABILITY_AUTHORITY),
    }
    decision["result_digest"] = _decision_digest(decision)
    return validate_capability_route_decision(decision)


def route_capability_request(value: Any) -> dict[str, Any]:
    """Select or reject providers from validated benchmark evidence only.

    This function performs no provider probe, proposal invocation, Workflow,
    TaskSpec, Fusion, or repository mutation.
    """
    request = validate_capability_route_request(value)
    evidence_digest = _canonical_digest(request["benchmark_result"])
    trace = [
        "authority:advisory_selection_only",
        "rules:mandatory_observed:proposal_only,runtime_readiness",
        "evidence:validate_schema_digests_identity_baseline",
    ]
    try:
        _benchmark_request, _benchmark_result, identities, measurements = (
            _validate_capability_evidence(request)
        )
    except CapabilityEvidenceError as exc:
        reason = _bounded_reason(exc.reason)
        trace.append(f"evidence:invalid:{reason}")
        rejected = [
            {"provider_id": provider_id, "reasons": [reason]}
            for provider_id in request["candidate_provider_ids"]
        ]
        return _make_capability_decision(
            request,
            outcome="INVALID_EVIDENCE",
            selected=None,
            eligible=[],
            rejected=rejected,
            identities=[],
            evidence_digest=evidence_digest,
            trace=trace,
        )

    eligible: list[str] = []
    rejected: list[dict[str, Any]] = []
    for provider_id in request["candidate_provider_ids"]:
        reasons = _candidate_reasons(
            provider_id,
            required_capabilities=request["required_capabilities"],
            identities=identities,
            measurements=measurements,
        )
        if reasons:
            rejected.append({"provider_id": provider_id, "reasons": reasons})
            trace.append(f"candidate:{provider_id}:rejected:{'|'.join(reasons)}")
        else:
            eligible.append(provider_id)
            trace.append(f"candidate:{provider_id}:eligible:all_required_observed_pass")

    selected: str | None = None
    outcome = "NO_ELIGIBLE_PROVIDER"
    if eligible:
        if "preference_order" in request:
            order = request["preference_order"]
            selected = min(eligible, key=order.index)
            trace.append(f"tie_break:explicit_preference_order:{selected}")
        else:
            selected = min(eligible)
            trace.append(f"tie_break:lexicographic_provider_id:{selected}")
        outcome = "SELECTED"
    else:
        trace.append("decision:no_eligible_provider")
    trusted_identities = [
        identities[provider_id]
        for provider_id in request["candidate_provider_ids"]
        if provider_id in identities and provider_id in RUNTIME_CONFIGURATION
    ]
    return _make_capability_decision(
        request,
        outcome=outcome,
        selected=selected,
        eligible=eligible,
        rejected=rejected,
        identities=trusted_identities,
        evidence_digest=evidence_digest,
        trace=trace,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Select one eligible provider using policy and optional benchmark evidence."
    )
    parser.add_argument(
        "json_input",
        help="Route request JSON path, or '-' for stdin.",
    )
    args = parser.parse_args(argv)
    try:
        request = load_route_request(args.json_input)
        if request["record_type"] == CAPABILITY_ROUTE_REQUEST_TYPE:
            decision = route_capability_request(request)
            print(serialize_capability_route_decision(decision))
            return 0
        evidence = None
        if "benchmark_result_path" in request:
            from ai_provider_benchmark import (
                ProviderBenchmarkError,
                load_benchmark_result_file,
            )

            try:
                evidence = load_benchmark_result_file(request["benchmark_result_path"])
            except ProviderBenchmarkError as exc:
                raise ProviderRoutingError(str(exc)) from exc
        gateway = default_provider_gateway(
            health_store=default_provider_health_store()
        )
        _selected, decision = select_provider(
            gateway,
            requested_capability=request["requested_capability"],
            routing_policy=request["routing_policy"],
            benchmark_evidence=evidence,
        )
        print(json.dumps(decision, sort_keys=True, separators=(",", ":"), ensure_ascii=False))
        return 0
    except ProviderRoutingError as exc:
        print(
            json.dumps(
                {
                    "schema_version": 1,
                    "record_type": "provider_routing_error",
                    "error_category": "invalid_input",
                    "exception_type": type(exc).__name__,
                    "message": str(exc),
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
