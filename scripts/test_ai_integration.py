#!/usr/bin/env python3
"""Focused deterministic offline tests for P18.1 integration onboarding."""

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
import ai_skills as skills  # noqa: E402
from ai_capability_benchmark import CapabilityBenchmarkError  # noqa: E402
from ai_coding_agent_runtime import RUNTIME_CONFIGURATION  # noqa: E402


class FakeRuntime:
    def __init__(
        self,
        provider_id: str,
        *,
        ready: bool = True,
        repository_editing: bool = False,
    ) -> None:
        self.provider_id = provider_id
        self.ready = ready
        self.repository_editing = repository_editing
        self.probe_calls = 0

    def capability_profile(self) -> dict:
        return {
            "schema_version": 1,
            "record_type": "coding_agent_runtime_profile",
            "provider_id": self.provider_id,
            "display_name": self.provider_id.title(),
            "runtime_kind": RUNTIME_CONFIGURATION[self.provider_id]["runtime_kind"],
            "invocation_mode": "ephemeral_read_only",
            "supported_contributions": [
                "bounded_workflow_proposal",
                "repository_answer",
                "repository_plan",
            ],
            "planning": True,
            "repository_editing": self.repository_editing,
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
                "display_name": self.provider_id.title(),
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


def test_all_providers_pass_with_one_readiness_probe_each_and_no_mutation() -> None:
    runtimes = {provider: FakeRuntime(provider) for provider in integration.PROVIDERS}
    before = subprocess.run(
        ["git", "status", "--short"], cwd=ROOT, text=True, capture_output=True, check=True
    ).stdout
    with patch.dict(os.environ, {"WORKBENCH_GROK_RUNTIME_EXECUTABLE": "/fixture/grok"}):
        report = integration.build_report(ROOT, runtime_factory=runtimes.__getitem__)
    after = subprocess.run(
        ["git", "status", "--short"], cwd=ROOT, text=True, capture_output=True, check=True
    ).stdout
    assert report["outcome"] == "PASS"
    assert report["summary"] == {
        "PASS": 4,
        "WARNING": 0,
        "NOT_READY": 0,
        "POLICY_STOP": 0,
    }
    assert all(runtime.probe_calls == 1 for runtime in runtimes.values())
    assert before == after
    assert report["diagnostic_boundary"]["proposal_invocations"] == 0
    assert report["diagnostic_boundary"]["repository_mutation"] is False


def test_not_ready_is_factual_and_secret_safe() -> None:
    runtime = FakeRuntime("grok", ready=False)
    secret = "do-not-print-this-config-value"
    with patch.dict(os.environ, {"WORKBENCH_GROK_RUNTIME_EXECUTABLE": secret}):
        report = integration.build_report(ROOT, "grok", runtime_factory=lambda _provider: runtime)
    serialized = json.dumps(report)
    assert report["outcome"] == "NOT_READY"
    assert secret not in serialized
    checks = {item["check_id"]: item for item in report["providers"][0]["checks"]}
    assert checks["executable_presence"]["outcome"] == "NOT_READY"
    assert checks["configuration"]["outcome"] == "PASS"
    assert "is set" in checks["configuration"]["evidence"]


def test_missing_routing_foundation_is_warning_not_invented_evidence() -> None:
    def missing(_path: Path) -> dict:
        raise CapabilityBenchmarkError("offline suite missing")

    report = integration.build_report(
        ROOT,
        "codex",
        runtime_factory=lambda _provider: FakeRuntime("codex"),
        suite_loader=missing,
    )
    assert report["outcome"] == "WARNING"
    routing = next(
        item for item in report["providers"][0]["checks"] if item["check_id"] == "routing_evidence"
    )
    assert routing["outcome"] == "WARNING"
    assert "unavailable" in routing["evidence"]


def test_authority_violation_is_policy_stop_even_when_runtime_is_ready() -> None:
    report = integration.build_report(
        ROOT,
        "claude",
        runtime_factory=lambda _provider: FakeRuntime("claude", repository_editing=True),
    )
    assert report["outcome"] == "POLICY_STOP"
    authority = next(
        item for item in report["providers"][0]["checks"] if item["check_id"] == "proposal_only_authority"
    )
    assert authority["outcome"] == "POLICY_STOP"
    assert integration._exit_for("POLICY_STOP") == 3


def test_rendered_report_has_all_explicit_outcomes_and_boundary() -> None:
    report = integration.build_report(
        ROOT, "codex", runtime_factory=lambda _provider: FakeRuntime("codex")
    )
    rendered = integration.render_report(report)
    for outcome in integration.OUTCOMES:
        assert outcome in rendered
    assert "readiness probes only" in rendered
    assert "no repository mutation" in rendered


def test_guide_prompts_and_cli_are_checked_in_and_provider_specific() -> None:
    guide = integration.render_guide("codex")
    assert "## Codex" in guide
    assert "## Claude" not in guide
    assert "## Troubleshooting" in guide
    for name in integration.PROMPT_NAMES:
        prompt = integration.render_prompt(name, "gemini")
        assert "Provider: gemini" in prompt
        assert "{{provider}}" not in prompt
        assert "risk scores" in prompt
    completed = subprocess.run(
        [str(ROOT / "ai"), "integrate", "prompt", "builder", "codex"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert "Provider: codex" in completed.stdout


def test_integration_skills_use_existing_strict_repository_format() -> None:
    for skill_id in integration.INTEGRATION_SKILLS:
        path = ROOT / ".ai" / "skills" / skill_id / "skill.json"
        value = json.loads(path.read_text(encoding="utf-8"))
        assert skills.validate_skill(value, str(path))["skill_id"] == skill_id
    rendered = integration.render_skills()
    assert all(skill_id in rendered for skill_id in integration.INTEGRATION_SKILLS)


def main() -> int:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
        print(f"PASS: {test.__name__}")
    print(f"\n{len(tests)}/{len(tests)} integration tests passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
