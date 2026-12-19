#!/usr/bin/env python3
"""Focused deterministic tests for provider routing and P10.1 benchmark ranking."""

from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from ai_provider_benchmark import (  # noqa: E402
    CONTEXT_COST_UNAVAILABLE_REASON,
    compute_suite_digest,
    validate_benchmark_result,
    validate_benchmark_suite,
)
from ai_provider_gateway import (  # noqa: E402
    CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
    ProviderGateway,
    ProviderInvocationError,
    make_provider_invocation,
)
from ai_provider_routing import ProviderRoutingError, select_provider  # noqa: E402


def probe(state: str = "ready") -> dict[str, Any]:
    if state == "unavailable":
        return {"availability": "unavailable", "authentication": "not_checked", "readiness": "not_ready", "executable": None, "version": None, "selected_model": None, "reason": "provider_unavailable"}
    return {"availability": "available", "authentication": "authenticated", "readiness": state, "executable": "/test/provider", "version": "test", "selected_model": None, "reason": "ready" if state == "ready" else "authentication_check_failed"}


class Adapter:
    def __init__(self, provider_id: str, state: str = "ready", *, supported: bool = True, fail: bool = False) -> None:
        self.provider_id = provider_id
        self.probe_result = probe(state)
        self.supported = supported
        self.fail = fail
        self.probe_calls = 0
        self.invoke_calls = 0

    def capability_contract(self) -> dict[str, Any]:
        capabilities = [CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL] if self.supported else ["other_capability"]
        return {"schema_version": 1, "record_type": "provider_capability_contract", "provider_id": self.provider_id, "display_name": self.provider_id, "capabilities": capabilities, "invocation_mode": "ephemeral_read_only"}

    def probe(self) -> dict[str, Any]:
        self.probe_calls += 1
        return dict(self.probe_result)

    def invoke(self, invocation: dict[str, Any]) -> Any:
        self.invoke_calls += 1
        if self.fail:
            raise ProviderInvocationError("selected provider failed")
        return {"steps": []}


def policy(privacy: str = "cloud_allowed", cost: str = "prefer_free", quota: str = "allow_unknown") -> dict[str, str]:
    return {"privacy": privacy, "cost": cost, "quota": quota}


def gateway(states: dict[str, str] | None = None, *, unsupported: set[str] | None = None, failed: set[str] | None = None) -> tuple[ProviderGateway, dict[str, Adapter]]:
    states, unsupported, failed = states or {}, unsupported or set(), failed or set()
    adapters = {provider_id: Adapter(provider_id, states.get(provider_id, "ready"), supported=provider_id not in unsupported, fail=provider_id in failed) for provider_id in ("codex", "claude", "ollama")}
    return ProviderGateway(list(adapters.values())), adapters


def choose(gw: ProviderGateway, value: dict[str, str]) -> str:
    return select_provider(gw, requested_capability=CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL, routing_policy=value)[0]


def expect_routing_error(action: Any) -> None:
    try:
        action()
    except ProviderRoutingError:
        return
    raise AssertionError("Expected ProviderRoutingError")


def test_local_free_unmetered_selects_only_ready_ollama() -> None:
    gw, adapters = gateway()
    assert choose(gw, policy("local_only", "free_only", "unmetered_only")) == "ollama"
    assert adapters["codex"].probe_calls == adapters["claude"].probe_calls == 0


def test_local_policy_fails_without_cloud_probe_when_ollama_unavailable() -> None:
    gw, adapters = gateway({"ollama": "unavailable"})
    expect_routing_error(lambda: choose(gw, policy("local_only", "free_only", "unmetered_only")))
    assert adapters["codex"].probe_calls == adapters["claude"].probe_calls == 0
    assert sum(item.invoke_calls for item in adapters.values()) == 0


def test_prefer_free_order_is_ollama_then_codex_then_claude() -> None:
    assert choose(gateway()[0], policy()) == "ollama"
    assert choose(gateway({"ollama": "not_ready"})[0], policy()) == "codex"
    assert choose(gateway({"ollama": "not_ready", "codex": "unavailable"})[0], policy()) == "claude"


def test_paid_allowed_order_is_codex_then_claude_then_ollama() -> None:
    paid = policy(cost="paid_allowed")
    assert choose(gateway()[0], paid) == "codex"
    assert choose(gateway({"codex": "unavailable"})[0], paid) == "claude"
    assert choose(gateway({"codex": "unavailable", "claude": "not_ready"})[0], paid) == "ollama"


def test_free_and_unmetered_policies_exclude_cloud_without_probe() -> None:
    for value in (policy(cost="free_only"), policy(quota="unmetered_only")):
        gw, adapters = gateway({"ollama": "unavailable"})
        expect_routing_error(lambda value=value, gw=gw: choose(gw, value))
        assert adapters["codex"].probe_calls == adapters["claude"].probe_calls == 0


def test_unsupported_candidates_are_excluded_without_probe() -> None:
    gw, adapters = gateway(unsupported={"ollama"})
    assert choose(gw, policy()) == "codex"
    assert adapters["ollama"].probe_calls == 0


def test_no_eligible_provider_invokes_nobody() -> None:
    gw, adapters = gateway({"ollama": "unavailable", "codex": "unavailable", "claude": "not_ready"})
    expect_routing_error(lambda: choose(gw, policy()))
    assert sum(item.invoke_calls for item in adapters.values()) == 0


def test_malformed_policy_fails_before_probe_or_invoke() -> None:
    malformed = [None, {}, {"privacy": "local_only", "cost": "free_only", "quota": "unknown"}, {**policy(), "extra": True}]
    for value in malformed:
        gw, adapters = gateway()
        expect_routing_error(lambda value=value, gw=gw: choose(gw, value))
        assert sum(item.probe_calls + item.invoke_calls for item in adapters.values()) == 0


def test_routing_does_not_generate_and_returns_decision_evidence() -> None:
    gw, adapters = gateway()
    selected, evidence = select_provider(gw, requested_capability=CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL, routing_policy=policy())
    assert selected == "ollama"
    assert sum(item.invoke_calls for item in adapters.values()) == 0
    assert evidence == {"schema_version": 1, "record_type": "provider_routing_decision", "selected_provider": "ollama", "requested_capability": CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL, "routing_policy": policy(), "decision_reason": "first_eligible_provider_in_deterministic_order"}


def test_selected_invocation_failure_never_falls_back() -> None:
    gw, adapters = gateway(failed={"ollama"})
    with tempfile.TemporaryDirectory() as temporary:
        invocation = make_provider_invocation(provider_id="auto", requested_capability=CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL, repository_root=Path(temporary), prompt="proposal", output_schema={})
        try:
            gw.route_and_invoke(invocation, policy())
        except ProviderInvocationError:
            pass
        else:
            raise AssertionError("Expected selected provider failure")
    assert adapters["ollama"].invoke_calls == 1
    assert adapters["codex"].invoke_calls == adapters["claude"].invoke_calls == 0


def test_auto_gateway_response_contains_factual_routing_evidence() -> None:
    gw, _ = gateway()
    with tempfile.TemporaryDirectory() as temporary:
        invocation = make_provider_invocation(provider_id="auto", requested_capability=CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL, repository_root=Path(temporary), prompt="proposal", output_schema={})
        response = gw.route_and_invoke(invocation, policy())
    assert response["provider_id"] == "ollama"
    assert response["routing"]["selected_provider"] == "ollama"


def _measurement(
    *,
    case_id: str,
    provider_id: str,
    outcome: str,
    failure_class: str | None,
    latency_ms: int | None,
    context_size_bytes: int | None = 100,
    context_cost: Any = None,
    context_cost_unit: Any = None,
    context_cost_reason: Any = CONTEXT_COST_UNAVAILABLE_REASON,
) -> dict[str, Any]:
    return {
        "case_id": case_id,
        "provider_id": provider_id,
        "requested_capability": CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
        "outcome": outcome,
        "failure_class": failure_class,
        "latency_ms": latency_ms,
        "context_size_bytes": context_size_bytes,
        "context_cost": context_cost,
        "context_cost_unit": context_cost_unit,
        "context_cost_reason": context_cost_reason,
    }


def _summary(provider_id: str, *, pass_count: int, fail_count: int = 0, latency: float | None = None, size: float | None = None) -> dict[str, Any]:
    return {
        "provider_id": provider_id,
        "case_count": pass_count + fail_count,
        "pass_count": pass_count,
        "fail_count": fail_count,
        "skipped_count": 0,
        "median_latency_ms": latency,
        "median_context_size_bytes": size,
        "context_cost_available": False,
    }


def benchmark_evidence(
    measurements: list[dict[str, Any]],
    *,
    providers: list[str] | None = None,
    suite_id: str = "provider-routing-v1",
    suite_digest: str | None = None,
    capability: str = CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
) -> dict[str, Any]:
    suite = {
        "schema_version": 1,
        "record_type": "provider_benchmark_suite",
        "suite_id": suite_id,
        "requested_capability": capability,
        "description": "routing test suite",
        "cases": [
            {
                "case_id": "single-file-exact-replace",
                "objective": "Change value.txt",
                "constraints": ["one step"],
            }
        ],
    }
    validate_benchmark_suite(suite)
    digest = suite_digest or compute_suite_digest(suite)
    requested = providers or sorted({item["provider_id"] for item in measurements})
    summaries = []
    for provider_id in requested:
        items = [item for item in measurements if item["provider_id"] == provider_id]
        pass_count = sum(1 for item in items if item["outcome"] == "pass")
        fail_count = sum(1 for item in items if item["outcome"] == "fail")
        latencies = [item["latency_ms"] for item in items if item["latency_ms"] is not None]
        sizes = [item["context_size_bytes"] for item in items if item["context_size_bytes"] is not None]
        summaries.append(
            _summary(
                provider_id,
                pass_count=pass_count,
                fail_count=fail_count,
                latency=(sorted(latencies)[len(latencies) // 2] if latencies else None),
                size=(sorted(sizes)[len(sizes) // 2] if sizes else None),
            )
        )
    return validate_benchmark_result(
        {
            "schema_version": 1,
            "record_type": "provider_benchmark_result",
            "suite_id": suite_id,
            "suite_digest": digest,
            "repository_root": "/tmp/repository",
            "repository_head": "abc123",
            "requested_providers": requested,
            "requested_capability": capability,
            "total_case_count": 1,
            "measurements": measurements,
            "provider_summaries": summaries,
        }
    )


def test_routing_hard_policy_filters_applied_before_benchmark_ranking() -> None:
    # Cloud providers have stronger synthetic benchmark evidence, but local_only
    # policy must still exclude them before ranking.
    evidence = benchmark_evidence(
        [
            _measurement(case_id="c1", provider_id="codex", outcome="pass", failure_class=None, latency_ms=1),
            _measurement(case_id="c1", provider_id="claude", outcome="pass", failure_class=None, latency_ms=1),
            _measurement(case_id="c1", provider_id="ollama", outcome="fail", failure_class="provider_invocation_error", latency_ms=500),
        ],
        providers=["codex", "claude", "ollama"],
    )
    gw, adapters = gateway()
    selected, decision = select_provider(
        gw,
        requested_capability=CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
        routing_policy=policy("local_only", "free_only", "unmetered_only"),
        benchmark_evidence=evidence,
    )
    assert selected == "ollama"
    assert decision["benchmark_evidence_used"] is True
    assert adapters["codex"].probe_calls == adapters["claude"].probe_calls == 0
    assert sum(item.invoke_calls for item in adapters.values()) == 0


def test_successful_benchmark_evidence_changes_selection_among_eligible_providers() -> None:
    # prefer_free static order is ollama, codex, claude. Evidence making only
    # codex successful must select codex instead of the static first eligible.
    evidence = benchmark_evidence(
        [
            _measurement(case_id="c1", provider_id="ollama", outcome="fail", failure_class="malformed_provider_output", latency_ms=10),
            _measurement(case_id="c1", provider_id="codex", outcome="pass", failure_class=None, latency_ms=20),
            _measurement(case_id="c1", provider_id="claude", outcome="fail", failure_class="provider_invocation_error", latency_ms=30),
        ],
        providers=["ollama", "codex", "claude"],
    )
    selected, decision = select_provider(
        gateway()[0],
        requested_capability=CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
        routing_policy=policy(),
        benchmark_evidence=evidence,
    )
    assert selected == "codex"
    assert decision["decision_reason"] == "benchmark_success_before_no_success"
    assert decision["benchmark_evidence_used"] is True


def test_no_evidence_routing_remains_backward_compatible() -> None:
    gw, adapters = gateway()
    selected, evidence = select_provider(
        gw,
        requested_capability=CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
        routing_policy=policy(),
    )
    assert selected == "ollama"
    assert evidence == {
        "schema_version": 1,
        "record_type": "provider_routing_decision",
        "selected_provider": "ollama",
        "requested_capability": CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
        "routing_policy": policy(),
        "decision_reason": "first_eligible_provider_in_deterministic_order",
    }
    assert "benchmark_evidence_used" not in evidence
    assert sum(item.invoke_calls for item in adapters.values()) == 0


def test_benchmark_ties_use_existing_deterministic_order() -> None:
    evidence = benchmark_evidence(
        [
            _measurement(case_id="c1", provider_id="ollama", outcome="pass", failure_class=None, latency_ms=50, context_size_bytes=200),
            _measurement(case_id="c1", provider_id="codex", outcome="pass", failure_class=None, latency_ms=50, context_size_bytes=200),
            _measurement(case_id="c1", provider_id="claude", outcome="pass", failure_class=None, latency_ms=50, context_size_bytes=200),
        ],
        providers=["ollama", "codex", "claude"],
    )
    selected, decision = select_provider(
        gateway()[0],
        requested_capability=CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
        routing_policy=policy(),
        benchmark_evidence=evidence,
    )
    assert selected == "ollama"
    assert decision["tie_break_reason"] == "static_provider_order"


def test_routing_performs_no_generation_invocation_with_evidence() -> None:
    evidence = benchmark_evidence(
        [
            _measurement(case_id="c1", provider_id="codex", outcome="pass", failure_class=None, latency_ms=5),
        ],
        providers=["codex", "claude", "ollama"],
    )
    gw, adapters = gateway()
    select_provider(
        gw,
        requested_capability=CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
        routing_policy=policy(cost="paid_allowed"),
        benchmark_evidence=evidence,
    )
    assert sum(item.invoke_calls for item in adapters.values()) == 0


def test_selected_invocation_failure_still_receives_no_automatic_fallback_with_evidence() -> None:
    evidence = benchmark_evidence(
        [
            _measurement(case_id="c1", provider_id="ollama", outcome="pass", failure_class=None, latency_ms=5),
            _measurement(case_id="c1", provider_id="codex", outcome="pass", failure_class=None, latency_ms=50),
        ],
        providers=["ollama", "codex", "claude"],
    )
    gw, adapters = gateway(failed={"ollama"})
    # route_and_invoke does not accept benchmark evidence; selection without
    # evidence still fails closed without fallback. Explicit select_provider with
    # evidence also never invokes during selection.
    selected, _decision = select_provider(
        gw,
        requested_capability=CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
        routing_policy=policy(),
        benchmark_evidence=evidence,
    )
    assert selected == "ollama"
    assert sum(item.invoke_calls for item in adapters.values()) == 0
    with tempfile.TemporaryDirectory() as temporary:
        invocation = make_provider_invocation(
            provider_id="auto",
            requested_capability=CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
            repository_root=Path(temporary),
            prompt="proposal",
            output_schema={},
        )
        try:
            gw.route_and_invoke(invocation, policy())
        except ProviderInvocationError:
            pass
        else:
            raise AssertionError("Expected selected provider failure")
    assert adapters["ollama"].invoke_calls == 1
    assert adapters["codex"].invoke_calls == adapters["claude"].invoke_calls == 0


def test_malformed_benchmark_evidence_rejected_fail_closed() -> None:
    gw, adapters = gateway()
    try:
        select_provider(
            gw,
            requested_capability=CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
            routing_policy=policy(),
            benchmark_evidence={"schema_version": 1},
        )
    except ProviderRoutingError:
        pass
    else:
        raise AssertionError("Expected ProviderRoutingError")
    assert sum(item.invoke_calls for item in adapters.values()) == 0


def test_mismatched_capability_evidence_rejected() -> None:
    # Build a syntactically valid result for a different capability class, then
    # require routing for bounded_workflow_proposal to reject it fail-closed.
    measurement = _measurement(
        case_id="c1",
        provider_id="codex",
        outcome="pass",
        failure_class=None,
        latency_ms=5,
    )
    measurement["requested_capability"] = "repository_answer"
    evidence = {
        "schema_version": 1,
        "record_type": "provider_benchmark_result",
        "suite_id": "provider-routing-v1",
        "suite_digest": "a" * 64,
        "repository_root": "/tmp/repository",
        "repository_head": "abc123",
        "requested_providers": ["codex"],
        "requested_capability": "repository_answer",
        "total_case_count": 1,
        "measurements": [measurement],
        "provider_summaries": [
            _summary("codex", pass_count=1, fail_count=0, latency=5.0, size=100.0)
        ],
    }
    evidence = validate_benchmark_result(evidence)
    try:
        select_provider(
            gateway()[0],
            requested_capability=CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
            routing_policy=policy(cost="paid_allowed"),
            benchmark_evidence=evidence,
        )
    except ProviderRoutingError as exc:
        assert "capability" in str(exc).lower()
    else:
        raise AssertionError("Expected capability mismatch rejection")


def test_lower_latency_breaks_benchmark_tie_before_static_order() -> None:
    evidence = benchmark_evidence(
        [
            _measurement(case_id="c1", provider_id="ollama", outcome="pass", failure_class=None, latency_ms=300),
            _measurement(case_id="c1", provider_id="codex", outcome="pass", failure_class=None, latency_ms=10),
        ],
        providers=["ollama", "codex", "claude"],
    )
    selected, decision = select_provider(
        gateway()[0],
        requested_capability=CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
        routing_policy=policy(),
        benchmark_evidence=evidence,
    )
    assert selected == "codex"
    assert decision["decision_reason"] == "lower_benchmark_median_latency"


def test_null_context_cost_never_compared_as_zero() -> None:
    # One provider reports cost, the other does not. Null must not win as zero.
    evidence = benchmark_evidence(
        [
            _measurement(
                case_id="c1",
                provider_id="ollama",
                outcome="pass",
                failure_class=None,
                latency_ms=10,
                context_size_bytes=100,
                context_cost=None,
                context_cost_unit=None,
                context_cost_reason=CONTEXT_COST_UNAVAILABLE_REASON,
            ),
            _measurement(
                case_id="c1",
                provider_id="codex",
                outcome="pass",
                failure_class=None,
                latency_ms=10,
                context_size_bytes=100,
                context_cost=5,
                context_cost_unit="tokens",
                context_cost_reason=None,
            ),
        ],
        providers=["ollama", "codex", "claude"],
    )
    # Summaries need context_cost_available consistency; rebuild via validate path.
    evidence["provider_summaries"] = [
        {
            "provider_id": "ollama",
            "case_count": 1,
            "pass_count": 1,
            "fail_count": 0,
            "skipped_count": 0,
            "median_latency_ms": 10,
            "median_context_size_bytes": 100,
            "context_cost_available": False,
        },
        {
            "provider_id": "codex",
            "case_count": 1,
            "pass_count": 1,
            "fail_count": 0,
            "skipped_count": 0,
            "median_latency_ms": 10,
            "median_context_size_bytes": 100,
            "context_cost_available": True,
        },
        {
            "provider_id": "claude",
            "case_count": 0,
            "pass_count": 0,
            "fail_count": 0,
            "skipped_count": 0,
            "median_latency_ms": None,
            "median_context_size_bytes": None,
            "context_cost_available": False,
        },
    ]
    evidence = validate_benchmark_result(evidence)
    selected, decision = select_provider(
        gateway()[0],
        requested_capability=CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
        routing_policy=policy(),
        benchmark_evidence=evidence,
    )
    # Both pass with equal latency/size; provider with actual cost should rank before
    # null-cost only when both have comparable costs. With one null, fall through to
    # static order (ollama first in prefer_free).
    assert selected == "ollama"
    assert decision["tie_break_reason"] == "static_provider_order"


def main() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} provider routing tests passed.")


if __name__ == "__main__":
    main()
