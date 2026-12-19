#!/usr/bin/env python3
"""Provider-neutral proposal-only coding-agent runtime contract."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Protocol

from ai_provider_gateway import (
    ProviderContractError,
    ProviderGateway,
    ProviderGatewayError,
    ProviderInvocationError,
    ProviderNotReadyError,
    ProviderUnavailableError,
    UnknownProviderError,
    UnsupportedCapabilityError,
    make_provider_invocation,
    validate_provider_response,
    validate_provider_status,
)
from ai_provider_runtime import ProviderHealthStore, default_provider_health_store


SCHEMA_VERSION = 1
REQUEST_RECORD_TYPE = "coding_agent_runtime_request"
PROFILE_RECORD_TYPE = "coding_agent_runtime_profile"
PROBE_RECORD_TYPE = "coding_agent_runtime_probe"
RESULT_RECORD_TYPE = "coding_agent_runtime_result"
MAX_PROMPT_BYTES = 64 * 1024
MAX_ALLOWED_PATHS = 8
MAX_DIAGNOSTIC_CHARS = 256
HEX_DIGEST = re.compile(r"\A[0-9a-f]{64}\Z")
PROVIDER_ID = re.compile(r"\A[a-z][a-z0-9_.-]*\Z")
RUNTIME_CONFIGURATION = {
    "claude": {"runtime_kind": "claude_cli", "tool_support": True},
    "codex": {"runtime_kind": "codex_cli", "tool_support": False},
    "gemini": {"runtime_kind": "gemini_cli", "tool_support": True},
    "grok": {"runtime_kind": "grok_command", "tool_support": False},
}

REQUEST_FIELDS = {
    "schema_version",
    "record_type",
    "provider_id",
    "requested_capability",
    "repository_root",
    "prompt",
    "output_schema",
    "context_digest",
    "input_artifact_digest",
    "authority",
}
AUTHORITY_FIELDS = {
    "mode",
    "allowed_paths",
    "mutation_authorized",
    "execution_authorized",
}
PROFILE_FIELDS = {
    "schema_version",
    "record_type",
    "provider_id",
    "display_name",
    "runtime_kind",
    "invocation_mode",
    "supported_contributions",
    "planning",
    "repository_editing",
    "structured_output",
    "session_continuation",
    "provider_session_identity",
    "tool_support",
    "review",
    "large_context_analysis",
    "ui_browser_work",
    "usage_reporting",
    "cost_reporting",
    "capability_source",
}
PROBE_FIELDS = {
    "schema_version",
    "record_type",
    "provider_id",
    "runtime_kind",
    "provider_status",
    "session_continuation_supported",
    "usage_reporting_available",
    "cost_reporting_available",
}
RESULT_FIELDS = {
    "schema_version",
    "record_type",
    "provider",
    "requested_capability",
    "status",
    "provider_session",
    "elapsed_ms",
    "usage",
    "cost",
    "diagnostics",
    "context_digest",
    "input_artifact_digest",
    "output_artifact_digest",
    "authority",
    "proposal",
}
PROVIDER_FIELDS = {
    "provider_id",
    "display_name",
    "runtime_kind",
    "runtime_version",
    "model_id",
}
SESSION_FIELDS = {"available", "session_id", "continuation_supported"}
USAGE_FIELDS = {"available", "input_tokens", "output_tokens", "total_tokens"}
COST_FIELDS = {"available", "amount", "currency"}
DIAGNOSTIC_FIELDS = {"available", "category", "message"}


class CodingAgentRuntimeError(RuntimeError):
    """Base error for runtime contract and adapter failures."""


class RuntimeContractError(CodingAgentRuntimeError, ValueError):
    """Raised when a runtime artifact violates the canonical contract."""


class RuntimeContinuationUnavailable(CodingAgentRuntimeError):
    """Raised when continuation is requested from an ephemeral runtime."""


class CodingAgentRuntimeAdapter(Protocol):
    """Provider-neutral logical contract implemented by coding runtimes."""

    def capability_profile(self) -> dict[str, Any]: ...

    def probe(self) -> dict[str, Any]: ...

    def start(self, request: Any) -> dict[str, Any]: ...

    def continue_contribution(self, session_id: str, prompt: str) -> dict[str, Any]: ...

    def collect(self, result: Any) -> dict[str, Any]: ...


def _exact(value: dict[str, Any], fields: set[str], label: str) -> None:
    if set(value) != fields:
        raise RuntimeContractError(
            f"{label} must contain exactly: {', '.join(sorted(fields))}."
        )


def _canonical(value: Any, label: str = "value") -> Any:
    try:
        return json.loads(
            json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False)
        )
    except (TypeError, ValueError) as exc:
        raise RuntimeContractError(f"{label} must contain JSON data.") from exc


def _digest(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or PROVIDER_ID.fullmatch(value) is None:
        raise RuntimeContractError(f"{label} must be a canonical identifier.")
    return value


def _hex_digest(value: Any, label: str) -> str:
    if not isinstance(value, str) or HEX_DIGEST.fullmatch(value) is None:
        raise RuntimeContractError(f"{label} must be a lowercase SHA-256 digest.")
    return value


def _allowed_path(value: Any) -> str:
    if not isinstance(value, str) or not value or "\0" in value or "\\" in value:
        raise RuntimeContractError("allowed_paths entries must be safe relative paths.")
    path = PurePosixPath(value)
    if path.is_absolute() or path.as_posix() != value or any(
        part in {"", ".", ".."} for part in value.split("/")
    ):
        raise RuntimeContractError("allowed_paths entries must be canonical relative paths.")
    return value


def validate_authority(value: Any) -> dict[str, Any]:
    """Validate the immutable proposal-only Workbench authority boundary."""
    if not isinstance(value, dict):
        raise RuntimeContractError("authority must be an object.")
    _exact(value, AUTHORITY_FIELDS, "authority")
    if value["mode"] != "proposal_only":
        raise RuntimeContractError("authority.mode must equal proposal_only.")
    paths = value["allowed_paths"]
    if not isinstance(paths, list) or len(paths) > MAX_ALLOWED_PATHS:
        raise RuntimeContractError("authority.allowed_paths must contain at most 8 paths.")
    normalized = [_allowed_path(item) for item in paths]
    if normalized != sorted(set(normalized)):
        raise RuntimeContractError("authority.allowed_paths must be unique and sorted.")
    if value["mutation_authorized"] is not False:
        raise RuntimeContractError("Coding runtime mutation authority must remain false.")
    if value["execution_authorized"] is not False:
        raise RuntimeContractError("Coding runtime execution authority must remain false.")
    return {
        "mode": "proposal_only",
        "allowed_paths": normalized,
        "mutation_authorized": False,
        "execution_authorized": False,
    }


def validate_runtime_request(value: Any) -> dict[str, Any]:
    """Validate one grounded bounded request for a coding-agent contribution."""
    if not isinstance(value, dict):
        raise RuntimeContractError("Runtime request must be an object.")
    _exact(value, REQUEST_FIELDS, "Runtime request")
    if value["schema_version"] != SCHEMA_VERSION:
        raise RuntimeContractError("Unsupported runtime request schema version.")
    if value["record_type"] != REQUEST_RECORD_TYPE:
        raise RuntimeContractError("Unsupported runtime request record type.")
    provider_id = _identifier(value["provider_id"], "provider_id")
    capability = _identifier(value["requested_capability"], "requested_capability")
    root = value["repository_root"]
    if not isinstance(root, str) or not root or not Path(root).is_absolute():
        raise RuntimeContractError("repository_root must be an absolute path.")
    prompt = value["prompt"]
    if not isinstance(prompt, str) or not prompt or len(prompt.encode("utf-8")) > MAX_PROMPT_BYTES:
        raise RuntimeContractError("prompt must contain 1-65536 UTF-8 bytes.")
    if not isinstance(value["output_schema"], dict):
        raise RuntimeContractError("output_schema must be an object.")
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": REQUEST_RECORD_TYPE,
        "provider_id": provider_id,
        "requested_capability": capability,
        "repository_root": root,
        "prompt": prompt,
        "output_schema": _canonical(value["output_schema"], "output_schema"),
        "context_digest": _hex_digest(value["context_digest"], "context_digest"),
        "input_artifact_digest": _hex_digest(
            value["input_artifact_digest"], "input_artifact_digest"
        ),
        "authority": validate_authority(value["authority"]),
    }


def validate_runtime_profile(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RuntimeContractError("Runtime profile must be an object.")
    _exact(value, PROFILE_FIELDS, "Runtime profile")
    if value["schema_version"] != SCHEMA_VERSION or value["record_type"] != PROFILE_RECORD_TYPE:
        raise RuntimeContractError("Unsupported runtime profile contract.")
    if not isinstance(value["display_name"], str) or not value["display_name"]:
        raise RuntimeContractError("display_name must be non-empty.")
    provider_id = _identifier(value["provider_id"], "provider_id")
    configuration = RUNTIME_CONFIGURATION.get(provider_id)
    if (
        configuration is None
        or value["runtime_kind"] != configuration["runtime_kind"]
        or value["invocation_mode"] != "ephemeral_read_only"
    ):
        raise RuntimeContractError("Unsupported coding-agent runtime mode.")
    contributions = value["supported_contributions"]
    if (
        not isinstance(contributions, list)
        or not contributions
        or any(not isinstance(item, str) for item in contributions)
        or contributions != sorted(set(contributions))
    ):
        raise RuntimeContractError("supported_contributions must be unique and sorted.")
    for contribution in contributions:
        _identifier(contribution, "supported_contribution")
    boolean_fields = {
        "planning", "repository_editing", "structured_output",
        "session_continuation", "provider_session_identity", "tool_support",
        "review", "ui_browser_work", "usage_reporting", "cost_reporting",
    }
    if any(not isinstance(value[field], bool) for field in boolean_fields):
        raise RuntimeContractError("Runtime capability flags must be boolean.")
    if value["large_context_analysis"] not in {"not_benchmarked", "benchmarked"}:
        raise RuntimeContractError("Invalid large_context_analysis evidence state.")
    if value["capability_source"] != "live_provider_contract":
        raise RuntimeContractError("Invalid capability_source.")
    return _canonical(value)


def validate_runtime_probe(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RuntimeContractError("Runtime probe must be an object.")
    _exact(value, PROBE_FIELDS, "Runtime probe")
    if value["schema_version"] != SCHEMA_VERSION or value["record_type"] != PROBE_RECORD_TYPE:
        raise RuntimeContractError("Unsupported runtime probe contract.")
    provider_id = _identifier(value["provider_id"], "provider_id")
    configuration = RUNTIME_CONFIGURATION.get(provider_id)
    if configuration is None or value["runtime_kind"] != configuration["runtime_kind"]:
        raise RuntimeContractError("Unsupported runtime_kind.")
    try:
        status = validate_provider_status(value["provider_status"])
    except ProviderContractError as exc:
        raise RuntimeContractError("Malformed provider status in runtime probe.") from exc
    if status["provider"]["provider_id"] != provider_id:
        raise RuntimeContractError("Runtime probe provider linkage mismatch.")
    for field in (
        "session_continuation_supported",
        "usage_reporting_available",
        "cost_reporting_available",
    ):
        if value[field] is not False:
            raise RuntimeContractError(f"Runtime {field} must remain factually false.")
    return {**value, "provider_status": status}


def _validate_availability(value: Any, fields: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise RuntimeContractError(f"{label} must be an object.")
    _exact(value, fields, label)
    if not isinstance(value["available"], bool):
        raise RuntimeContractError(f"{label}.available must be boolean.")
    return dict(value)


def validate_runtime_result(value: Any) -> dict[str, Any]:
    """Validate collected evidence suitable for later Fusion feedback."""
    if not isinstance(value, dict):
        raise RuntimeContractError("Runtime result must be an object.")
    _exact(value, RESULT_FIELDS, "Runtime result")
    if value["schema_version"] != SCHEMA_VERSION or value["record_type"] != RESULT_RECORD_TYPE:
        raise RuntimeContractError("Unsupported runtime result contract.")
    provider = value["provider"]
    if not isinstance(provider, dict):
        raise RuntimeContractError("provider must be an object.")
    _exact(provider, PROVIDER_FIELDS, "provider")
    provider_id = _identifier(provider["provider_id"], "provider.provider_id")
    configuration = RUNTIME_CONFIGURATION.get(provider_id)
    if configuration is None or provider["runtime_kind"] != configuration["runtime_kind"]:
        raise RuntimeContractError("provider.runtime_kind does not match provider identity.")
    for field in ("display_name",):
        if not isinstance(provider[field], str) or not provider[field]:
            raise RuntimeContractError(f"provider.{field} must be non-empty.")
    for field in ("runtime_version", "model_id"):
        if provider[field] is not None and (
            not isinstance(provider[field], str) or not provider[field]
        ):
            raise RuntimeContractError(f"provider.{field} must be null or non-empty.")
    _identifier(value["requested_capability"], "requested_capability")
    if value["status"] not in {"succeeded", "failed"}:
        raise RuntimeContractError("Invalid runtime result status.")
    session = _validate_availability(value["provider_session"], SESSION_FIELDS, "provider_session")
    usage = _validate_availability(value["usage"], USAGE_FIELDS, "usage")
    cost = _validate_availability(value["cost"], COST_FIELDS, "cost")
    diagnostics = _validate_availability(value["diagnostics"], DIAGNOSTIC_FIELDS, "diagnostics")
    if session != {"available": False, "session_id": None, "continuation_supported": False}:
        raise RuntimeContractError("Ephemeral runtime must report no provider session.")
    if usage != {
        "available": False,
        "input_tokens": None,
        "output_tokens": None,
        "total_tokens": None,
    }:
        raise RuntimeContractError("Runtime usage must remain unavailable and null.")
    if cost != {"available": False, "amount": None, "currency": None}:
        raise RuntimeContractError("Runtime cost must remain unavailable and null.")
    if not isinstance(value["elapsed_ms"], int) or isinstance(value["elapsed_ms"], bool) or value["elapsed_ms"] < 0:
        raise RuntimeContractError("elapsed_ms must be a non-negative integer.")
    context_digest = _hex_digest(value["context_digest"], "context_digest")
    input_digest = _hex_digest(value["input_artifact_digest"], "input_artifact_digest")
    output_digest = value["output_artifact_digest"]
    proposal = _canonical(value["proposal"], "proposal")
    if value["status"] == "succeeded":
        if diagnostics != {"available": False, "category": None, "message": None}:
            raise RuntimeContractError("Successful runtime result cannot contain diagnostics.")
        if output_digest != _digest(proposal):
            raise RuntimeContractError("Runtime output artifact digest mismatch.")
    else:
        if proposal is not None or output_digest is not None:
            raise RuntimeContractError("Failed runtime result cannot claim proposal output.")
        if diagnostics["available"] is not True:
            raise RuntimeContractError("Failed runtime result requires diagnostics.")
        if (
            not isinstance(diagnostics["category"], str)
            or not diagnostics["category"]
            or not isinstance(diagnostics["message"], str)
            or not diagnostics["message"]
            or len(diagnostics["message"]) > MAX_DIAGNOSTIC_CHARS
            or "\n" in diagnostics["message"]
        ):
            raise RuntimeContractError("Failed runtime diagnostics must be bounded strings.")
    if output_digest is not None:
        _hex_digest(output_digest, "output_artifact_digest")
    return {
        **value,
        "provider": dict(provider),
        "provider_session": session,
        "usage": usage,
        "cost": cost,
        "diagnostics": diagnostics,
        "context_digest": context_digest,
        "input_artifact_digest": input_digest,
        "authority": validate_authority(value["authority"]),
        "proposal": proposal,
    }


def serialize_runtime_artifact(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _bounded_diagnostic(exc: BaseException) -> str:
    text = str(exc).splitlines()[0].strip() if str(exc) else exc.__class__.__name__
    return text[:MAX_DIAGNOSTIC_CHARS]


def default_coding_agent_runtime_gateway(
    *,
    health_store: ProviderHealthStore | None = None,
) -> ProviderGateway:
    """Register all implemented coding runtimes in the canonical gateway."""
    from ai_provider_claude import ClaudeProviderAdapter
    from ai_provider_codex import CodexProviderAdapter
    from ai_provider_gemini_cli import GeminiCliProviderAdapter
    from ai_provider_grok import GrokCommandProviderAdapter

    return ProviderGateway(
        [
            CodexProviderAdapter(),
            ClaudeProviderAdapter(),
            GeminiCliProviderAdapter(),
            GrokCommandProviderAdapter(),
        ],
        health_store=health_store,
    )


class GatewayCodingAgentRuntimeAdapter:
    """Compose one registered gateway provider as a proposal-only runtime."""

    def __init__(
        self,
        provider_id: str,
        gateway: ProviderGateway | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if provider_id not in RUNTIME_CONFIGURATION:
            raise UnknownProviderError(f"Unknown coding-agent runtime: {provider_id}.")
        self._provider_id = provider_id
        self._configuration = RUNTIME_CONFIGURATION[provider_id]
        self._gateway = gateway or default_coding_agent_runtime_gateway()
        self._clock = clock

    def capability_profile(self) -> dict[str, Any]:
        contract = self._gateway.capability_contract(self._provider_id)
        capabilities = contract["capabilities"]
        return validate_runtime_profile(
            {
                "schema_version": SCHEMA_VERSION,
                "record_type": PROFILE_RECORD_TYPE,
                "provider_id": self._provider_id,
                "display_name": contract["display_name"],
                "runtime_kind": self._configuration["runtime_kind"],
                "invocation_mode": contract["invocation_mode"],
                "supported_contributions": capabilities,
                "planning": "repository_plan" in capabilities,
                "repository_editing": False,
                "structured_output": True,
                "session_continuation": False,
                "provider_session_identity": False,
                "tool_support": self._configuration["tool_support"],
                "review": False,
                "large_context_analysis": "not_benchmarked",
                "ui_browser_work": False,
                "usage_reporting": False,
                "cost_reporting": False,
                "capability_source": "live_provider_contract",
            }
        )

    def probe(self) -> dict[str, Any]:
        status = self._gateway.status(self._provider_id)
        return validate_runtime_probe(
            {
                "schema_version": SCHEMA_VERSION,
                "record_type": PROBE_RECORD_TYPE,
                "provider_id": self._provider_id,
                "runtime_kind": self._configuration["runtime_kind"],
                "provider_status": status,
                "session_continuation_supported": False,
                "usage_reporting_available": False,
                "cost_reporting_available": False,
            }
        )

    def start(self, request: Any) -> dict[str, Any]:
        request = validate_runtime_request(request)
        if request["provider_id"] != self._provider_id:
            raise UnknownProviderError(
                f"Runtime adapter {self._provider_id} cannot dispatch provider "
                f"{request['provider_id']}."
            )
        started = self._clock()
        status: dict[str, Any] | None = None
        try:
            status = self._gateway.status(
                self._provider_id,
                requested_capability=request["requested_capability"],
            )
            invocation = make_provider_invocation(
                provider_id=self._provider_id,
                requested_capability=request["requested_capability"],
                repository_root=Path(request["repository_root"]),
                prompt=request["prompt"],
                output_schema=request["output_schema"],
            )
            try:
                response = validate_provider_response(self._gateway.invoke(invocation))
            except ProviderContractError as exc:
                raise RuntimeContractError(
                    "Malformed provider response for coding-agent runtime."
                ) from exc
            if (
                response["provider_id"] != request["provider_id"]
                or response["requested_capability"]
                != request["requested_capability"]
            ):
                raise RuntimeContractError(
                    "Provider response linkage does not match runtime request."
                )
        except (
            ProviderContractError,
            ProviderInvocationError,
            ProviderNotReadyError,
            ProviderUnavailableError,
            RuntimeContractError,
            UnsupportedCapabilityError,
        ) as exc:
            return self._failure_result(request, status, started, exc)
        elapsed_ms = max(0, round((self._clock() - started) * 1000))
        proposal = response["proposal"]
        result = {
            "schema_version": SCHEMA_VERSION,
            "record_type": RESULT_RECORD_TYPE,
            "provider": self._provider_facts(status),
            "requested_capability": request["requested_capability"],
            "status": "succeeded",
            "provider_session": {
                "available": False,
                "session_id": None,
                "continuation_supported": False,
            },
            "elapsed_ms": elapsed_ms,
            "usage": {
                "available": False,
                "input_tokens": None,
                "output_tokens": None,
                "total_tokens": None,
            },
            "cost": {"available": False, "amount": None, "currency": None},
            "diagnostics": {"available": False, "category": None, "message": None},
            "context_digest": request["context_digest"],
            "input_artifact_digest": request["input_artifact_digest"],
            "output_artifact_digest": _digest(proposal),
            "authority": request["authority"],
            "proposal": proposal,
        }
        return validate_runtime_result(result)

    def _failure_result(
        self,
        request: dict[str, Any],
        status: dict[str, Any] | None,
        started: float,
        exc: BaseException,
    ) -> dict[str, Any]:
        result = {
            "schema_version": SCHEMA_VERSION,
            "record_type": RESULT_RECORD_TYPE,
            "provider": self._provider_facts(status),
            "requested_capability": request["requested_capability"],
            "status": "failed",
            "provider_session": {
                "available": False,
                "session_id": None,
                "continuation_supported": False,
            },
            "elapsed_ms": max(0, round((self._clock() - started) * 1000)),
            "usage": {
                "available": False,
                "input_tokens": None,
                "output_tokens": None,
                "total_tokens": None,
            },
            "cost": {"available": False, "amount": None, "currency": None},
            "diagnostics": {
                "available": True,
                "category": exc.__class__.__name__,
                "message": _bounded_diagnostic(exc),
            },
            "context_digest": request["context_digest"],
            "input_artifact_digest": request["input_artifact_digest"],
            "output_artifact_digest": None,
            "authority": request["authority"],
            "proposal": None,
        }
        return validate_runtime_result(result)

    def _provider_facts(self, status: dict[str, Any] | None) -> dict[str, Any]:
        contract = self._gateway.capability_contract(self._provider_id)
        return {
            "provider_id": self._provider_id,
            "display_name": contract["display_name"],
            "runtime_kind": self._configuration["runtime_kind"],
            "runtime_version": None if status is None else status["version"],
            "model_id": None if status is None else status["selected_model"],
        }

    def continue_contribution(self, session_id: str, prompt: str) -> dict[str, Any]:
        del session_id, prompt
        raise RuntimeContinuationUnavailable(
            f"{self._provider_id} runtime continuation is unavailable in "
            "ephemeral proposal-only mode."
        )

    def collect(self, result: Any) -> dict[str, Any]:
        return validate_runtime_result(result)


class CodexCodingAgentRuntimeAdapter(GatewayCodingAgentRuntimeAdapter):
    def __init__(
        self,
        gateway: ProviderGateway | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__("codex", gateway, clock=clock)


class ClaudeCodingAgentRuntimeAdapter(GatewayCodingAgentRuntimeAdapter):
    def __init__(
        self,
        gateway: ProviderGateway | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__("claude", gateway, clock=clock)


class GeminiCodingAgentRuntimeAdapter(GatewayCodingAgentRuntimeAdapter):
    def __init__(
        self,
        gateway: ProviderGateway | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__("gemini", gateway, clock=clock)


class GrokCodingAgentRuntimeAdapter(GatewayCodingAgentRuntimeAdapter):
    def __init__(
        self,
        gateway: ProviderGateway | None = None,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        super().__init__("grok", gateway, clock=clock)


RUNTIME_ADAPTERS = {
    "claude": ClaudeCodingAgentRuntimeAdapter,
    "codex": CodexCodingAgentRuntimeAdapter,
    "gemini": GeminiCodingAgentRuntimeAdapter,
    "grok": GrokCodingAgentRuntimeAdapter,
}


def runtime_adapter(
    provider_id: str,
    *,
    health_store: ProviderHealthStore | None = None,
) -> CodingAgentRuntimeAdapter:
    """Return exactly the requested runtime; never route or fall back."""
    adapter_type = RUNTIME_ADAPTERS.get(provider_id)
    if adapter_type is None:
        raise UnknownProviderError(f"Unknown coding-agent runtime: {provider_id}.")
    gateway = (
        None
        if health_store is None
        else default_coding_agent_runtime_gateway(health_store=health_store)
    )
    return adapter_type(gateway)


def _load_json(source: str) -> Any:
    try:
        text = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
        return json.loads(text)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeContractError("Unable to load runtime request JSON.") from exc


def run_cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Provider-neutral coding-agent runtime contract.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in ("profile", "probe"):
        sub = subparsers.add_parser(command)
        sub.add_argument("provider_id", nargs="?", default="codex")
    run = subparsers.add_parser("run")
    run.add_argument("request")
    args = parser.parse_args(argv)
    try:
        if args.command == "profile":
            adapter = runtime_adapter(args.provider_id)
            artifact = adapter.capability_profile()
            code = 0
        elif args.command == "probe":
            adapter = runtime_adapter(
                args.provider_id,
                health_store=default_provider_health_store(),
            )
            artifact = adapter.probe()
            provider_status = artifact["provider_status"]
            code = 0 if provider_status["readiness"] == "ready" else 1
        else:
            request = validate_runtime_request(_load_json(args.request))
            adapter = runtime_adapter(
                request["provider_id"],
                health_store=default_provider_health_store(
                    Path(request["repository_root"])
                ),
            )
            artifact = adapter.start(request)
            code = 0 if artifact["status"] == "succeeded" else 1
        print(serialize_runtime_artifact(artifact))
        return code
    except (CodingAgentRuntimeError, ProviderGatewayError) as exc:
        error = {
            "schema_version": SCHEMA_VERSION,
            "record_type": "coding_agent_runtime_error",
            "category": exc.__class__.__name__,
            "message": _bounded_diagnostic(exc),
        }
        print(serialize_runtime_artifact(error), file=sys.stderr)
        return 2


def main() -> None:
    raise SystemExit(run_cli())


if __name__ == "__main__":
    main()
