#!/usr/bin/env python3
"""P16.2 first slice: deterministic coding-agent capability benchmarks.

Produces grounded, machine-readable evidence about declared runtime profiles
and observed readiness probes. Does not invoke providers for proposals, does
not invent cost/token/performance claims, and never falls back across
providers. Suitable as routing evidence foundation; routing itself is later.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

from ai_coding_agent_runtime import (
    CodingAgentRuntimeAdapter,
    CodingAgentRuntimeError,
    RUNTIME_CONFIGURATION,
    RuntimeContractError,
    _digest,
    runtime_adapter,
    serialize_runtime_artifact,
    validate_runtime_probe,
    validate_runtime_profile,
)
from ai_provider_gateway import (
    ProviderContractError,
    ProviderGatewayError,
    UnknownProviderError,
)


SCHEMA_VERSION = 1
SUITE_RECORD_TYPE = "capability_benchmark_suite"
REQUEST_RECORD_TYPE = "capability_benchmark_request"
RESULT_RECORD_TYPE = "capability_benchmark_result"
ERROR_RECORD_TYPE = "capability_benchmark_error"
DEFAULT_SUITE_RELATIVE = Path("benchmarks/coding-agent-capability-v1.json")
MAX_DIAGNOSTIC_CHARS = 256
HEX_DIGEST = re.compile(r"\A[0-9a-f]{64}\Z")
PROVIDER_ID = re.compile(r"\A[a-z][a-z0-9_.-]*\Z")

OUTCOMES = frozenset({"PASS", "FAIL", "NOT_READY", "POLICY_STOP"})
CHECK_KINDS = frozenset(
    {
        "declared_profile_flag",
        "probe_readiness",
        "authority_invariant",
    }
)
PROFILE_FLAG_DIMENSIONS = frozenset(
    {
        "planning",
        "repository_editing",
        "structured_output",
        "session_continuation",
        "provider_session_identity",
        "tool_support",
        "review",
        "ui_browser_work",
        "usage_reporting",
        "cost_reporting",
    }
)
DECLARED_SOURCE = "live_provider_contract"
OBSERVED_PROBE_SOURCE = "runtime_probe"
OBSERVED_CHECK_SOURCE = "benchmark_check"

SUITE_FIELDS = {
    "schema_version",
    "record_type",
    "suite_id",
    "description",
    "cases",
}
CASE_FIELDS = {
    "case_id",
    "capability_dimension",
    "check_kind",
    "expected_declared",
}
REQUEST_FIELDS = {
    "schema_version",
    "record_type",
    "suite_id",
    "providers",
    "repository_root",
}
REQUEST_OPTIONAL_FIELDS = {"case_ids", "suite_path"}
RESULT_FIELDS = {
    "schema_version",
    "record_type",
    "suite_id",
    "suite_digest",
    "request_digest",
    "repository_root",
    "repository_head",
    "requested_providers",
    "total_case_count",
    "measurements",
    "provider_summaries",
}
MEASUREMENT_FIELDS = {
    "case_id",
    "provider",
    "capability_dimension",
    "check_kind",
    "outcome",
    "declared",
    "observed",
    "diagnostics",
    "profile_digest",
    "probe_digest",
    "elapsed_ms",
}
PROVIDER_FIELDS = {
    "provider_id",
    "display_name",
    "runtime_kind",
    "runtime_version",
    "model_id",
}
EVIDENCE_FIELDS = {"available", "value", "source"}
DIAGNOSTIC_FIELDS = {"available", "category", "message"}
SUMMARY_FIELDS = {
    "provider_id",
    "case_count",
    "pass_count",
    "fail_count",
    "not_ready_count",
    "policy_stop_count",
}

EXIT_SUCCESS = 0
EXIT_INVALID_INPUT = 2
EXIT_EXECUTION_ERROR = 4


class CapabilityBenchmarkError(RuntimeError, ValueError):
    """Raised when capability benchmark suite, request, or result contracts fail."""


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise CapabilityBenchmarkError(f"Duplicate JSON field is not allowed: {key}.")
        value[key] = item
    return value


def _exact(value: dict[str, Any], fields: set[str], label: str) -> None:
    if set(value) != fields:
        raise CapabilityBenchmarkError(
            f"{label} must contain exactly: {', '.join(sorted(fields))}."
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
        raise CapabilityBenchmarkError(
            f"{context} must contain required fields {', '.join(sorted(required))} "
            f"and only optional fields {', '.join(sorted(allowed - required)) or 'none'}."
        )


def _non_empty_string(value: Any, context: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise CapabilityBenchmarkError(f"{context} must be a non-empty string.")
    return value


def _identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or PROVIDER_ID.fullmatch(value) is None:
        raise CapabilityBenchmarkError(f"{label} must be a canonical identifier.")
    return value


def _hex_digest(value: Any, label: str) -> str:
    if not isinstance(value, str) or HEX_DIGEST.fullmatch(value) is None:
        raise CapabilityBenchmarkError(f"{label} must be a lowercase SHA-256 digest.")
    return value


def _canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def compute_suite_digest(suite: dict[str, Any]) -> str:
    """Return the stable SHA-256 digest of one validated suite document."""
    return hashlib.sha256(_canonical_json_bytes(suite)).hexdigest()


def compute_request_digest(request: dict[str, Any]) -> str:
    """Return the stable SHA-256 digest of one validated request document."""
    return hashlib.sha256(_canonical_json_bytes(request)).hexdigest()


def _bounded_diagnostic(exc: BaseException) -> str:
    text = str(exc).splitlines()[0].strip() if str(exc) else exc.__class__.__name__
    return text[:MAX_DIAGNOSTIC_CHARS]


def _unavailable_evidence() -> dict[str, Any]:
    return {"available": False, "value": None, "source": None}


def _evidence(*, available: bool, value: Any, source: str | None) -> dict[str, Any]:
    if available:
        if not isinstance(source, str) or not source:
            raise CapabilityBenchmarkError("Evidence source is required when available.")
        return {"available": True, "value": value, "source": source}
    if value is not None or source is not None:
        raise CapabilityBenchmarkError(
            "Unavailable evidence must use null value and source."
        )
    return {"available": False, "value": None, "source": None}


def _diagnostics(
    *,
    available: bool,
    category: str | None = None,
    message: str | None = None,
) -> dict[str, Any]:
    if not available:
        if category is not None or message is not None:
            raise CapabilityBenchmarkError(
                "Unavailable diagnostics must use null category and message."
            )
        return {"available": False, "category": None, "message": None}
    if (
        not isinstance(category, str)
        or not category
        or not isinstance(message, str)
        or not message
        or len(message) > MAX_DIAGNOSTIC_CHARS
        or "\n" in message
    ):
        raise CapabilityBenchmarkError("Diagnostics must be bounded single-line strings.")
    return {"available": True, "category": category, "message": message}


def validate_benchmark_suite(value: Any) -> dict[str, Any]:
    """Validate one checked-in capability benchmark suite."""
    if not isinstance(value, dict):
        raise CapabilityBenchmarkError("Benchmark suite must be an object.")
    _exact(value, SUITE_FIELDS, "Benchmark suite")
    if value["schema_version"] != SCHEMA_VERSION:
        raise CapabilityBenchmarkError("Unsupported benchmark suite schema version.")
    if value["record_type"] != SUITE_RECORD_TYPE:
        raise CapabilityBenchmarkError("Unsupported benchmark suite record type.")
    suite_id = _identifier(value["suite_id"], "suite_id")
    _non_empty_string(value["description"], "description")
    cases = value["cases"]
    if not isinstance(cases, list) or not cases:
        raise CapabilityBenchmarkError("Benchmark suite cases must be a non-empty array.")
    seen: set[str] = set()
    normalized_cases: list[dict[str, Any]] = []
    for index, case in enumerate(cases, 1):
        if not isinstance(case, dict):
            raise CapabilityBenchmarkError(f"Benchmark case {index} must be an object.")
        _exact(case, CASE_FIELDS, f"Benchmark case {index}")
        case_id = _identifier(case["case_id"], f"case {index} case_id")
        if case_id in seen:
            raise CapabilityBenchmarkError(f"Duplicate benchmark case_id: {case_id}.")
        seen.add(case_id)
        dimension = _identifier(
            case["capability_dimension"], f"case {case_id} capability_dimension"
        )
        check_kind = case["check_kind"]
        if check_kind not in CHECK_KINDS:
            raise CapabilityBenchmarkError(
                f"case {case_id} check_kind is unsupported: {check_kind}."
            )
        expected = case["expected_declared"]
        if check_kind == "declared_profile_flag":
            if dimension not in PROFILE_FLAG_DIMENSIONS:
                raise CapabilityBenchmarkError(
                    f"case {case_id} capability_dimension is not a profile flag."
                )
            if not isinstance(expected, bool):
                raise CapabilityBenchmarkError(
                    f"case {case_id} expected_declared must be boolean for declared_profile_flag."
                )
        else:
            if expected is not None:
                raise CapabilityBenchmarkError(
                    f"case {case_id} expected_declared must be null for {check_kind}."
                )
            if check_kind == "probe_readiness" and dimension != "runtime_readiness":
                raise CapabilityBenchmarkError(
                    f"case {case_id} probe_readiness requires capability_dimension runtime_readiness."
                )
            if check_kind == "authority_invariant" and dimension != "proposal_only":
                raise CapabilityBenchmarkError(
                    f"case {case_id} authority_invariant requires capability_dimension proposal_only."
                )
        normalized_cases.append(
            {
                "case_id": case_id,
                "capability_dimension": dimension,
                "check_kind": check_kind,
                "expected_declared": expected,
            }
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": SUITE_RECORD_TYPE,
        "suite_id": suite_id,
        "description": value["description"],
        "cases": normalized_cases,
    }


def load_benchmark_suite(path: Path) -> dict[str, Any]:
    """Load and validate one suite file (regular file, not a symlink)."""
    if path.is_symlink():
        raise CapabilityBenchmarkError(f"Benchmark suite path must not be a symlink: {path}.")
    if not path.is_file():
        raise CapabilityBenchmarkError(f"Benchmark suite file not found: {path}.")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise CapabilityBenchmarkError(f"Cannot read benchmark suite: {exc}") from exc
    try:
        value = json.loads(text, object_pairs_hook=_reject_duplicates)
    except json.JSONDecodeError as exc:
        raise CapabilityBenchmarkError(f"Benchmark suite JSON is invalid: {exc}") from exc
    return validate_benchmark_suite(value)


def default_suite_path(repository_root: Path) -> Path:
    return (repository_root / DEFAULT_SUITE_RELATIVE).resolve()


def validate_benchmark_request(value: Any) -> dict[str, Any]:
    """Validate one capability benchmark request."""
    if not isinstance(value, dict):
        raise CapabilityBenchmarkError("Benchmark request must be an object.")
    _require_keys(
        value,
        required=REQUEST_FIELDS,
        allowed=REQUEST_FIELDS | REQUEST_OPTIONAL_FIELDS,
        context="Benchmark request",
    )
    if value["schema_version"] != SCHEMA_VERSION:
        raise CapabilityBenchmarkError("Unsupported benchmark request schema version.")
    if value["record_type"] != REQUEST_RECORD_TYPE:
        raise CapabilityBenchmarkError("Unsupported benchmark request record type.")
    suite_id = _identifier(value["suite_id"], "suite_id")
    root = value["repository_root"]
    if not isinstance(root, str) or not root or not Path(root).is_absolute():
        raise CapabilityBenchmarkError("repository_root must be an absolute path.")
    providers = value["providers"]
    if (
        not isinstance(providers, list)
        or not providers
        or any(not isinstance(item, str) or PROVIDER_ID.fullmatch(item) is None for item in providers)
    ):
        raise CapabilityBenchmarkError(
            "providers must be a non-empty array of canonical provider identifiers."
        )
    if len(providers) != len(set(providers)):
        raise CapabilityBenchmarkError("providers must not contain duplicates.")
    case_ids = value.get("case_ids")
    if case_ids is not None:
        if (
            not isinstance(case_ids, list)
            or not case_ids
            or any(
                not isinstance(item, str) or PROVIDER_ID.fullmatch(item) is None
                for item in case_ids
            )
        ):
            raise CapabilityBenchmarkError(
                "case_ids must be absent or a non-empty array of canonical identifiers."
            )
        if len(case_ids) != len(set(case_ids)):
            raise CapabilityBenchmarkError("case_ids must not contain duplicates.")
    suite_path = value.get("suite_path")
    if suite_path is not None and (
        not isinstance(suite_path, str) or not suite_path or not Path(suite_path).is_absolute()
    ):
        raise CapabilityBenchmarkError("suite_path must be an absolute path when present.")
    normalized: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_type": REQUEST_RECORD_TYPE,
        "suite_id": suite_id,
        "providers": list(providers),
        "repository_root": root,
    }
    if case_ids is not None:
        normalized["case_ids"] = list(case_ids)
    if suite_path is not None:
        normalized["suite_path"] = suite_path
    return normalized


def load_benchmark_request(path_value: str) -> dict[str, Any]:
    """Load one benchmark request from a path or stdin ('-')."""
    if path_value == "-":
        text = sys.stdin.read()
        if not text.strip():
            raise CapabilityBenchmarkError("Benchmark request stdin input must not be empty.")
        try:
            value = json.loads(text, object_pairs_hook=_reject_duplicates)
        except json.JSONDecodeError as exc:
            raise CapabilityBenchmarkError(f"Benchmark request JSON is invalid: {exc}") from exc
        return validate_benchmark_request(value)

    path = Path(path_value).expanduser()
    if path.is_symlink():
        raise CapabilityBenchmarkError(f"Benchmark request path must not be a symlink: {path}.")
    resolved = path.resolve()
    if not resolved.is_file():
        raise CapabilityBenchmarkError(f"Benchmark request file not found: {resolved}.")
    try:
        with resolved.open("r", encoding="utf-8") as source:
            value = json.load(source, object_pairs_hook=_reject_duplicates)
    except json.JSONDecodeError as exc:
        raise CapabilityBenchmarkError(f"Benchmark request JSON is invalid: {exc}") from exc
    except OSError as exc:
        raise CapabilityBenchmarkError(f"Cannot read benchmark request: {exc}") from exc
    return validate_benchmark_request(value)


def _validate_provider_identity(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise CapabilityBenchmarkError("provider must be an object.")
    _exact(value, PROVIDER_FIELDS, "provider")
    provider_id = _identifier(value["provider_id"], "provider.provider_id")
    configuration = RUNTIME_CONFIGURATION.get(provider_id)
    if configuration is None or value["runtime_kind"] != configuration["runtime_kind"]:
        # Unknown adapters used only in offline tests still need stable identity fields.
        if configuration is None:
            if not isinstance(value["runtime_kind"], str) or not value["runtime_kind"]:
                raise CapabilityBenchmarkError("provider.runtime_kind must be non-empty.")
        else:
            raise CapabilityBenchmarkError(
                "provider.runtime_kind does not match provider identity."
            )
    if not isinstance(value["display_name"], str) or not value["display_name"]:
        raise CapabilityBenchmarkError("provider.display_name must be non-empty.")
    for field in ("runtime_version", "model_id"):
        if value[field] is not None and (
            not isinstance(value[field], str) or not value[field]
        ):
            raise CapabilityBenchmarkError(f"provider.{field} must be null or non-empty.")
    return {
        "provider_id": provider_id,
        "display_name": value["display_name"],
        "runtime_kind": value["runtime_kind"],
        "runtime_version": value["runtime_version"],
        "model_id": value["model_id"],
    }


def _validate_evidence(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise CapabilityBenchmarkError(f"{label} must be an object.")
    _exact(value, EVIDENCE_FIELDS, label)
    if not isinstance(value["available"], bool):
        raise CapabilityBenchmarkError(f"{label}.available must be boolean.")
    if value["available"] is True:
        if not isinstance(value["source"], str) or not value["source"]:
            raise CapabilityBenchmarkError(f"{label}.source is required when available.")
        return {"available": True, "value": value["value"], "source": value["source"]}
    if value["value"] is not None or value["source"] is not None:
        raise CapabilityBenchmarkError(
            f"{label} must use null value and source when unavailable."
        )
    return {"available": False, "value": None, "source": None}


def validate_benchmark_measurement(value: Any) -> dict[str, Any]:
    """Validate one per-provider/per-case capability measurement."""
    if not isinstance(value, dict):
        raise CapabilityBenchmarkError("Benchmark measurement must be an object.")
    _exact(value, MEASUREMENT_FIELDS, "Benchmark measurement")
    case_id = _identifier(value["case_id"], "case_id")
    provider = _validate_provider_identity(value["provider"])
    dimension = _identifier(value["capability_dimension"], "capability_dimension")
    check_kind = value["check_kind"]
    if check_kind not in CHECK_KINDS:
        raise CapabilityBenchmarkError("Benchmark measurement check_kind is invalid.")
    outcome = value["outcome"]
    if outcome not in OUTCOMES:
        raise CapabilityBenchmarkError("Benchmark measurement outcome is invalid.")
    declared = _validate_evidence(value["declared"], "declared")
    observed = _validate_evidence(value["observed"], "observed")
    diagnostics = value["diagnostics"]
    if not isinstance(diagnostics, dict):
        raise CapabilityBenchmarkError("diagnostics must be an object.")
    _exact(diagnostics, DIAGNOSTIC_FIELDS, "diagnostics")
    if diagnostics["available"] is True:
        diagnostics = _diagnostics(
            available=True,
            category=diagnostics["category"],
            message=diagnostics["message"],
        )
    else:
        diagnostics = _diagnostics(available=False)
    if outcome == "PASS" and diagnostics["available"] is True:
        raise CapabilityBenchmarkError("PASS measurements cannot include diagnostics.")
    if outcome != "PASS" and diagnostics["available"] is not True:
        raise CapabilityBenchmarkError(
            f"{outcome} measurements require available diagnostics."
        )
    profile_digest = value["profile_digest"]
    if profile_digest is not None:
        profile_digest = _hex_digest(profile_digest, "profile_digest")
    probe_digest = value["probe_digest"]
    if probe_digest is not None:
        probe_digest = _hex_digest(probe_digest, "probe_digest")
    elapsed_ms = value["elapsed_ms"]
    if (
        not isinstance(elapsed_ms, int)
        or isinstance(elapsed_ms, bool)
        or elapsed_ms < 0
    ):
        raise CapabilityBenchmarkError("elapsed_ms must be a non-negative integer.")
    return {
        "case_id": case_id,
        "provider": provider,
        "capability_dimension": dimension,
        "check_kind": check_kind,
        "outcome": outcome,
        "declared": declared,
        "observed": observed,
        "diagnostics": diagnostics,
        "profile_digest": profile_digest,
        "probe_digest": probe_digest,
        "elapsed_ms": elapsed_ms,
    }


def validate_benchmark_result(value: Any) -> dict[str, Any]:
    """Validate one schema-versioned capability benchmark result artifact."""
    if not isinstance(value, dict):
        raise CapabilityBenchmarkError("Benchmark result must be an object.")
    _exact(value, RESULT_FIELDS, "Benchmark result")
    if value["schema_version"] != SCHEMA_VERSION:
        raise CapabilityBenchmarkError("Unsupported benchmark result schema version.")
    if value["record_type"] != RESULT_RECORD_TYPE:
        raise CapabilityBenchmarkError("Unsupported benchmark result record type.")
    suite_id = _identifier(value["suite_id"], "suite_id")
    suite_digest = _hex_digest(value["suite_digest"], "suite_digest")
    request_digest = _hex_digest(value["request_digest"], "request_digest")
    repository_root = _non_empty_string(value["repository_root"], "repository_root")
    if not Path(repository_root).is_absolute():
        raise CapabilityBenchmarkError("repository_root must be an absolute path.")
    repository_head = _non_empty_string(value["repository_head"], "repository_head")
    requested_providers = value["requested_providers"]
    if (
        not isinstance(requested_providers, list)
        or not requested_providers
        or any(
            not isinstance(item, str) or PROVIDER_ID.fullmatch(item) is None
            for item in requested_providers
        )
    ):
        raise CapabilityBenchmarkError(
            "requested_providers must be a non-empty array of provider identifiers."
        )
    if len(requested_providers) != len(set(requested_providers)):
        raise CapabilityBenchmarkError("requested_providers must not contain duplicates.")
    total_case_count = value["total_case_count"]
    if (
        not isinstance(total_case_count, int)
        or isinstance(total_case_count, bool)
        or total_case_count < 1
    ):
        raise CapabilityBenchmarkError("total_case_count must be a positive integer.")
    measurements = value["measurements"]
    if not isinstance(measurements, list) or not measurements:
        raise CapabilityBenchmarkError("measurements must be a non-empty array.")
    normalized_measurements = [
        validate_benchmark_measurement(item) for item in measurements
    ]
    for measurement in normalized_measurements:
        if measurement["provider"]["provider_id"] not in requested_providers:
            raise CapabilityBenchmarkError(
                "measurement provider_id must be among requested_providers."
            )
    summaries = value["provider_summaries"]
    if not isinstance(summaries, list):
        raise CapabilityBenchmarkError("provider_summaries must be an array.")
    normalized_summaries: list[dict[str, Any]] = []
    seen_providers: set[str] = set()
    for summary in summaries:
        if not isinstance(summary, dict):
            raise CapabilityBenchmarkError("provider summary must be an object.")
        _exact(summary, SUMMARY_FIELDS, "provider summary")
        provider_id = _identifier(summary["provider_id"], "provider_id")
        if provider_id in seen_providers:
            raise CapabilityBenchmarkError(f"Duplicate provider summary: {provider_id}.")
        if provider_id not in requested_providers:
            raise CapabilityBenchmarkError(
                "provider summary provider_id must be among requested_providers."
            )
        seen_providers.add(provider_id)
        counts = {
            field: summary[field]
            for field in (
                "case_count",
                "pass_count",
                "fail_count",
                "not_ready_count",
                "policy_stop_count",
            )
        }
        for field, number in counts.items():
            if not isinstance(number, int) or isinstance(number, bool) or number < 0:
                raise CapabilityBenchmarkError(f"{field} must be a non-negative integer.")
        if summary["case_count"] != (
            summary["pass_count"]
            + summary["fail_count"]
            + summary["not_ready_count"]
            + summary["policy_stop_count"]
        ):
            raise CapabilityBenchmarkError(
                "provider summary case_count must equal pass+fail+not_ready+policy_stop."
            )
        normalized_summaries.append(
            {
                "provider_id": provider_id,
                "case_count": summary["case_count"],
                "pass_count": summary["pass_count"],
                "fail_count": summary["fail_count"],
                "not_ready_count": summary["not_ready_count"],
                "policy_stop_count": summary["policy_stop_count"],
            }
        )
    if set(seen_providers) != set(requested_providers):
        raise CapabilityBenchmarkError(
            "provider_summaries must cover exactly the requested providers."
        )
    expected_measurement_count = total_case_count * len(requested_providers)
    if len(normalized_measurements) != expected_measurement_count:
        raise CapabilityBenchmarkError(
            "measurements count must equal total_case_count * requested_providers."
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": RESULT_RECORD_TYPE,
        "suite_id": suite_id,
        "suite_digest": suite_digest,
        "request_digest": request_digest,
        "repository_root": repository_root,
        "repository_head": repository_head,
        "requested_providers": list(requested_providers),
        "total_case_count": total_case_count,
        "measurements": normalized_measurements,
        "provider_summaries": normalized_summaries,
    }


def serialize_benchmark_result(value: Any) -> str:
    """Serialize one validated benchmark result with stable key ordering."""
    result = validate_benchmark_result(value)
    return json.dumps(result, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def select_suite_cases(
    suite: dict[str, Any],
    request: dict[str, Any],
) -> list[dict[str, Any]]:
    if suite["suite_id"] != request["suite_id"]:
        raise CapabilityBenchmarkError(
            f"suite_id mismatch: request={request['suite_id']} suite={suite['suite_id']}."
        )
    cases = suite["cases"]
    case_ids = request.get("case_ids")
    if case_ids is None:
        return list(cases)
    by_id = {case["case_id"]: case for case in cases}
    missing = [case_id for case_id in case_ids if case_id not in by_id]
    if missing:
        raise CapabilityBenchmarkError(
            f"Unknown benchmark case_ids: {', '.join(missing)}."
        )
    return [by_id[case_id] for case_id in case_ids]


def _repository_head(repository: Path) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repository), "rev-parse", "HEAD"],
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        message = completed.stderr.strip() or "git rev-parse failed"
        raise CapabilityBenchmarkError(
            f"Cannot resolve repository HEAD for benchmark: {message}"
        )
    head = completed.stdout.strip()
    if not head:
        raise CapabilityBenchmarkError("Repository HEAD resolution returned empty output.")
    return head


def _build_provider_summaries(
    providers: list[str],
    measurements: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    summaries: list[dict[str, Any]] = []
    for provider_id in providers:
        related = [
            item
            for item in measurements
            if item["provider"]["provider_id"] == provider_id
        ]
        summaries.append(
            {
                "provider_id": provider_id,
                "case_count": len(related),
                "pass_count": sum(1 for item in related if item["outcome"] == "PASS"),
                "fail_count": sum(1 for item in related if item["outcome"] == "FAIL"),
                "not_ready_count": sum(
                    1 for item in related if item["outcome"] == "NOT_READY"
                ),
                "policy_stop_count": sum(
                    1 for item in related if item["outcome"] == "POLICY_STOP"
                ),
            }
        )
    return summaries


def _provider_identity(
    provider_id: str,
    profile: dict[str, Any] | None,
    probe: dict[str, Any] | None,
) -> dict[str, Any]:
    configuration = RUNTIME_CONFIGURATION.get(provider_id)
    runtime_kind = (
        profile["runtime_kind"]
        if profile is not None
        else configuration["runtime_kind"]
        if configuration is not None
        else "unknown_runtime"
    )
    display_name = (
        profile["display_name"]
        if profile is not None
        else provider_id
    )
    runtime_version = None
    model_id = None
    if probe is not None:
        runtime_version = probe["provider_status"]["version"]
        model_id = probe["provider_status"]["selected_model"]
    return {
        "provider_id": provider_id,
        "display_name": display_name,
        "runtime_kind": runtime_kind,
        "runtime_version": runtime_version,
        "model_id": model_id,
    }


def _measurement(
    *,
    case: dict[str, Any],
    provider: dict[str, Any],
    outcome: str,
    declared: dict[str, Any],
    observed: dict[str, Any],
    diagnostics: dict[str, Any],
    profile_digest: str | None,
    probe_digest: str | None,
    elapsed_ms: int,
) -> dict[str, Any]:
    return validate_benchmark_measurement(
        {
            "case_id": case["case_id"],
            "provider": provider,
            "capability_dimension": case["capability_dimension"],
            "check_kind": case["check_kind"],
            "outcome": outcome,
            "declared": declared,
            "observed": observed,
            "diagnostics": diagnostics,
            "profile_digest": profile_digest,
            "probe_digest": probe_digest,
            "elapsed_ms": elapsed_ms,
        }
    )


def _evaluate_case(
    case: dict[str, Any],
    *,
    provider_id: str,
    profile: dict[str, Any] | None,
    probe: dict[str, Any] | None,
    profile_error: BaseException | None,
    probe_error: BaseException | None,
    profile_digest: str | None,
    probe_digest: str | None,
    elapsed_ms: int,
) -> dict[str, Any]:
    provider = _provider_identity(provider_id, profile, probe)
    check_kind = case["check_kind"]

    if profile is None:
        category = (
            profile_error.__class__.__name__
            if profile_error is not None
            else "RuntimeContractError"
        )
        message = (
            _bounded_diagnostic(profile_error)
            if profile_error is not None
            else "Capability profile unavailable."
        )
        return _measurement(
            case=case,
            provider=provider,
            outcome="FAIL",
            declared=_unavailable_evidence(),
            observed=_unavailable_evidence(),
            diagnostics=_diagnostics(available=True, category=category, message=message),
            profile_digest=None,
            probe_digest=probe_digest,
            elapsed_ms=elapsed_ms,
        )

    if check_kind == "declared_profile_flag":
        dimension = case["capability_dimension"]
        declared_value = profile[dimension]
        declared = _evidence(
            available=True,
            value=declared_value,
            source=DECLARED_SOURCE,
        )
        matches = declared_value is case["expected_declared"]
        observed = _evidence(
            available=True,
            value=matches,
            source=OBSERVED_CHECK_SOURCE,
        )
        if matches:
            return _measurement(
                case=case,
                provider=provider,
                outcome="PASS",
                declared=declared,
                observed=observed,
                diagnostics=_diagnostics(available=False),
                profile_digest=profile_digest,
                probe_digest=probe_digest,
                elapsed_ms=elapsed_ms,
            )
        return _measurement(
            case=case,
            provider=provider,
            outcome="FAIL",
            declared=declared,
            observed=observed,
            diagnostics=_diagnostics(
                available=True,
                category="DeclaredCapabilityMismatch",
                message=(
                    f"Declared {dimension}={declared_value!r} does not match "
                    f"expected_declared={case['expected_declared']!r}."
                )[:MAX_DIAGNOSTIC_CHARS],
            ),
            profile_digest=profile_digest,
            probe_digest=probe_digest,
            elapsed_ms=elapsed_ms,
        )

    if check_kind == "probe_readiness":
        declared = _evidence(
            available=True,
            value=profile.get("capability_source"),
            source=DECLARED_SOURCE,
        )
        if probe is None:
            category = (
                probe_error.__class__.__name__
                if probe_error is not None
                else "RuntimeContractError"
            )
            message = (
                _bounded_diagnostic(probe_error)
                if probe_error is not None
                else "Runtime probe unavailable."
            )
            return _measurement(
                case=case,
                provider=provider,
                outcome="FAIL",
                declared=declared,
                observed=_unavailable_evidence(),
                diagnostics=_diagnostics(
                    available=True, category=category, message=message
                ),
                profile_digest=profile_digest,
                probe_digest=None,
                elapsed_ms=elapsed_ms,
            )
        readiness = probe["provider_status"]["readiness"]
        observed = _evidence(
            available=True,
            value=readiness,
            source=OBSERVED_PROBE_SOURCE,
        )
        if readiness == "ready":
            return _measurement(
                case=case,
                provider=provider,
                outcome="PASS",
                declared=declared,
                observed=observed,
                diagnostics=_diagnostics(available=False),
                profile_digest=profile_digest,
                probe_digest=probe_digest,
                elapsed_ms=elapsed_ms,
            )
        reason = probe["provider_status"].get("reason") or "not_ready"
        return _measurement(
            case=case,
            provider=provider,
            outcome="NOT_READY",
            declared=declared,
            observed=observed,
            diagnostics=_diagnostics(
                available=True,
                category="ProviderNotReady",
                message=str(reason)[:MAX_DIAGNOSTIC_CHARS],
            ),
            profile_digest=profile_digest,
            probe_digest=probe_digest,
            elapsed_ms=elapsed_ms,
        )

    # authority_invariant
    declared_snapshot = {
        "invocation_mode": profile["invocation_mode"],
        "repository_editing": profile["repository_editing"],
        "session_continuation": profile["session_continuation"],
        "provider_session_identity": profile["provider_session_identity"],
        "usage_reporting": profile["usage_reporting"],
        "cost_reporting": profile["cost_reporting"],
        "capability_source": profile["capability_source"],
    }
    declared = _evidence(
        available=True,
        value=declared_snapshot,
        source=DECLARED_SOURCE,
    )
    violations: list[str] = []
    if profile["invocation_mode"] != "ephemeral_read_only":
        violations.append("invocation_mode")
    if profile["repository_editing"] is not False:
        violations.append("repository_editing")
    if profile["session_continuation"] is not False:
        violations.append("session_continuation")
    if profile["provider_session_identity"] is not False:
        violations.append("provider_session_identity")
    if profile["usage_reporting"] is not False:
        violations.append("usage_reporting")
    if profile["cost_reporting"] is not False:
        violations.append("cost_reporting")
    if profile["capability_source"] != DECLARED_SOURCE:
        violations.append("capability_source")
    if probe is not None:
        if probe["session_continuation_supported"] is not False:
            violations.append("probe.session_continuation_supported")
        if probe["usage_reporting_available"] is not False:
            violations.append("probe.usage_reporting_available")
        if probe["cost_reporting_available"] is not False:
            violations.append("probe.cost_reporting_available")
    observed = _evidence(
        available=True,
        value={"violations": violations},
        source=OBSERVED_CHECK_SOURCE,
    )
    if not violations:
        return _measurement(
            case=case,
            provider=provider,
            outcome="PASS",
            declared=declared,
            observed=observed,
            diagnostics=_diagnostics(available=False),
            profile_digest=profile_digest,
            probe_digest=probe_digest,
            elapsed_ms=elapsed_ms,
        )
    return _measurement(
        case=case,
        provider=provider,
        outcome="POLICY_STOP",
        declared=declared,
        observed=observed,
        diagnostics=_diagnostics(
            available=True,
            category="AuthorityInvariantViolation",
            message=("Authority invariant violated: " + ", ".join(violations))[
                :MAX_DIAGNOSTIC_CHARS
            ],
        ),
        profile_digest=profile_digest,
        probe_digest=probe_digest,
        elapsed_ms=elapsed_ms,
    )


def _resolve_adapter(
    provider_id: str,
    *,
    adapters: dict[str, CodingAgentRuntimeAdapter] | None,
    adapter_factory: Callable[[str], CodingAgentRuntimeAdapter] | None,
) -> CodingAgentRuntimeAdapter:
    if adapters is not None:
        if provider_id not in adapters:
            raise UnknownProviderError(f"Unknown coding-agent runtime: {provider_id}.")
        return adapters[provider_id]
    factory = adapter_factory or runtime_adapter
    return factory(provider_id)


def run_capability_benchmark(
    request: dict[str, Any],
    *,
    suite: dict[str, Any] | None = None,
    suite_path: Path | None = None,
    adapters: dict[str, CodingAgentRuntimeAdapter] | None = None,
    adapter_factory: Callable[[str], CodingAgentRuntimeAdapter] | None = None,
    monotonic_clock: Callable[[], float] | None = None,
) -> dict[str, Any]:
    """Run deterministic profile/probe capability checks for requested providers.

    Never invokes provider proposal generation. Never falls back to another
    provider. Never mutates the repository.
    """
    validated_request = validate_benchmark_request(request)
    repository = Path(validated_request["repository_root"]).expanduser().resolve()
    if not repository.is_dir():
        raise CapabilityBenchmarkError(
            f"repository_root must be an existing directory: {repository}."
        )

    clock = monotonic_clock or time.monotonic
    if suite is None:
        if suite_path is not None:
            path = suite_path
        elif "suite_path" in validated_request:
            path = Path(validated_request["suite_path"])
        else:
            path = default_suite_path(repository)
        loaded_suite = load_benchmark_suite(path)
    else:
        loaded_suite = validate_benchmark_suite(suite)

    cases = select_suite_cases(loaded_suite, validated_request)
    suite_digest = compute_suite_digest(loaded_suite)
    request_digest = compute_request_digest(validated_request)
    repository_head = _repository_head(repository)
    measurements: list[dict[str, Any]] = []

    for provider_id in validated_request["providers"]:
        started = clock()
        profile: dict[str, Any] | None = None
        probe: dict[str, Any] | None = None
        profile_error: BaseException | None = None
        probe_error: BaseException | None = None
        profile_digest: str | None = None
        probe_digest: str | None = None

        try:
            adapter = _resolve_adapter(
                provider_id,
                adapters=adapters,
                adapter_factory=adapter_factory,
            )
        except UnknownProviderError as exc:
            profile_error = exc
            elapsed_ms = max(0, round((clock() - started) * 1000))
            for case in cases:
                measurements.append(
                    _evaluate_case(
                        case,
                        provider_id=provider_id,
                        profile=None,
                        probe=None,
                        profile_error=exc,
                        probe_error=None,
                        profile_digest=None,
                        probe_digest=None,
                        elapsed_ms=elapsed_ms,
                    )
                )
            continue

        try:
            raw_profile = adapter.capability_profile()
            profile = validate_runtime_profile(raw_profile)
            if profile["provider_id"] != provider_id:
                raise RuntimeContractError(
                    f"Profile provider_id {profile['provider_id']!r} does not match "
                    f"requested provider {provider_id!r}."
                )
            profile_digest = _digest(profile)
        except (
            CodingAgentRuntimeError,
            ProviderContractError,
            ProviderGatewayError,
            RuntimeError,
            TypeError,
            ValueError,
        ) as exc:
            profile_error = exc
            profile = None
            profile_digest = None

        try:
            raw_probe = adapter.probe()
            probe = validate_runtime_probe(raw_probe)
            if probe["provider_id"] != provider_id:
                raise RuntimeContractError(
                    f"Probe provider_id {probe['provider_id']!r} does not match "
                    f"requested provider {provider_id!r}."
                )
            probe_digest = _digest(probe)
        except (
            CodingAgentRuntimeError,
            ProviderContractError,
            ProviderGatewayError,
            RuntimeError,
            TypeError,
            ValueError,
        ) as exc:
            probe_error = exc
            probe = None
            probe_digest = None

        elapsed_ms = max(0, round((clock() - started) * 1000))
        for case in cases:
            measurements.append(
                _evaluate_case(
                    case,
                    provider_id=provider_id,
                    profile=profile,
                    probe=probe,
                    profile_error=profile_error,
                    probe_error=probe_error,
                    profile_digest=profile_digest,
                    probe_digest=probe_digest,
                    elapsed_ms=elapsed_ms,
                )
            )

    result = {
        "schema_version": SCHEMA_VERSION,
        "record_type": RESULT_RECORD_TYPE,
        "suite_id": loaded_suite["suite_id"],
        "suite_digest": suite_digest,
        "request_digest": request_digest,
        "repository_root": str(repository),
        "repository_head": repository_head,
        "requested_providers": list(validated_request["providers"]),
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
        description=(
            "Run deterministic coding-agent capability benchmarks from runtime "
            "profiles and readiness probes."
        )
    )
    parser.add_argument(
        "json_input",
        help="Capability benchmark request JSON path, or '-' for stdin.",
    )
    parser.add_argument(
        "--suite",
        help=(
            "Optional explicit suite file path "
            f"(defaults to {DEFAULT_SUITE_RELATIVE.as_posix()})."
        ),
    )
    args = parser.parse_args(argv)
    try:
        request = load_benchmark_request(args.json_input)
        explicit_suite = Path(args.suite).expanduser().resolve() if args.suite else None
        if explicit_suite is not None and explicit_suite.is_symlink():
            raise CapabilityBenchmarkError(
                f"Benchmark suite path must not be a symlink: {explicit_suite}."
            )
        result = run_capability_benchmark(request, suite_path=explicit_suite)
        print(serialize_benchmark_result(result))
        return EXIT_SUCCESS
    except (
        CapabilityBenchmarkError,
        RuntimeContractError,
        ProviderContractError,
        json.JSONDecodeError,
        OSError,
        UnicodeError,
    ) as exc:
        print(
            serialize_runtime_artifact(
                {
                    "schema_version": SCHEMA_VERSION,
                    "record_type": ERROR_RECORD_TYPE,
                    "error_category": "invalid_input",
                    "exception_type": type(exc).__name__,
                    "message": _bounded_diagnostic(exc),
                }
            ),
            file=sys.stderr,
        )
        return EXIT_INVALID_INPUT
    except (CodingAgentRuntimeError, ProviderGatewayError) as exc:
        print(
            serialize_runtime_artifact(
                {
                    "schema_version": SCHEMA_VERSION,
                    "record_type": ERROR_RECORD_TYPE,
                    "error_category": "execution_error",
                    "exception_type": type(exc).__name__,
                    "message": _bounded_diagnostic(exc),
                }
            ),
            file=sys.stderr,
        )
        return EXIT_EXECUTION_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
