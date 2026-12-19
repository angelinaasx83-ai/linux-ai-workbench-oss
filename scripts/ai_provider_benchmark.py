#!/usr/bin/env python3
"""Checked-in provider task benchmarks for evidence-driven routing."""

from __future__ import annotations

import argparse
import hashlib
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Callable

from ai_agent_runner import plan_agent_request
from ai_provider_gateway import (
    CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
    ProviderContractError,
    ProviderGateway,
    ProviderGatewayError,
    ProviderInvocationError,
    ProviderNotReadyError,
    ProviderUnavailableError,
    UnknownProviderError,
    UnsupportedCapabilityError,
    default_provider_gateway,
    validate_provider_invocation,
)
from ai_task_runner import RepositoryBaselineError, TaskSpecContractError
from ai_workflow_runner import (
    EXIT_INVALID_INPUT,
    EXIT_POLICY_STOP,
    EXIT_EXECUTION_ERROR,
    WorkflowContractError,
)


SCHEMA_VERSION = 1
DEFAULT_SUITE_RELATIVE = Path("benchmarks/provider-routing-v1.json")
SUPPORTED_CAPABILITIES = frozenset({CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL})

SUITE_FIELDS = {
    "schema_version",
    "record_type",
    "suite_id",
    "requested_capability",
    "description",
    "cases",
}
CASE_FIELDS = {"case_id", "objective", "constraints"}
REQUEST_FIELDS = {
    "schema_version",
    "record_type",
    "suite_id",
    "providers",
    "repository",
    "requested_capability",
}
REQUEST_OPTIONAL_FIELDS = {"case_ids"}
RESULT_FIELDS = {
    "schema_version",
    "record_type",
    "suite_id",
    "suite_digest",
    "repository_root",
    "repository_head",
    "requested_providers",
    "requested_capability",
    "total_case_count",
    "measurements",
    "provider_summaries",
}
MEASUREMENT_FIELDS = {
    "case_id",
    "provider_id",
    "requested_capability",
    "outcome",
    "failure_class",
    "latency_ms",
    "context_size_bytes",
    "context_cost",
    "context_cost_unit",
    "context_cost_reason",
}
OUTCOMES = frozenset({"pass", "fail", "skipped"})
FAILURE_CLASSES = frozenset(
    {
        "unknown_provider",
        "unsupported_capability",
        "unavailable",
        "not_ready",
        "provider_invocation_error",
        "malformed_provider_output",
        "preflight_failed",
        "repository_baseline_error",
        "invalid_request",
        "skipped",
    }
)
CONTEXT_COST_UNAVAILABLE_REASON = "provider_did_not_report_token_or_monetary_cost"


class ProviderBenchmarkError(ProviderContractError):
    """Raised when benchmark suite, request, or result contracts fail."""


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ProviderBenchmarkError(f"Duplicate JSON field is not allowed: {key}.")
        value[key] = item
    return value


def _require_exact_fields(value: dict[str, Any], expected: set[str], context: str) -> None:
    if set(value) != expected:
        raise ProviderBenchmarkError(
            f"{context} must contain exactly: {', '.join(sorted(expected))}."
        )


def _require_keys(
    value: dict[str, Any],
    *,
    required: set[str],
    allowed: set[str],
    context: str,
) -> None:
    keys = set(value)
    if not required <= keys or not keys <= allowed:
        raise ProviderBenchmarkError(
            f"{context} must contain required fields {', '.join(sorted(required))} "
            f"and only optional fields {', '.join(sorted(allowed - required)) or 'none'}."
        )


def _non_empty_string(value: Any, context: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProviderBenchmarkError(f"{context} must be a non-empty string.")
    return value


def canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def compute_suite_digest(suite: dict[str, Any]) -> str:
    """Return the stable SHA-256 digest of one validated suite document."""
    return hashlib.sha256(canonical_json_bytes(suite)).hexdigest()


def validate_benchmark_suite(value: Any) -> dict[str, Any]:
    """Validate one checked-in provider benchmark suite."""
    if not isinstance(value, dict):
        raise ProviderBenchmarkError("Benchmark suite must be an object.")
    _require_exact_fields(value, SUITE_FIELDS, "Benchmark suite")
    if value["schema_version"] != SCHEMA_VERSION:
        raise ProviderBenchmarkError("Unsupported benchmark suite schema version.")
    if value["record_type"] != "provider_benchmark_suite":
        raise ProviderBenchmarkError("Unsupported benchmark suite record type.")
    suite_id = _non_empty_string(value["suite_id"], "suite_id")
    capability = _non_empty_string(value["requested_capability"], "requested_capability")
    if capability not in SUPPORTED_CAPABILITIES:
        raise ProviderBenchmarkError(
            f"Benchmark suite requested_capability is unsupported: {capability}."
        )
    _non_empty_string(value["description"], "description")
    cases = value["cases"]
    if not isinstance(cases, list) or not cases:
        raise ProviderBenchmarkError("Benchmark suite cases must be a non-empty array.")
    seen: set[str] = set()
    normalized_cases: list[dict[str, Any]] = []
    for index, case in enumerate(cases, 1):
        if not isinstance(case, dict):
            raise ProviderBenchmarkError(f"Benchmark case {index} must be an object.")
        _require_exact_fields(case, CASE_FIELDS, f"Benchmark case {index}")
        case_id = _non_empty_string(case["case_id"], f"case {index} case_id")
        if case_id in seen:
            raise ProviderBenchmarkError(f"Duplicate benchmark case_id: {case_id}.")
        seen.add(case_id)
        objective = _non_empty_string(case["objective"], f"case {case_id} objective")
        constraints = case["constraints"]
        if (
            not isinstance(constraints, list)
            or not constraints
            or any(not isinstance(item, str) or not item.strip() for item in constraints)
        ):
            raise ProviderBenchmarkError(
                f"case {case_id} constraints must be a non-empty array of non-empty strings."
            )
        normalized_cases.append(
            {
                "case_id": case_id,
                "objective": objective,
                "constraints": list(constraints),
            }
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": "provider_benchmark_suite",
        "suite_id": suite_id,
        "requested_capability": capability,
        "description": value["description"],
        "cases": normalized_cases,
    }


def load_benchmark_suite(path: Path) -> dict[str, Any]:
    """Load and validate one suite file (regular file, not a symlink)."""
    if path.is_symlink():
        raise ProviderBenchmarkError(f"Benchmark suite path must not be a symlink: {path}.")
    if not path.is_file():
        raise ProviderBenchmarkError(f"Benchmark suite file not found: {path}.")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ProviderBenchmarkError(f"Cannot read benchmark suite: {exc}") from exc
    try:
        value = json.loads(text, object_pairs_hook=_reject_duplicates)
    except json.JSONDecodeError as exc:
        raise ProviderBenchmarkError(f"Benchmark suite JSON is invalid: {exc}") from exc
    return validate_benchmark_suite(value)


def default_suite_path(repository_root: Path) -> Path:
    return (repository_root / DEFAULT_SUITE_RELATIVE).resolve()


def validate_benchmark_request(value: Any) -> dict[str, Any]:
    """Validate one already-decoded benchmark request."""
    if not isinstance(value, dict):
        raise ProviderBenchmarkError("Benchmark request must be an object.")
    _require_keys(
        value,
        required=REQUEST_FIELDS,
        allowed=REQUEST_FIELDS | REQUEST_OPTIONAL_FIELDS,
        context="Benchmark request",
    )
    if value["schema_version"] != SCHEMA_VERSION:
        raise ProviderBenchmarkError("Unsupported benchmark request schema version.")
    if value["record_type"] != "provider_benchmark_request":
        raise ProviderBenchmarkError("Unsupported benchmark request record type.")
    suite_id = _non_empty_string(value["suite_id"], "suite_id")
    repository = _non_empty_string(value["repository"], "repository")
    capability = _non_empty_string(value["requested_capability"], "requested_capability")
    if capability not in SUPPORTED_CAPABILITIES:
        raise ProviderBenchmarkError(
            f"requested_capability is unsupported for benchmarks: {capability}."
        )
    providers = value["providers"]
    if (
        not isinstance(providers, list)
        or not providers
        or any(not isinstance(item, str) or not item.strip() for item in providers)
    ):
        raise ProviderBenchmarkError(
            "providers must be a non-empty array of non-empty provider identifiers."
        )
    if len(providers) != len(set(providers)):
        raise ProviderBenchmarkError("providers must not contain duplicates.")
    case_ids = value.get("case_ids")
    if case_ids is not None:
        if (
            not isinstance(case_ids, list)
            or not case_ids
            or any(not isinstance(item, str) or not item.strip() for item in case_ids)
        ):
            raise ProviderBenchmarkError(
                "case_ids must be null/absent or a non-empty array of non-empty strings."
            )
        if len(case_ids) != len(set(case_ids)):
            raise ProviderBenchmarkError("case_ids must not contain duplicates.")
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": "provider_benchmark_request",
        "suite_id": suite_id,
        "providers": list(providers),
        "repository": repository,
        "requested_capability": capability,
        **({"case_ids": list(case_ids)} if case_ids is not None else {}),
    }


def load_benchmark_request(path_value: str) -> dict[str, Any]:
    """Load one benchmark request from a path or stdin ('-')."""
    if path_value == "-":
        text = sys.stdin.read()
        if not text.strip():
            raise ProviderBenchmarkError("Benchmark request stdin input must not be empty.")
        try:
            value = json.loads(text, object_pairs_hook=_reject_duplicates)
        except json.JSONDecodeError as exc:
            raise ProviderBenchmarkError(f"Benchmark request JSON is invalid: {exc}") from exc
        return validate_benchmark_request(value)

    path = Path(path_value).expanduser()
    if path.is_symlink():
        raise ProviderBenchmarkError(f"Benchmark request path must not be a symlink: {path}.")
    resolved = path.resolve()
    if not resolved.is_file():
        raise ProviderBenchmarkError(f"Benchmark request file not found: {resolved}.")
    try:
        with resolved.open("r", encoding="utf-8") as source:
            value = json.load(source, object_pairs_hook=_reject_duplicates)
    except json.JSONDecodeError as exc:
        raise ProviderBenchmarkError(f"Benchmark request JSON is invalid: {exc}") from exc
    except OSError as exc:
        raise ProviderBenchmarkError(f"Cannot read benchmark request: {exc}") from exc
    return validate_benchmark_request(value)


def validate_benchmark_measurement(value: Any) -> dict[str, Any]:
    """Validate one per-provider/per-case benchmark measurement."""
    if not isinstance(value, dict):
        raise ProviderBenchmarkError("Benchmark measurement must be an object.")
    _require_exact_fields(value, MEASUREMENT_FIELDS, "Benchmark measurement")
    case_id = _non_empty_string(value["case_id"], "case_id")
    provider_id = _non_empty_string(value["provider_id"], "provider_id")
    capability = _non_empty_string(value["requested_capability"], "requested_capability")
    outcome = value["outcome"]
    if outcome not in OUTCOMES:
        raise ProviderBenchmarkError("Benchmark measurement outcome is invalid.")
    failure_class = value["failure_class"]
    if failure_class is not None and (
        not isinstance(failure_class, str) or failure_class not in FAILURE_CLASSES
    ):
        raise ProviderBenchmarkError("Benchmark measurement failure_class is invalid.")
    if outcome == "pass" and failure_class is not None:
        raise ProviderBenchmarkError("pass measurements must use failure_class null.")
    if outcome in {"fail", "skipped"} and failure_class is None:
        raise ProviderBenchmarkError(
            f"{outcome} measurements require a stable failure_class."
        )
    latency_ms = value["latency_ms"]
    if latency_ms is not None and (
        not isinstance(latency_ms, int) or isinstance(latency_ms, bool) or latency_ms < 0
    ):
        raise ProviderBenchmarkError("latency_ms must be null or a non-negative integer.")
    context_size_bytes = value["context_size_bytes"]
    if context_size_bytes is not None and (
        not isinstance(context_size_bytes, int)
        or isinstance(context_size_bytes, bool)
        or context_size_bytes < 0
    ):
        raise ProviderBenchmarkError(
            "context_size_bytes must be null or a non-negative integer."
        )
    context_cost = value["context_cost"]
    context_cost_unit = value["context_cost_unit"]
    context_cost_reason = value["context_cost_reason"]
    if context_cost is None:
        if context_cost_unit is not None:
            raise ProviderBenchmarkError(
                "context_cost_unit must be null when context_cost is null."
            )
        if not isinstance(context_cost_reason, str) or not context_cost_reason.strip():
            raise ProviderBenchmarkError(
                "context_cost_reason must explain why context_cost is unavailable."
            )
    else:
        if isinstance(context_cost, bool) or not isinstance(context_cost, (int, float)):
            raise ProviderBenchmarkError(
                "context_cost must be null or a finite number actually reported by the provider."
            )
        if not isinstance(context_cost_unit, str) or not context_cost_unit.strip():
            raise ProviderBenchmarkError(
                "context_cost_unit is required when context_cost is present."
            )
        if context_cost_reason is not None:
            raise ProviderBenchmarkError(
                "context_cost_reason must be null when context_cost is present."
            )
    return {
        "case_id": case_id,
        "provider_id": provider_id,
        "requested_capability": capability,
        "outcome": outcome,
        "failure_class": failure_class,
        "latency_ms": latency_ms,
        "context_size_bytes": context_size_bytes,
        "context_cost": context_cost,
        "context_cost_unit": context_cost_unit,
        "context_cost_reason": context_cost_reason,
    }


def validate_benchmark_result(value: Any) -> dict[str, Any]:
    """Validate one schema-versioned provider benchmark result artifact."""
    if not isinstance(value, dict):
        raise ProviderBenchmarkError("Benchmark result must be an object.")
    _require_exact_fields(value, RESULT_FIELDS, "Benchmark result")
    if value["schema_version"] != SCHEMA_VERSION:
        raise ProviderBenchmarkError("Unsupported benchmark result schema version.")
    if value["record_type"] != "provider_benchmark_result":
        raise ProviderBenchmarkError("Unsupported benchmark result record type.")
    suite_id = _non_empty_string(value["suite_id"], "suite_id")
    suite_digest = value["suite_digest"]
    if (
        not isinstance(suite_digest, str)
        or len(suite_digest) != 64
        or any(character not in "0123456789abcdef" for character in suite_digest)
    ):
        raise ProviderBenchmarkError("suite_digest must be a lowercase SHA-256 hex digest.")
    repository_root = _non_empty_string(value["repository_root"], "repository_root")
    repository_head = _non_empty_string(value["repository_head"], "repository_head")
    requested_providers = value["requested_providers"]
    if (
        not isinstance(requested_providers, list)
        or not requested_providers
        or any(not isinstance(item, str) or not item for item in requested_providers)
    ):
        raise ProviderBenchmarkError(
            "requested_providers must be a non-empty array of provider identifiers."
        )
    if requested_providers != sorted(set(requested_providers)):
        # Preserve request order for factual reporting; only reject duplicates.
        if len(requested_providers) != len(set(requested_providers)):
            raise ProviderBenchmarkError("requested_providers must not contain duplicates.")
    capability = _non_empty_string(value["requested_capability"], "requested_capability")
    total_case_count = value["total_case_count"]
    if (
        not isinstance(total_case_count, int)
        or isinstance(total_case_count, bool)
        or total_case_count < 1
    ):
        raise ProviderBenchmarkError("total_case_count must be a positive integer.")
    measurements = value["measurements"]
    if not isinstance(measurements, list):
        raise ProviderBenchmarkError("measurements must be an array.")
    normalized_measurements = [
        validate_benchmark_measurement(item) for item in measurements
    ]
    for measurement in normalized_measurements:
        if measurement["requested_capability"] != capability:
            raise ProviderBenchmarkError(
                "measurement requested_capability must match the result capability."
            )
        if measurement["provider_id"] not in requested_providers:
            raise ProviderBenchmarkError(
                "measurement provider_id must be among requested_providers."
            )
    summaries = value["provider_summaries"]
    if not isinstance(summaries, list):
        raise ProviderBenchmarkError("provider_summaries must be an array.")
    summary_fields = {
        "provider_id",
        "case_count",
        "pass_count",
        "fail_count",
        "skipped_count",
        "median_latency_ms",
        "median_context_size_bytes",
        "context_cost_available",
    }
    normalized_summaries: list[dict[str, Any]] = []
    seen_providers: set[str] = set()
    for summary in summaries:
        if not isinstance(summary, dict):
            raise ProviderBenchmarkError("provider summary must be an object.")
        _require_exact_fields(summary, summary_fields, "provider summary")
        provider_id = _non_empty_string(summary["provider_id"], "provider_id")
        if provider_id in seen_providers:
            raise ProviderBenchmarkError(f"Duplicate provider summary: {provider_id}.")
        if provider_id not in requested_providers:
            raise ProviderBenchmarkError(
                "provider summary provider_id must be among requested_providers."
            )
        seen_providers.add(provider_id)
        for field in ("case_count", "pass_count", "fail_count", "skipped_count"):
            number = summary[field]
            if not isinstance(number, int) or isinstance(number, bool) or number < 0:
                raise ProviderBenchmarkError(f"{field} must be a non-negative integer.")
        if summary["case_count"] != (
            summary["pass_count"] + summary["fail_count"] + summary["skipped_count"]
        ):
            raise ProviderBenchmarkError(
                "provider summary case_count must equal pass+fail+skipped."
            )
        median_latency = summary["median_latency_ms"]
        if median_latency is not None and (
            not isinstance(median_latency, (int, float))
            or isinstance(median_latency, bool)
            or median_latency < 0
        ):
            raise ProviderBenchmarkError(
                "median_latency_ms must be null or a non-negative number."
            )
        median_context = summary["median_context_size_bytes"]
        if median_context is not None and (
            not isinstance(median_context, (int, float))
            or isinstance(median_context, bool)
            or median_context < 0
        ):
            raise ProviderBenchmarkError(
                "median_context_size_bytes must be null or a non-negative number."
            )
        if not isinstance(summary["context_cost_available"], bool):
            raise ProviderBenchmarkError("context_cost_available must be boolean.")
        normalized_summaries.append(
            {
                "provider_id": provider_id,
                "case_count": summary["case_count"],
                "pass_count": summary["pass_count"],
                "fail_count": summary["fail_count"],
                "skipped_count": summary["skipped_count"],
                "median_latency_ms": median_latency,
                "median_context_size_bytes": median_context,
                "context_cost_available": summary["context_cost_available"],
            }
        )
    if set(seen_providers) != set(requested_providers):
        raise ProviderBenchmarkError(
            "provider_summaries must cover exactly the requested providers."
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": "provider_benchmark_result",
        "suite_id": suite_id,
        "suite_digest": suite_digest,
        "repository_root": repository_root,
        "repository_head": repository_head,
        "requested_providers": list(requested_providers),
        "requested_capability": capability,
        "total_case_count": total_case_count,
        "measurements": normalized_measurements,
        "provider_summaries": normalized_summaries,
    }


def load_benchmark_result_file(path_value: str) -> dict[str, Any]:
    """Load benchmark evidence from an explicit local result file."""
    path = Path(path_value).expanduser()
    if path.is_symlink():
        raise ProviderBenchmarkError(
            f"Benchmark result path must not be a symlink: {path}."
        )
    if not path.exists():
        raise ProviderBenchmarkError(f"Benchmark result file not found: {path}.")
    if not path.is_file():
        raise ProviderBenchmarkError(f"Benchmark result path is not a regular file: {path}.")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ProviderBenchmarkError(f"Cannot read benchmark result: {exc}") from exc
    try:
        value = json.loads(text, object_pairs_hook=_reject_duplicates)
    except json.JSONDecodeError as exc:
        raise ProviderBenchmarkError(f"Benchmark result JSON is invalid: {exc}") from exc
    return validate_benchmark_result(value)


def serialize_benchmark_result(value: Any) -> str:
    """Serialize one validated benchmark result with stable key ordering."""
    result = validate_benchmark_result(value)
    return json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def verify_benchmark_result_matches_suite(
    result: Any,
    suite: Any,
) -> dict[str, Any]:
    """Fail closed when a result does not match a known suite identity/digest."""
    validated_result = validate_benchmark_result(result)
    validated_suite = validate_benchmark_suite(suite)
    if validated_result["suite_id"] != validated_suite["suite_id"]:
        raise ProviderBenchmarkError(
            f"suite_id mismatch: result={validated_result['suite_id']} "
            f"suite={validated_suite['suite_id']}."
        )
    expected_digest = compute_suite_digest(validated_suite)
    if validated_result["suite_digest"] != expected_digest:
        raise ProviderBenchmarkError(
            "suite_digest mismatch against the known suite document."
        )
    if (
        validated_result["requested_capability"]
        != validated_suite["requested_capability"]
    ):
        raise ProviderBenchmarkError(
            "requested_capability mismatch against the known suite document."
        )
    return validated_result


def _median(values: list[int | float]) -> float | None:
    if not values:
        return None
    return float(statistics.median(values))


def _build_provider_summaries(
    providers: list[str],
    measurements: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    summaries: list[dict[str, Any]] = []
    for provider_id in providers:
        items = [item for item in measurements if item["provider_id"] == provider_id]
        pass_count = sum(1 for item in items if item["outcome"] == "pass")
        fail_count = sum(1 for item in items if item["outcome"] == "fail")
        skipped_count = sum(1 for item in items if item["outcome"] == "skipped")
        latencies = [
            item["latency_ms"]
            for item in items
            if item["latency_ms"] is not None
        ]
        context_sizes = [
            item["context_size_bytes"]
            for item in items
            if item["context_size_bytes"] is not None
        ]
        context_cost_available = any(item["context_cost"] is not None for item in items)
        summaries.append(
            {
                "provider_id": provider_id,
                "case_count": len(items),
                "pass_count": pass_count,
                "fail_count": fail_count,
                "skipped_count": skipped_count,
                "median_latency_ms": _median(latencies),
                "median_context_size_bytes": _median(context_sizes),
                "context_cost_available": context_cost_available,
            }
        )
    return summaries


def _classify_exception(exc: BaseException) -> str:
    if isinstance(exc, UnknownProviderError):
        return "unknown_provider"
    if isinstance(exc, UnsupportedCapabilityError):
        return "unsupported_capability"
    if isinstance(exc, ProviderUnavailableError):
        return "unavailable"
    if isinstance(exc, ProviderNotReadyError):
        return "not_ready"
    if isinstance(exc, ProviderInvocationError):
        return "provider_invocation_error"
    if isinstance(exc, RepositoryBaselineError):
        return "repository_baseline_error"
    if isinstance(
        exc,
        (
            WorkflowContractError,
            TaskSpecContractError,
            ProviderContractError,
            json.JSONDecodeError,
            TypeError,
            ValueError,
        ),
    ):
        return "malformed_provider_output"
    if isinstance(exc, ProviderGatewayError):
        return "provider_invocation_error"
    return "provider_invocation_error"


class _MeasuringGateway:
    """Gateway wrapper that records factual invocation prompt size and latency."""

    def __init__(
        self,
        gateway: ProviderGateway,
        *,
        monotonic_clock: Callable[[], float],
    ) -> None:
        self._gateway = gateway
        self._monotonic_clock = monotonic_clock
        self.last_latency_ms: int | None = None
        self.last_context_size_bytes: int | None = None

    def provider_ids(self) -> tuple[str, ...]:
        return self._gateway.provider_ids()

    def capability_contract(self, provider_id: str) -> dict[str, Any]:
        return self._gateway.capability_contract(provider_id)

    def status(
        self,
        provider_id: str,
        *,
        requested_capability: str | None = None,
    ) -> dict[str, Any]:
        return self._gateway.status(
            provider_id,
            requested_capability=requested_capability,
        )

    def invoke(self, value: Any) -> dict[str, Any]:
        invocation = validate_provider_invocation(value)
        self.last_context_size_bytes = len(invocation["prompt"].encode("utf-8"))
        started = self._monotonic_clock()
        try:
            return self._gateway.invoke(invocation)
        finally:
            elapsed = self._monotonic_clock() - started
            self.last_latency_ms = max(0, int(elapsed * 1000))

    def route_and_invoke(self, value: Any, routing_policy: Any) -> dict[str, Any]:
        raise ProviderBenchmarkError(
            "Benchmark measurements must invoke one explicit provider; auto routing is forbidden."
        )


def _unavailable_cost_fields() -> dict[str, Any]:
    return {
        "context_cost": None,
        "context_cost_unit": None,
        "context_cost_reason": CONTEXT_COST_UNAVAILABLE_REASON,
    }


def _measurement(
    *,
    case_id: str,
    provider_id: str,
    requested_capability: str,
    outcome: str,
    failure_class: str | None,
    latency_ms: int | None,
    context_size_bytes: int | None,
) -> dict[str, Any]:
    return validate_benchmark_measurement(
        {
            "case_id": case_id,
            "provider_id": provider_id,
            "requested_capability": requested_capability,
            "outcome": outcome,
            "failure_class": failure_class,
            "latency_ms": latency_ms,
            "context_size_bytes": context_size_bytes,
            **_unavailable_cost_fields(),
        }
    )


def _repository_head(repository: Path) -> str:
    import subprocess

    completed = subprocess.run(
        ["git", "-C", str(repository), "rev-parse", "HEAD"],
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        raise ProviderBenchmarkError(
            f"Cannot resolve repository HEAD for benchmark: {completed.stderr.strip()}"
        )
    head = completed.stdout.strip()
    if not head:
        raise ProviderBenchmarkError("Repository HEAD resolution returned empty output.")
    return head


def select_suite_cases(
    suite: dict[str, Any],
    request: dict[str, Any],
) -> list[dict[str, Any]]:
    if suite["suite_id"] != request["suite_id"]:
        raise ProviderBenchmarkError(
            f"suite_id mismatch: request={request['suite_id']} suite={suite['suite_id']}."
        )
    if suite["requested_capability"] != request["requested_capability"]:
        raise ProviderBenchmarkError(
            "requested_capability does not match the benchmark suite capability."
        )
    cases = suite["cases"]
    case_ids = request.get("case_ids")
    if case_ids is None:
        return list(cases)
    by_id = {case["case_id"]: case for case in cases}
    missing = [case_id for case_id in case_ids if case_id not in by_id]
    if missing:
        raise ProviderBenchmarkError(
            f"Unknown benchmark case_ids: {', '.join(missing)}."
        )
    return [by_id[case_id] for case_id in case_ids]


def run_provider_benchmark(
    request: dict[str, Any],
    *,
    gateway: ProviderGateway | None = None,
    suite: dict[str, Any] | None = None,
    suite_path: Path | None = None,
    monotonic_clock: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Run the checked-in suite through the canonical provider-backed plan path."""
    validated_request = validate_benchmark_request(request)
    repository = Path(validated_request["repository"]).expanduser().resolve()
    if not repository.is_dir():
        raise ProviderBenchmarkError(f"repository must be an existing directory: {repository}.")

    selected_gateway = gateway or default_provider_gateway()
    clock = monotonic_clock or time.monotonic
    if suite is None:
        path = suite_path or default_suite_path(repository)
        loaded_suite = load_benchmark_suite(path)
    else:
        loaded_suite = validate_benchmark_suite(suite)
    cases = select_suite_cases(loaded_suite, validated_request)
    suite_digest = compute_suite_digest(loaded_suite)
    repository_head = _repository_head(repository)
    capability = validated_request["requested_capability"]
    measurements: list[dict[str, Any]] = []

    for provider_id in validated_request["providers"]:
        for case in cases:
            measuring = _MeasuringGateway(selected_gateway, monotonic_clock=clock)
            try:
                if provider_id not in selected_gateway.provider_ids():
                    raise UnknownProviderError(f"Unknown provider: {provider_id}.")
                contract = selected_gateway.capability_contract(provider_id)
                if capability not in contract["capabilities"]:
                    raise UnsupportedCapabilityError(
                        f"Provider {provider_id} does not support capability {capability}."
                    )
                agent_request = {
                    "objective": case["objective"],
                    "repository": str(repository),
                    "constraints": list(case["constraints"]),
                    "provider": provider_id,
                }
                plan_agent_request(agent_request, gateway=measuring)  # type: ignore[arg-type]
                measurements.append(
                    _measurement(
                        case_id=case["case_id"],
                        provider_id=provider_id,
                        requested_capability=capability,
                        outcome="pass",
                        failure_class=None,
                        latency_ms=measuring.last_latency_ms,
                        context_size_bytes=measuring.last_context_size_bytes,
                    )
                )
            except Exception as exc:  # noqa: BLE001 - bounded classification, continue suite
                failure_class = _classify_exception(exc)
                if failure_class == "repository_baseline_error":
                    # Dirty or mismatched baseline is a hard stop for the suite run.
                    raise
                # Preflight failures after a valid response still have measured latency.
                if isinstance(exc, WorkflowContractError) and str(exc).startswith(
                    "AGENT_PREFLIGHT_FAILED:"
                ):
                    failure_class = "preflight_failed"
                measurements.append(
                    _measurement(
                        case_id=case["case_id"],
                        provider_id=provider_id,
                        requested_capability=capability,
                        outcome="fail",
                        failure_class=failure_class,
                        latency_ms=measuring.last_latency_ms,
                        context_size_bytes=measuring.last_context_size_bytes,
                    )
                )

    result = {
        "schema_version": SCHEMA_VERSION,
        "record_type": "provider_benchmark_result",
        "suite_id": loaded_suite["suite_id"],
        "suite_digest": suite_digest,
        "repository_root": str(repository),
        "repository_head": repository_head,
        "requested_providers": list(validated_request["providers"]),
        "requested_capability": capability,
        "total_case_count": len(cases),
        "measurements": measurements,
        "provider_summaries": _build_provider_summaries(
            list(validated_request["providers"]),
            measurements,
        ),
    }
    return validate_benchmark_result(result)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Run checked-in provider task benchmarks through the canonical gateway."
    )
    parser.add_argument(
        "json_input",
        help="Benchmark request JSON path, or '-' for stdin.",
    )
    parser.add_argument(
        "--suite",
        help="Optional explicit suite file path (defaults to benchmarks/provider-routing-v1.json).",
    )
    args = parser.parse_args(argv)
    try:
        request = load_benchmark_request(args.json_input)
        suite_path = Path(args.suite).expanduser().resolve() if args.suite else None
        if suite_path is not None and suite_path.is_symlink():
            raise ProviderBenchmarkError(
                f"Benchmark suite path must not be a symlink: {suite_path}."
            )
        result = run_provider_benchmark(request, suite_path=suite_path)
        print(serialize_benchmark_result(result))
        return 0
    except RepositoryBaselineError as exc:
        print(
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "record_type": "provider_benchmark_error",
                    "error_category": "policy_stop",
                    "exception_type": type(exc).__name__,
                    "message": str(exc),
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
            file=sys.stderr,
        )
        return EXIT_POLICY_STOP
    except (
        ProviderBenchmarkError,
        ProviderContractError,
        WorkflowContractError,
        TaskSpecContractError,
        json.JSONDecodeError,
        OSError,
        UnicodeError,
    ) as exc:
        print(
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "record_type": "provider_benchmark_error",
                    "error_category": "invalid_input",
                    "exception_type": type(exc).__name__,
                    "message": str(exc),
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
            file=sys.stderr,
        )
        return EXIT_INVALID_INPUT
    except ProviderGatewayError as exc:
        print(
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "record_type": "provider_benchmark_error",
                    "error_category": "provider_error",
                    "exception_type": type(exc).__name__,
                    "message": str(exc),
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
            file=sys.stderr,
        )
        return EXIT_EXECUTION_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
