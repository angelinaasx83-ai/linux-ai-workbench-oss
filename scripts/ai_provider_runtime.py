#!/usr/bin/env python3
"""Secret-free provider runtime resolution and bounded health persistence."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable, Mapping


SCHEMA_VERSION = 1
CONFIG_RECORD_TYPE = "provider_runtime_configuration"
HEALTH_STATE_RECORD_TYPE = "provider_health_state"
HEALTH_RECORD_TYPE = "provider_runtime_health"
HEALTH_REPORT_TYPE = "provider_runtime_health_report"
CONFIG_RELATIVE_PATH = Path(".workbench/provider-runtime-v1.json")
HEALTH_RELATIVE_PATH = Path(".workbench/provider-health-v1.json")
PROVIDER_IDS = ("claude", "codex", "gemini", "grok", "ollama")
CLI_PROVIDER_IDS = ("claude", "codex", "gemini", "grok")
DEFAULT_EXECUTABLES: dict[str, str | None] = {
    "claude": "claude",
    "codex": "codex",
    "gemini": "gemini",
    "grok": None,
    "ollama": None,
}
HEALTH_STATES = frozenset({"READY", "DEGRADED", "NOT_READY"})
MAX_PROVIDERS = 8
MAX_REASONS = 4
MAX_REASON_CHARS = 128
_IDENTIFIER = re.compile(r"\A[a-z][a-z0-9_.-]*\Z")
_SECRET_MARKERS = (
    "api_key",
    "credential",
    "password",
    "private_key",
    "secret",
    "token",
)


class ProviderRuntimeConfigurationError(ValueError):
    """A runtime configuration or persisted health artifact is invalid."""


def _canonical(value: Any) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ProviderRuntimeConfigurationError(
            "Provider runtime data must contain canonical JSON values."
        ) from exc


def _provider_id(value: Any) -> str:
    if not isinstance(value, str) or _IDENTIFIER.fullmatch(value) is None:
        raise ProviderRuntimeConfigurationError(
            "Provider identifier must be canonical."
        )
    return value


def _safe_reference(value: Any) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or value != value.strip()
        or any(character in value for character in ("\0", "\n", "\r"))
    ):
        raise ProviderRuntimeConfigurationError(
            "Runtime executable or launcher reference must be a non-empty single line."
        )
    return value


def _reject_secret_fields(value: Any) -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            normalized = str(key).lower().replace("-", "_")
            if any(marker in normalized for marker in _SECRET_MARKERS):
                raise ProviderRuntimeConfigurationError(
                    "Provider runtime configuration must not contain credential fields."
                )
            _reject_secret_fields(item)
    elif isinstance(value, list):
        for item in value:
            _reject_secret_fields(item)


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ProviderRuntimeConfigurationError(
                f"Duplicate provider runtime field is not allowed: {key}."
            )
        value[key] = item
    return value


def validate_runtime_configuration(value: Any) -> dict[str, Any]:
    """Validate the optional, secret-free Workbench runtime configuration."""
    if not isinstance(value, dict) or set(value) != {
        "schema_version",
        "record_type",
        "providers",
    }:
        raise ProviderRuntimeConfigurationError(
            "Provider runtime configuration fields are invalid or incomplete."
        )
    _reject_secret_fields(value)
    if (
        value["schema_version"] != SCHEMA_VERSION
        or value["record_type"] != CONFIG_RECORD_TYPE
    ):
        raise ProviderRuntimeConfigurationError(
            "Unsupported provider runtime configuration contract."
        )
    providers = value["providers"]
    if not isinstance(providers, dict) or len(providers) > MAX_PROVIDERS:
        raise ProviderRuntimeConfigurationError(
            "Provider runtime configuration providers must be a bounded object."
        )
    normalized: dict[str, dict[str, str]] = {}
    for provider, item in providers.items():
        provider = _provider_id(provider)
        if provider not in PROVIDER_IDS:
            raise ProviderRuntimeConfigurationError(
                f"Unknown configured provider: {provider}."
            )
        if (
            not isinstance(item, dict)
            or len(item) != 1
            or next(iter(item), None) not in {"executable", "launcher"}
        ):
            raise ProviderRuntimeConfigurationError(
                f"Provider {provider} must configure exactly one executable or launcher reference."
            )
        kind, reference = next(iter(item.items()))
        normalized[provider] = {kind: _safe_reference(reference)}
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": CONFIG_RECORD_TYPE,
        "providers": {key: normalized[key] for key in sorted(normalized)},
    }


def load_runtime_configuration(path: Path) -> dict[str, Any] | None:
    """Load one exact non-symlink configuration file, if present."""
    if path.is_symlink():
        raise ProviderRuntimeConfigurationError(
            "Provider runtime configuration path must be a regular non-symlink file."
        )
    if not path.exists():
        return None
    if not path.is_file():
        raise ProviderRuntimeConfigurationError(
            "Provider runtime configuration path must be a regular non-symlink file."
        )
    try:
        value = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=_reject_duplicates,
        )
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ProviderRuntimeConfigurationError(
            "Unable to load provider runtime configuration JSON."
        ) from exc
    return validate_runtime_configuration(value)


def _environment_names(provider_id: str) -> tuple[str, str]:
    prefix = f"WORKBENCH_{provider_id.upper()}_RUNTIME"
    return f"{prefix}_EXECUTABLE", f"{prefix}_LAUNCHER"


def _resolution(
    provider_id: str,
    *,
    executable: str | None,
    configured: bool,
    source: str,
    reference_kind: str | None,
    reason: str,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": "provider_runtime_resolution",
        "provider_id": provider_id,
        "executable": executable,
        "configured": configured,
        "source": source,
        "reference_kind": reference_kind,
        "reason": reason,
    }


def resolve_provider_runtime(
    provider_id: str,
    *,
    repository_root: Path | None = None,
    environ: Mapping[str, str] | None = None,
    config_path: Path | None = None,
    path_lookup: Callable[[str], str | None] = shutil.which,
) -> dict[str, Any]:
    """Resolve one provider launcher without reading or retaining credentials.

    Precedence is fail-closed and deterministic: executable environment
    reference, launcher environment reference, repository configuration, then
    the provider's PATH default. An invalid higher-precedence reference never
    silently falls through to a lower-precedence runtime.
    """
    provider_id = _provider_id(provider_id)
    if provider_id not in PROVIDER_IDS:
        return _resolution(
            provider_id,
            executable=None,
            configured=False,
            source="unconfigured",
            reference_kind=None,
            reason="unknown_provider",
        )
    env = os.environ if environ is None else environ
    executable_env, launcher_env = _environment_names(provider_id)
    selected: tuple[str, str, str] | None = None
    for name, kind in ((executable_env, "executable"), (launcher_env, "launcher")):
        value = env.get(name)
        if not isinstance(value, str) or not value:
            continue
        try:
            reference = _safe_reference(value)
        except ProviderRuntimeConfigurationError:
            return _resolution(
                provider_id,
                executable=None,
                configured=True,
                source="environment",
                reference_kind=kind,
                reason="invalid_configuration",
            )
        selected = (reference, "environment", kind)
        break

    root = Path.cwd() if repository_root is None else Path(repository_root)
    selected_config_path = config_path or (root.resolve() / CONFIG_RELATIVE_PATH)
    if selected is None:
        try:
            configuration = load_runtime_configuration(selected_config_path)
        except ProviderRuntimeConfigurationError:
            return _resolution(
                provider_id,
                executable=None,
                configured=True,
                source="workbench_configuration",
                reference_kind=None,
                reason="invalid_configuration",
            )
        item = None if configuration is None else configuration["providers"].get(provider_id)
        if item is not None:
            kind, reference = next(iter(item.items()))
            selected = (reference, "workbench_configuration", kind)

    if selected is None:
        default = DEFAULT_EXECUTABLES[provider_id]
        if default is None:
            return _resolution(
                provider_id,
                executable=None,
                configured=False,
                source="unconfigured",
                reference_kind=None,
                reason="runtime_unconfigured",
            )
        selected = (default, "path", "executable")

    reference, source, kind = selected
    resolved = path_lookup(reference)
    if not isinstance(resolved, str) or not resolved:
        return _resolution(
            provider_id,
            executable=None,
            configured=source != "path",
            source=source,
            reference_kind=kind,
            reason="missing_executable",
        )
    return _resolution(
        provider_id,
        executable=resolved,
        configured=source != "path",
        source=source,
        reference_kind=kind,
        reason="resolved",
    )


def public_runtime_resolution(value: Mapping[str, Any]) -> dict[str, Any]:
    """Return secret-free configuration provenance for health output."""
    return {
        "configured": value.get("configured") is True,
        "source": value.get("source", "unknown"),
        "reference_kind": value.get("reference_kind"),
        "resolution_reason": value.get("reason", "invalid_configuration"),
    }


def _bounded_reasons(value: Any) -> list[str]:
    if (
        not isinstance(value, list)
        or not value
        or len(value) > MAX_REASONS
        or any(
            not isinstance(item, str)
            or not item
            or "\n" in item
            or len(item) > MAX_REASON_CHARS
            for item in value
        )
    ):
        raise ProviderRuntimeConfigurationError(
            "Provider health reasons must be non-empty and bounded."
        )
    return sorted(set(value))


def validate_health_state(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != {
        "schema_version",
        "record_type",
        "providers",
    }:
        raise ProviderRuntimeConfigurationError(
            "Provider health state fields are invalid or incomplete."
        )
    if (
        value["schema_version"] != SCHEMA_VERSION
        or value["record_type"] != HEALTH_STATE_RECORD_TYPE
    ):
        raise ProviderRuntimeConfigurationError(
            "Unsupported provider health state contract."
        )
    providers = value["providers"]
    if not isinstance(providers, dict) or len(providers) > MAX_PROVIDERS:
        raise ProviderRuntimeConfigurationError(
            "Provider health state providers must be a bounded object."
        )
    normalized: dict[str, dict[str, Any]] = {}
    for provider, item in providers.items():
        provider = _provider_id(provider)
        if (
            not isinstance(item, dict)
            or set(item) != {"health_state", "reasons"}
            or item["health_state"] not in HEALTH_STATES
        ):
            raise ProviderRuntimeConfigurationError(
                f"Provider {provider} health entry is invalid."
            )
        normalized[provider] = {
            "health_state": item["health_state"],
            "reasons": _bounded_reasons(item["reasons"]),
        }
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": HEALTH_STATE_RECORD_TYPE,
        "providers": {key: normalized[key] for key in sorted(normalized)},
    }


class ProviderHealthStore:
    """Persist only bounded non-secret provider health facts."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def load(self) -> dict[str, dict[str, Any]]:
        if self.path.is_symlink():
            raise ProviderRuntimeConfigurationError(
                "Provider health path must be a regular non-symlink file."
            )
        if not self.path.exists():
            return {}
        if not self.path.is_file():
            raise ProviderRuntimeConfigurationError(
                "Provider health path must be a regular non-symlink file."
            )
        try:
            value = json.loads(
                self.path.read_text(encoding="utf-8"),
                object_pairs_hook=_reject_duplicates,
            )
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise ProviderRuntimeConfigurationError(
                "Unable to load provider health state JSON."
            ) from exc
        return validate_health_state(value)["providers"]

    def record(self, provider_id: str, health_state: str, reasons: list[str]) -> None:
        provider_id = _provider_id(provider_id)
        if health_state not in HEALTH_STATES:
            raise ProviderRuntimeConfigurationError("Invalid provider health state.")
        entry = {
            "health_state": health_state,
            "reasons": _bounded_reasons(reasons),
        }
        providers = self.load()
        providers[provider_id] = entry
        if len(providers) > MAX_PROVIDERS:
            raise ProviderRuntimeConfigurationError(
                "Provider health store exceeded its provider bound."
            )
        artifact = validate_health_state(
            {
                "schema_version": SCHEMA_VERSION,
                "record_type": HEALTH_STATE_RECORD_TYPE,
                "providers": providers,
            }
        )
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=self.path.parent,
                prefix=f".{self.path.name}.",
                delete=False,
            ) as temporary:
                temporary.write(_canonical(artifact) + "\n")
                temporary_path = Path(temporary.name)
            temporary_path.chmod(0o600)
            temporary_path.replace(self.path)
        finally:
            if temporary_path is not None and temporary_path.exists():
                temporary_path.unlink()


def default_provider_health_store(repository_root: Path | None = None) -> ProviderHealthStore:
    root = Path.cwd() if repository_root is None else Path(repository_root)
    return ProviderHealthStore(root.resolve() / HEALTH_RELATIVE_PATH)


def validate_provider_health(value: Any) -> dict[str, Any]:
    fields = {
        "schema_version",
        "record_type",
        "provider_id",
        "health_state",
        "reasons",
        "runtime_configuration",
        "provider_status",
    }
    if not isinstance(value, dict) or set(value) != fields:
        raise ProviderRuntimeConfigurationError(
            "Provider runtime health fields are invalid or incomplete."
        )
    provider_id = _provider_id(value["provider_id"])
    if (
        value["schema_version"] != SCHEMA_VERSION
        or value["record_type"] != HEALTH_RECORD_TYPE
        or value["health_state"] not in HEALTH_STATES
    ):
        raise ProviderRuntimeConfigurationError(
            "Unsupported provider runtime health contract."
        )
    configuration = value["runtime_configuration"]
    if not isinstance(configuration, dict) or set(configuration) != {
        "configured",
        "source",
        "reference_kind",
        "resolution_reason",
    }:
        raise ProviderRuntimeConfigurationError(
            "Provider runtime health configuration facts are invalid."
        )
    if not isinstance(configuration["configured"], bool):
        raise ProviderRuntimeConfigurationError(
            "Provider runtime configured state must be boolean."
        )
    for field in ("source", "resolution_reason"):
        if not isinstance(configuration[field], str) or not configuration[field]:
            raise ProviderRuntimeConfigurationError(
                "Provider runtime configuration facts must be non-empty strings."
            )
    if configuration["reference_kind"] not in {None, "executable", "launcher"}:
        raise ProviderRuntimeConfigurationError(
            "Provider runtime reference kind is invalid."
        )
    if value["provider_status"] is not None and not isinstance(
        value["provider_status"], dict
    ):
        raise ProviderRuntimeConfigurationError(
            "Provider status must be null or a structured status record."
        )
    return {
        **value,
        "provider_id": provider_id,
        "reasons": _bounded_reasons(value["reasons"]),
        "runtime_configuration": dict(configuration),
        "provider_status": (
            None if value["provider_status"] is None else dict(value["provider_status"])
        ),
    }


def build_health_report(
    provider_id: str | None,
    *,
    refresh: bool,
    gateway: Any,
) -> dict[str, Any]:
    provider_ids = gateway.provider_ids() if provider_id is None else (_provider_id(provider_id),)
    providers = [gateway.health(item, refresh=refresh) for item in provider_ids]
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": HEALTH_REPORT_TYPE,
        "providers": providers,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Inspect bounded provider runtime health without invoking proposals."
    )
    parser.add_argument("provider_id", nargs="?")
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args(argv)
    try:
        from ai_coding_agent_runtime import default_coding_agent_runtime_gateway

        gateway = default_coding_agent_runtime_gateway(
            health_store=default_provider_health_store()
        )
        report = build_health_report(
            args.provider_id,
            refresh=args.refresh,
            gateway=gateway,
        )
        print(_canonical(report))
        return 0 if all(item["health_state"] == "READY" for item in report["providers"]) else 1
    except (ProviderRuntimeConfigurationError, ValueError) as exc:
        print(
            _canonical(
                {
                    "schema_version": SCHEMA_VERSION,
                    "record_type": "provider_runtime_health_error",
                    "exception_type": type(exc).__name__,
                    "message": str(exc).splitlines()[0][:256],
                }
            ),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
