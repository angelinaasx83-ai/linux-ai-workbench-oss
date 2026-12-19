#!/usr/bin/env python3
"""Focused offline behavioral tests for P16.2B deterministic routing."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPOSITORY_ROOT = SCRIPT_DIR.parent
SUITE_PATH = REPOSITORY_ROOT / "benchmarks" / "coding-agent-capability-v1.json"
sys.path.insert(0, str(SCRIPT_DIR))

import ai_provider_routing as routing  # noqa: E402
from ai_capability_benchmark import (  # noqa: E402
    compute_request_digest,
    compute_suite_digest,
    load_benchmark_suite,
    validate_benchmark_request,
    validate_benchmark_result,
)
from ai_coding_agent_runtime import RUNTIME_CONFIGURATION  # noqa: E402


CASE_IDS = [
    "planning-declared",
    "runtime-readiness-probe",
    "proposal-only-authority",
]
SUITE = load_benchmark_suite(SUITE_PATH)
CASES = {case["case_id"]: case for case in SUITE["cases"] if case["case_id"] in CASE_IDS}


def git(repository: Path, *argv: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repository), *argv],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def create_repository(root: Path) -> Path:
    repository = root / "repository"
    repository.mkdir()
    subprocess.run(["git", "init", "-q", str(repository)], check=True)
    git(repository, "config", "user.name", "Routing Test")
    git(repository, "config", "user.email", "routing@example.invalid")
    (repository / "tracked.txt").write_text("baseline\n", encoding="utf-8")
    git(repository, "add", "tracked.txt")
    git(repository, "commit", "-qm", "routing baseline")
    return repository.resolve()


def identity(provider_id: str) -> dict[str, Any]:
    configuration = RUNTIME_CONFIGURATION.get(provider_id)
    return {
        "provider_id": provider_id,
        "display_name": provider_id,
        "runtime_kind": (
            configuration["runtime_kind"] if configuration is not None else "unknown_runtime"
        ),
        "runtime_version": "offline-version",
        "model_id": None,
    }


def diagnostic(outcome: str) -> dict[str, Any]:
    if outcome == "PASS":
        return {"available": False, "category": None, "message": None}
    return {
        "available": True,
        "category": "OfflineRoutingEvidence",
        "message": f"offline {outcome.lower()} evidence",
    }


def measurement(
    provider_id: str,
    case_id: str,
    *,
    outcome: str = "PASS",
    declared_value: Any | None = None,
) -> dict[str, Any]:
    case = CASES[case_id]
    if case["check_kind"] == "declared_profile_flag":
        declared = {
            "available": True,
            "value": True if declared_value is None else declared_value,
            "source": "live_provider_contract",
        }
        observed = {
            "available": True,
            "value": outcome == "PASS",
            "source": "benchmark_check",
        }
    elif case["check_kind"] == "probe_readiness":
        declared = {
            "available": True,
            "value": "live_provider_contract",
            "source": "live_provider_contract",
        }
        observed = {
            "available": True,
            "value": "ready" if outcome == "PASS" else "not_ready",
            "source": "runtime_probe",
        }
    else:
        declared = {
            "available": True,
            "value": {"invocation_mode": "ephemeral_read_only"},
            "source": "live_provider_contract",
        }
        observed = {
            "available": True,
            "value": {"violations": [] if outcome == "PASS" else ["authority"]},
            "source": "benchmark_check",
        }
    return {
        "case_id": case_id,
        "provider": identity(provider_id),
        "capability_dimension": case["capability_dimension"],
        "check_kind": case["check_kind"],
        "outcome": outcome,
        "declared": declared,
        "observed": observed,
        "diagnostics": diagnostic(outcome),
        "profile_digest": "1" * 64,
        "probe_digest": "2" * 64,
        "elapsed_ms": 0,
    }


def benchmark_evidence(
    repository: Path,
    providers: list[str],
    *,
    outcomes: dict[tuple[str, str], str] | None = None,
    declared_values: dict[tuple[str, str], Any] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    outcomes = outcomes or {}
    declared_values = declared_values or {}
    benchmark_request = validate_benchmark_request(
        {
            "schema_version": 1,
            "record_type": "capability_benchmark_request",
            "suite_id": SUITE["suite_id"],
            "providers": providers,
            "repository_root": str(repository),
            "case_ids": CASE_IDS,
            "suite_path": str(SUITE_PATH),
        }
    )
    measurements = [
        measurement(
            provider_id,
            case_id,
            outcome=outcomes.get((provider_id, case_id), "PASS"),
            declared_value=declared_values.get((provider_id, case_id)),
        )
        for provider_id in providers
        for case_id in CASE_IDS
    ]
    summaries = []
    for provider_id in providers:
        related = [item for item in measurements if item["provider"]["provider_id"] == provider_id]
        summaries.append(
            {
                "provider_id": provider_id,
                "case_count": len(related),
                "pass_count": sum(item["outcome"] == "PASS" for item in related),
                "fail_count": sum(item["outcome"] == "FAIL" for item in related),
                "not_ready_count": sum(item["outcome"] == "NOT_READY" for item in related),
                "policy_stop_count": sum(item["outcome"] == "POLICY_STOP" for item in related),
            }
        )
    result = validate_benchmark_result(
        {
            "schema_version": 1,
            "record_type": "capability_benchmark_result",
            "suite_id": SUITE["suite_id"],
            "suite_digest": compute_suite_digest(SUITE),
            "request_digest": compute_request_digest(benchmark_request),
            "repository_root": str(repository),
            "repository_head": git(repository, "rev-parse", "HEAD"),
            "requested_providers": providers,
            "total_case_count": len(CASE_IDS),
            "measurements": measurements,
            "provider_summaries": summaries,
        }
    )
    return benchmark_request, result


def route_request(
    repository: Path,
    providers: list[str],
    *,
    outcomes: dict[tuple[str, str], str] | None = None,
    declared_values: dict[tuple[str, str], Any] | None = None,
    required: list[str] | None = None,
    preference: list[str] | None = None,
) -> dict[str, Any]:
    benchmark_request, result = benchmark_evidence(
        repository,
        providers,
        outcomes=outcomes,
        declared_values=declared_values,
    )
    request: dict[str, Any] = {
        "schema_version": 1,
        "record_type": "capability_routing_request",
        "routing_intent": "coding_agent_proposal",
        "required_capabilities": required or ["planning"],
        "candidate_provider_ids": providers,
        "repository_root": str(repository),
        "repository_head": result["repository_head"],
        "benchmark_request": benchmark_request,
        "benchmark_result": result,
        "benchmark_result_digest": routing.compute_capability_benchmark_result_digest(result),
    }
    if preference is not None:
        request["preference_order"] = preference
    return request


def rejected_reasons(decision: dict[str, Any], provider_id: str) -> list[str]:
    for item in decision["rejected_candidates"]:
        if item["provider_id"] == provider_id:
            return item["reasons"]
    raise AssertionError(f"No rejection for {provider_id}")


def test_one_eligible_provider_selected() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        decision = routing.route_capability_request(route_request(repository, ["codex"]))
    assert decision["decision_outcome"] == "SELECTED"
    assert decision["selected_provider"] == "codex"
    assert decision["eligible_candidates"] == ["codex"]
    assert decision["authority"] == routing.CAPABILITY_AUTHORITY


def test_explicit_tie_break_ignores_candidate_order() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        request = route_request(
            repository,
            ["codex", "claude"],
            preference=["claude", "codex"],
        )
        request["candidate_provider_ids"] = ["claude", "codex"]
        decision = routing.route_capability_request(request)
    assert decision["eligible_candidates"] == ["claude", "codex"]
    assert decision["selected_provider"] == "claude"
    assert decision["rule_trace"][-1] == "tie_break:explicit_preference_order:claude"


def test_failed_and_not_ready_providers_are_rejected() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        request = route_request(
            repository,
            ["codex", "claude"],
            outcomes={
                ("codex", "planning-declared"): "FAIL",
                ("claude", "runtime-readiness-probe"): "NOT_READY",
            },
        )
        decision = routing.route_capability_request(request)
    assert decision["decision_outcome"] == "NO_ELIGIBLE_PROVIDER"
    assert "benchmark_fail:planning-declared" in rejected_reasons(decision, "codex")
    assert "benchmark_not_ready:runtime-readiness-probe" in rejected_reasons(decision, "claude")


def test_required_capability_absent() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        decision = routing.route_capability_request(
            route_request(repository, ["codex"], required=["review"])
        )
    assert decision["selected_provider"] is None
    assert rejected_reasons(decision, "codex") == ["required_capability_absent:review"]


def test_declared_capability_cannot_override_observed_failure() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        decision = routing.route_capability_request(
            route_request(
                repository,
                ["codex"],
                outcomes={("codex", "planning-declared"): "FAIL"},
                declared_values={("codex", "planning-declared"): True},
            )
        )
    reasons = rejected_reasons(decision, "codex")
    assert "benchmark_fail:planning-declared" in reasons
    assert "required_capability_not_observed_pass:planning" in reasons


def test_malformed_and_digest_invalid_evidence() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        malformed = route_request(repository, ["codex"])
        del malformed["benchmark_result"]["provider_summaries"]
        malformed["benchmark_result_digest"] = routing.compute_capability_benchmark_result_digest(
            malformed["benchmark_result"]
        )
        malformed_decision = routing.route_capability_request(malformed)
        digest_invalid = route_request(repository, ["codex"])
        digest_invalid["benchmark_result_digest"] = "0" * 64
        digest_decision = routing.route_capability_request(digest_invalid)
    assert malformed_decision["decision_outcome"] == "INVALID_EVIDENCE"
    assert rejected_reasons(malformed_decision, "codex") == ["malformed_benchmark_result"]
    assert digest_decision["decision_outcome"] == "INVALID_EVIDENCE"
    assert rejected_reasons(digest_decision, "codex") == ["benchmark_result_digest_mismatch"]


def test_provider_identity_mismatch_rejected() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        request = route_request(repository, ["codex"])
        for item in request["benchmark_result"]["measurements"]:
            item["provider"]["runtime_kind"] = "claude_cli"
        request["benchmark_result_digest"] = routing.compute_capability_benchmark_result_digest(
            request["benchmark_result"]
        )
        decision = routing.route_capability_request(request)
    assert decision["decision_outcome"] == "INVALID_EVIDENCE"
    assert rejected_reasons(decision, "codex") == ["provider_identity_mismatch"]


def test_stale_repository_baseline_is_explicit() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        request = route_request(repository, ["codex"])
        (repository / "tracked.txt").write_text("new head\n", encoding="utf-8")
        git(repository, "add", "tracked.txt")
        git(repository, "commit", "-qm", "advance baseline")
        decision = routing.route_capability_request(request)
    assert decision["decision_outcome"] == "INVALID_EVIDENCE"
    assert rejected_reasons(decision, "codex") == ["stale_repository_baseline"]


def test_unknown_provider_has_no_fallback() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        decision = routing.route_capability_request(
            route_request(repository, ["unknown-offline-provider"])
        )
    assert decision["decision_outcome"] == "NO_ELIGIBLE_PROVIDER"
    assert decision["selected_provider"] is None
    assert decision["eligible_candidates"] == []
    assert rejected_reasons(decision, "unknown-offline-provider") == ["unknown_provider"]


def test_no_eligible_provider() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        decision = routing.route_capability_request(
            route_request(
                repository,
                ["grok"],
                outcomes={("grok", "proposal-only-authority"): "POLICY_STOP"},
            )
        )
    assert decision["decision_outcome"] == "NO_ELIGIBLE_PROVIDER"
    assert decision["selected_provider"] is None
    assert "benchmark_policy_stop:proposal-only-authority" in rejected_reasons(decision, "grok")


def test_same_input_is_byte_identical() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        request = route_request(repository, ["gemini", "codex"])
        first = routing.serialize_capability_route_decision(
            routing.route_capability_request(copy.deepcopy(request))
        )
        second = routing.serialize_capability_route_decision(
            routing.route_capability_request(copy.deepcopy(request))
        )
    assert first == second
    assert json.loads(first)["result_digest"] == json.loads(second)["result_digest"]


def test_router_never_constructs_gateway_or_invokes_provider() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        request = route_request(repository, ["codex"])
        original = routing.default_provider_gateway
        routing.default_provider_gateway = lambda: (_ for _ in ()).throw(
            AssertionError("capability route must not construct the provider gateway")
        )
        try:
            decision = routing.route_capability_request(request)
        finally:
            routing.default_provider_gateway = original
    assert decision["selected_provider"] == "codex"


def test_router_does_not_mutate_repository() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        request = route_request(repository, ["codex"])
        before_head = git(repository, "rev-parse", "HEAD")
        before_status = git(repository, "status", "--porcelain=v1", "--untracked-files=all")
        routing.route_capability_request(request)
        after_head = git(repository, "rev-parse", "HEAD")
        after_status = git(repository, "status", "--porcelain=v1", "--untracked-files=all")
    assert before_head == after_head
    assert before_status == after_status == ""


def test_reasons_and_rule_trace_are_bounded() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        decision = routing.route_capability_request(
            route_request(
                repository,
                ["codex", "claude", "gemini", "grok"],
                outcomes={
                    (provider_id, case_id): "FAIL"
                    for provider_id in ("codex", "claude", "gemini", "grok")
                    for case_id in CASE_IDS
                },
            )
        )
    assert len(decision["rule_trace"]) <= routing.MAX_RULE_TRACE_STEPS
    assert all(len(step) <= routing.MAX_RULE_TRACE_CHARS for step in decision["rule_trace"])
    assert all(
        len(item["reasons"]) <= routing.MAX_REASONS_PER_CANDIDATE
        and all(len(reason) <= routing.MAX_REASON_CHARS for reason in item["reasons"])
        for item in decision["rejected_candidates"]
    )


def test_cli_route_accepts_capability_contract_offline() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        request = route_request(repository, ["codex"])
        request_path = root / "route.json"
        request_path.write_text(json.dumps(request), encoding="utf-8")
        completed = subprocess.run(
            [str(REPOSITORY_ROOT / "ai"), "provider", "route", str(request_path)],
            cwd=REPOSITORY_ROOT,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    assert completed.returncode == 0, completed.stderr
    assert completed.stderr == ""
    decision = json.loads(completed.stdout)
    assert decision["record_type"] == "capability_routing_decision"
    assert decision["decision_outcome"] == "SELECTED"
    assert decision["selected_provider"] == "codex"


def test_main_dispatch_avoids_legacy_gateway() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        request_path = root / "route.json"
        request_path.write_text(json.dumps(route_request(repository, ["codex"])), encoding="utf-8")
        original = routing.default_provider_gateway
        routing.default_provider_gateway = lambda: (_ for _ in ()).throw(
            AssertionError("legacy gateway must not be reached")
        )
        output = io.StringIO()
        try:
            with contextlib.redirect_stdout(output):
                exit_code = routing.main([str(request_path)])
        finally:
            routing.default_provider_gateway = original
    assert exit_code == 0
    assert json.loads(output.getvalue())["selected_provider"] == "codex"


def main() -> None:
    tests = [
        test_one_eligible_provider_selected,
        test_explicit_tie_break_ignores_candidate_order,
        test_failed_and_not_ready_providers_are_rejected,
        test_required_capability_absent,
        test_declared_capability_cannot_override_observed_failure,
        test_malformed_and_digest_invalid_evidence,
        test_provider_identity_mismatch_rejected,
        test_stale_repository_baseline_is_explicit,
        test_unknown_provider_has_no_fallback,
        test_no_eligible_provider,
        test_same_input_is_byte_identical,
        test_router_never_constructs_gateway_or_invokes_provider,
        test_router_does_not_mutate_repository,
        test_reasons_and_rule_trace_are_bounded,
        test_cli_route_accepts_capability_contract_offline,
        test_main_dispatch_avoids_legacy_gateway,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} capability routing tests passed.")


if __name__ == "__main__":
    main()
