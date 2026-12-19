#!/usr/bin/env python3
"""Focused mocked tests for the Claude Code provider adapter."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch


SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from ai_provider_claude import (  # noqa: E402
    MAX_AGENTIC_TURNS,
    ClaudeProviderAdapter,
    claude_print_argv,
)
from ai_provider_gateway import (  # noqa: E402
    DEFAULT_PROVIDER_ID,
    ProviderGateway,
    ProviderInvocationError,
    UnsupportedCapabilityError,
    default_provider_gateway,
    make_provider_invocation,
)
from ai_provider_process import BoundedProcessResult  # noqa: E402


def invocation(
    capability: str = "bounded_workflow_proposal",
) -> dict[str, Any]:
    return make_provider_invocation(
        provider_id="claude",
        requested_capability=capability,
        repository_root=Path("/tmp/test-claude-provider"),
        prompt="Return one bounded proposal.",
        output_schema={"type": "object"},
    )


def ready_probe() -> dict[str, Any]:
    return {
        "availability": "available",
        "authentication": "authenticated",
        "readiness": "ready",
        "executable": "/test/claude",
        "version": "2.1.0 (Claude Code)",
        "selected_model": None,
        "reason": "ready",
    }


def completed(
    returncode: int,
    stdout: str = "",
) -> BoundedProcessResult:
    return BoundedProcessResult(
        returncode=returncode,
        stdout=stdout.encode("utf-8"),
        stderr=b"",
        stdout_truncated=False,
        stderr_truncated=False,
    )


def expect_invocation_error(action: Any) -> ProviderInvocationError:
    try:
        action()
    except ProviderInvocationError as exc:
        return exc
    raise AssertionError("Expected ProviderInvocationError.")


def test_contract_and_argv_are_bounded_read_only_and_noninteractive() -> None:
    adapter = ClaudeProviderAdapter()
    contract = adapter.capability_contract()
    argv = claude_print_argv("claude", {"type": "object"})

    assert contract["provider_id"] == "claude"
    assert contract["capabilities"] == [
        "bounded_workflow_proposal", "repository_answer", "repository_plan"
    ]
    assert contract["invocation_mode"] == "ephemeral_read_only"
    assert "--print" in argv
    assert argv[argv.index("--output-format") + 1] == "json"
    assert argv[argv.index("--max-turns") + 1] == str(MAX_AGENTIC_TURNS)
    assert argv[argv.index("--permission-mode") + 1] == "plan"
    assert argv[argv.index("--tools") + 1] == "Read,Glob,Grep"
    assert "--no-session-persistence" in argv
    assert "--strict-mcp-config" in argv
    assert "--dangerously-skip-permissions" not in argv


def test_unavailable_executable_is_explicitly_not_ready() -> None:
    with patch("ai_provider_claude.shutil.which", return_value=None):
        status = ClaudeProviderAdapter().probe()

    assert status == {
        "availability": "unavailable",
        "authentication": "not_checked",
        "readiness": "not_ready",
        "executable": None,
        "version": None,
        "selected_model": None,
        "reason": "provider_unavailable",
    }


def test_available_executable_with_unknown_authentication_is_not_ready() -> None:
    results = [
        completed(0, "2.1.0 (Claude Code)\n"),
        completed(2),
    ]
    with (
        patch("ai_provider_claude.shutil.which", return_value="/test/claude"),
        patch("ai_provider_claude.run_bounded_process", side_effect=results),
    ):
        status = ClaudeProviderAdapter().probe()

    assert status["availability"] == "available"
    assert status["authentication"] == "not_checked"
    assert status["readiness"] == "not_ready"
    assert status["reason"] == "authentication_status_unknown"


def test_malformed_provider_output_fails_closed() -> None:
    with (
        patch("ai_provider_claude.shutil.which", return_value="/test/claude"),
        patch("ai_provider_claude.run_bounded_process", return_value=completed(0, "not-json")),
    ):
        error = expect_invocation_error(
            lambda: ClaudeProviderAdapter().invoke(invocation())
        )

    assert "valid JSON response data" in str(error)


def test_provider_reported_failure_fails_closed() -> None:
    payload = {
        "type": "result",
        "subtype": "error_max_turns",
        "is_error": True,
    }
    with (
        patch("ai_provider_claude.shutil.which", return_value="/test/claude"),
        patch(
            "ai_provider_claude.run_bounded_process",
            return_value=completed(0, json.dumps(payload)),
        ),
    ):
        error = expect_invocation_error(
            lambda: ClaudeProviderAdapter().invoke(invocation())
        )

    assert "reported proposal generation failure" in str(error)


def test_timeout_and_nonzero_exit_are_deterministic_failures() -> None:
    adapter = ClaudeProviderAdapter()
    with (
        patch("ai_provider_claude.shutil.which", return_value="/test/claude"),
        patch(
            "ai_provider_claude.run_bounded_process",
            side_effect=subprocess.TimeoutExpired(["claude"], 120),
        ),
    ):
        timeout_error = expect_invocation_error(
            lambda: adapter.invoke(invocation())
        )
    assert "timed out" in str(timeout_error)

    with (
        patch("ai_provider_claude.shutil.which", return_value="/test/claude"),
        patch("ai_provider_claude.run_bounded_process", return_value=completed(17)),
    ):
        exit_error = expect_invocation_error(
            lambda: adapter.invoke(invocation())
        )
    assert "exit code 17" in str(exit_error)


def test_success_converts_to_canonical_provider_response() -> None:
    proposal = {"steps": [{"provider_data": "still untrusted"}]}
    payload = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "structured_output": proposal,
    }
    adapter = ClaudeProviderAdapter()
    gateway = ProviderGateway([adapter])
    with (
        patch.object(adapter, "probe", return_value=ready_probe()),
        patch("ai_provider_claude.shutil.which", return_value="/test/claude"),
        patch(
            "ai_provider_claude.run_bounded_process",
            return_value=completed(0, json.dumps(payload)),
        ),
    ):
        response = gateway.invoke(invocation())

    assert response == {
        "schema_version": 1,
        "record_type": "provider_response",
        "provider_id": "claude",
        "requested_capability": "bounded_workflow_proposal",
        "proposal": proposal,
    }


def test_unsupported_capability_is_rejected_before_probe_or_invoke() -> None:
    adapter = ClaudeProviderAdapter()
    gateway = ProviderGateway([adapter])
    with (
        patch.object(adapter, "probe") as probe,
        patch.object(adapter, "invoke") as invoke,
    ):
        try:
            gateway.invoke(invocation("repository_mutation"))
        except UnsupportedCapabilityError:
            pass
        else:
            raise AssertionError("Expected UnsupportedCapabilityError.")

    probe.assert_not_called()
    invoke.assert_not_called()


def test_default_registry_preserves_existing_providers_and_codex_default() -> None:
    assert default_provider_gateway().provider_ids() == (
        "claude",
        "codex",
        "gemini",
        "ollama",
    )
    assert DEFAULT_PROVIDER_ID == "codex"


def main() -> None:
    tests = [
        test_contract_and_argv_are_bounded_read_only_and_noninteractive,
        test_unavailable_executable_is_explicitly_not_ready,
        test_available_executable_with_unknown_authentication_is_not_ready,
        test_malformed_provider_output_fails_closed,
        test_provider_reported_failure_fails_closed,
        test_timeout_and_nonzero_exit_are_deterministic_failures,
        test_success_converts_to_canonical_provider_response,
        test_unsupported_capability_is_rejected_before_probe_or_invoke,
        test_default_registry_preserves_existing_providers_and_codex_default,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} Claude provider adapter tests passed.")


if __name__ == "__main__":
    main()
