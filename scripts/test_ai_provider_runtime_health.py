#!/usr/bin/env python3
"""Focused offline tests for provider runtime configuration and health."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any


SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

from ai_provider_codex import CodexProviderAdapter  # noqa: E402
from ai_provider_gateway import (  # noqa: E402
    CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
    ProviderGateway,
    make_provider_invocation,
)
from ai_provider_process import ProviderProcessTimeoutError  # noqa: E402
from ai_provider_routing import select_provider  # noqa: E402
from ai_provider_runtime import (  # noqa: E402
    ProviderHealthStore,
    ProviderRuntimeConfigurationError,
    build_health_report,
    resolve_provider_runtime,
    validate_runtime_configuration,
)


CAPABILITY = CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL


def configuration(provider: str, kind: str, reference: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "record_type": "provider_runtime_configuration",
        "providers": {provider: {kind: reference}},
    }


def write_configuration(root: Path, value: dict[str, Any]) -> Path:
    path = root / ".workbench" / "provider-runtime-v1.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def lookup(mapping: dict[str, str]):
    return mapping.get


def test_configuration_precedence_is_environment_then_file_then_path() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        write_configuration(root, configuration("codex", "launcher", "file-codex"))
        mapping = {
            "env-codex": "/resolved/env-codex",
            "env-launcher": "/resolved/env-launcher",
            "file-codex": "/resolved/file-codex",
            "codex": "/resolved/path-codex",
        }
        executable_env = resolve_provider_runtime(
            "codex",
            repository_root=root,
            environ={
                "WORKBENCH_CODEX_RUNTIME_EXECUTABLE": "env-codex",
                "WORKBENCH_CODEX_RUNTIME_LAUNCHER": "env-launcher",
            },
            path_lookup=lookup(mapping),
        )
        launcher_env = resolve_provider_runtime(
            "codex",
            repository_root=root,
            environ={"WORKBENCH_CODEX_RUNTIME_LAUNCHER": "env-launcher"},
            path_lookup=lookup(mapping),
        )
        file_value = resolve_provider_runtime(
            "codex", repository_root=root, environ={}, path_lookup=lookup(mapping)
        )
        path_value = resolve_provider_runtime(
            "claude", repository_root=root, environ={}, path_lookup=lambda value: f"/resolved/{value}"
        )
    assert executable_env["executable"] == "/resolved/env-codex"
    assert executable_env["source"] == "environment"
    assert executable_env["reference_kind"] == "executable"
    assert launcher_env["executable"] == "/resolved/env-launcher"
    assert launcher_env["reference_kind"] == "launcher"
    assert file_value["executable"] == "/resolved/file-codex"
    assert file_value["source"] == "workbench_configuration"
    assert path_value["executable"] == "/resolved/claude"
    assert path_value["source"] == "path"


def test_existing_grok_environment_configuration_remains_compatible() -> None:
    resolved = resolve_provider_runtime(
        "grok",
        environ={"WORKBENCH_GROK_RUNTIME_EXECUTABLE": "grok-bridge"},
        config_path=Path("/definitely/missing/provider-runtime.json"),
        path_lookup=lambda value: "/fixture/grok" if value == "grok-bridge" else None,
    )
    assert resolved["executable"] == "/fixture/grok"
    assert resolved["source"] == "environment"
    assert resolved["configured"] is True


def test_invalid_or_secret_bearing_configuration_fails_closed() -> None:
    try:
        validate_runtime_configuration(
            {
                "schema_version": 1,
                "record_type": "provider_runtime_configuration",
                "providers": {
                    "codex": {
                        "executable": "codex",
                        "api_token": "must-never-persist",
                    }
                },
            }
        )
    except ProviderRuntimeConfigurationError:
        pass
    else:
        raise AssertionError("Credential-like runtime configuration was accepted.")

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        write_configuration(
            root,
            {
                "schema_version": 1,
                "record_type": "provider_runtime_configuration",
                "providers": {"codex": {"executable": "codex", "extra": True}},
            },
        )
        adapter = CodexProviderAdapter(environ={}, repository_root=root)
        status = ProviderGateway([adapter]).status("codex")
    assert status["readiness"] == "not_ready"
    assert status["reason"] == "invalid_configuration"
    assert "must-never-persist" not in json.dumps(status)


def ready_probe(provider_id: str) -> dict[str, Any]:
    return {
        "availability": "available",
        "authentication": "authenticated",
        "readiness": "ready",
        "executable": f"/fixture/{provider_id}",
        "version": f"{provider_id}-test",
        "selected_model": None,
        "reason": "ready",
    }


class RuntimeAdapter:
    def __init__(self, provider_id: str, *, timeout_once: bool = False) -> None:
        self.provider_id = provider_id
        self.timeout_once = timeout_once
        self.invoke_calls = 0
        self.probe_calls = 0

    def capability_contract(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "record_type": "provider_capability_contract",
            "provider_id": self.provider_id,
            "display_name": self.provider_id,
            "capabilities": [CAPABILITY],
            "invocation_mode": "ephemeral_read_only",
        }

    def runtime_configuration(self) -> dict[str, Any]:
        return {
            "configured": False,
            "source": "path",
            "reference_kind": "executable",
            "reason": "resolved",
        }

    def probe(self) -> dict[str, Any]:
        self.probe_calls += 1
        return ready_probe(self.provider_id)

    def invoke(self, invocation: dict[str, Any]) -> Any:
        del invocation
        self.invoke_calls += 1
        if self.timeout_once and self.invoke_calls == 1:
            raise ProviderProcessTimeoutError("bounded provider timeout")
        return {"steps": []}


class NotAuthenticatedAdapter(RuntimeAdapter):
    def probe(self) -> dict[str, Any]:
        self.probe_calls += 1
        return {
            "availability": "available",
            "authentication": "not_authenticated",
            "readiness": "not_ready",
            "executable": f"/fixture/{self.provider_id}",
            "version": f"{self.provider_id}-test",
            "selected_model": None,
            "reason": "authentication_check_failed",
        }


def invocation(root: Path, provider_id: str) -> dict[str, Any]:
    return make_provider_invocation(
        provider_id=provider_id,
        requested_capability=CAPABILITY,
        repository_root=root,
        prompt="Return one proposal.",
        output_schema={},
    )


def test_timeout_degrades_and_later_success_recovers_without_clock_dependency() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        store = ProviderHealthStore(root / ".workbench" / "provider-health-v1.json")
        adapter = RuntimeAdapter("codex", timeout_once=True)
        gateway = ProviderGateway([adapter], health_store=store)
        try:
            gateway.invoke(invocation(root, "codex"))
        except ProviderProcessTimeoutError:
            pass
        else:
            raise AssertionError("Expected one bounded timeout.")
        degraded = gateway.health("codex")
        persisted_degraded = store.load()["codex"]
        recovered_response = gateway.invoke(invocation(root, "codex"))
        recovered = gateway.health("codex")
        persisted_recovered = store.load()["codex"]
    assert degraded["health_state"] == "DEGRADED"
    assert degraded["reasons"] == ["provider_invocation_timeout"]
    assert persisted_degraded["health_state"] == "DEGRADED"
    assert recovered_response["provider_id"] == "codex"
    assert recovered["health_state"] == "READY"
    assert recovered["reasons"] == ["provider_invocation_succeeded"]
    assert persisted_recovered["health_state"] == "READY"
    assert adapter.invoke_calls == 2


def test_missing_authentication_remains_not_ready() -> None:
    gateway = ProviderGateway([NotAuthenticatedAdapter("codex")])
    health = gateway.health("codex")
    assert health["health_state"] == "NOT_READY"
    assert health["reasons"] == ["authentication_check_failed"]
    assert health["provider_status"]["authentication"] == "not_authenticated"


def test_routing_prefers_ready_over_equivalent_degraded_provider() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        ollama = RuntimeAdapter("ollama", timeout_once=True)
        codex = RuntimeAdapter("codex")
        claude = NotAuthenticatedAdapter("claude")
        gateway = ProviderGateway([ollama, codex, claude])
        try:
            gateway.invoke(invocation(root, "ollama"))
        except ProviderProcessTimeoutError:
            pass
        else:
            raise AssertionError("Expected degraded Ollama fixture.")
        selected, decision = select_provider(
            gateway,
            requested_capability=CAPABILITY,
            routing_policy={
                "privacy": "cloud_allowed",
                "cost": "prefer_free",
                "quota": "allow_unknown",
            },
        )
    assert selected == "codex"
    assert decision["selected_provider"] == "codex"
    assert ollama.probe_calls == 1
    assert ollama.invoke_calls == 1
    assert codex.invoke_calls == claude.invoke_calls == 0


def test_ready_health_precedes_better_historical_benchmark_for_degraded_peer() -> None:
    from test_ai_provider_routing import _measurement, benchmark_evidence

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        ollama = RuntimeAdapter("ollama", timeout_once=True)
        codex = RuntimeAdapter("codex")
        claude = NotAuthenticatedAdapter("claude")
        gateway = ProviderGateway([ollama, codex, claude])
        try:
            gateway.invoke(invocation(root, "ollama"))
        except ProviderProcessTimeoutError:
            pass
        evidence = benchmark_evidence(
            [
                _measurement(
                    case_id="health-routing",
                    provider_id="ollama",
                    outcome="pass",
                    failure_class=None,
                    latency_ms=1,
                ),
                _measurement(
                    case_id="health-routing",
                    provider_id="codex",
                    outcome="fail",
                    failure_class="provider_invocation_error",
                    latency_ms=100,
                ),
            ],
            providers=["ollama", "codex", "claude"],
        )
        selected, decision = select_provider(
            gateway,
            requested_capability=CAPABILITY,
            routing_policy={
                "privacy": "cloud_allowed",
                "cost": "prefer_free",
                "quota": "allow_unknown",
            },
            benchmark_evidence=evidence,
        )
    assert selected == "codex"
    assert decision["decision_reason"] == "ready_health_before_degraded"
    ranking = {item["provider_id"]: item for item in decision["benchmark_ranking"]}
    assert ranking["codex"]["health_state"] == "READY"
    assert ranking["ollama"]["health_state"] == "DEGRADED"


def test_provider_neutral_health_report_and_cli_are_deterministic_and_offline() -> None:
    adapters = [RuntimeAdapter(provider) for provider in ("codex", "claude")]
    gateway = ProviderGateway(adapters)
    report = build_health_report(None, refresh=False, gateway=gateway)
    assert report["record_type"] == "provider_runtime_health_report"
    assert [item["provider_id"] for item in report["providers"]] == ["claude", "codex"]
    assert all(item["health_state"] == "READY" for item in report["providers"])

    with tempfile.TemporaryDirectory() as temporary:
        environment = dict(os.environ)
        for provider in ("CODEX", "CLAUDE", "GEMINI", "GROK"):
            environment[f"WORKBENCH_{provider}_RUNTIME_EXECUTABLE"] = (
                f"missing-{provider.lower()}-offline-fixture"
            )
        completed = subprocess.run(
            [str(ROOT / "ai"), "provider", "health"],
            cwd=temporary,
            env=environment,
            text=True,
            capture_output=True,
            check=False,
            timeout=10,
        )
    assert completed.returncode == 1, completed.stderr
    assert completed.stderr == ""
    cli_report = json.loads(completed.stdout)
    assert cli_report["record_type"] == "provider_runtime_health_report"
    assert [item["provider_id"] for item in cli_report["providers"]] == [
        "claude",
        "codex",
        "gemini",
        "grok",
    ]
    assert all(item["health_state"] == "NOT_READY" for item in cli_report["providers"])


def main() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
        print(f"PASS: {test.__name__}")
    print(f"\n{len(tests)}/{len(tests)} provider runtime health tests passed.")


if __name__ == "__main__":
    main()
