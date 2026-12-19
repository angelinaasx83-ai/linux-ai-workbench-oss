#!/usr/bin/env python3
"""Focused behavioral tests for the P6.1 provider-neutral gateway."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any


SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from ai_provider_gateway import (  # noqa: E402
    ProviderContractError,
    ProviderGateway,
    ProviderNotReadyError,
    ProviderUnavailableError,
    UnknownProviderError,
    UnsupportedCapabilityError,
    make_provider_invocation,
    serialize_provider_capability_contract,
    serialize_provider_response,
    serialize_provider_status,
)


def ready_probe() -> dict[str, Any]:
    return {
        "availability": "available",
        "authentication": "authenticated",
        "readiness": "ready",
        "executable": "/test/provider",
        "version": "provider test-version",
        "selected_model": None,
        "reason": "ready",
    }


class FakeAdapter:
    def __init__(
        self,
        provider_id: str = "fake",
        *,
        capabilities: list[str] | None = None,
        probe: dict[str, Any] | None = None,
        proposal: Any = None,
    ) -> None:
        self.provider_id = provider_id
        self.capabilities = capabilities or ["bounded_workflow_proposal"]
        self.probe_result = probe or ready_probe()
        self.proposal = {"steps": []} if proposal is None else proposal
        self.probe_calls = 0
        self.invoke_calls = 0

    def capability_contract(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "record_type": "provider_capability_contract",
            "provider_id": self.provider_id,
            "display_name": f"{self.provider_id} test provider",
            "capabilities": self.capabilities,
            "invocation_mode": "ephemeral_read_only",
        }

    def probe(self) -> dict[str, Any]:
        self.probe_calls += 1
        return dict(self.probe_result)

    def invoke(self, invocation: dict[str, Any]) -> Any:
        self.invoke_calls += 1
        assert invocation["provider_id"] == self.provider_id
        return self.proposal


def invocation(
    provider_id: str = "fake",
    capability: str = "bounded_workflow_proposal",
) -> dict[str, Any]:
    with tempfile.TemporaryDirectory() as temporary:
        return make_provider_invocation(
            provider_id=provider_id,
            requested_capability=capability,
            repository_root=Path(temporary),
            prompt="Return one bounded proposal.",
            output_schema={"type": "object"},
        )


def expect_exception(exception_type: type[Exception], action: Any) -> Exception:
    try:
        action()
    except exception_type as exc:
        return exc
    raise AssertionError(f"Expected {exception_type.__name__}.")


def test_capability_contract_has_canonical_serialization() -> None:
    adapter = FakeAdapter(capabilities=["alpha", "bounded_workflow_proposal"])
    contract = ProviderGateway([adapter]).capability_contract("fake")
    serialized = serialize_provider_capability_contract(contract)
    assert serialized == (
        '{"capabilities":["alpha","bounded_workflow_proposal"],'
        '"display_name":"fake test provider",'
        '"invocation_mode":"ephemeral_read_only","provider_id":"fake",'
        '"record_type":"provider_capability_contract","schema_version":1}'
    )
    assert json.loads(serialized) == contract


def test_malformed_capability_data_fails_registration() -> None:
    malformed = FakeAdapter(capabilities=["zeta", "alpha", "alpha"])
    expect_exception(ProviderContractError, lambda: ProviderGateway([malformed]))


def test_discovery_is_sorted_and_unknown_provider_fails_closed() -> None:
    gateway = ProviderGateway([FakeAdapter("zeta"), FakeAdapter("alpha")])
    assert gateway.provider_ids() == ("alpha", "zeta")
    expect_exception(
        UnknownProviderError,
        lambda: gateway.capability_contract("missing"),
    )


def test_status_separates_runtime_and_requested_support() -> None:
    gateway = ProviderGateway([FakeAdapter()])
    supported = gateway.status(
        "fake",
        requested_capability="bounded_workflow_proposal",
    )
    unsupported = gateway.status(
        "fake",
        requested_capability="repository_mutation",
    )
    assert supported["availability"] == "available"
    assert supported["authentication"] == "authenticated"
    assert supported["readiness"] == "ready"
    assert supported["requested_capability_supported"] is True
    assert unsupported["readiness"] == "ready"
    assert unsupported["requested_capability_supported"] is False
    assert serialize_provider_status(supported) == serialize_provider_status(
        supported
    )


def test_malformed_probe_data_fails_closed() -> None:
    malformed_probe = ready_probe()
    malformed_probe["authentication"] = "unknown"
    gateway = ProviderGateway([FakeAdapter(probe=malformed_probe)])
    expect_exception(
        ProviderContractError,
        lambda: gateway.status("fake"),
    )


def test_unsupported_capability_is_rejected_before_probe_or_invoke() -> None:
    adapter = FakeAdapter()
    gateway = ProviderGateway([adapter])
    expect_exception(
        UnsupportedCapabilityError,
        lambda: gateway.invoke(invocation(capability="repository_mutation")),
    )
    assert adapter.probe_calls == 0
    assert adapter.invoke_calls == 0


def test_unavailable_provider_is_rejected_before_invoke() -> None:
    adapter = FakeAdapter(
        probe={
            "availability": "unavailable",
            "authentication": "not_checked",
            "readiness": "not_ready",
            "executable": None,
            "version": None,
            "selected_model": None,
            "reason": "provider_unavailable",
        }
    )
    gateway = ProviderGateway([adapter])
    expect_exception(
        ProviderUnavailableError,
        lambda: gateway.invoke(invocation()),
    )
    assert adapter.invoke_calls == 0


def test_unauthenticated_provider_is_rejected_before_invoke() -> None:
    adapter = FakeAdapter(
        probe={
            "availability": "available",
            "authentication": "not_authenticated",
            "readiness": "not_ready",
            "executable": "/test/provider",
            "version": "provider test-version",
            "selected_model": None,
            "reason": "authentication_check_failed",
        }
    )
    gateway = ProviderGateway([adapter])
    expect_exception(
        ProviderNotReadyError,
        lambda: gateway.invoke(invocation()),
    )
    assert adapter.invoke_calls == 0


def test_ready_provider_returns_neutral_untrusted_response() -> None:
    proposal = {"provider_claim": "not execution permission"}
    adapter = FakeAdapter(proposal=proposal)
    response = ProviderGateway([adapter]).invoke(invocation())
    assert response == {
        "schema_version": 1,
        "record_type": "provider_response",
        "provider_id": "fake",
        "requested_capability": "bounded_workflow_proposal",
        "proposal": proposal,
    }
    assert json.loads(serialize_provider_response(response)) == response
    assert adapter.invoke_calls == 1


def test_non_json_provider_output_fails_closed() -> None:
    gateway = ProviderGateway([FakeAdapter(proposal=object())])
    expect_exception(ProviderContractError, lambda: gateway.invoke(invocation()))


def main() -> None:
    tests = [
        test_capability_contract_has_canonical_serialization,
        test_malformed_capability_data_fails_registration,
        test_discovery_is_sorted_and_unknown_provider_fails_closed,
        test_status_separates_runtime_and_requested_support,
        test_malformed_probe_data_fails_closed,
        test_unsupported_capability_is_rejected_before_probe_or_invoke,
        test_unavailable_provider_is_rejected_before_invoke,
        test_unauthenticated_provider_is_rejected_before_invoke,
        test_ready_provider_returns_neutral_untrusted_response,
        test_non_json_provider_output_fails_closed,
    ]
    for test in tests:
        test()
    print(
        f"PASS: {len(tests)}/{len(tests)} provider gateway tests passed."
    )


if __name__ == "__main__":
    main()
