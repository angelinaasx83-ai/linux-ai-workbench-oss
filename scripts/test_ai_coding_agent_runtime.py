#!/usr/bin/env python3
"""Focused deterministic tests for the P15.1 coding-agent runtime."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch


SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from ai_coding_agent_runtime import (  # noqa: E402
    CodexCodingAgentRuntimeAdapter,
    RuntimeContractError,
    RuntimeContinuationUnavailable,
    validate_runtime_request,
    validate_runtime_result,
)
from ai_provider_codex import CodexProviderAdapter  # noqa: E402
from ai_provider_gateway import (  # noqa: E402
    ProviderGateway,
    ProviderInvocationError,
)


DIGEST_A = "a" * 64
DIGEST_B = "b" * 64


def runtime_request(root: Path) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "record_type": "coding_agent_runtime_request",
        "provider_id": "codex",
        "requested_capability": "repository_plan",
        "repository_root": str(root),
        "prompt": "Use the grounded package and return one bounded plan.",
        "output_schema": {
            "type": "object",
            "properties": {"summary": {"type": "string"}},
            "required": ["summary"],
            "additionalProperties": False,
        },
        "context_digest": DIGEST_A,
        "input_artifact_digest": DIGEST_B,
        "authority": {
            "mode": "proposal_only",
            "allowed_paths": ["scripts/example.py"],
            "mutation_authorized": False,
            "execution_authorized": False,
        },
    }


def ready_status() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "record_type": "provider_status",
        "provider": {
            "schema_version": 1,
            "record_type": "provider_capability_contract",
            "provider_id": "codex",
            "display_name": "Codex CLI",
            "capabilities": [
                "bounded_workflow_proposal",
                "repository_answer",
                "repository_plan",
            ],
            "invocation_mode": "ephemeral_read_only",
        },
        "availability": "available",
        "authentication": "authenticated",
        "readiness": "ready",
        "executable": "/test/codex",
        "version": "codex-cli test-version",
        "selected_model": None,
        "reason": "ready",
        "requested_capability": None,
        "requested_capability_supported": None,
    }


class FakeGateway:
    def __init__(self, response: dict[str, Any] | None = None) -> None:
        self.response = response or {
            "schema_version": 1,
            "record_type": "provider_response",
            "provider_id": "codex",
            "requested_capability": "repository_plan",
            "proposal": {"summary": "bounded plan"},
        }
        self.invocation: dict[str, Any] | None = None

    def capability_contract(self, provider_id: str) -> dict[str, Any]:
        assert provider_id == "codex"
        return ready_status()["provider"]

    def status(self, provider_id: str, *, requested_capability: str | None = None) -> dict[str, Any]:
        assert provider_id == "codex"
        status = ready_status()
        status["requested_capability"] = requested_capability
        status["requested_capability_supported"] = (
            None if requested_capability is None else requested_capability in status["provider"]["capabilities"]
        )
        return status

    def invoke(self, invocation: dict[str, Any]) -> dict[str, Any]:
        self.invocation = invocation
        return self.response


class FailingGateway(FakeGateway):
    def invoke(self, invocation: dict[str, Any]) -> dict[str, Any]:
        del invocation
        raise ProviderInvocationError("deterministic invocation failure " + "x" * 400)


def expect_contract_error(action: Any) -> None:
    try:
        action()
    except RuntimeContractError:
        return
    raise AssertionError("Expected RuntimeContractError.")


def test_contract_validation_rejects_scope_and_digest_expansion() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        request = runtime_request(Path(temporary))
        assert validate_runtime_request(request) == request
        bad_digest = {**request, "context_digest": "not-a-digest"}
        expect_contract_error(lambda: validate_runtime_request(bad_digest))
        expanded = {
            **request,
            "authority": {**request["authority"], "execution_authorized": True},
        }
        expect_contract_error(lambda: validate_runtime_request(expanded))


def test_codex_capability_projection_is_factual_and_proposal_only() -> None:
    profile = CodexCodingAgentRuntimeAdapter(FakeGateway()).capability_profile()
    assert profile["supported_contributions"] == [
        "bounded_workflow_proposal",
        "repository_answer",
        "repository_plan",
    ]
    assert profile["planning"] is True
    assert profile["repository_editing"] is False
    assert profile["structured_output"] is True
    assert profile["session_continuation"] is False
    assert profile["provider_session_identity"] is False
    assert profile["large_context_analysis"] == "not_benchmarked"
    assert profile["capability_source"] == "live_provider_contract"


def test_probe_normalizes_live_gateway_status_without_claims() -> None:
    probe = CodexCodingAgentRuntimeAdapter(FakeGateway()).probe()
    assert probe["provider_status"]["readiness"] == "ready"
    assert probe["provider_status"]["version"] == "codex-cli test-version"
    assert probe["session_continuation_supported"] is False
    assert probe["usage_reporting_available"] is False
    assert probe["cost_reporting_available"] is False


def test_success_result_preserves_authority_and_unavailable_facts() -> None:
    gateway = FakeGateway()
    clock_values = iter([10.0, 10.125])
    adapter = CodexCodingAgentRuntimeAdapter(gateway, clock=lambda: next(clock_values))
    with tempfile.TemporaryDirectory() as temporary:
        request = runtime_request(Path(temporary))
        result = adapter.start(request)
    assert result["status"] == "succeeded"
    assert result["elapsed_ms"] == 125
    assert result["authority"] == request["authority"]
    assert result["provider"]["runtime_version"] == "codex-cli test-version"
    assert result["provider"]["model_id"] is None
    assert result["provider_session"] == {
        "available": False,
        "session_id": None,
        "continuation_supported": False,
    }
    assert result["usage"] == {
        "available": False,
        "input_tokens": None,
        "output_tokens": None,
        "total_tokens": None,
    }
    assert result["cost"] == {"available": False, "amount": None, "currency": None}
    assert gateway.invocation is not None
    assert set(gateway.invocation) == {
        "schema_version", "record_type", "provider_id", "requested_capability",
        "repository_root", "prompt", "output_schema",
    }


def test_malformed_provider_result_is_a_structured_failure() -> None:
    gateway = FakeGateway(response={"proposal": {"summary": "missing envelope"}})
    with tempfile.TemporaryDirectory() as temporary:
        result = CodexCodingAgentRuntimeAdapter(gateway).start(
            runtime_request(Path(temporary))
        )
    assert result["status"] == "failed"
    assert result["diagnostics"]["category"] == "RuntimeContractError"
    assert result["proposal"] is None


def test_result_collection_rejects_tampering() -> None:
    clock_values = iter([1.0, 1.0])
    adapter = CodexCodingAgentRuntimeAdapter(FakeGateway(), clock=lambda: next(clock_values))
    with tempfile.TemporaryDirectory() as temporary:
        result = adapter.start(runtime_request(Path(temporary)))
    tampered = {**result, "output_artifact_digest": "0" * 64}
    expect_contract_error(lambda: validate_runtime_result(tampered))


def test_continuation_is_explicitly_unavailable() -> None:
    adapter = CodexCodingAgentRuntimeAdapter(FakeGateway())
    try:
        adapter.continue_contribution("session-unavailable", "continue")
    except RuntimeContinuationUnavailable as exc:
        assert "ephemeral" in str(exc)
    else:
        raise AssertionError("Expected RuntimeContinuationUnavailable.")


def test_failed_result_has_bounded_diagnostics_and_no_false_output() -> None:
    clock_values = iter([2.0, 2.010])
    adapter = CodexCodingAgentRuntimeAdapter(
        FailingGateway(), clock=lambda: next(clock_values)
    )
    with tempfile.TemporaryDirectory() as temporary:
        result = adapter.start(runtime_request(Path(temporary)))
    assert result["status"] == "failed"
    assert result["proposal"] is None
    assert result["output_artifact_digest"] is None
    assert result["diagnostics"]["available"] is True
    assert result["diagnostics"]["category"] == "ProviderInvocationError"
    assert len(result["diagnostics"]["message"]) == 256
    assert result["usage"]["available"] is False
    assert result["cost"]["available"] is False
    assert result["authority"]["mutation_authorized"] is False


def test_non_network_vertical_slice_uses_real_gateway_and_codex_adapter() -> None:
    proposal = {"summary": "grounded offline vertical slice"}
    adapter = CodexProviderAdapter()
    gateway = ProviderGateway([adapter])
    clock_values = iter([4.0, 4.050])
    runtime = CodexCodingAgentRuntimeAdapter(gateway, clock=lambda: next(clock_values))
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        fake_codex = root / "codex"
        fake_codex.write_text(
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys\n"
            "args = sys.argv[1:]\n"
            "sys.stdin.read()\n"
            "output = pathlib.Path(args[args.index('--output-last-message') + 1])\n"
            f"output.write_text(json.dumps({proposal!r}), encoding='utf-8')\n",
            encoding="utf-8",
        )
        fake_codex.chmod(0o755)
        provider_probe = {
            "availability": "available",
            "authentication": "authenticated",
            "readiness": "ready",
            "executable": str(fake_codex),
            "version": "codex-cli deterministic-test-double",
            "selected_model": None,
            "reason": "ready",
        }
        with (
            patch.object(adapter, "probe", return_value=provider_probe),
            patch("ai_provider_codex.shutil.which", return_value=str(fake_codex)),
        ):
            result = runtime.start(runtime_request(root))
    assert result["status"] == "succeeded"
    assert result["proposal"] == proposal
    assert result["context_digest"] == DIGEST_A
    assert result["input_artifact_digest"] == DIGEST_B
    assert result["authority"]["execution_authorized"] is False
    assert result["diagnostics"]["available"] is False


def test_user_facing_cli_vertical_slice_is_deterministic_and_offline() -> None:
    proposal = {"summary": "user-facing offline runtime slice"}
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        fake_codex = root / "codex"
        fake_codex.write_text(
            "#!/usr/bin/env python3\n"
            "import json, pathlib, sys\n"
            "args = sys.argv[1:]\n"
            "if args == ['--version']:\n"
            "    print('codex-cli offline-dogfood')\n"
            "elif args == ['login', 'status']:\n"
            "    raise SystemExit(0)\n"
            "elif args and args[0] == 'exec':\n"
            "    sys.stdin.read()\n"
            "    output = pathlib.Path(args[args.index('--output-last-message') + 1])\n"
            f"    output.write_text(json.dumps({proposal!r}), encoding='utf-8')\n"
            "else:\n"
            "    raise SystemExit(2)\n",
            encoding="utf-8",
        )
        fake_codex.chmod(0o755)
        request_path = root / "runtime-request.json"
        request_path.write_text(json.dumps(runtime_request(root)), encoding="utf-8")
        environment = dict(os.environ)
        environment["PATH"] = str(root) + os.pathsep + environment.get("PATH", "")
        completed = subprocess.run(
            [str(SCRIPT_DIR.parent / "ai"), "provider", "runtime", "run", str(request_path)],
            cwd=SCRIPT_DIR.parent,
            env=environment,
            text=True,
            capture_output=True,
            check=False,
            timeout=30,
        )
    assert completed.returncode == 0, completed.stderr
    assert completed.stderr == ""
    result = json.loads(completed.stdout)
    assert result["record_type"] == "coding_agent_runtime_result"
    assert result["status"] == "succeeded"
    assert result["proposal"] == proposal
    assert result["provider"]["runtime_version"] == "codex-cli offline-dogfood"
    assert result["provider_session"]["available"] is False
    assert result["authority"]["execution_authorized"] is False


def main() -> None:
    tests = [
        test_contract_validation_rejects_scope_and_digest_expansion,
        test_codex_capability_projection_is_factual_and_proposal_only,
        test_probe_normalizes_live_gateway_status_without_claims,
        test_success_result_preserves_authority_and_unavailable_facts,
        test_malformed_provider_result_is_a_structured_failure,
        test_result_collection_rejects_tampering,
        test_continuation_is_explicitly_unavailable,
        test_failed_result_has_bounded_diagnostics_and_no_false_output,
        test_non_network_vertical_slice_uses_real_gateway_and_codex_adapter,
        test_user_facing_cli_vertical_slice_is_deterministic_and_offline,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} coding-agent runtime tests passed.")


if __name__ == "__main__":
    main()
