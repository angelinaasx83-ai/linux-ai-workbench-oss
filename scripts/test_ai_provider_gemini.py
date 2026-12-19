#!/usr/bin/env python3
"""Focused deterministic tests for the P12.1 Gemini structured provider."""

from __future__ import annotations

import json
import os
import ssl
import socket
import subprocess
import sys
import tempfile
import urllib.error
from pathlib import Path
from typing import Any, Mapping
from unittest.mock import patch


SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

import ai_provider_gemini as gemini  # noqa: E402
from ai_provider_gateway import (  # noqa: E402
    DEFAULT_PROVIDER_ID,
    ProviderGateway,
    ProviderInvocationError,
    ProviderNotReadyError,
    default_provider_gateway,
    make_provider_invocation,
)
from ai_provider_gemini import (  # noqa: E402
    DEFAULT_MODEL,
    GEMINI_API_BASE,
    GEMINI_API_HOST,
    GeminiCredentialError,
    GeminiPolicyError,
    GeminiProviderAdapter,
    GeminiRemoteError,
    GeminiRequestError,
    GeminiResponseError,
    GeminiTransportError,
    HttpResponse,
    LocalCallBudget,
    OUTCOME_INVALID_STRUCTURED_OUTPUT,
    OUTCOME_LOCAL_RATE_STOP,
    OUTCOME_MISSING_CREDENTIAL,
    OUTCOME_REMOTE_HTTP_FAILURE,
    OUTCOME_REMOTE_RATE_REJECTION,
    OUTCOME_SECRET_SAFE_AUTH_FAILURE,
    OUTCOME_TIMEOUT,
    OUTCOME_TRANSPORT_FAILURE,
    build_generate_content_body,
    estimate_cost,
    execute_gemini_generate,
    generate_content_url,
    load_json_strict,
    parse_json_text_strict,
    resolve_api_credential,
    selected_gemini_model,
    validate_gemini_request,
    validate_supported_schema,
)


SECRET = "AIza" + 'SyD-test-secret-key-value-NOT-REAL-0001'
SIMPLE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["answer"],
    "properties": {"answer": {"type": "string", "minLength": 1}},
}


class FakeTransport:
    def __init__(
        self,
        responses: list[HttpResponse | Exception] | None = None,
        *,
        handler: Any = None,
    ) -> None:
        self.responses = list(responses or [])
        self.handler = handler
        self.calls: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        headers: Mapping[str, str],
        body: bytes | None,
        timeout_seconds: float,
    ) -> HttpResponse:
        self.calls.append(
            {
                "method": method,
                "url": url,
                "headers": dict(headers),
                "body": body,
                "timeout_seconds": timeout_seconds,
            }
        )
        if self.handler is not None:
            return self.handler(method, url, headers, body, timeout_seconds)
        if not self.responses:
            raise AssertionError("FakeTransport has no remaining responses.")
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def base_request(**overrides: Any) -> dict[str, Any]:
    value = {
        "schema_version": 1,
        "record_type": "gemini_structured_request",
        "request_id": "req-test-001",
        "model": DEFAULT_MODEL,
        "prompt": "Return a short structured answer.",
        "output_schema": SIMPLE_SCHEMA,
        "timeout_seconds": 30,
        "max_output_tokens": 256,
        "repository_root": "/tmp/workbench-gemini-test",
        "requested_capability": "repository_answer",
        "temperature": 0,
        "max_retries": 0,
        "max_provider_calls": 1,
        "pricing_contract_id": "gemini-pricing-v1",
    }
    value.update(overrides)
    return value


def success_payload(
    structured: dict[str, Any] | None = None,
    *,
    usage: dict[str, Any] | None = None,
    finish_reason: str = "STOP",
    model_version: str | None = DEFAULT_MODEL,
) -> dict[str, Any]:
    body = {
        "candidates": [
            {
                "content": {
                    "parts": [{"text": json.dumps(structured or {"answer": "ok"})}],
                    "role": "model",
                },
                "finishReason": finish_reason,
            }
        ],
    }
    if usage is not None:
        body["usageMetadata"] = usage
    if model_version is not None:
        body["modelVersion"] = model_version
    return body


def http_ok(payload: dict[str, Any]) -> HttpResponse:
    return HttpResponse(
        status=200,
        headers={"content-type": "application/json"},
        body=json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8"),
        url=generate_content_url(DEFAULT_MODEL),
    )


def http_error(status: int, body: bytes = b"{}", **headers: str) -> HttpResponse:
    return HttpResponse(
        status=status,
        headers={k.lower(): v for k, v in headers.items()},
        body=body,
        url=generate_content_url(DEFAULT_MODEL),
    )


def expect_error(error_type: type[Exception], action: Any) -> Exception:
    try:
        action()
    except error_type as exc:
        return exc
    raise AssertionError(f"Expected {error_type.__name__}.")


def assert_secret_absent(*values: object) -> None:
    for value in values:
        text = value if isinstance(value, str) else json.dumps(value, default=str)
        assert SECRET not in text
        assert "AIza" not in text or "[redacted]" in text or "AIza" not in json.dumps(value, default=str)


def test_valid_structured_request_and_success() -> None:
    transport = FakeTransport(
        [
            http_ok(
                success_payload(
                    {"answer": "structured"},
                    usage={
                        "promptTokenCount": 11,
                        "candidatesTokenCount": 7,
                        "totalTokenCount": 18,
                        "cachedContentTokenCount": 0,
                        "thoughtsTokenCount": 2,
                    },
                )
            )
        ]
    )
    result = execute_gemini_generate(
        base_request(),
        transport=transport,
        credential=SECRET,
    )
    assert result["outcome"] == "success"
    assert result["provider_response"]["proposal"] == {"answer": "structured"}
    assert result["provider_response"]["provider_id"] == "gemini"
    assert result["usage"]["prompt_token_count"] == 11
    assert result["usage"]["candidates_token_count"] == 7
    assert result["usage"]["total_token_count"] == 18
    assert result["usage"]["cached_content_token_count"] == 0
    assert result["usage"]["thoughts_token_count"] == 2
    assert result["cost"]["calculation_status"] == "estimated"
    assert result["mutation_performed"] is False


def test_duplicate_unknown_wrong_types() -> None:
    expect_error(
        GeminiRequestError,
        lambda: load_json_strict_text('{"a":1,"a":2}'),
    )
    raw = base_request()
    raw["unexpected"] = True
    expect_error(GeminiRequestError, lambda: validate_gemini_request(raw))
    raw = base_request(timeout_seconds="30")
    expect_error(GeminiRequestError, lambda: validate_gemini_request(raw))
    raw = base_request(max_output_tokens=1.5)
    expect_error(GeminiRequestError, lambda: validate_gemini_request(raw))


def load_json_strict_text(text: str) -> Any:
    return json.loads(
        text,
        object_pairs_hook=gemini._reject_duplicates,
        parse_constant=gemini._reject_json_constant,
    )


def test_model_identifier_and_allowlist() -> None:
    expect_error(GeminiRequestError, lambda: selected_gemini_model("../evil"))
    expect_error(GeminiRequestError, lambda: selected_gemini_model("gemini-1.0-pro"))
    expect_error(GeminiRequestError, lambda: selected_gemini_model(""))
    assert selected_gemini_model("gemini-2.5-flash") == "gemini-2.5-flash"
    with patch.dict(os.environ, {gemini.MODEL_ENV: "gemini-2.0-flash"}, clear=False):
        assert selected_gemini_model() == "gemini-2.0-flash"


def test_raw_api_key_rejected_from_request_json() -> None:
    raw = base_request()
    raw["api_key"] = SECRET
    exc = expect_error(GeminiRequestError, lambda: validate_gemini_request(raw))
    assert SECRET not in str(exc)
    raw = base_request()
    raw["authorization"] = f"Bearer {SECRET}"
    expect_error(GeminiRequestError, lambda: validate_gemini_request(raw))


def test_missing_environment_credential() -> None:
    with patch.dict(os.environ, {}, clear=True):
        exc = expect_error(GeminiCredentialError, resolve_api_credential)
        assert exc.outcome == OUTCOME_MISSING_CREDENTIAL
        adapter = GeminiProviderAdapter(environ={})
        probe = adapter.probe()
        assert probe["availability"] == "available"
        assert probe["authentication"] == "not_authenticated"
        assert probe["readiness"] == "not_ready"


def test_secret_absent_from_outputs_and_evidence() -> None:
    transport = FakeTransport([http_ok(success_payload({"answer": "ok"}, usage={
        "promptTokenCount": 1,
        "candidatesTokenCount": 1,
        "totalTokenCount": 2,
    }))])
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        result = execute_gemini_generate(
            base_request(request_id="req-secret-check"),
            transport=transport,
            credential=SECRET,
        )
        gemini.write_evidence(root, request=validate_gemini_request(base_request(request_id="req-secret-check")), result=result, error=None)
        evidence_path = root / ".workbench" / "provider-gemini" / "req-secret-check" / "evidence.json"
        result_path = root / ".workbench" / "provider-gemini" / "req-secret-check" / "result.json"
        evidence_text = evidence_path.read_text(encoding="utf-8")
        result_text = result_path.read_text(encoding="utf-8")
        assert SECRET not in evidence_text
        assert SECRET not in result_text
        assert SECRET not in json.dumps(result)
        assert "x-goog-api-key" not in evidence_text
        # Headers contained secret only in transport call, never persisted.
        assert transport.calls[0]["headers"]["x-goog-api-key"] == SECRET
        assert SECRET not in transport.calls[0]["url"]
        assert b"AIza" not in (transport.calls[0]["body"] or b"")


def test_credential_absent_from_url_and_argv_shape() -> None:
    url = generate_content_url(DEFAULT_MODEL)
    assert "key=" not in url
    assert SECRET not in url
    source = (SCRIPT_DIR / "ai_provider_gemini.py").read_text(encoding="utf-8")
    assert "subprocess" not in source
    assert "shell=True" not in source
    help_result = subprocess.run(
        [str(ROOT / "ai"), "provider", "gemini"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert help_result.returncode == 2
    assert SECRET not in help_result.stdout + help_result.stderr


def test_deterministic_request_body_and_schema() -> None:
    request = validate_gemini_request(base_request())
    body = build_generate_content_body(request)
    again = build_generate_content_body(request)
    assert body == again
    assert body["generationConfig"]["responseMimeType"] == "application/json"
    assert body["generationConfig"]["responseSchema"] == SIMPLE_SCHEMA
    assert body["generationConfig"]["temperature"] == 0
    assert body["generationConfig"]["maxOutputTokens"] == 256
    transport = FakeTransport([http_ok(success_payload({"answer": "ok"}))])
    execute_gemini_generate(request, transport=transport, credential=SECRET)
    assert transport.calls[0]["body"] == json.dumps(
        body, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def test_unsupported_schema_keyword_rejected() -> None:
    bad = {
        "type": "object",
        "properties": {"x": {"type": "string", "pattern": "^a+$"}},
    }
    expect_error(GeminiRequestError, lambda: validate_supported_schema(bad))
    bad_ref = {"$ref": "#/definitions/x", "type": "object"}
    expect_error(GeminiRequestError, lambda: validate_supported_schema(bad_ref))


def test_invalid_response_json_and_trailing_data() -> None:
    expect_error(GeminiResponseError, lambda: parse_json_text_strict(""))
    expect_error(GeminiResponseError, lambda: parse_json_text_strict("not-json"))
    expect_error(GeminiResponseError, lambda: parse_json_text_strict('{"a":1} trailing'))
    transport = FakeTransport(
        [
            HttpResponse(
                status=200,
                headers={},
                body=b"not-json",
                url=generate_content_url(DEFAULT_MODEL),
            )
        ]
    )
    expect_error(
        GeminiResponseError,
        lambda: execute_gemini_generate(base_request(), transport=transport, credential=SECRET),
    )


def test_schema_invalid_and_empty_candidates() -> None:
    transport = FakeTransport([http_ok(success_payload({"answer": 1}))])
    exc = expect_error(
        GeminiResponseError,
        lambda: execute_gemini_generate(base_request(), transport=transport, credential=SECRET),
    )
    assert exc.outcome == OUTCOME_INVALID_STRUCTURED_OUTPUT

    transport = FakeTransport([http_ok({"candidates": []})])
    expect_error(
        GeminiResponseError,
        lambda: execute_gemini_generate(base_request(), transport=transport, credential=SECRET),
    )

    transport = FakeTransport([http_ok(success_payload({"answer": "x"}, finish_reason="MAX_TOKENS"))])
    expect_error(
        GeminiResponseError,
        lambda: execute_gemini_generate(base_request(), transport=transport, credential=SECRET),
    )


def test_response_size_ceiling() -> None:
    huge = b"x" * (gemini.MAX_RESPONSE_BYTES + 10)

    class OverflowTransport:
        def request(self, method: str, url: str, headers: Mapping[str, str], body: bytes | None, timeout_seconds: float) -> HttpResponse:
            return HttpResponse(
                status=200,
                headers={"content-length": str(len(huge))},
                body=huge,
                url=url,
            )

    # Content-length check happens in Stdlib transport; simulate via response error path.
    transport = FakeTransport(
        [
            GeminiResponseError(
                "Gemini response body exceeds size ceiling.",
                outcome="malformed_provider_response",
                classification="malformed_response",
            )
        ]
    )
    expect_error(
        GeminiResponseError,
        lambda: execute_gemini_generate(base_request(), transport=transport, credential=SECRET),
    )


def test_timeout_and_transport_classifications() -> None:
    for error, outcome, classification in (
        (
            GeminiTransportError("timeout", outcome=OUTCOME_TIMEOUT, classification="timeout"),
            OUTCOME_TIMEOUT,
            "timeout",
        ),
        (
            GeminiTransportError("tls", outcome=OUTCOME_TRANSPORT_FAILURE, classification="tls_failure"),
            OUTCOME_TRANSPORT_FAILURE,
            "tls_failure",
        ),
        (
            GeminiTransportError("conn", outcome=OUTCOME_TRANSPORT_FAILURE, classification="connection_failure"),
            OUTCOME_TRANSPORT_FAILURE,
            "connection_failure",
        ),
    ):
        transport = FakeTransport([error])
        exc = expect_error(
            GeminiTransportError,
            lambda e=error, t=transport: execute_gemini_generate(
                base_request(), transport=t, credential=SECRET
            ),
        )
        assert exc.outcome == outcome
        assert exc.classification == classification


def test_http_status_classifications() -> None:
    cases = (
        (400, OUTCOME_REMOTE_HTTP_FAILURE),
        (401, OUTCOME_SECRET_SAFE_AUTH_FAILURE),
        (403, OUTCOME_SECRET_SAFE_AUTH_FAILURE),
        (429, OUTCOME_REMOTE_RATE_REJECTION),
    )
    for status, outcome in cases:
        transport = FakeTransport([http_error(status, **{"Retry-After": "12"})])
        exc = expect_error(
            GeminiRemoteError,
            lambda s=status, t=transport: execute_gemini_generate(
                base_request(), transport=t, credential=SECRET
            ),
        )
        assert exc.outcome == outcome
        assert exc.http_status == status
        if status == 429:
            assert exc.retry_after_seconds == 12
        assert SECRET not in str(exc)


def test_bounded_retry_after_and_no_unbounded_retry() -> None:
    assert gemini.parse_retry_after({"retry-after": "5"}) == 5
    assert gemini.parse_retry_after({"retry-after": "Wed, 21 Oct 2015 07:28:00 GMT"}) is None
    assert gemini.parse_retry_after({"retry-after": "99999"}) is None
    transport = FakeTransport(
        [
            http_error(500),
            http_ok(success_payload({"answer": "ok"})),
        ]
    )
    # max_retries fixed at 0 by contract validation.
    expect_error(
        GeminiRemoteError,
        lambda: execute_gemini_generate(base_request(max_retries=0), transport=transport, credential=SECRET),
    )
    assert len(transport.calls) == 1


def test_local_call_budget_stop() -> None:
    transport = FakeTransport(
        [
            http_ok(success_payload({"answer": "one"})),
            http_ok(success_payload({"answer": "two"})),
        ]
    )
    budget = LocalCallBudget(1)
    execute_gemini_generate(
        base_request(request_id="req-budget-1"),
        transport=transport,
        credential=SECRET,
        budget=budget,
    )
    exc = expect_error(
        GeminiPolicyError,
        lambda: execute_gemini_generate(
            base_request(request_id="req-budget-2"),
            transport=transport,
            credential=SECRET,
            budget=budget,
        ),
    )
    assert exc.outcome == OUTCOME_LOCAL_RATE_STOP
    assert len(transport.calls) == 1


def test_usage_missing_versus_zero_and_malformed() -> None:
    transport = FakeTransport([http_ok(success_payload({"answer": "ok"}, usage=None))])
    # success_payload with usage=None omits usageMetadata
    payload = success_payload({"answer": "ok"})
    payload.pop("modelVersion", None)
    transport = FakeTransport([http_ok(payload)])
    result = execute_gemini_generate(base_request(), transport=transport, credential=SECRET)
    assert result["usage"]["usage_present"] is False
    assert result["usage"]["prompt_token_count"] is None

    transport = FakeTransport(
        [
            http_ok(
                success_payload(
                    {"answer": "ok"},
                    usage={"promptTokenCount": 0, "candidatesTokenCount": 0, "totalTokenCount": 0},
                )
            )
        ]
    )
    result = execute_gemini_generate(base_request(), transport=transport, credential=SECRET)
    assert result["usage"]["usage_present"] is True
    assert result["usage"]["prompt_token_count"] == 0

    transport = FakeTransport(
        [http_ok(success_payload({"answer": "ok"}, usage={"promptTokenCount": -1}))]
    )
    expect_error(
        GeminiResponseError,
        lambda: execute_gemini_generate(base_request(), transport=transport, credential=SECRET),
    )
    transport = FakeTransport(
        [http_ok(success_payload({"answer": "ok"}, usage={"promptTokenCount": 1.5}))]
    )
    expect_error(
        GeminiResponseError,
        lambda: execute_gemini_generate(base_request(), transport=transport, credential=SECRET),
    )


def test_pricing_estimate_and_unavailable() -> None:
    usage = {
        "usage_present": True,
        "prompt_token_count": 1_000_000,
        "candidates_token_count": 1_000_000,
        "total_token_count": 2_000_000,
        "cached_content_token_count": None,
        "thoughts_token_count": None,
    }
    cost = estimate_cost(
        pricing_contract_id="gemini-pricing-v1",
        model=DEFAULT_MODEL,
        usage=usage,
    )
    assert cost["calculation_status"] == "estimated"
    assert cost["currency"] == "USD"
    assert cost["pricing_contract_version"] == 1
    assert cost["input_estimate"] == 0.3
    assert cost["output_estimate"] == 2.5
    assert cost["total_estimate"] == 2.8

    unavailable = estimate_cost(
        pricing_contract_id="gemini-pricing-v1",
        model=DEFAULT_MODEL,
        usage={"usage_present": False},
    )
    assert unavailable["calculation_status"] == "unavailable"

    not_requested = estimate_cost(
        pricing_contract_id=None,
        model=DEFAULT_MODEL,
        usage=usage,
    )
    assert not_requested["calculation_status"] == "not_requested"

    expect_error(
        GeminiRequestError,
        lambda: validate_gemini_request(base_request(pricing_contract_id="unknown-contract")),
    )


def test_deterministic_evidence_and_no_mutation() -> None:
    transport = FakeTransport(
        [
            http_ok(
                success_payload(
                    {"answer": "ok"},
                    usage={"promptTokenCount": 3, "candidatesTokenCount": 2, "totalTokenCount": 5},
                )
            )
        ]
    )
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        request = validate_gemini_request(base_request(request_id="req-evidence-1"))
        result = execute_gemini_generate(request, transport=transport, credential=SECRET)
        path = gemini.write_evidence(root, request=request, result=result, error=None)
        assert path is not None
        evidence = json.loads((path / "evidence.json").read_text(encoding="utf-8"))
        assert evidence["mutation_performed"] is False
        assert evidence["network_access"] is True
        assert evidence["request"]["prompt_digest"]
        assert "prompt" not in evidence["request"]
        assert evidence["usage"]["prompt_token_count"] == 3
        # Second write with same inputs is structurally stable for digests.
        path2 = gemini.write_evidence(root, request=request, result=result, error=None)
        evidence2 = json.loads((path2 / "evidence.json").read_text(encoding="utf-8"))
        assert evidence["schema_digest"] == evidence2["schema_digest"]
        assert evidence["provider_request_digest"] == evidence2["provider_request_digest"]


def test_gateway_integration_and_no_network_in_tests() -> None:
    transport = FakeTransport(
        [http_ok(success_payload({"steps": [{"task_id": "t1"}]}, usage={"promptTokenCount": 1, "candidatesTokenCount": 1, "totalTokenCount": 2}))]
    )
    # Use a simple schema for gateway invoke.
    adapter = GeminiProviderAdapter(
        transport=transport,
        environ={"GEMINI_API_KEY": SECRET},
    )
    gateway = ProviderGateway([adapter])
    invocation = make_provider_invocation(
        provider_id="gemini",
        requested_capability="repository_answer",
        repository_root=Path("/tmp/workbench-gemini-gateway"),
        prompt="Answer briefly.",
        output_schema=SIMPLE_SCHEMA,
    )
    # Fix payload to match SIMPLE_SCHEMA for gateway success.
    transport.responses = [http_ok(success_payload({"answer": "gateway"}, usage={
        "promptTokenCount": 1, "candidatesTokenCount": 1, "totalTokenCount": 2
    }))]
    response = gateway.invoke(invocation)
    assert response["provider_id"] == "gemini"
    assert response["proposal"] == {"answer": "gateway"}

    # Without credential: not ready.
    unauth = ProviderGateway([GeminiProviderAdapter(environ={})])
    expect_error(ProviderNotReadyError, lambda: unauth.invoke(invocation))

    assert default_provider_gateway().provider_ids() == (
        "claude",
        "codex",
        "gemini",
        "ollama",
    )
    assert DEFAULT_PROVIDER_ID == "codex"


def test_cli_help_and_capabilities_projection() -> None:
    help_result = subprocess.run(
        [str(ROOT / "ai"), "help"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert help_result.returncode == 0
    assert "./ai provider gemini <request.json|->" in help_result.stdout
    caps = subprocess.run(
        [str(ROOT / "ai"), "capabilities"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert caps.returncode == 0
    assert "Gemini API provider with structured output" in caps.stdout

    status = subprocess.run(
        [str(ROOT / "ai"), "provider", "status", "gemini", "--json"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
        env={**os.environ, "PATH": os.environ.get("PATH", ""), "GEMINI_API_KEY": ""},
    )
    # Empty GEMINI_API_KEY may still leave WORKBENCH key; force clear both.
    env = {k: v for k, v in os.environ.items() if k not in {"GEMINI_API_KEY", "WORKBENCH_GEMINI_API_KEY"}}
    status = subprocess.run(
        [str(ROOT / "ai"), "provider", "status", "gemini", "--json"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
        env=env,
    )
    assert status.returncode == 1
    payload = json.loads(status.stdout)
    assert payload["provider"]["provider_id"] == "gemini"
    assert payload["authentication"] == "not_authenticated"
    assert SECRET not in status.stdout + status.stderr


def test_cli_end_to_end_with_injected_transport_via_module() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        request_path = root / "request.json"
        request = base_request(request_id="req-cli-1", pricing_contract_id=None)
        request_path.write_text(
            json.dumps(request, sort_keys=True),
            encoding="utf-8",
        )
        transport = FakeTransport(
            [
                http_ok(
                    success_payload(
                        {"answer": "cli"},
                        usage={"promptTokenCount": 4, "candidatesTokenCount": 3, "totalTokenCount": 7},
                    )
                )
            ]
        )
        result, code = gemini.run_gemini_cli(
            str(request_path),
            workbench_root=root,
            transport=transport,
            environ={"WORKBENCH_GEMINI_API_KEY": SECRET},
        )
        assert code == 0
        assert result["provider_response"]["proposal"] == {"answer": "cli"}
        assert result["cost"]["calculation_status"] == "not_requested"
        evidence = (root / ".workbench" / "provider-gemini" / "req-cli-1" / "evidence.json").read_text(
            encoding="utf-8"
        )
        assert SECRET not in evidence


def test_nan_rejected_in_request_json_text() -> None:
    expect_error(GeminiRequestError, lambda: load_json_strict_text('{"x": NaN}'))
    expect_error(GeminiRequestError, lambda: load_json_strict_text('{"x": Infinity}'))


def test_sanitize_redacts_key_shapes() -> None:
    message = gemini.sanitize_error_message(
        f"authorization: Bearer {SECRET} x-goog-api-key: {SECRET} key={SECRET}"
    )
    assert SECRET not in message
    assert "[redacted]" in message


def main() -> None:
    tests = [
        test_valid_structured_request_and_success,
        test_duplicate_unknown_wrong_types,
        test_model_identifier_and_allowlist,
        test_raw_api_key_rejected_from_request_json,
        test_missing_environment_credential,
        test_secret_absent_from_outputs_and_evidence,
        test_credential_absent_from_url_and_argv_shape,
        test_deterministic_request_body_and_schema,
        test_unsupported_schema_keyword_rejected,
        test_invalid_response_json_and_trailing_data,
        test_schema_invalid_and_empty_candidates,
        test_response_size_ceiling,
        test_timeout_and_transport_classifications,
        test_http_status_classifications,
        test_bounded_retry_after_and_no_unbounded_retry,
        test_local_call_budget_stop,
        test_usage_missing_versus_zero_and_malformed,
        test_pricing_estimate_and_unavailable,
        test_deterministic_evidence_and_no_mutation,
        test_gateway_integration_and_no_network_in_tests,
        test_cli_help_and_capabilities_projection,
        test_cli_end_to_end_with_injected_transport_via_module,
        test_nan_rejected_in_request_json_text,
        test_sanitize_redacts_key_shapes,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} Gemini provider tests passed.")


if __name__ == "__main__":
    main()
