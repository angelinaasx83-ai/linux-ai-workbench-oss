#!/usr/bin/env python3
"""Deterministic mocked tests for the loopback-only Ollama provider."""

from __future__ import annotations

import json
import os
import sys
import urllib.error
from pathlib import Path
from typing import Any
from unittest.mock import patch


SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import ai_provider_ollama  # noqa: E402
from ai_agent_runner import WorkflowContractError, _validate_proposal  # noqa: E402
from ai_provider_gateway import (  # noqa: E402
    DEFAULT_PROVIDER_ID,
    ProviderContractError,
    ProviderGateway,
    ProviderInvocationError,
    default_provider_gateway,
    make_provider_invocation,
)
from ai_provider_ollama import (  # noqa: E402
    DEFAULT_OLLAMA_MODEL,
    OLLAMA_ENDPOINT,
    OLLAMA_MODEL_ENV,
    OllamaProviderAdapter,
    _request_json,
    selected_ollama_model,
)


def invocation() -> dict[str, Any]:
    return make_provider_invocation(
        provider_id="ollama",
        requested_capability="bounded_workflow_proposal",
        repository_root=Path("/tmp/test-ollama-provider"),
        prompt="Only this explicit prompt may be submitted.",
        output_schema={"type": "object"},
    )


def ready_probe() -> dict[str, Any]:
    return {
        "availability": "available",
        "authentication": "not_required",
        "readiness": "ready",
        "executable": OLLAMA_ENDPOINT,
        "version": "local-http-api",
        "selected_model": DEFAULT_OLLAMA_MODEL,
        "reason": "ready",
    }


def expect_error(error_type: type[Exception], action: Any) -> Exception:
    try:
        action()
    except error_type as exc:
        return exc
    raise AssertionError(f"Expected {error_type.__name__}.")


def test_contract_registry_default_and_fixed_boundary() -> None:
    contract = OllamaProviderAdapter().capability_contract()
    assert contract["provider_id"] == "ollama"
    assert contract["capabilities"] == [
        "bounded_workflow_proposal", "repository_answer", "repository_plan"
    ]
    assert contract["invocation_mode"] == "ephemeral_read_only"
    assert default_provider_gateway().provider_ids() == (
        "claude",
        "codex",
        "gemini",
        "ollama",
    )
    assert DEFAULT_PROVIDER_ID == "codex"
    source = (SCRIPT_DIR / "ai_provider_ollama.py").read_text(encoding="utf-8")
    assert "http://127.0.0.1:11434" in source
    assert "ProxyHandler({})" in source
    assert "_NoRedirectHandler()" in source
    for forbidden in ("ollama.com", "https://", "subprocess", "shutil", "/api/pull", '"tools":'):
        assert forbidden not in source.lower()


def test_model_override_is_narrow_and_fails_closed() -> None:
    with patch.dict(os.environ, {}, clear=True):
        assert selected_ollama_model() == DEFAULT_OLLAMA_MODEL
    with patch.dict(os.environ, {OLLAMA_MODEL_ENV: "local/model:tag"}, clear=True):
        assert selected_ollama_model() == "local/model:tag"
    for unsafe in ("", "../model", "model name", "http://host/model", "model@cloud"):
        with patch.dict(os.environ, {OLLAMA_MODEL_ENV: unsafe}, clear=True):
            expect_error(ProviderContractError, selected_ollama_model)


def test_mocked_ready_unavailable_and_missing_model_status() -> None:
    adapter = OllamaProviderAdapter()
    with patch("ai_provider_ollama._request_json", return_value={"models": [{"name": DEFAULT_OLLAMA_MODEL}]}):
        assert adapter.probe() == ready_probe()
    with patch("ai_provider_ollama._request_json", side_effect=ProviderInvocationError("offline")):
        unavailable = adapter.probe()
    assert unavailable["availability"] == "unavailable"
    assert unavailable["authentication"] == "not_required"
    assert unavailable["reason"] == "provider_unavailable"
    with patch("ai_provider_ollama._request_json", return_value={"models": [{"name": "other:local"}]}):
        missing = adapter.probe()
    assert missing["availability"] == "available"
    assert missing["readiness"] == "not_ready"
    assert missing["selected_model"] == DEFAULT_OLLAMA_MODEL
    assert missing["reason"] == "model_not_present"


def test_success_is_nonstreaming_structured_and_canonical() -> None:
    proposal = {"steps": [{"untrusted": True}]}
    adapter = OllamaProviderAdapter()
    captured: dict[str, Any] = {}

    def generate(path: str, payload: dict[str, Any], timeout: int) -> Any:
        captured.update({"path": path, "payload": payload, "timeout": timeout})
        return {"done": True, "model": DEFAULT_OLLAMA_MODEL, "response": json.dumps(proposal)}

    with patch.object(adapter, "probe", return_value=ready_probe()), patch("ai_provider_ollama._request_json", side_effect=generate):
        response = ProviderGateway([adapter]).invoke(invocation())
    assert response["provider_id"] == "ollama"
    assert response["proposal"] == proposal
    assert captured["path"] == "/api/generate"
    assert captured["payload"] == {
        "format": {"type": "object"},
        "model": DEFAULT_OLLAMA_MODEL,
        "options": {"num_predict": 4096, "seed": 0, "temperature": 0},
        "prompt": ai_provider_ollama._PROPOSAL_ENVELOPE + "Only this explicit prompt may be submitted.",
        "stream": False,
    }
    assert "repository_root" not in json.dumps(captured["payload"])


def test_malformed_runtime_and_generation_responses_fail_closed() -> None:
    adapter = OllamaProviderAdapter()
    for malformed in ({}, {"models": "bad"}, {"models": [{}]}):
        with patch("ai_provider_ollama._request_json", return_value=malformed):
            assert adapter.probe()["availability"] == "unavailable"
    bad_responses = (
        {},
        {"done": False, "model": DEFAULT_OLLAMA_MODEL, "response": "{}"},
        {"done": True, "model": "other", "response": "{}"},
        {"done": True, "model": DEFAULT_OLLAMA_MODEL, "response": "not-json"},
        {"done": True, "model": DEFAULT_OLLAMA_MODEL, "response": "[]"},
    )
    for response in bad_responses:
        with patch("ai_provider_ollama._request_json", return_value=response):
            expect_error(ProviderInvocationError, lambda: adapter.invoke(invocation()))


def test_malformed_proposal_remains_blocked_by_canonical_workflow_validation() -> None:
    malformed = {"steps": []}
    response = {
        "done": True,
        "model": DEFAULT_OLLAMA_MODEL,
        "response": json.dumps(malformed),
    }
    with patch("ai_provider_ollama._request_json", return_value=response):
        proposal = OllamaProviderAdapter().invoke(invocation())
    expect_error(WorkflowContractError, lambda: _validate_proposal(proposal))


def test_timeout_http_failure_malformed_json_and_unsafe_endpoint_fail_closed() -> None:
    adapter = OllamaProviderAdapter()
    failures = (
        TimeoutError(),
        urllib.error.HTTPError(OLLAMA_ENDPOINT, 500, "failure", {}, None),
    )
    for failure in failures:
        with patch.object(ai_provider_ollama._URL_OPENER, "open", side_effect=failure):
            expect_error(
                ProviderInvocationError,
                lambda: _request_json("/api/tags", None, 1),
            )

    class MalformedResponse:
        status = 200
        headers: dict[str, str] = {}

        def __enter__(self) -> "MalformedResponse":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

        def read(self, limit: int) -> bytes:
            return b"not-json"

    with patch.object(ai_provider_ollama._URL_OPENER, "open", return_value=MalformedResponse()):
        expect_error(
            ProviderInvocationError,
            lambda: _request_json("/api/tags", None, 1),
        )
    with patch.object(ai_provider_ollama, "OLLAMA_ENDPOINT", "http://example.com:11434"):
        expect_error(ProviderContractError, adapter.probe)


def main() -> None:
    tests = [
        test_contract_registry_default_and_fixed_boundary,
        test_model_override_is_narrow_and_fails_closed,
        test_mocked_ready_unavailable_and_missing_model_status,
        test_success_is_nonstreaming_structured_and_canonical,
        test_malformed_runtime_and_generation_responses_fail_closed,
        test_malformed_proposal_remains_blocked_by_canonical_workflow_validation,
        test_timeout_http_failure_malformed_json_and_unsafe_endpoint_fail_closed,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} Ollama provider adapter tests passed.")


if __name__ == "__main__":
    main()
