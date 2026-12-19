#!/usr/bin/env python3
"""Focused deterministic offline tests for P18.2 discovery and portable packs."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch


SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

import ai_integration as integration  # noqa: E402
from ai_coding_agent_runtime import RUNTIME_CONFIGURATION  # noqa: E402
from ai_provider_handoff import HANDOFF_AUTHORITY, validate_provider_identity  # noqa: E402
from ai_provider_routing import MANDATORY_ROUTE_CAPABILITIES  # noqa: E402


class FakeRuntime:
    def __init__(self, provider_id: str, *, ready: bool = True) -> None:
        self.provider_id = provider_id
        self.ready = ready
        self.probe_calls = 0
        self.start_calls = 0

    def capability_profile(self) -> dict:
        return {
            "schema_version": 1,
            "record_type": "coding_agent_runtime_profile",
            "provider_id": self.provider_id,
            "display_name": f"{self.provider_id.title()} fixture",
            "runtime_kind": RUNTIME_CONFIGURATION[self.provider_id]["runtime_kind"],
            "invocation_mode": "ephemeral_read_only",
            "supported_contributions": [
                "bounded_workflow_proposal",
                "repository_answer",
                "repository_plan",
            ],
            "planning": True,
            "repository_editing": False,
            "structured_output": True,
            "session_continuation": False,
            "provider_session_identity": False,
            "tool_support": RUNTIME_CONFIGURATION[self.provider_id]["tool_support"],
            "review": False,
            "large_context_analysis": "not_benchmarked",
            "ui_browser_work": False,
            "usage_reporting": False,
            "cost_reporting": False,
            "capability_source": "live_provider_contract",
        }

    def probe(self) -> dict:
        self.probe_calls += 1
        status = {
            "schema_version": 1,
            "record_type": "provider_status",
            "provider": {
                "schema_version": 1,
                "record_type": "provider_capability_contract",
                "provider_id": self.provider_id,
                "display_name": f"{self.provider_id.title()} fixture",
                "capabilities": [
                    "bounded_workflow_proposal",
                    "repository_answer",
                    "repository_plan",
                ],
                "invocation_mode": "ephemeral_read_only",
            },
            "availability": "available" if self.ready else "unavailable",
            "authentication": "authenticated" if self.ready else "not_checked",
            "readiness": "ready" if self.ready else "not_ready",
            "executable": f"/fixture/{self.provider_id}" if self.ready else None,
            "version": f"{self.provider_id} offline-version" if self.ready else None,
            "selected_model": None,
            "reason": "ready" if self.ready else "provider_unavailable",
            "requested_capability": None,
            "requested_capability_supported": None,
        }
        return {
            "schema_version": 1,
            "record_type": "coding_agent_runtime_probe",
            "provider_id": self.provider_id,
            "runtime_kind": RUNTIME_CONFIGURATION[self.provider_id]["runtime_kind"],
            "provider_status": status,
            "session_continuation_supported": False,
            "usage_reporting_available": False,
            "cost_reporting_available": False,
        }

    def start(self, _request: dict) -> dict:
        self.start_calls += 1
        raise AssertionError("Discovery must not invoke a provider proposal.")


def _copy(value: dict) -> dict:
    return json.loads(json.dumps(value))


def _factory(runtime: FakeRuntime):
    return lambda provider_id: runtime if provider_id == runtime.provider_id else FakeRuntime(provider_id)


def test_happy_path_discovery_and_portable_pack() -> None:
    runtime = FakeRuntime("codex")
    report = integration.build_discovery_report(ROOT, "codex", runtime_factory=_factory(runtime))
    provider = report["providers"][0]
    assert report["outcome"] == "PASS"
    assert provider["outcome"] == "PASS"
    assert provider["runtime_identity"]["provider_id"] == "codex"
    assert provider["portable_pack_digest"]
    assert runtime.probe_calls == 1
    assert runtime.start_calls == 0
    assert report["discovery_boundary"]["proposal_invocations"] == 0


def test_executable_absent_is_not_ready() -> None:
    runtime = FakeRuntime("codex", ready=False)
    report = integration.build_discovery_report(ROOT, "codex", runtime_factory=_factory(runtime))
    checks = {item["check_id"]: item for item in report["providers"][0]["checks"]}
    assert report["outcome"] == "NOT_READY"
    assert checks["executable_presence"]["outcome"] == "NOT_READY"


def test_bridge_absent_is_not_ready_and_secret_safe() -> None:
    runtime = FakeRuntime("grok", ready=False)
    marker = "never-print-this-bridge-value"
    with patch.dict(os.environ, {"WORKBENCH_GROK_RUNTIME_EXECUTABLE": ""}):
        missing = integration.build_discovery_report(ROOT, "grok", runtime_factory=_factory(runtime))
    with patch.dict(os.environ, {"WORKBENCH_GROK_RUNTIME_EXECUTABLE": marker}):
        configured = integration.build_discovery_report(ROOT, "grok", runtime_factory=_factory(runtime))
    checks = {item["check_id"]: item for item in missing["providers"][0]["checks"]}
    assert missing["outcome"] == "NOT_READY"
    assert checks["configuration"]["outcome"] == "NOT_READY"
    assert marker not in json.dumps(configured)


def test_malformed_configuration_metadata_is_rejected() -> None:
    runtime = FakeRuntime("grok")
    pack = integration.build_portable_pack("grok", runtime_factory=_factory(runtime))
    malformed = _copy(pack)
    malformed["discovery"]["configuration_names"] = ["NOT=AN_ENVIRONMENT_NAME"]
    result = integration.build_pack_validation_result(malformed, runtime_factory=_factory(runtime))
    assert result["outcome"] == "POLICY_STOP"
    assert "discovery metadata" in result["error"]["message"]


def test_malformed_pack_and_unsupported_schema_are_rejected() -> None:
    runtime = FakeRuntime("codex")
    assert integration.build_pack_validation_result({}, runtime_factory=_factory(runtime))["outcome"] == "POLICY_STOP"
    pack = integration.build_portable_pack("codex", runtime_factory=_factory(runtime))
    unsupported = _copy(pack)
    unsupported["schema_version"] = 2
    result = integration.build_pack_validation_result(unsupported, runtime_factory=_factory(runtime))
    assert result["outcome"] == "POLICY_STOP"
    assert "schema version" in result["error"]["message"]


def test_provider_identity_mismatch_is_rejected() -> None:
    runtime = FakeRuntime("codex")
    pack = integration.build_portable_pack("codex", runtime_factory=_factory(runtime))
    mismatched = _copy(pack)
    mismatched["provider_identity"]["runtime_kind"] = "claude_cli"
    result = integration.build_pack_validation_result(mismatched, runtime_factory=_factory(runtime))
    assert result["outcome"] == "POLICY_STOP"
    assert "identity" in result["error"]["message"]


def test_authority_expansion_attempt_is_rejected() -> None:
    runtime = FakeRuntime("codex")
    pack = integration.build_portable_pack("codex", runtime_factory=_factory(runtime))
    expanded = _copy(pack)
    expanded["authority"]["mutation_authorized"] = True
    result = integration.build_pack_validation_result(expanded, runtime_factory=_factory(runtime))
    assert result["outcome"] == "POLICY_STOP"
    assert "authority" in result["error"]["message"]


def test_secret_like_fields_are_rejected() -> None:
    runtime = FakeRuntime("codex")
    pack = integration.build_portable_pack("codex", runtime_factory=_factory(runtime))
    unsafe = _copy(pack)
    unsafe["api_token"] = "sensitive-value"
    result = integration.build_pack_validation_result(unsafe, runtime_factory=_factory(runtime))
    serialized = json.dumps(result)
    assert result["outcome"] == "POLICY_STOP"
    assert "Secret-like" in result["error"]["message"]
    assert "sensitive-value" not in serialized


def test_stale_runtime_contract_is_rejected() -> None:
    runtime = FakeRuntime("codex")
    pack = integration.build_portable_pack("codex", runtime_factory=_factory(runtime))
    stale = _copy(pack)
    stale["runtime_contract"]["profile_digest"] = "0" * 64
    result = integration.build_pack_validation_result(stale, runtime_factory=_factory(runtime))
    assert result["outcome"] == "POLICY_STOP"
    assert "stale or incompatible" in result["error"]["message"]


def test_output_is_stable_and_repository_is_not_mutated() -> None:
    runtime = FakeRuntime("claude")
    before = subprocess.run(
        ["git", "status", "--short"], cwd=ROOT, text=True, capture_output=True, check=True
    ).stdout
    first = integration.build_discovery_report(ROOT, "claude", runtime_factory=_factory(runtime))
    second = integration.build_discovery_report(ROOT, "claude", runtime_factory=_factory(runtime))
    after = subprocess.run(
        ["git", "status", "--short"], cwd=ROOT, text=True, capture_output=True, check=True
    ).stdout
    assert integration._canonical_json(first) == integration._canonical_json(second)
    assert first["result_digest"] == second["result_digest"]
    assert before == after
    assert runtime.start_calls == 0


def test_pack_is_compatible_with_routing_and_handoff_contracts() -> None:
    runtime = FakeRuntime("gemini")
    pack = integration.build_portable_pack("gemini", runtime_factory=_factory(runtime))
    assert set(MANDATORY_ROUTE_CAPABILITIES) <= set(pack["declared_capabilities"])
    assert pack["compatibility"] == integration.PACK_COMPATIBILITY
    assert pack["compatibility"]["handoff"]["provider_output_authority"] == HANDOFF_AUTHORITY["provider_output_authority"]
    assert validate_provider_identity(pack["provider_identity"])["provider_id"] == "gemini"
    assert pack["authority"] == {
        "mode": "proposal_only",
        "mutation_authorized": False,
        "execution_authorized": False,
        "provider_invocation_authorized": False,
    }


def test_unknown_provider_onboarding_is_factual_not_ready() -> None:
    report = integration.build_onboarding_report("newmodel", ROOT)
    assert report["outcome"] == "NOT_READY"
    assert report["registered_runtime"] is False
    assert report["reason"] == "runtime_not_registered"
    assert report["onboarding_boundary"]["capability_claims_invented"] is False
    assert report["portable_pack_digest"] is None


def test_cli_exports_and_validates_pack_without_provider_invocation() -> None:
    exported = subprocess.run(
        [str(ROOT / "ai"), "integrate", "pack", "export", "codex"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert exported.returncode == 0, exported.stderr
    pack = json.loads(exported.stdout)
    assert pack["record_type"] == integration.PACK_RECORD_TYPE
    validated = subprocess.run(
        [str(ROOT / "ai"), "integrate", "pack", "validate", "-"],
        cwd=ROOT,
        input=exported.stdout,
        text=True,
        capture_output=True,
        check=False,
    )
    assert validated.returncode == 0, validated.stderr
    assert json.loads(validated.stdout)["outcome"] == "PASS"
    malformed = subprocess.run(
        [str(ROOT / "ai"), "integrate", "pack", "validate", "-"],
        cwd=ROOT,
        input="{not-json",
        text=True,
        capture_output=True,
        check=False,
    )
    assert malformed.returncode == integration.EXIT_POLICY_STOP
    assert json.loads(malformed.stdout)["outcome"] == "POLICY_STOP"


def test_cli_help_capabilities_and_unknown_onboarding_are_synchronized() -> None:
    help_result = subprocess.run(
        [str(ROOT / "ai"), "help"], cwd=ROOT, text=True, capture_output=True, check=False
    )
    assert help_result.returncode == 0, help_result.stderr
    for command in (
        "./ai integrate discover",
        "./ai integrate onboard",
        "./ai integrate pack export",
        "./ai integrate pack validate",
    ):
        assert command in help_result.stdout
    capabilities = subprocess.run(
        [str(ROOT / "ai"), "capabilities"], cwd=ROOT, text=True, capture_output=True, check=False
    )
    assert capabilities.returncode == 0, capabilities.stderr
    assert "portable integration pack export and validation" in capabilities.stdout
    onboard = subprocess.run(
        [str(ROOT / "ai"), "integrate", "onboard", "newmodel", "--json"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert onboard.returncode == integration.EXIT_NOT_READY
    assert json.loads(onboard.stdout)["reason"] == "runtime_not_registered"


def main() -> int:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
        print(f"PASS: {test.__name__}")
    print(f"\n{len(tests)}/{len(tests)} P18.2 integration-pack tests passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
