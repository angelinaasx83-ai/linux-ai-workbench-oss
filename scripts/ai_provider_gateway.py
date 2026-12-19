#!/usr/bin/env python3
"""Canonical provider capability contract and provider-neutral gateway."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any, Protocol

from ai_provider_runtime import (
    ProviderHealthStore,
    ProviderRuntimeConfigurationError,
    public_runtime_resolution,
    validate_provider_health,
)


SCHEMA_VERSION = 1
CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL = "bounded_workflow_proposal"
CAPABILITY_REPOSITORY_ANSWER = "repository_answer"
CAPABILITY_REPOSITORY_PLAN = "repository_plan"
DEFAULT_PROVIDER_ID = "codex"

_IDENTIFIER_PATTERN = re.compile(r"^[a-z][a-z0-9_.-]*$")
_CONTRACT_FIELDS = {
    "schema_version",
    "record_type",
    "provider_id",
    "display_name",
    "capabilities",
    "invocation_mode",
}
_PROBE_FIELDS = {
    "availability",
    "authentication",
    "readiness",
    "executable",
    "version",
    "selected_model",
    "reason",
}
_STATUS_FIELDS = {
    "schema_version",
    "record_type",
    "provider",
    *_PROBE_FIELDS,
    "requested_capability",
    "requested_capability_supported",
}
_INVOCATION_FIELDS = {
    "schema_version",
    "record_type",
    "provider_id",
    "requested_capability",
    "repository_root",
    "prompt",
    "output_schema",
}
_RESPONSE_FIELDS = {
    "schema_version",
    "record_type",
    "provider_id",
    "requested_capability",
    "proposal",
}


class ProviderGatewayError(RuntimeError):
    """Base class for deterministic provider gateway failures."""


class ProviderContractError(ProviderGatewayError, ValueError):
    """Raised when provider capability data is malformed."""


class UnknownProviderError(ProviderContractError):
    """Raised when a provider identifier is not registered."""


class UnsupportedCapabilityError(ProviderGatewayError):
    """Raised when a provider does not declare a requested capability."""


class ProviderUnavailableError(ProviderGatewayError):
    """Raised when the selected provider implementation is unavailable."""


class ProviderNotReadyError(ProviderGatewayError):
    """Raised when the selected provider is not authenticated and ready."""


class ProviderInvocationError(ProviderGatewayError):
    """Raised when a ready provider cannot produce proposal data."""


class ProviderAdapter(Protocol):
    """Neutral interface implemented by each provider adapter."""

    def capability_contract(self) -> dict[str, Any]:
        """Return the adapter's canonical declared capability contract."""

    def probe(self) -> dict[str, Any]:
        """Return availability, authentication, and readiness state."""

    def invoke(self, invocation: dict[str, Any]) -> Any:
        """Return untrusted proposal data for one validated invocation."""


def _require_exact_fields(
    value: dict[str, Any],
    expected: set[str],
    context: str,
) -> None:
    if set(value) != expected:
        raise ProviderContractError(
            f"{context} must contain exactly: {', '.join(sorted(expected))}."
        )


def _validate_identifier(value: Any, context: str) -> str:
    if not isinstance(value, str) or _IDENTIFIER_PATTERN.fullmatch(value) is None:
        raise ProviderContractError(
            f"{context} must match {_IDENTIFIER_PATTERN.pattern}."
        )
    return value


def validate_provider_capability_contract(value: Any) -> dict[str, Any]:
    """Validate and return one canonical provider capability representation."""
    if not isinstance(value, dict):
        raise ProviderContractError("Provider capability contract must be an object.")
    _require_exact_fields(value, _CONTRACT_FIELDS, "Provider capability contract")
    if value["schema_version"] != SCHEMA_VERSION:
        raise ProviderContractError("Unsupported provider capability schema version.")
    if value["record_type"] != "provider_capability_contract":
        raise ProviderContractError("Unsupported provider capability record type.")
    provider_id = _validate_identifier(value["provider_id"], "provider_id")
    display_name = value["display_name"]
    if not isinstance(display_name, str) or not display_name.strip():
        raise ProviderContractError("display_name must be a non-empty string.")
    capabilities = value["capabilities"]
    if (
        not isinstance(capabilities, list)
        or not capabilities
        or any(not isinstance(item, str) for item in capabilities)
    ):
        raise ProviderContractError(
            "capabilities must be a non-empty array of capability identifiers."
        )
    for capability in capabilities:
        _validate_identifier(capability, "capability")
    if capabilities != sorted(set(capabilities)):
        raise ProviderContractError(
            "capabilities must be unique and sorted lexicographically."
        )
    if value["invocation_mode"] not in {"ephemeral_read_only"}:
        raise ProviderContractError("Unsupported provider invocation_mode.")
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": "provider_capability_contract",
        "provider_id": provider_id,
        "display_name": display_name,
        "capabilities": list(capabilities),
        "invocation_mode": value["invocation_mode"],
    }


def serialize_provider_capability_contract(value: Any) -> str:
    """Serialize one validated contract with stable ordering and spacing."""
    contract = validate_provider_capability_contract(value)
    return json.dumps(contract, sort_keys=True, separators=(",", ":"))


def _validate_probe(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProviderContractError("Provider probe result must be an object.")
    _require_exact_fields(value, _PROBE_FIELDS, "Provider probe result")
    availability = value["availability"]
    authentication = value["authentication"]
    readiness = value["readiness"]
    if availability not in {"available", "unavailable"}:
        raise ProviderContractError("Invalid provider availability state.")
    if authentication not in {
        "authenticated",
        "not_authenticated",
        "not_checked",
        "not_required",
    }:
        raise ProviderContractError("Invalid provider authentication state.")
    if readiness not in {"ready", "not_ready"}:
        raise ProviderContractError("Invalid provider readiness state.")
    executable = value["executable"]
    version = value["version"]
    selected_model = value["selected_model"]
    reason = value["reason"]
    if executable is not None and (
        not isinstance(executable, str) or not executable
    ):
        raise ProviderContractError("executable must be null or a non-empty string.")
    if version is not None and (not isinstance(version, str) or not version):
        raise ProviderContractError("version must be null or a non-empty string.")
    if selected_model is not None and (
        not isinstance(selected_model, str) or not selected_model
    ):
        raise ProviderContractError("selected_model must be null or a non-empty string.")
    if not isinstance(reason, str) or not reason:
        raise ProviderContractError("Provider probe reason must be a non-empty string.")
    if availability == "unavailable" and (
        executable is not None
        or version is not None
        or authentication not in {"not_checked", "not_required"}
        or readiness != "not_ready"
    ):
        raise ProviderContractError("Unavailable provider probe state is inconsistent.")
    if availability == "available" and executable is None:
        raise ProviderContractError("Available provider probe must identify its executable.")
    if readiness == "ready" and (
        availability != "available"
        or authentication not in {"authenticated", "not_required"}
        or version is None
    ):
        raise ProviderContractError("Ready provider probe state is inconsistent.")
    return dict(value)


def validate_provider_status(value: Any) -> dict[str, Any]:
    """Validate a canonical runtime status record."""
    if not isinstance(value, dict):
        raise ProviderContractError("Provider status must be an object.")
    _require_exact_fields(value, _STATUS_FIELDS, "Provider status")
    if value["schema_version"] != SCHEMA_VERSION:
        raise ProviderContractError("Unsupported provider status schema version.")
    if value["record_type"] != "provider_status":
        raise ProviderContractError("Unsupported provider status record type.")
    contract = validate_provider_capability_contract(value["provider"])
    probe = _validate_probe({field: value[field] for field in _PROBE_FIELDS})
    requested = value["requested_capability"]
    supported = value["requested_capability_supported"]
    if requested is None:
        if supported is not None:
            raise ProviderContractError(
                "requested_capability_supported must be null when no capability is requested."
            )
    else:
        _validate_identifier(requested, "requested_capability")
        if not isinstance(supported, bool):
            raise ProviderContractError(
                "requested_capability_supported must be boolean for a capability request."
            )
        if supported != (requested in contract["capabilities"]):
            raise ProviderContractError("Requested capability support state is inconsistent.")
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": "provider_status",
        "provider": contract,
        **probe,
        "requested_capability": requested,
        "requested_capability_supported": supported,
    }


def serialize_provider_status(value: Any) -> str:
    """Serialize one validated provider status record deterministically."""
    status = validate_provider_status(value)
    return json.dumps(status, sort_keys=True, separators=(",", ":"))


def validate_provider_invocation(value: Any) -> dict[str, Any]:
    """Validate one neutral request for untrusted provider proposal data."""
    if not isinstance(value, dict):
        raise ProviderContractError("Provider invocation must be an object.")
    _require_exact_fields(value, _INVOCATION_FIELDS, "Provider invocation")
    if value["schema_version"] != SCHEMA_VERSION:
        raise ProviderContractError("Unsupported provider invocation schema version.")
    if value["record_type"] != "provider_invocation":
        raise ProviderContractError("Unsupported provider invocation record type.")
    provider_id = _validate_identifier(value["provider_id"], "provider_id")
    capability = _validate_identifier(
        value["requested_capability"],
        "requested_capability",
    )
    repository_root = value["repository_root"]
    prompt = value["prompt"]
    output_schema = value["output_schema"]
    if not isinstance(repository_root, str) or not repository_root:
        raise ProviderContractError("repository_root must be a non-empty string.")
    if not Path(repository_root).is_absolute():
        raise ProviderContractError("repository_root must be absolute.")
    if not isinstance(prompt, str) or not prompt:
        raise ProviderContractError("prompt must be a non-empty string.")
    if not isinstance(output_schema, dict):
        raise ProviderContractError("output_schema must be an object.")
    try:
        normalized_schema = json.loads(
            json.dumps(output_schema, sort_keys=True, allow_nan=False)
        )
    except (TypeError, ValueError) as exc:
        raise ProviderContractError("output_schema must contain JSON data.") from exc
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": "provider_invocation",
        "provider_id": provider_id,
        "requested_capability": capability,
        "repository_root": repository_root,
        "prompt": prompt,
        "output_schema": normalized_schema,
    }


def make_provider_invocation(
    *,
    provider_id: str,
    requested_capability: str,
    repository_root: Path,
    prompt: str,
    output_schema: dict[str, Any],
) -> dict[str, Any]:
    """Construct and validate one canonical neutral provider invocation."""
    return validate_provider_invocation(
        {
            "schema_version": SCHEMA_VERSION,
            "record_type": "provider_invocation",
            "provider_id": provider_id,
            "requested_capability": requested_capability,
            "repository_root": str(repository_root.resolve()),
            "prompt": prompt,
            "output_schema": output_schema,
        }
    )


def serialize_provider_invocation(value: Any) -> str:
    """Serialize one validated neutral invocation deterministically."""
    invocation = validate_provider_invocation(value)
    return json.dumps(invocation, sort_keys=True, separators=(",", ":"))


def validate_provider_response(value: Any) -> dict[str, Any]:
    """Validate the neutral envelope without trusting proposal semantics."""
    if not isinstance(value, dict):
        raise ProviderContractError("Provider response must be an object.")
    _require_exact_fields(value, _RESPONSE_FIELDS, "Provider response")
    if value["schema_version"] != SCHEMA_VERSION:
        raise ProviderContractError("Unsupported provider response schema version.")
    if value["record_type"] != "provider_response":
        raise ProviderContractError("Unsupported provider response record type.")
    provider_id = _validate_identifier(value["provider_id"], "provider_id")
    capability = _validate_identifier(
        value["requested_capability"],
        "requested_capability",
    )
    try:
        proposal = json.loads(
            json.dumps(value["proposal"], sort_keys=True, allow_nan=False)
        )
    except (TypeError, ValueError) as exc:
        raise ProviderContractError("Provider proposal must contain JSON data.") from exc
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": "provider_response",
        "provider_id": provider_id,
        "requested_capability": capability,
        "proposal": proposal,
    }


def serialize_provider_response(value: Any) -> str:
    """Serialize one validated neutral response envelope deterministically."""
    response = validate_provider_response(value)
    return json.dumps(response, sort_keys=True, separators=(",", ":"))


class ProviderGateway:
    """Validate, discover, probe, and invoke registered provider adapters."""

    def __init__(
        self,
        adapters: list[ProviderAdapter],
        *,
        health_store: ProviderHealthStore | None = None,
    ) -> None:
        self._adapters: dict[str, ProviderAdapter] = {}
        self._contracts: dict[str, dict[str, Any]] = {}
        self._health_store = health_store
        self._health: dict[str, dict[str, Any]] = {}
        for adapter in adapters:
            contract = validate_provider_capability_contract(
                adapter.capability_contract()
            )
            provider_id = contract["provider_id"]
            if provider_id in self._adapters:
                raise ProviderContractError(
                    f"Duplicate provider registration: {provider_id}."
                )
            self._adapters[provider_id] = adapter
            self._contracts[provider_id] = contract

    def _runtime_configuration(self, provider_id: str) -> dict[str, Any]:
        resolver = getattr(self._adapters[provider_id], "runtime_configuration", None)
        if not callable(resolver):
            return {
                "configured": False,
                "source": "adapter_managed",
                "reference_kind": None,
                "resolution_reason": "not_exposed",
            }
        try:
            return public_runtime_resolution(resolver())
        except (OSError, ValueError) as exc:
            raise ProviderContractError(
                f"Invalid runtime configuration for provider {provider_id}."
            ) from exc

    def _load_health(self, provider_id: str) -> dict[str, Any] | None:
        if provider_id in self._health:
            return self._health[provider_id]
        if self._health_store is None:
            return None
        try:
            entry = self._health_store.load().get(provider_id)
        except ProviderRuntimeConfigurationError as exc:
            raise ProviderContractError("Persisted provider health is invalid.") from exc
        if entry is not None:
            self._health[provider_id] = entry
        return entry

    def _observe_health(
        self,
        provider_id: str,
        health_state: str,
        reasons: list[str],
    ) -> None:
        entry = {"health_state": health_state, "reasons": sorted(set(reasons))}
        self._health[provider_id] = entry
        if self._health_store is not None:
            try:
                self._health_store.record(provider_id, health_state, entry["reasons"])
            except ProviderRuntimeConfigurationError as exc:
                raise ProviderContractError("Unable to persist provider health.") from exc

    def _observe_probe(self, provider_id: str, probe: dict[str, Any]) -> None:
        if probe["readiness"] == "ready":
            self._observe_health(provider_id, "READY", ["readiness_probe_succeeded"])
        elif probe["reason"] in {"readiness_probe_timeout", "version_probe_timeout"}:
            self._observe_health(provider_id, "DEGRADED", [probe["reason"]])
        else:
            self._observe_health(provider_id, "NOT_READY", [probe["reason"]])

    def health(
        self,
        provider_id: str,
        *,
        refresh: bool = False,
    ) -> dict[str, Any]:
        """Return current bounded health, probing only when absent or refreshed."""
        contract = self.capability_contract(provider_id)
        status: dict[str, Any] | None = None
        entry = None if refresh else self._load_health(provider_id)
        if entry is None:
            status = self.status(provider_id)
            entry = self._load_health(provider_id)
        assert entry is not None
        if status is None and entry["health_state"] != "DEGRADED":
            # Current non-degraded state is still factual, but no duplicate probe
            # is needed merely to inspect the bounded persisted observation.
            status = None
        return validate_provider_health(
            {
                "schema_version": SCHEMA_VERSION,
                "record_type": "provider_runtime_health",
                "provider_id": contract["provider_id"],
                "health_state": entry["health_state"],
                "reasons": entry["reasons"],
                "runtime_configuration": self._runtime_configuration(provider_id),
                "provider_status": status,
            }
        )

    def provider_ids(self) -> tuple[str, ...]:
        """Return registered provider identifiers in deterministic order."""
        return tuple(sorted(self._adapters))

    def capability_contract(self, provider_id: str) -> dict[str, Any]:
        """Return one validated registered provider contract."""
        _validate_identifier(provider_id, "provider_id")
        if provider_id not in self._contracts:
            raise UnknownProviderError(f"Unknown provider: {provider_id}.")
        return json.loads(serialize_provider_capability_contract(self._contracts[provider_id]))

    def status(
        self,
        provider_id: str,
        *,
        requested_capability: str | None = None,
    ) -> dict[str, Any]:
        """Return canonical status with runtime and requested-support states."""
        contract = self.capability_contract(provider_id)
        if requested_capability is not None:
            _validate_identifier(requested_capability, "requested_capability")
        probe = _validate_probe(self._adapters[provider_id].probe())
        self._observe_probe(provider_id, probe)
        status = {
            "schema_version": SCHEMA_VERSION,
            "record_type": "provider_status",
            "provider": contract,
            **probe,
            "requested_capability": requested_capability,
            "requested_capability_supported": (
                None
                if requested_capability is None
                else requested_capability in contract["capabilities"]
            ),
        }
        return validate_provider_status(status)

    def invoke(self, value: Any) -> dict[str, Any]:
        """Invoke a ready adapter and return untrusted data in a neutral envelope."""
        invocation = validate_provider_invocation(value)
        provider_id = invocation["provider_id"]
        contract = self.capability_contract(provider_id)
        capability = invocation["requested_capability"]
        if capability not in contract["capabilities"]:
            raise UnsupportedCapabilityError(
                f"Provider {provider_id} does not support capability {capability}."
            )
        status = self.status(
            provider_id,
            requested_capability=capability,
        )
        if status["availability"] != "available":
            raise ProviderUnavailableError(
                f"Provider {provider_id} is unavailable."
            )
        if status["readiness"] != "ready":
            raise ProviderNotReadyError(
                f"Provider {provider_id} is not authenticated and ready."
            )
        try:
            proposal = self._adapters[provider_id].invoke(invocation)
        except Exception as exc:
            from ai_provider_process import ProviderProcessTimeoutError

            if isinstance(exc, ProviderProcessTimeoutError):
                self._observe_health(
                    provider_id,
                    "DEGRADED",
                    ["provider_invocation_timeout"],
                )
            raise
        self._observe_health(provider_id, "READY", ["provider_invocation_succeeded"])
        return validate_provider_response(
            {
                "schema_version": SCHEMA_VERSION,
                "record_type": "provider_response",
                "provider_id": provider_id,
                "requested_capability": capability,
                "proposal": proposal,
            }
        )

    def route_and_invoke(self, value: Any, routing_policy: Any) -> dict[str, Any]:
        """Select exactly one eligible provider, then invoke only that provider."""
        from ai_provider_routing import select_provider

        invocation = validate_provider_invocation(value)
        if invocation["provider_id"] != "auto":
            raise ProviderContractError("Auto routing requires provider_id auto.")
        provider_id, decision = select_provider(
            self,
            requested_capability=invocation["requested_capability"],
            routing_policy=routing_policy,
        )
        selected_invocation = {**invocation, "provider_id": provider_id}
        response = self.invoke(selected_invocation)
        return {**response, "routing": decision}


def default_provider_gateway(
    *,
    health_store: ProviderHealthStore | None = None,
) -> ProviderGateway:
    """Discover the provider implementations shipped by this repository."""
    from ai_provider_claude import ClaudeProviderAdapter
    from ai_provider_codex import CodexProviderAdapter
    from ai_provider_gemini import GeminiProviderAdapter
    from ai_provider_ollama import OllamaProviderAdapter

    return ProviderGateway(
        [
            CodexProviderAdapter(),
            ClaudeProviderAdapter(),
            GeminiProviderAdapter(),
            OllamaProviderAdapter(),
        ],
        health_store=health_store,
    )


def _status_exit_code(status: dict[str, Any]) -> int:
    if status["availability"] != "available" or status["readiness"] != "ready":
        return 1
    if status["requested_capability_supported"] is False:
        return 1
    return 0


def _render_status(status: dict[str, Any]) -> str:
    contract = status["provider"]
    provider_label = contract["display_name"]
    if provider_label.endswith(" CLI"):
        provider_label = provider_label[: -len(" CLI")]
    lines = [
        "Linux AI Workbench provider status",
        f"Provider: {contract['display_name']}",
        "Scope: optional; required only for ./ai agent ... commands",
    ]
    if status["availability"] == "unavailable":
        if status["authentication"] == "not_required":
            lines.extend(["Local API: UNAVAILABLE", "Authentication: NOT REQUIRED"])
        else:
            lines.extend(["CLI: NOT FOUND", "Authentication: NOT CHECKED"])
    else:
        lines.extend(["CLI: FOUND", f"Path: {status['executable']}"])
        if status["version"] is None:
            lines.append("Version: UNAVAILABLE")
        else:
            lines.append(f"Version: {status['version']}")
        authentication = {
            "authenticated": "AUTHENTICATED",
            "not_authenticated": "NOT AUTHENTICATED",
            "not_checked": "NOT CHECKED",
            "not_required": "NOT REQUIRED",
        }[status["authentication"]]
        lines.append(f"Authentication: {authentication}")
    if status["selected_model"] is not None:
        lines.append(f"Selected model: {status['selected_model']}")
    lines.append(
        "Declared capabilities: " + ", ".join(contract["capabilities"])
    )
    if status["requested_capability"] is not None:
        support = "SUPPORTED" if status["requested_capability_supported"] else "UNSUPPORTED"
        lines.append(
            f"Requested capability: {status['requested_capability']} ({support})"
        )
    if contract["invocation_mode"] == "ephemeral_read_only":
        lines.append("Planning boundary: ephemeral, sandbox read-only")
    if status["requested_capability_supported"] is False:
        lines.append("NOT READY: Requested provider capability is unsupported.")
    elif status["reason"] == "provider_unavailable":
        lines.append(f"NOT READY: {contract['display_name']} is unavailable.")
    elif status["reason"] == "version_check_failed":
        lines.append(f"NOT READY: {provider_label} version check failed.")
    elif status["reason"] == "authentication_check_failed":
        lines.append(
            f"NOT READY: {provider_label} authentication check failed."
        )
    elif status["reason"] == "model_not_present":
        lines.append("NOT READY: Selected Ollama model is not present locally.")
    elif status["readiness"] == "ready":
        readiness = (
            "available locally"
            if status["authentication"] == "not_required"
            else "available and authenticated"
        )
        lines.append(
            f"READY: {provider_label} provider is {readiness}."
        )
    else:
        lines.append("NOT READY: Provider is not authenticated and ready.")
    return "\n".join(lines) + "\n"


def _error_record(exc: Exception) -> str:
    return json.dumps(
        {
            "schema_version": SCHEMA_VERSION,
            "record_type": "provider_gateway_error",
            "exception_type": type(exc).__name__,
            "message": str(exc),
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    subparsers = parser.add_subparsers(dest="command", required=True)
    status_parser = subparsers.add_parser("status")
    status_parser.add_argument("provider_id", nargs="?", default=DEFAULT_PROVIDER_ID)
    status_parser.add_argument("--capability")
    status_parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    try:
        status = default_provider_gateway().status(
            args.provider_id,
            requested_capability=args.capability,
        )
    except ProviderContractError as exc:
        print(_error_record(exc), file=sys.stderr)
        return 2

    if args.json:
        print(serialize_provider_status(status))
    else:
        print(_render_status(status), end="")
    return _status_exit_code(status)


if __name__ == "__main__":
    raise SystemExit(main())
