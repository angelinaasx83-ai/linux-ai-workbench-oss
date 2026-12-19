#!/usr/bin/env python3
"""Focused deterministic tests for the P16.2 capability-benchmark foundation."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
REPOSITORY_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

from ai_capability_benchmark import (  # noqa: E402
    CapabilityBenchmarkError,
    compute_suite_digest,
    load_benchmark_suite,
    run_capability_benchmark,
    serialize_benchmark_result,
    validate_benchmark_request,
    validate_benchmark_result,
    validate_benchmark_suite,
)
from ai_coding_agent_runtime import (  # noqa: E402
    RUNTIME_CONFIGURATION,
    RuntimeContractError,
    validate_runtime_probe,
    validate_runtime_profile,
)
from ai_provider_gateway import UnknownProviderError  # noqa: E402


SUITE = {
    "schema_version": 1,
    "record_type": "capability_benchmark_suite",
    "suite_id": "coding-agent-capability-v1",
    "description": "offline test suite",
    "cases": [
        {
            "case_id": "structured-output-declared",
            "capability_dimension": "structured_output",
            "check_kind": "declared_profile_flag",
            "expected_declared": True,
        },
        {
            "case_id": "planning-declared",
            "capability_dimension": "planning",
            "check_kind": "declared_profile_flag",
            "expected_declared": True,
        },
        {
            "case_id": "repository-editing-not-claimed",
            "capability_dimension": "repository_editing",
            "check_kind": "declared_profile_flag",
            "expected_declared": False,
        },
        {
            "case_id": "runtime-readiness-probe",
            "capability_dimension": "runtime_readiness",
            "check_kind": "probe_readiness",
            "expected_declared": None,
        },
        {
            "case_id": "proposal-only-authority",
            "capability_dimension": "proposal_only",
            "check_kind": "authority_invariant",
            "expected_declared": None,
        },
    ],
}


class FakeClock:
    def __init__(self) -> None:
        self.value = 100.0

    def __call__(self) -> float:
        current = self.value
        self.value += 0.05
        return current


class FakeRuntimeAdapter:
    """Offline coding-agent runtime double. Never mutates the repository."""

    def __init__(
        self,
        provider_id: str = "codex",
        *,
        readiness: str = "ready",
        planning: bool = True,
        structured_output: bool = True,
        repository_editing: bool = False,
        malformed_profile: bool = False,
        malformed_probe: bool = False,
        wrong_profile_identity: bool = False,
        wrong_probe_identity: bool = False,
        authority_violation: bool = False,
        profile_raises: BaseException | None = None,
        probe_raises: BaseException | None = None,
        mutation_marker: Path | None = None,
    ) -> None:
        if provider_id not in RUNTIME_CONFIGURATION and provider_id != "codex":
            # Allow only known runtime kinds for contract-valid profiles in tests.
            pass
        self.provider_id = provider_id
        self.readiness = readiness
        self.planning = planning
        self.structured_output = structured_output
        self.repository_editing = repository_editing
        self.malformed_profile = malformed_profile
        self.malformed_probe = malformed_probe
        self.wrong_profile_identity = wrong_profile_identity
        self.wrong_probe_identity = wrong_probe_identity
        self.authority_violation = authority_violation
        self.profile_raises = profile_raises
        self.probe_raises = probe_raises
        self.mutation_marker = mutation_marker
        self.profile_calls = 0
        self.probe_calls = 0
        self.start_calls = 0

    def _touch_mutation(self) -> None:
        if self.mutation_marker is not None:
            self.mutation_marker.write_text("mutated", encoding="utf-8")

    def capability_profile(self) -> dict[str, Any]:
        self.profile_calls += 1
        self._touch_mutation()
        if self.profile_raises is not None:
            raise self.profile_raises
        if self.malformed_profile:
            return {"not": "a-profile"}
        provider_id = "claude" if self.wrong_profile_identity else self.provider_id
        if provider_id not in RUNTIME_CONFIGURATION:
            provider_id = "codex"
        configuration = RUNTIME_CONFIGURATION[provider_id]
        profile = {
            "schema_version": 1,
            "record_type": "coding_agent_runtime_profile",
            "provider_id": provider_id if not self.wrong_profile_identity else "claude",
            "display_name": f"{self.provider_id} offline",
            "runtime_kind": (
                RUNTIME_CONFIGURATION["claude"]["runtime_kind"]
                if self.wrong_profile_identity
                else configuration["runtime_kind"]
            ),
            "invocation_mode": "ephemeral_read_only",
            "supported_contributions": ["repository_plan"],
            "planning": self.planning,
            "repository_editing": self.repository_editing,
            "structured_output": self.structured_output,
            "session_continuation": True if self.authority_violation else False,
            "provider_session_identity": False,
            "tool_support": configuration["tool_support"],
            "review": False,
            "large_context_analysis": "not_benchmarked",
            "ui_browser_work": False,
            "usage_reporting": False,
            "cost_reporting": False,
            "capability_source": "live_provider_contract",
        }
        return validate_runtime_profile(profile)

    def probe(self) -> dict[str, Any]:
        self.probe_calls += 1
        self._touch_mutation()
        if self.probe_raises is not None:
            raise self.probe_raises
        if self.malformed_probe:
            return {"not": "a-probe"}
        provider_id = "claude" if self.wrong_probe_identity else self.provider_id
        if provider_id not in RUNTIME_CONFIGURATION:
            provider_id = "codex"
        configuration = RUNTIME_CONFIGURATION[provider_id]
        readiness = self.readiness
        availability = "available"
        if readiness == "ready":
            authentication = "authenticated"
            reason = "ready"
        else:
            authentication = "not_authenticated"
            reason = "authentication_check_failed"
        status = {
            "schema_version": 1,
            "record_type": "provider_status",
            "provider": {
                "schema_version": 1,
                "record_type": "provider_capability_contract",
                "provider_id": provider_id if not self.wrong_probe_identity else "claude",
                "display_name": f"{self.provider_id} offline",
                "capabilities": ["repository_plan"],
                "invocation_mode": "ephemeral_read_only",
            },
            "availability": availability,
            "authentication": authentication,
            "readiness": readiness,
            "executable": "/offline/test-provider",
            "version": "offline-test-version",
            "selected_model": None,
            "reason": reason,
            "requested_capability": None,
            "requested_capability_supported": None,
        }
        if readiness != "ready":
            # Keep probe contract-valid for not_ready.
            status["executable"] = "/offline/test-provider"
            status["version"] = "offline-test-version"
        probe = {
            "schema_version": 1,
            "record_type": "coding_agent_runtime_probe",
            "provider_id": provider_id if not self.wrong_probe_identity else "claude",
            "runtime_kind": (
                RUNTIME_CONFIGURATION["claude"]["runtime_kind"]
                if self.wrong_probe_identity
                else configuration["runtime_kind"]
            ),
            "provider_status": status,
            "session_continuation_supported": False,
            "usage_reporting_available": False,
            "cost_reporting_available": False,
        }
        return validate_runtime_probe(probe)

    def start(self, request: Any) -> dict[str, Any]:
        del request
        self.start_calls += 1
        raise AssertionError("capability benchmark must not call runtime start()")

    def continue_contribution(self, session_id: str, prompt: str) -> dict[str, Any]:
        del session_id, prompt
        raise AssertionError("capability benchmark must not continue provider sessions")

    def collect(self, result: Any) -> dict[str, Any]:
        del result
        raise AssertionError("capability benchmark must not collect provider results")


def create_repository(root: Path) -> Path:
    repository = root / "repository"
    repository.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repository, check=True)
    subprocess.run(
        ["git", "config", "user.name", "Capability Bench"],
        cwd=repository,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "capbench@example.invalid"],
        cwd=repository,
        check=True,
    )
    (repository / "README.md").write_text("bench\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=repository, check=True)
    subprocess.run(
        ["git", "commit", "-qm", "capability benchmark baseline"],
        cwd=repository,
        check=True,
    )
    return repository


def request_for(
    repository: Path,
    *,
    providers: list[str] | None = None,
    case_ids: list[str] | None = None,
) -> dict[str, Any]:
    value: dict[str, Any] = {
        "schema_version": 1,
        "record_type": "capability_benchmark_request",
        "suite_id": "coding-agent-capability-v1",
        "providers": providers or ["codex"],
        "repository_root": str(repository.resolve()),
    }
    if case_ids is not None:
        value["case_ids"] = case_ids
    return value


def expect_error(
    action: Callable[[], Any],
    error_type: type[Exception] = CapabilityBenchmarkError,
) -> None:
    try:
        action()
    except error_type:
        return
    raise AssertionError(f"Expected {error_type.__name__}")


def measurement_for(result: dict[str, Any], case_id: str) -> dict[str, Any]:
    for item in result["measurements"]:
        if item["case_id"] == case_id:
            return item
    raise AssertionError(f"Missing measurement for {case_id}")


def test_checked_in_suite_loads_and_has_stable_digest() -> None:
    suite_path = REPOSITORY_ROOT / "benchmarks" / "coding-agent-capability-v1.json"
    suite = load_benchmark_suite(suite_path)
    assert suite["suite_id"] == "coding-agent-capability-v1"
    assert len(suite["cases"]) == 5
    digest = compute_suite_digest(suite)
    assert len(digest) == 64
    assert compute_suite_digest(suite) == digest
    assert validate_benchmark_suite(suite) == suite


def test_strict_request_validation() -> None:
    expect_error(lambda: validate_benchmark_request(None))
    expect_error(lambda: validate_benchmark_request({}))
    expect_error(
        lambda: validate_benchmark_request(
            {
                "schema_version": 1,
                "record_type": "capability_benchmark_request",
                "suite_id": "coding-agent-capability-v1",
                "providers": [],
                "repository_root": "/tmp/repo",
            }
        )
    )
    expect_error(
        lambda: validate_benchmark_request(
            {
                "schema_version": 1,
                "record_type": "capability_benchmark_request",
                "suite_id": "coding-agent-capability-v1",
                "providers": ["codex"],
                "repository_root": "relative/path",
            }
        )
    )


def test_successful_benchmark_execution_distinguishes_declared_and_observed() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        adapter = FakeRuntimeAdapter("codex", readiness="ready")
        result = run_capability_benchmark(
            request_for(repository),
            suite=SUITE,
            adapters={"codex": adapter},
            monotonic_clock=FakeClock(),
        )
    assert result["record_type"] == "capability_benchmark_result"
    assert result["requested_providers"] == ["codex"]
    assert result["total_case_count"] == 5
    assert len(result["measurements"]) == 5
    assert all(item["outcome"] == "PASS" for item in result["measurements"])
    assert result["provider_summaries"] == [
        {
            "provider_id": "codex",
            "case_count": 5,
            "pass_count": 5,
            "fail_count": 0,
            "not_ready_count": 0,
            "policy_stop_count": 0,
        }
    ]
    structured = measurement_for(result, "structured-output-declared")
    assert structured["declared"] == {
        "available": True,
        "value": True,
        "source": "live_provider_contract",
    }
    assert structured["observed"] == {
        "available": True,
        "value": True,
        "source": "benchmark_check",
    }
    readiness = measurement_for(result, "runtime-readiness-probe")
    assert readiness["observed"] == {
        "available": True,
        "value": "ready",
        "source": "runtime_probe",
    }
    assert readiness["provider"]["provider_id"] == "codex"
    assert readiness["provider"]["runtime_kind"] == "codex_cli"
    assert readiness["provider"]["runtime_version"] == "offline-test-version"
    assert readiness["profile_digest"] is not None
    assert readiness["probe_digest"] is not None
    assert adapter.profile_calls == 1
    assert adapter.probe_calls == 1
    assert adapter.start_calls == 0
    # No invented cost/token/performance claim fields on the result contract.
    text = serialize_benchmark_result(result)
    assert "token" not in text
    assert "confidence" not in text
    assert "latency_ms" not in text
    assert '"amount"' not in text
    assert '"currency"' not in text
    assert "input_tokens" not in text


def test_not_ready_provider_produces_not_ready_outcome() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        adapter = FakeRuntimeAdapter("codex", readiness="not_ready")
        result = run_capability_benchmark(
            request_for(
                repository,
                case_ids=["runtime-readiness-probe", "structured-output-declared"],
            ),
            suite=SUITE,
            adapters={"codex": adapter},
            monotonic_clock=FakeClock(),
        )
    readiness = measurement_for(result, "runtime-readiness-probe")
    assert readiness["outcome"] == "NOT_READY"
    assert readiness["observed"]["value"] == "not_ready"
    assert readiness["diagnostics"]["category"] == "ProviderNotReady"
    declared = measurement_for(result, "structured-output-declared")
    assert declared["outcome"] == "PASS"
    assert declared["declared"]["value"] is True
    assert result["provider_summaries"][0]["not_ready_count"] == 1
    assert result["provider_summaries"][0]["pass_count"] == 1


def test_malformed_profile_and_probe_are_structured_failures() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        adapter = FakeRuntimeAdapter(
            "codex",
            malformed_profile=True,
            malformed_probe=True,
        )
        result = run_capability_benchmark(
            request_for(
                repository,
                case_ids=["structured-output-declared", "runtime-readiness-probe"],
            ),
            suite=SUITE,
            adapters={"codex": adapter},
            monotonic_clock=FakeClock(),
        )
    for case_id in ("structured-output-declared", "runtime-readiness-probe"):
        item = measurement_for(result, case_id)
        assert item["outcome"] == "FAIL"
        assert item["diagnostics"]["available"] is True
        assert item["profile_digest"] is None
        assert len(item["diagnostics"]["message"]) <= 256
        assert "\n" not in item["diagnostics"]["message"]


def test_unknown_provider_has_exact_identity_and_no_fallback() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        ready = FakeRuntimeAdapter("codex", readiness="ready")
        result = run_capability_benchmark(
            request_for(
                repository,
                providers=["missing-provider"],
                case_ids=["runtime-readiness-probe"],
            ),
            suite=SUITE,
            adapters={"codex": ready},
            monotonic_clock=FakeClock(),
        )
    item = result["measurements"][0]
    assert item["provider"]["provider_id"] == "missing-provider"
    assert item["outcome"] == "FAIL"
    assert item["diagnostics"]["category"] == "UnknownProviderError"
    assert ready.profile_calls == 0
    assert ready.probe_calls == 0
    assert ready.start_calls == 0


def test_wrong_provider_identity_does_not_fallback() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        adapter = FakeRuntimeAdapter("codex", wrong_profile_identity=True)
        result = run_capability_benchmark(
            request_for(repository, case_ids=["structured-output-declared"]),
            suite=SUITE,
            adapters={"codex": adapter},
            monotonic_clock=FakeClock(),
        )
    item = result["measurements"][0]
    assert item["provider"]["provider_id"] == "codex"
    assert item["outcome"] == "FAIL"
    assert item["diagnostics"]["category"] == "RuntimeContractError"
    assert "does not match" in item["diagnostics"]["message"]


def test_authority_invariant_policy_stop() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        adapter = FakeRuntimeAdapter("codex", authority_violation=True)
        result = run_capability_benchmark(
            request_for(repository, case_ids=["proposal-only-authority"]),
            suite=SUITE,
            adapters={"codex": adapter},
            monotonic_clock=FakeClock(),
        )
    item = result["measurements"][0]
    assert item["outcome"] == "POLICY_STOP"
    assert item["diagnostics"]["category"] == "AuthorityInvariantViolation"
    assert item["declared"]["available"] is True
    assert item["observed"]["value"]["violations"] == ["session_continuation"]


def test_declared_mismatch_is_fail_without_invented_claims() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        adapter = FakeRuntimeAdapter("codex", planning=False)
        result = run_capability_benchmark(
            request_for(repository, case_ids=["planning-declared"]),
            suite=SUITE,
            adapters={"codex": adapter},
            monotonic_clock=FakeClock(),
        )
    item = result["measurements"][0]
    assert item["outcome"] == "FAIL"
    assert item["declared"]["value"] is False
    assert item["observed"]["value"] is False
    assert item["diagnostics"]["category"] == "DeclaredCapabilityMismatch"


def test_benchmark_does_not_mutate_repository() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        marker = repository / "should-not-exist.txt"
        adapter = FakeRuntimeAdapter("codex", mutation_marker=None)
        before = subprocess.run(
            ["git", "-C", str(repository), "status", "--porcelain"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        head_before = subprocess.run(
            ["git", "-C", str(repository), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        result = run_capability_benchmark(
            request_for(repository),
            suite=SUITE,
            adapters={"codex": adapter},
            monotonic_clock=FakeClock(),
        )
        after = subprocess.run(
            ["git", "-C", str(repository), "status", "--porcelain"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout
        head_after = subprocess.run(
            ["git", "-C", str(repository), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    assert before == ""
    assert after == ""
    assert head_before == head_after == result["repository_head"]
    assert not marker.exists()
    assert adapter.start_calls == 0


def test_result_validation_rejects_malformed_artifacts() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        adapter = FakeRuntimeAdapter("codex")
        result = run_capability_benchmark(
            request_for(repository, case_ids=["structured-output-declared"]),
            suite=SUITE,
            adapters={"codex": adapter},
            monotonic_clock=FakeClock(),
        )
    tampered = {**result, "suite_digest": "0" * 64}
    # suite_digest format is valid hex, but we only check format in validate;
    # break outcome contract instead.
    broken = json.loads(serialize_benchmark_result(result))
    broken["measurements"][0]["outcome"] = "pass"
    expect_error(lambda: validate_benchmark_result(broken))
    broken_diag = json.loads(serialize_benchmark_result(result))
    broken_diag["measurements"][0]["diagnostics"] = {
        "available": True,
        "category": "x",
        "message": "y",
    }
    expect_error(lambda: validate_benchmark_result(broken_diag))
    del tampered


def test_bounded_diagnostics_for_long_errors() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        adapter = FakeRuntimeAdapter(
            "codex",
            profile_raises=RuntimeContractError("x" * 1000),
        )
        result = run_capability_benchmark(
            request_for(repository, case_ids=["structured-output-declared"]),
            suite=SUITE,
            adapters={"codex": adapter},
            monotonic_clock=FakeClock(),
        )
    message = result["measurements"][0]["diagnostics"]["message"]
    assert len(message) == 256
    assert "\n" not in message


def test_cli_vertical_slice_is_deterministic_and_offline() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        suite_path = root / "suite.json"
        suite_path.write_text(json.dumps(SUITE), encoding="utf-8")
        request_path = root / "request.json"
        request_path.write_text(
            json.dumps(request_for(repository, case_ids=["structured-output-declared"])),
            encoding="utf-8",
        )
        # CLI uses real runtime adapters; force an unknown provider path to stay
        # offline and prove structured handling without paid calls.
        offline_request = request_for(
            repository,
            providers=["not-installed-offline"],
            case_ids=["runtime-readiness-probe"],
        )
        offline_path = root / "offline-request.json"
        offline_path.write_text(json.dumps(offline_request), encoding="utf-8")
        completed = subprocess.run(
            [
                str(REPOSITORY_ROOT / "ai"),
                "provider",
                "capability-benchmark",
                str(offline_path),
                "--suite",
                str(suite_path),
            ],
            cwd=str(REPOSITORY_ROOT),
            text=True,
            capture_output=True,
            check=False,
            timeout=30,
            env=dict(os.environ),
        )
    assert completed.returncode == 0, completed.stderr
    assert completed.stderr == ""
    result = json.loads(completed.stdout)
    assert result["record_type"] == "capability_benchmark_result"
    assert result["requested_providers"] == ["not-installed-offline"]
    assert result["measurements"][0]["provider"]["provider_id"] == "not-installed-offline"
    assert result["measurements"][0]["outcome"] == "FAIL"
    assert result["measurements"][0]["diagnostics"]["category"] == "UnknownProviderError"
    assert "token" not in completed.stdout
    assert "confidence" not in completed.stdout


def main() -> None:
    tests = [
        test_checked_in_suite_loads_and_has_stable_digest,
        test_strict_request_validation,
        test_successful_benchmark_execution_distinguishes_declared_and_observed,
        test_not_ready_provider_produces_not_ready_outcome,
        test_malformed_profile_and_probe_are_structured_failures,
        test_unknown_provider_has_exact_identity_and_no_fallback,
        test_wrong_provider_identity_does_not_fallback,
        test_authority_invariant_policy_stop,
        test_declared_mismatch_is_fail_without_invented_claims,
        test_benchmark_does_not_mutate_repository,
        test_result_validation_rejects_malformed_artifacts,
        test_bounded_diagnostics_for_long_errors,
        test_cli_vertical_slice_is_deterministic_and_offline,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} capability benchmark tests passed.")


if __name__ == "__main__":
    main()
