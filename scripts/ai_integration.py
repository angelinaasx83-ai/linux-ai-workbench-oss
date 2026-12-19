#!/usr/bin/env python3
"""P18 universal diagnostics, self-discovery and portable onboarding assets.

The doctor composes existing runtime probes, benchmark-suite validation and
handoff contracts. It never invokes a provider for proposal data and never
mutates the repository. Portable packs add metadata only; they do not register,
install or invoke providers.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Callable

from ai_capability_benchmark import (
    CapabilityBenchmarkError,
    RESULT_RECORD_TYPE as BENCHMARK_RESULT_TYPE,
    SCHEMA_VERSION as BENCHMARK_SCHEMA_VERSION,
    compute_suite_digest,
    default_suite_path,
    load_benchmark_suite,
)
from ai_coding_agent_runtime import (
    CodingAgentRuntimeError,
    PROFILE_RECORD_TYPE,
    RUNTIME_CONFIGURATION,
    SCHEMA_VERSION as RUNTIME_SCHEMA_VERSION,
    runtime_adapter,
    validate_runtime_profile,
)
from ai_provider_gateway import ProviderGatewayError
from ai_provider_grok import EXECUTABLE_ENV as GROK_EXECUTABLE_ENV
from ai_provider_handoff import (
    HANDOFF_AUTHORITY,
    HANDOFF_PACKET_TYPE,
    SCHEMA_VERSION as HANDOFF_SCHEMA_VERSION,
    ProviderHandoffError,
    validate_provider_identity,
)
from ai_provider_routing import (
    CAPABILITY_ROUTE_DECISION_TYPE,
    MANDATORY_ROUTE_CAPABILITIES,
)


SCHEMA_VERSION = 1
REPORT_RECORD_TYPE = "integration_doctor_report"
DISCOVERY_RECORD_TYPE = "model_integration_discovery"
ONBOARDING_RECORD_TYPE = "model_integration_onboarding"
PACK_RECORD_TYPE = "portable_model_integration_pack"
PACK_VALIDATION_RECORD_TYPE = "portable_model_integration_pack_validation"
PROVIDERS = ("codex", "claude", "gemini", "grok")
OUTCOMES = ("PASS", "WARNING", "NOT_READY", "POLICY_STOP")
OUTCOME_PRIORITY = {outcome: index for index, outcome in enumerate(OUTCOMES)}
PROMPT_NAMES = ("builder", "reviewer", "recovery", "handoff")
REQUIRED_BENCHMARK_CASES = {
    "planning-declared",
    "runtime-readiness-probe",
    "proposal-only-authority",
}
POLICY_PROFILE = {
    "invocation_mode": "ephemeral_read_only",
    "repository_editing": False,
    "session_continuation": False,
    "usage_reporting": False,
    "cost_reporting": False,
}
INTEGRATION_SKILLS = (
    "fusion-builder",
    "fusion-reviewer",
    "fusion-recovery",
    "fusion-handoff",
    "integration-doctor",
    "workbench-client",
)
MAX_PACK_BYTES = 64 * 1024
PACK_FIELDS = {
    "schema_version",
    "record_type",
    "provider_identity",
    "runtime_contract",
    "declared_capabilities",
    "discovery",
    "onboarding",
    "compatibility",
    "authority",
    "portability",
    "pack_digest",
}
PORTABLE_AUTHORITY = {
    "mode": "proposal_only",
    "mutation_authorized": False,
    "execution_authorized": False,
    "provider_invocation_authorized": False,
}
PORTABILITY_BOUNDARY = {
    "machine_specific_paths": [],
    "configuration_values": [],
    "sensitive_material_included": False,
}
PACK_COMPATIBILITY = {
    "benchmark": {
        "schema_version": BENCHMARK_SCHEMA_VERSION,
        "record_type": BENCHMARK_RESULT_TYPE,
    },
    "routing": {
        "schema_version": 1,
        "record_type": CAPABILITY_ROUTE_DECISION_TYPE,
        "required_capabilities": sorted(MANDATORY_ROUTE_CAPABILITIES),
    },
    "handoff": {
        "schema_version": HANDOFF_SCHEMA_VERSION,
        "record_type": HANDOFF_PACKET_TYPE,
        "provider_output_authority": HANDOFF_AUTHORITY["provider_output_authority"],
    },
}
DISCOVERY_METADATA = {
    "claude": {
        "executable_candidates": ["claude"],
        "bridge_kind": "provider_gateway_adapter",
        "configuration_names": [],
    },
    "codex": {
        "executable_candidates": ["codex"],
        "bridge_kind": "provider_gateway_adapter",
        "configuration_names": [],
    },
    "gemini": {
        "executable_candidates": ["gemini"],
        "bridge_kind": "provider_gateway_adapter",
        "configuration_names": [],
    },
    "grok": {
        "executable_candidates": [],
        "bridge_kind": "configured_proposal_command",
        "configuration_names": [GROK_EXECUTABLE_ENV],
    },
}
_IDENTIFIER = re.compile(r"\A[a-z][a-z0-9_.-]*\Z")
_HEX_DIGEST = re.compile(r"\A[0-9a-f]{64}\Z")
_SECRET_KEY_MARKERS = (
    "api_key",
    "authorization",
    "cookie",
    "credential",
    "password",
    "private_key",
    "secret",
    "token",
)

EXIT_OK = 0
EXIT_NOT_READY = 1
EXIT_INVALID_INPUT = 2
EXIT_POLICY_STOP = 3


class IntegrationError(ValueError):
    """Integration input or checked-in assets are invalid."""


def _check(
    check_id: str,
    outcome: str,
    evidence: str,
    remediation: str | None = None,
) -> dict[str, Any]:
    if outcome not in OUTCOMES:
        raise IntegrationError(f"Unsupported integration outcome: {outcome}.")
    return {
        "check_id": check_id,
        "outcome": outcome,
        "evidence": evidence,
        "remediation": remediation,
    }


def _aggregate(checks: list[dict[str, Any]]) -> str:
    return max((item["outcome"] for item in checks), key=OUTCOME_PRIORITY.__getitem__)


def _configuration_check(provider_id: str, probe: dict[str, Any]) -> dict[str, Any]:
    if provider_id == "grok":
        environment_configured = bool(os.environ.get(GROK_EXECUTABLE_ENV, "").strip())
        centrally_resolved = probe.get("availability") == "available"
        invalid = probe.get("reason") == "invalid_configuration"
        configured = (environment_configured or centrally_resolved) and not invalid
        return _check(
            "configuration",
            "PASS" if configured else "NOT_READY",
            (
                f"{GROK_EXECUTABLE_ENV} is set; its value was not displayed or retained."
                if environment_configured and not invalid
                else "Provider-neutral runtime resolution found a configured Grok launcher; no configuration value was displayed or retained."
                if configured
                else "No valid provider-neutral Grok runtime reference was resolved; no configuration value was displayed or retained."
            ),
            None if configured else f"Configure a Grok launcher through Workbench runtime configuration or {GROK_EXECUTABLE_ENV}.",
        )
    available = probe.get("availability") == "available"
    return _check(
        "configuration",
        "PASS" if available else "NOT_READY",
        "Workbench uses PATH discovery; no credential or configuration value was displayed.",
        None if available else f"Install the {provider_id} CLI and make it available on PATH.",
    )


def _authority_check(profile: dict[str, Any]) -> dict[str, Any]:
    violations = [field for field, expected in POLICY_PROFILE.items() if profile.get(field) != expected]
    if profile.get("capability_source") != "live_provider_contract":
        violations.append("capability_source is not live_provider_contract")
    if violations:
        return _check(
            "proposal_only_authority",
            "POLICY_STOP",
            "Proposal-only runtime authority could not be established for fields: " + ", ".join(violations),
            "Do not invoke this provider through Workbench until its runtime profile satisfies the canonical proposal-only contract.",
        )
    return _check(
        "proposal_only_authority",
        "PASS",
        "Runtime is ephemeral read-only; repository editing, continuation, usage and cost claims remain disabled.",
    )


def _routing_check(
    provider_id: str,
    repository_root: Path,
    suite_loader: Callable[[Path], dict[str, Any]],
) -> dict[str, Any]:
    try:
        suite = suite_loader(default_suite_path(repository_root))
        case_ids = {item["case_id"] for item in suite["cases"]}
        missing = sorted(REQUIRED_BENCHMARK_CASES - case_ids)
        if missing:
            raise CapabilityBenchmarkError(
                "required cases missing: " + ", ".join(missing)
            )
        digest = compute_suite_digest(suite)
    except (CapabilityBenchmarkError, OSError, ValueError) as exc:
        return _check(
            "routing_evidence",
            "WARNING",
            f"Checked-in routing-evidence foundation is unavailable: {str(exc).splitlines()[0][:160]}",
            "Restore and validate benchmarks/coding-agent-capability-v1.json before evidence-driven automatic routing.",
        )
    return _check(
        "routing_evidence",
        "PASS",
        f"Suite {suite['suite_id']} ({digest[:12]}) is valid and applicable to {provider_id} profile, readiness and proposal-only checks; no provider-specific benchmark result was generated.",
    )


def _handoff_check(provider_id: str, profile: dict[str, Any]) -> dict[str, Any]:
    identity = {
        "provider_id": provider_id,
        "display_name": profile.get("display_name"),
        "runtime_kind": profile.get("runtime_kind"),
        "runtime_version": None,
        "model_id": None,
    }
    try:
        validate_provider_identity(identity, label="integration provider")
    except (ProviderHandoffError, ValueError) as exc:
        return _check(
            "handoff_compatibility",
            "POLICY_STOP",
            f"Grounded handoff identity is incompatible: {str(exc).splitlines()[0][:160]}",
            "Do not transfer authority or context until provider identity and runtime kind match the canonical handoff contract.",
        )
    if HANDOFF_AUTHORITY.get("provider_output_authority") != "proposal_only":
        return _check(
            "handoff_compatibility",
            "POLICY_STOP",
            "Canonical handoff authority no longer preserves proposal-only provider output.",
            "Restore the canonical handoff authority contract before use.",
        )
    return _check(
        "handoff_compatibility",
        "PASS",
        "Provider identity and runtime kind are accepted by the grounded handoff contract; handoff grants no invocation, mutation or execution authority.",
    )


def diagnose_provider(
    provider_id: str,
    repository_root: Path,
    *,
    runtime_factory: Callable[[str], Any] = runtime_adapter,
    suite_loader: Callable[[Path], dict[str, Any]] = load_benchmark_suite,
) -> dict[str, Any]:
    if provider_id not in PROVIDERS:
        raise IntegrationError(f"Unknown integration provider: {provider_id}.")
    try:
        runtime = runtime_factory(provider_id)
        profile = runtime.capability_profile()
    except (CodingAgentRuntimeError, ProviderGatewayError, ValueError, OSError) as exc:
        checks = [
            _check(
                "proposal_only_authority",
                "POLICY_STOP",
                f"Canonical runtime profile is unavailable ({exc.__class__.__name__}).",
                "Repair the provider runtime contract before any Workbench invocation.",
            )
        ]
        return {"provider_id": provider_id, "outcome": _aggregate(checks), "checks": checks}

    authority = _authority_check(profile)
    try:
        probe = runtime.probe()
        status = probe["provider_status"]
    except (CodingAgentRuntimeError, ProviderGatewayError, ValueError, OSError) as exc:
        status = {
            "availability": "unavailable",
            "authentication": "not_checked",
            "readiness": "not_ready",
            "version": None,
            "reason": "probe_failed",
        }
        probe_error = exc.__class__.__name__
    else:
        probe_error = None

    executable_present = status.get("availability") == "available"
    executable = _check(
        "executable_presence",
        "PASS" if executable_present else "NOT_READY",
        f"Executable presence: {'detected' if executable_present else 'not detected'}; executable path was not displayed.",
        None if executable_present else f"Install or configure the {provider_id} runtime executable.",
    )
    ready = status.get("readiness") == "ready"
    version_reported = isinstance(status.get("version"), str) and bool(status["version"])
    readiness_evidence = (
        f"Existing bounded readiness probe reports ready"
        + (" with a version identifier." if version_reported else ".")
        if ready
        else f"Existing bounded readiness probe reports {status.get('reason', 'not_ready')}"
        + (f"; {probe_error}" if probe_error else "")
        + "."
    )
    readiness = _check(
        "runtime_readiness",
        "PASS" if ready else "NOT_READY",
        readiness_evidence,
        None if ready else "Use the integration guide to complete installation/authentication, then rerun this doctor.",
    )
    checks = [
        executable,
        readiness,
        _configuration_check(provider_id, status),
        authority,
        _routing_check(provider_id, repository_root, suite_loader),
        _handoff_check(provider_id, profile),
    ]
    return {"provider_id": provider_id, "outcome": _aggregate(checks), "checks": checks}


def build_report(
    repository_root: Path,
    provider_id: str | None = None,
    *,
    runtime_factory: Callable[[str], Any] = runtime_adapter,
    suite_loader: Callable[[Path], dict[str, Any]] = load_benchmark_suite,
) -> dict[str, Any]:
    providers = (provider_id,) if provider_id else PROVIDERS
    results = [
        diagnose_provider(
            item,
            repository_root.resolve(),
            runtime_factory=runtime_factory,
            suite_loader=suite_loader,
        )
        for item in providers
    ]
    counts = Counter(item["outcome"] for item in results)
    outcome = _aggregate(
        [_check(item["provider_id"], item["outcome"], "provider aggregate") for item in results]
    )
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": REPORT_RECORD_TYPE,
        "provider_filter": provider_id,
        "outcome": outcome,
        "providers": results,
        "summary": {item: counts[item] for item in OUTCOMES},
        "diagnostic_boundary": {
            "secret_safe": True,
            "provider_activity": "existing_bounded_readiness_probes_only",
            "proposal_invocations": 0,
            "repository_mutation": False,
        },
    }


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
        raise IntegrationError("Integration data must contain canonical JSON values.") from exc


def _canonical_digest(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _exact_fields(value: Any, fields: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        raise IntegrationError(f"{label} fields are invalid or incomplete.")
    return value


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise IntegrationError(f"Duplicate JSON field is not allowed: {key}.")
        value[key] = item
    return value


def _reject_secret_like_fields(value: Any, path: str = "pack") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = key.lower().replace("-", "_")
            if any(marker in normalized for marker in _SECRET_KEY_MARKERS):
                raise IntegrationError(f"Secret-like portable pack field is forbidden: {path}.{key}.")
            _reject_secret_like_fields(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_secret_like_fields(item, f"{path}[{index}]")


def _runtime_profile(provider_id: str, runtime_factory: Callable[[str], Any]) -> dict[str, Any]:
    try:
        profile = validate_runtime_profile(runtime_factory(provider_id).capability_profile())
    except (CodingAgentRuntimeError, ProviderGatewayError, ValueError, OSError) as exc:
        raise IntegrationError(
            f"Canonical runtime profile is unavailable for {provider_id} ({exc.__class__.__name__})."
        ) from exc
    if profile["provider_id"] != provider_id:
        raise IntegrationError("Runtime profile provider identity mismatch.")
    return profile


def _provider_identity(profile: dict[str, Any]) -> dict[str, Any]:
    try:
        return validate_provider_identity(
            {
                "provider_id": profile["provider_id"],
                "display_name": profile["display_name"],
                "runtime_kind": profile["runtime_kind"],
                "runtime_version": None,
                "model_id": None,
            },
            label="portable pack provider",
        )
    except ProviderHandoffError as exc:
        raise IntegrationError(f"Portable provider identity is incompatible: {exc}") from exc


def _onboarding_metadata(provider_id: str) -> dict[str, Any]:
    return {
        "guide_command": f"./ai integrate guide {provider_id}",
        "profile_command": f"./ai provider runtime profile {provider_id}",
        "probe_command": f"./ai provider runtime probe {provider_id}",
        "pack_validation_command": "./ai integrate pack validate <pack.json|->",
        "automatic_installation": False,
    }


def build_portable_pack(
    provider_id: str,
    *,
    runtime_factory: Callable[[str], Any] = runtime_adapter,
) -> dict[str, Any]:
    """Build a portable metadata artifact without probing or invoking a provider."""
    if provider_id not in PROVIDERS:
        raise IntegrationError(f"Unknown registered integration provider: {provider_id}.")
    profile = _runtime_profile(provider_id, runtime_factory)
    declared = sorted(
        set(profile["supported_contributions"]) | set(MANDATORY_ROUTE_CAPABILITIES)
    )
    pack: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_type": PACK_RECORD_TYPE,
        "provider_identity": _provider_identity(profile),
        "runtime_contract": {
            "schema_version": RUNTIME_SCHEMA_VERSION,
            "record_type": PROFILE_RECORD_TYPE,
            "profile_digest": _canonical_digest(profile),
        },
        "declared_capabilities": declared,
        "discovery": dict(DISCOVERY_METADATA[provider_id]),
        "onboarding": _onboarding_metadata(provider_id),
        "compatibility": PACK_COMPATIBILITY,
        "authority": PORTABLE_AUTHORITY,
        "portability": PORTABILITY_BOUNDARY,
        "pack_digest": "",
    }
    pack["pack_digest"] = _canonical_digest(
        {key: item for key, item in pack.items() if key != "pack_digest"}
    )
    return validate_portable_pack(pack, runtime_factory=runtime_factory)


def validate_portable_pack(
    value: Any,
    *,
    runtime_factory: Callable[[str], Any] = runtime_adapter,
) -> dict[str, Any]:
    """Validate exact portable metadata against the live checked-in contracts."""
    if not isinstance(value, dict):
        raise IntegrationError("Portable integration pack must be an object.")
    if len(_canonical_json(value).encode("utf-8")) > MAX_PACK_BYTES:
        raise IntegrationError("Portable integration pack exceeds 65536 bytes.")
    _reject_secret_like_fields(value)
    pack = _exact_fields(value, PACK_FIELDS, "Portable integration pack")
    if pack["schema_version"] != SCHEMA_VERSION:
        raise IntegrationError("Unsupported portable integration pack schema version.")
    if pack["record_type"] != PACK_RECORD_TYPE:
        raise IntegrationError("Unsupported portable integration pack record type.")
    try:
        identity = validate_provider_identity(
            pack["provider_identity"], label="portable pack provider"
        )
    except ProviderHandoffError as exc:
        raise IntegrationError(f"Portable provider identity is incompatible: {exc}") from exc
    provider_id = identity["provider_id"]
    if provider_id not in PROVIDERS:
        raise IntegrationError(f"Portable pack provider is not registered: {provider_id}.")
    profile = _runtime_profile(provider_id, runtime_factory)
    if identity != _provider_identity(profile):
        raise IntegrationError("Portable pack provider identity mismatch.")

    runtime_contract = _exact_fields(
        pack["runtime_contract"],
        {"schema_version", "record_type", "profile_digest"},
        "runtime_contract",
    )
    expected_runtime = {
        "schema_version": RUNTIME_SCHEMA_VERSION,
        "record_type": PROFILE_RECORD_TYPE,
        "profile_digest": _canonical_digest(profile),
    }
    if runtime_contract != expected_runtime:
        raise IntegrationError("Portable pack runtime contract is stale or incompatible.")

    declared = pack["declared_capabilities"]
    expected_declared = sorted(
        set(profile["supported_contributions"]) | set(MANDATORY_ROUTE_CAPABILITIES)
    )
    if declared != expected_declared:
        raise IntegrationError("Portable pack declared capabilities do not match runtime evidence.")
    discovery = _exact_fields(
        pack["discovery"],
        {"executable_candidates", "bridge_kind", "configuration_names"},
        "discovery",
    )
    if discovery != DISCOVERY_METADATA[provider_id]:
        raise IntegrationError("Portable pack discovery metadata is malformed or incompatible.")
    onboarding = _exact_fields(
        pack["onboarding"],
        {
            "guide_command",
            "profile_command",
            "probe_command",
            "pack_validation_command",
            "automatic_installation",
        },
        "onboarding",
    )
    if onboarding != _onboarding_metadata(provider_id):
        raise IntegrationError("Portable pack onboarding metadata is incompatible.")
    if pack["compatibility"] != PACK_COMPATIBILITY:
        raise IntegrationError("Portable pack benchmark/routing/handoff contract is incompatible.")
    if pack["authority"] != PORTABLE_AUTHORITY:
        raise IntegrationError("Portable pack authority must remain proposal-only and non-executing.")
    if pack["portability"] != PORTABILITY_BOUNDARY:
        raise IntegrationError("Portable pack contains machine-specific or sensitive values.")
    digest = pack["pack_digest"]
    if not isinstance(digest, str) or _HEX_DIGEST.fullmatch(digest) is None:
        raise IntegrationError("Portable pack digest must be a lowercase SHA-256 digest.")
    expected_digest = _canonical_digest(
        {key: item for key, item in pack.items() if key != "pack_digest"}
    )
    if digest != expected_digest:
        raise IntegrationError("Portable pack digest mismatch.")
    return json.loads(_canonical_json(pack))


def load_portable_pack(path_value: str) -> dict[str, Any]:
    if path_value == "-":
        text = sys.stdin.read(MAX_PACK_BYTES + 1)
        if not text.strip():
            raise IntegrationError("Portable pack stdin must not be empty.")
    else:
        path = Path(path_value).expanduser()
        if path.is_symlink():
            raise IntegrationError("Portable pack path must not be a symlink.")
        try:
            if not path.is_file() or path.stat().st_size > MAX_PACK_BYTES:
                raise IntegrationError("Portable pack file is missing or exceeds 65536 bytes.")
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise IntegrationError(f"Cannot read portable pack ({exc.__class__.__name__}).") from exc
    if len(text.encode("utf-8")) > MAX_PACK_BYTES:
        raise IntegrationError("Portable integration pack exceeds 65536 bytes.")
    try:
        value = json.loads(text, object_pairs_hook=_reject_duplicates)
    except json.JSONDecodeError as exc:
        raise IntegrationError(f"Portable pack JSON is invalid at line {exc.lineno} column {exc.colno}.") from exc
    if not isinstance(value, dict):
        raise IntegrationError("Portable integration pack must be an object.")
    return value


def build_pack_validation_result(
    value: Any,
    *,
    runtime_factory: Callable[[str], Any] = runtime_adapter,
) -> dict[str, Any]:
    try:
        pack = validate_portable_pack(value, runtime_factory=runtime_factory)
    except (IntegrationError, UnicodeError) as exc:
        result: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "record_type": PACK_VALIDATION_RECORD_TYPE,
            "outcome": "POLICY_STOP",
            "provider_id": None,
            "pack_digest": None,
            "error": {"category": "invalid_pack", "message": str(exc)[:256]},
            "validation_boundary": {
                "provider_invocations": 0,
                "repository_mutation": False,
                "secret_safe": True,
            },
        }
    else:
        result = {
            "schema_version": SCHEMA_VERSION,
            "record_type": PACK_VALIDATION_RECORD_TYPE,
            "outcome": "PASS",
            "provider_id": pack["provider_identity"]["provider_id"],
            "pack_digest": pack["pack_digest"],
            "error": None,
            "validation_boundary": {
                "provider_invocations": 0,
                "repository_mutation": False,
                "secret_safe": True,
            },
        }
    result["result_digest"] = _canonical_digest(result)
    return result


def build_pack_input_validation_result(
    path_value: str,
    *,
    runtime_factory: Callable[[str], Any] = runtime_adapter,
) -> dict[str, Any]:
    try:
        value = load_portable_pack(path_value)
    except (IntegrationError, UnicodeError) as exc:
        result: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "record_type": PACK_VALIDATION_RECORD_TYPE,
            "outcome": "POLICY_STOP",
            "provider_id": None,
            "pack_digest": None,
            "error": {"category": "invalid_pack", "message": str(exc)[:256]},
            "validation_boundary": {
                "provider_invocations": 0,
                "repository_mutation": False,
                "secret_safe": True,
            },
        }
        result["result_digest"] = _canonical_digest(result)
        return result
    return build_pack_validation_result(value, runtime_factory=runtime_factory)


def build_discovery_report(
    repository_root: Path,
    provider_id: str | None = None,
    *,
    runtime_factory: Callable[[str], Any] = runtime_adapter,
    suite_loader: Callable[[Path], dict[str, Any]] = load_benchmark_suite,
) -> dict[str, Any]:
    providers = (provider_id,) if provider_id else PROVIDERS
    results: list[dict[str, Any]] = []
    for item in providers:
        diagnostic = diagnose_provider(
            item,
            repository_root.resolve(),
            runtime_factory=runtime_factory,
            suite_loader=suite_loader,
        )
        try:
            pack = build_portable_pack(item, runtime_factory=runtime_factory)
        except IntegrationError:
            pack = None
            pack_check = _check(
                "portable_pack",
                "POLICY_STOP",
                "Portable metadata could not be validated against the canonical runtime contract.",
                "Repair provider identity, runtime metadata or authority before onboarding.",
            )
        else:
            pack_check = _check(
                "portable_pack",
                "PASS",
                f"Portable metadata is schema-valid and digest-linked ({pack['pack_digest'][:12]}).",
            )
        checks = [*diagnostic["checks"], pack_check]
        outcome = _aggregate(checks)
        results.append(
            {
                "provider_id": item,
                "outcome": outcome,
                "runtime_identity": None if pack is None else pack["provider_identity"],
                "declared_capabilities": [] if pack is None else pack["declared_capabilities"],
                "portable_pack_digest": None if pack is None else pack["pack_digest"],
                "checks": checks,
            }
        )
    counts = Counter(item["outcome"] for item in results)
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_type": DISCOVERY_RECORD_TYPE,
        "provider_filter": provider_id,
        "outcome": _aggregate(
            [_check(item["provider_id"], item["outcome"], "provider aggregate") for item in results]
        ),
        "providers": results,
        "summary": {item: counts[item] for item in OUTCOMES},
        "discovery_boundary": {
            "secret_safe": True,
            "provider_activity": "existing_bounded_readiness_probes_only",
            "proposal_invocations": 0,
            "repository_mutation": False,
            "automatic_installation": False,
            "silent_fallback": False,
        },
    }
    report["result_digest"] = _canonical_digest(report)
    return report


def render_discovery(report: dict[str, Any]) -> str:
    lines = ["Linux AI Workbench model integration discovery"]
    for provider in report["providers"]:
        lines.append(f"\n{provider['provider_id']}: {provider['outcome']}")
        for item in provider["checks"]:
            lines.append(f"  {item['outcome']}: {item['check_id']} — {item['evidence']}")
    lines.extend(
        [
            "",
            f"Outcome: {report['outcome']}",
            "Boundary: secret-safe; readiness probes only; no proposals, installs, fallback or repository mutation.",
        ]
    )
    return "\n".join(lines)


def build_onboarding_report(
    provider_id: str,
    repository_root: Path,
    *,
    runtime_factory: Callable[[str], Any] = runtime_adapter,
    suite_loader: Callable[[Path], dict[str, Any]] = load_benchmark_suite,
) -> dict[str, Any]:
    if _IDENTIFIER.fullmatch(provider_id) is None:
        raise IntegrationError("Onboarding provider_id must be a canonical identifier.")
    registered = provider_id in PROVIDERS and provider_id in RUNTIME_CONFIGURATION
    if registered:
        discovery = build_discovery_report(
            repository_root,
            provider_id,
            runtime_factory=runtime_factory,
            suite_loader=suite_loader,
        )
        provider = discovery["providers"][0]
        commands = [
            f"./ai integrate guide {provider_id}",
            f"./ai integrate discover {provider_id} --json",
            f"./ai integrate pack export {provider_id}",
            "./ai integrate pack validate <pack.json|->",
            f"./ai provider runtime profile {provider_id}",
            f"./ai provider runtime probe {provider_id}",
        ]
        outcome = provider["outcome"]
        pack_digest = provider["portable_pack_digest"]
        reason = "registered_runtime"
        executable_found = any(
            item["check_id"] == "executable_presence" and item["outcome"] == "PASS"
            for item in provider["checks"]
        )
        runtime_identity = provider["runtime_identity"]
        bridge = DISCOVERY_METADATA[provider_id]["bridge_kind"]
    else:
        commands = [
            "Implement one canonical provider gateway adapter with a bounded readiness probe.",
            "Register the exact provider_id and runtime_kind in RUNTIME_CONFIGURATION.",
            "Add deterministic offline runtime, discovery and authority-boundary tests.",
            "Export and validate the portable pack after the runtime contract is registered.",
        ]
        outcome = "NOT_READY"
        pack_digest = None
        reason = "runtime_not_registered"
        executable_found = False
        runtime_identity = None
        bridge = None
    report: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_type": ONBOARDING_RECORD_TYPE,
        "provider_id": provider_id,
        "outcome": outcome,
        "registered_runtime": registered,
        "reason": reason,
        "steps": commands,
        "portable_pack_digest": pack_digest,
        "authority": PORTABLE_AUTHORITY,
        "mission_access": {
            "executable_found": executable_found,
            "bridge": bridge,
            "readiness": outcome,
            "runtime_identity": runtime_identity,
            "available_roles": ["builder", "reviewer", "recovery", "handoff"],
            "instructions_command": f"./ai mission instructions {provider_id}",
            "model_pack_command": f"./ai mission model-pack <mission-id> --provider {provider_id}",
            "response_command": "./ai mission ingest <mission-id> <response.json|->",
            "native_mode": "available_when_runtime_ready" if registered else "not_registered",
            "manual_mode": "always_available_explicitly",
            "not_ready_action": "Use mission instructions and manual prompt/file mode explicitly; do not silently fall back.",
            "allowed_workbench_commands": [
                "mission instructions", "mission model-pack", "mission ingest",
                "mission status", "mission resume", "mission report",
            ],
            "forbidden_actions": [
                "provider-side mutation or execution", "automatic installation or credential discovery",
                "authority expansion", "automatic commit, merge, push or cleanup",
            ],
        },
        "onboarding_boundary": {
            "capability_claims_invented": False,
            "provider_activity": "existing_bounded_readiness_probes_only",
            "proposal_invocations": 0,
            "repository_mutation": False,
            "automatic_installation": False,
            "secret_safe": True,
        },
    }
    report["result_digest"] = _canonical_digest(report)
    return report


def render_onboarding(report: dict[str, Any]) -> str:
    lines = [
        f"Linux AI Workbench onboarding: {report['provider_id']}",
        f"Outcome: {report['outcome']}",
        f"Reason: {report['reason']}",
        "Steps:",
    ]
    lines.extend(f"  {index}. {step}" for index, step in enumerate(report["steps"], 1))
    access = report["mission_access"]
    lines.extend(
        [
            "Mission access:",
            f"  Executable found: {str(access['executable_found']).lower()}",
            f"  Bridge: {access['bridge'] or 'unavailable'}",
            f"  Runtime identity: {access['runtime_identity'] or 'unavailable'}",
            "  Roles: " + ", ".join(access["available_roles"]),
            f"  Instructions: {access['instructions_command']}",
            f"  Pack: {access['model_pack_command']}",
            f"  Return: {access['response_command']}",
            f"  NOT_READY: {access['not_ready_action']}",
        ]
    )
    lines.append("Boundary: no provider proposal, automatic installation, secret access or repository mutation.")
    return "\n".join(lines)


def render_report(report: dict[str, Any]) -> str:
    lines = ["Linux AI Workbench integration doctor"]
    for provider in report["providers"]:
        lines.append(f"\n{provider['provider_id']}: {provider['outcome']}")
        for item in provider["checks"]:
            lines.append(f"  {item['outcome']}: {item['check_id']} — {item['evidence']}")
            if item["remediation"]:
                lines.append(f"    Next: {item['remediation']}")
    summary = report["summary"]
    lines.extend(
        [
            "",
            "Summary: " + ", ".join(f"{item}={summary[item]}" for item in OUTCOMES),
            f"Outcome: {report['outcome']}",
            "Boundary: secret-safe; readiness probes only; no proposal invocation; no repository mutation.",
        ]
    )
    return "\n".join(lines)


def _asset_root() -> Path:
    return Path(__file__).resolve().parent.parent


def render_guide(provider_id: str | None = None) -> str:
    text = (_asset_root() / "docs" / "INTEGRATIONS.md").read_text(encoding="utf-8")
    if provider_id is None:
        return text.rstrip()
    heading = {"codex": "Codex", "claude": "Claude", "gemini": "Gemini", "grok": "Grok"}[provider_id]
    sections = text.split("\n## ")
    intro = sections[0].rstrip()
    selected = next((item for item in sections[1:] if item.startswith(heading + "\n")), None)
    troubleshooting = next((item for item in sections[1:] if item.startswith("Troubleshooting\n")), None)
    if selected is None or troubleshooting is None:
        raise IntegrationError("Integration guide sections are malformed.")
    return f"{intro}\n\n## {selected.rstrip()}\n\n## {troubleshooting.rstrip()}"


def render_prompt(name: str, provider_id: str | None = None) -> str:
    if name not in PROMPT_NAMES:
        raise IntegrationError(f"Unknown integration prompt: {name}.")
    text = (_asset_root() / "prompts" / f"{name}.md").read_text(encoding="utf-8")
    return text.replace("{{provider}}", provider_id or "<codex|claude|gemini|grok>").rstrip()


def render_skills() -> str:
    return "\n".join(
        ["P18.1 checked-in integration skills", *[f"- {item}: ./ai skill show {item}" for item in INTEGRATION_SKILLS]]
    )


def _exit_for(outcome: str) -> int:
    if outcome == "POLICY_STOP":
        return EXIT_POLICY_STOP
    if outcome == "NOT_READY":
        return EXIT_NOT_READY
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Inspect and use Workbench provider integrations.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    doctor = subparsers.add_parser("doctor")
    doctor.add_argument("provider", nargs="?", choices=PROVIDERS)
    doctor.add_argument("--json", action="store_true")
    discover = subparsers.add_parser("discover")
    discover.add_argument("provider", nargs="?", choices=PROVIDERS)
    discover.add_argument("--json", action="store_true")
    onboard = subparsers.add_parser("onboard")
    onboard.add_argument("provider")
    onboard.add_argument("--json", action="store_true")
    pack = subparsers.add_parser("pack")
    pack_commands = pack.add_subparsers(dest="pack_command", required=True)
    pack_export = pack_commands.add_parser("export")
    pack_export.add_argument("provider", choices=PROVIDERS)
    pack_validate = pack_commands.add_parser("validate")
    pack_validate.add_argument("input")
    guide = subparsers.add_parser("guide")
    guide.add_argument("provider", nargs="?", choices=PROVIDERS)
    prompt = subparsers.add_parser("prompt")
    prompt.add_argument("workflow", choices=PROMPT_NAMES)
    prompt.add_argument("provider", nargs="?", choices=PROVIDERS)
    subparsers.add_parser("skills")
    args = parser.parse_args(argv)
    try:
        if args.command == "doctor":
            report = build_report(_asset_root(), args.provider)
            print(json.dumps(report, ensure_ascii=False, sort_keys=True, separators=(",", ":")) if args.json else render_report(report))
            return _exit_for(report["outcome"])
        if args.command == "discover":
            report = build_discovery_report(_asset_root(), args.provider)
            print(_canonical_json(report) if args.json else render_discovery(report))
            return _exit_for(report["outcome"])
        if args.command == "onboard":
            report = build_onboarding_report(args.provider, _asset_root())
            print(_canonical_json(report) if args.json else render_onboarding(report))
            return _exit_for(report["outcome"])
        if args.command == "pack":
            if args.pack_command == "export":
                print(_canonical_json(build_portable_pack(args.provider)))
                return EXIT_OK
            validation = build_pack_input_validation_result(args.input)
            print(_canonical_json(validation))
            return _exit_for(validation["outcome"])
        if args.command == "guide":
            print(render_guide(args.provider))
        elif args.command == "prompt":
            print(render_prompt(args.workflow, args.provider))
        else:
            print(render_skills())
        return EXIT_OK
    except (IntegrationError, OSError, UnicodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_INVALID_INPUT


if __name__ == "__main__":
    raise SystemExit(main())
