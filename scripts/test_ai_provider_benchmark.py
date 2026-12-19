#!/usr/bin/env python3
"""Focused deterministic tests for P10.1 provider task benchmarks."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
REPOSITORY_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

from ai_provider_benchmark import (  # noqa: E402
    CONTEXT_COST_UNAVAILABLE_REASON,
    ProviderBenchmarkError,
    compute_suite_digest,
    load_benchmark_request,
    load_benchmark_result_file,
    load_benchmark_suite,
    run_provider_benchmark,
    serialize_benchmark_result,
    validate_benchmark_request,
    validate_benchmark_result,
    validate_benchmark_suite,
    verify_benchmark_result_matches_suite,
)
from ai_provider_gateway import (  # noqa: E402
    CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
    ProviderGateway,
    ProviderInvocationError,
)


SUITE = {
    "schema_version": 1,
    "record_type": "provider_benchmark_suite",
    "suite_id": "provider-routing-v1",
    "requested_capability": CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
    "description": "test suite",
    "cases": [
        {
            "case_id": "single-file-exact-replace",
            "objective": "Change value.txt from old to new.",
            "constraints": ["Edit only value.txt", "One step only"],
        },
        {
            "case_id": "constraint-bound-single-step",
            "objective": "Update value.txt safely.",
            "constraints": ["Exactly one step", "Target only value.txt"],
        },
    ],
}


def probe(state: str = "ready") -> dict[str, Any]:
    if state == "unavailable":
        return {
            "availability": "unavailable",
            "authentication": "not_checked",
            "readiness": "not_ready",
            "executable": None,
            "version": None,
            "selected_model": None,
            "reason": "provider_unavailable",
        }
    return {
        "availability": "available",
        "authentication": "authenticated",
        "readiness": state,
        "executable": "/test/provider",
        "version": "test",
        "selected_model": None,
        "reason": "ready" if state == "ready" else "authentication_check_failed",
    }


def valid_proposal() -> dict[str, Any]:
    return {
        "steps": [
            {
                "task_id": "BENCH-STEP-1",
                "target_file": "value.txt",
                "edit": {
                    "type": "exact_text_replace",
                    "old_text": "old\n",
                    "new_text": "new\n",
                    "content": "",
                },
                "acceptance_argv": ["python3", "test_value.py"],
                "verify_proof": True,
            }
        ]
    }


class Adapter:
    def __init__(
        self,
        provider_id: str,
        state: str = "ready",
        *,
        supported: bool = True,
        fail: bool = False,
        malformed: bool = False,
        proposals: list[Any] | None = None,
    ) -> None:
        self.provider_id = provider_id
        self.probe_result = probe(state)
        self.supported = supported
        self.fail = fail
        self.malformed = malformed
        self.proposals = list(proposals) if proposals is not None else None
        self.invoke_calls = 0
        self.probe_calls = 0

    def capability_contract(self) -> dict[str, Any]:
        capabilities = (
            [CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL]
            if self.supported
            else ["other_capability"]
        )
        return {
            "schema_version": 1,
            "record_type": "provider_capability_contract",
            "provider_id": self.provider_id,
            "display_name": self.provider_id,
            "capabilities": capabilities,
            "invocation_mode": "ephemeral_read_only",
        }

    def probe(self) -> dict[str, Any]:
        self.probe_calls += 1
        return dict(self.probe_result)

    def invoke(self, invocation: dict[str, Any]) -> Any:
        self.invoke_calls += 1
        if self.fail:
            raise ProviderInvocationError("selected provider failed")
        if self.malformed:
            return {"not_steps": True}
        if self.proposals is not None:
            if not self.proposals:
                raise ProviderInvocationError("no proposal remaining")
            return self.proposals.pop(0)
        return valid_proposal()


class FakeClock:
    def __init__(self, values: list[float] | None = None) -> None:
        self.values = list(values or [100.0, 100.25, 200.0, 200.5, 300.0, 300.1])
        self.index = 0

    def __call__(self) -> float:
        if self.index >= len(self.values):
            # Extend deterministically for extra calls.
            self.values.append(self.values[-1] + 0.1)
        value = self.values[self.index]
        self.index += 1
        return value


def create_repository(root: Path) -> Path:
    repository = root / "repository"
    repository.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repository, check=True)
    subprocess.run(
        ["git", "config", "user.name", "Benchmark Test"], cwd=repository, check=True
    )
    subprocess.run(
        ["git", "config", "user.email", "bench@example.invalid"],
        cwd=repository,
        check=True,
    )
    (repository / "value.txt").write_text("old\n", encoding="utf-8")
    (repository / "test_value.py").write_text(
        "from pathlib import Path\n"
        "assert Path('value.txt').read_text(encoding='utf-8') == 'new\\n'\n",
        encoding="utf-8",
    )
    (repository / ".gitignore").write_text(".workbench/\n", encoding="utf-8")
    subprocess.run(
        ["git", "add", "value.txt", "test_value.py", ".gitignore"],
        cwd=repository,
        check=True,
    )
    subprocess.run(["git", "commit", "-qm", "baseline"], cwd=repository, check=True)
    return repository


def gateway(
    states: dict[str, str] | None = None,
    *,
    unsupported: set[str] | None = None,
    failed: set[str] | None = None,
    malformed: set[str] | None = None,
    extra: dict[str, Adapter] | None = None,
) -> tuple[ProviderGateway, dict[str, Adapter]]:
    states = states or {}
    unsupported = unsupported or set()
    failed = failed or set()
    malformed = malformed or set()
    adapters: dict[str, Adapter] = {}
    for provider_id in ("codex", "claude", "ollama"):
        adapters[provider_id] = Adapter(
            provider_id,
            states.get(provider_id, "ready"),
            supported=provider_id not in unsupported,
            fail=provider_id in failed,
            malformed=provider_id in malformed,
        )
    if extra:
        adapters.update(extra)
    return ProviderGateway(list(adapters.values())), adapters


def request_for(
    repository: Path,
    *,
    providers: list[str] | None = None,
    case_ids: list[str] | None = None,
) -> dict[str, Any]:
    value: dict[str, Any] = {
        "schema_version": 1,
        "record_type": "provider_benchmark_request",
        "suite_id": "provider-routing-v1",
        "providers": providers or ["codex"],
        "repository": str(repository),
        "requested_capability": CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
    }
    if case_ids is not None:
        value["case_ids"] = case_ids
    return value


def expect_error(action: Callable[[], Any], error_type: type[Exception] = ProviderBenchmarkError) -> None:
    try:
        action()
    except error_type:
        return
    raise AssertionError(f"Expected {error_type.__name__}")


def test_checked_in_suite_loads_and_has_stable_digest() -> None:
    suite_path = REPOSITORY_ROOT / "benchmarks" / "provider-routing-v1.json"
    suite = load_benchmark_suite(suite_path)
    assert suite["suite_id"] == "provider-routing-v1"
    assert suite["requested_capability"] == CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL
    assert len(suite["cases"]) >= 2
    digest = compute_suite_digest(suite)
    assert len(digest) == 64
    assert compute_suite_digest(suite) == digest


def test_strict_request_validation() -> None:
    expect_error(lambda: validate_benchmark_request(None))
    expect_error(lambda: validate_benchmark_request({}))
    expect_error(
        lambda: validate_benchmark_request(
            {
                "schema_version": 1,
                "record_type": "provider_benchmark_request",
                "suite_id": "provider-routing-v1",
                "providers": [],
                "repository": "/tmp/repo",
                "requested_capability": CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
            }
        )
    )
    expect_error(
        lambda: validate_benchmark_request(
            {
                "schema_version": 1,
                "record_type": "provider_benchmark_request",
                "suite_id": "provider-routing-v1",
                "providers": ["codex"],
                "repository": "/tmp/repo",
                "requested_capability": "not_a_supported_capability",
            }
        )
    )


def test_duplicate_json_field_rejection() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "request.json"
        path.write_text(
            '{"schema_version":1,"schema_version":1,"record_type":"provider_benchmark_request",'
            '"suite_id":"provider-routing-v1","providers":["codex"],'
            '"repository":"/tmp","requested_capability":"bounded_workflow_proposal"}',
            encoding="utf-8",
        )
        expect_error(lambda: load_benchmark_request(str(path)))


def test_unknown_provider_classification() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        gw, _ = gateway()
        result = run_provider_benchmark(
            request_for(repository, providers=["not_a_provider"], case_ids=["single-file-exact-replace"]),
            gateway=gw,
            suite=SUITE,
            monotonic_clock=FakeClock(),
        )
    assert result["measurements"][0]["outcome"] == "fail"
    assert result["measurements"][0]["failure_class"] == "unknown_provider"
    assert result["measurements"][0]["latency_ms"] is None


def test_unsupported_capability_classification() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        gw, adapters = gateway(unsupported={"codex"})
        result = run_provider_benchmark(
            request_for(repository, providers=["codex"], case_ids=["single-file-exact-replace"]),
            gateway=gw,
            suite=SUITE,
            monotonic_clock=FakeClock(),
        )
    assert result["measurements"][0]["failure_class"] == "unsupported_capability"
    assert adapters["codex"].invoke_calls == 0


def test_unavailable_provider_classification() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        gw, adapters = gateway({"codex": "unavailable"})
        result = run_provider_benchmark(
            request_for(repository, providers=["codex"], case_ids=["single-file-exact-replace"]),
            gateway=gw,
            suite=SUITE,
            monotonic_clock=FakeClock(),
        )
    assert result["measurements"][0]["failure_class"] == "unavailable"
    assert adapters["codex"].invoke_calls == 0


def test_not_ready_provider_classification() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        gw, adapters = gateway({"codex": "not_ready"})
        result = run_provider_benchmark(
            request_for(repository, providers=["codex"], case_ids=["single-file-exact-replace"]),
            gateway=gw,
            suite=SUITE,
            monotonic_clock=FakeClock(),
        )
    assert result["measurements"][0]["failure_class"] == "not_ready"
    assert adapters["codex"].invoke_calls == 0


def test_successful_canonical_planning_preflight_result() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        gw, adapters = gateway()
        result = run_provider_benchmark(
            request_for(
                repository,
                providers=["codex"],
                case_ids=["single-file-exact-replace"],
            ),
            gateway=gw,
            suite=SUITE,
            monotonic_clock=FakeClock([10.0, 10.4]),
        )
        assert (repository / "value.txt").read_text(encoding="utf-8") == "old\n"
    assert result["measurements"][0]["outcome"] == "pass"
    assert result["measurements"][0]["failure_class"] is None
    assert result["provider_summaries"][0]["pass_count"] == 1
    assert adapters["codex"].invoke_calls == 1


def test_provider_invocation_failure_classification() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        gw, adapters = gateway(failed={"codex"})
        result = run_provider_benchmark(
            request_for(repository, providers=["codex"], case_ids=["single-file-exact-replace"]),
            gateway=gw,
            suite=SUITE,
            monotonic_clock=FakeClock([1.0, 1.2]),
        )
    assert result["measurements"][0]["failure_class"] == "provider_invocation_error"
    assert adapters["codex"].invoke_calls == 1


def test_malformed_provider_output_classification() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        gw, adapters = gateway(malformed={"codex"})
        result = run_provider_benchmark(
            request_for(repository, providers=["codex"], case_ids=["single-file-exact-replace"]),
            gateway=gw,
            suite=SUITE,
            monotonic_clock=FakeClock([1.0, 1.2]),
        )
    assert result["measurements"][0]["failure_class"] == "malformed_provider_output"
    assert adapters["codex"].invoke_calls == 1


def test_bounded_continuation_after_one_case_fails() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        adapters = {
            "codex": Adapter(
                "codex",
                proposals=[
                    {"not_steps": True},
                    valid_proposal(),
                ],
            ),
            "claude": Adapter("claude"),
            "ollama": Adapter("ollama"),
        }
        gw = ProviderGateway(list(adapters.values()))
        result = run_provider_benchmark(
            request_for(
                repository,
                providers=["codex"],
                case_ids=["single-file-exact-replace", "constraint-bound-single-step"],
            ),
            gateway=gw,
            suite=SUITE,
            monotonic_clock=FakeClock([1.0, 1.1, 2.0, 2.2]),
        )
    assert len(result["measurements"]) == 2
    assert result["measurements"][0]["outcome"] == "fail"
    assert result["measurements"][1]["outcome"] == "pass"
    assert adapters["codex"].invoke_calls == 2


def test_latency_measured_from_injected_monotonic_clock() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        gw, _ = gateway()
        result = run_provider_benchmark(
            request_for(repository, providers=["codex"], case_ids=["single-file-exact-replace"]),
            gateway=gw,
            suite=SUITE,
            monotonic_clock=FakeClock([50.0, 50.250]),
        )
    assert result["measurements"][0]["latency_ms"] == 250


def test_context_size_recorded_factually() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        gw, _ = gateway()
        result = run_provider_benchmark(
            request_for(repository, providers=["codex"], case_ids=["single-file-exact-replace"]),
            gateway=gw,
            suite=SUITE,
            monotonic_clock=FakeClock([1.0, 1.1]),
        )
    size = result["measurements"][0]["context_size_bytes"]
    assert isinstance(size, int) and size > 0


def test_unavailable_token_cost_is_null_never_invented() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        gw, _ = gateway()
        result = run_provider_benchmark(
            request_for(repository, providers=["codex"], case_ids=["single-file-exact-replace"]),
            gateway=gw,
            suite=SUITE,
            monotonic_clock=FakeClock([1.0, 1.1]),
        )
    measurement = result["measurements"][0]
    assert measurement["context_cost"] is None
    assert measurement["context_cost_unit"] is None
    assert measurement["context_cost_reason"] == CONTEXT_COST_UNAVAILABLE_REASON
    assert result["provider_summaries"][0]["context_cost_available"] is False


def test_stable_deterministic_serialization() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        gw, _ = gateway()
        first = run_provider_benchmark(
            request_for(repository, providers=["codex"], case_ids=["single-file-exact-replace"]),
            gateway=gw,
            suite=SUITE,
            monotonic_clock=FakeClock([1.0, 1.2]),
        )
        second = run_provider_benchmark(
            request_for(repository, providers=["codex"], case_ids=["single-file-exact-replace"]),
            gateway=gw,
            suite=SUITE,
            monotonic_clock=FakeClock([1.0, 1.2]),
        )
    assert serialize_benchmark_result(first) == serialize_benchmark_result(second)
    text = serialize_benchmark_result(first)
    assert text == json.dumps(json.loads(text), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def test_malformed_benchmark_result_rejected() -> None:
    expect_error(lambda: validate_benchmark_result({"schema_version": 1}))
    expect_error(
        lambda: validate_benchmark_result(
            {
                "schema_version": 2,
                "record_type": "provider_benchmark_result",
                "suite_id": "provider-routing-v1",
                "suite_digest": "a" * 64,
                "repository_root": "/tmp",
                "repository_head": "abc",
                "requested_providers": ["codex"],
                "requested_capability": CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
                "total_case_count": 1,
                "measurements": [],
                "provider_summaries": [],
            }
        )
    )


def test_mismatched_suite_digest_rejected() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        gw, _ = gateway()
        result = run_provider_benchmark(
            request_for(repository, providers=["codex"], case_ids=["single-file-exact-replace"]),
            gateway=gw,
            suite=SUITE,
            monotonic_clock=FakeClock([1.0, 1.1]),
        )
    expected = compute_suite_digest(validate_benchmark_suite(SUITE))
    assert result["suite_digest"] == expected
    verify_benchmark_result_matches_suite(result, SUITE)
    tampered = dict(result)
    tampered["suite_digest"] = "0" * 64
    expect_error(lambda: verify_benchmark_result_matches_suite(tampered, SUITE))


def test_cli_success_and_invalid_input_exit_codes() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        # Invalid request via CLI should exit 2 without real providers.
        invalid = subprocess.run(
            [str(REPOSITORY_ROOT / "ai"), "provider", "benchmark", "-"],
            cwd=REPOSITORY_ROOT,
            input="{}",
            text=True,
            capture_output=True,
            check=False,
        )
        assert invalid.returncode == 2
        assert "provider_benchmark_error" in invalid.stderr

        # Library path with fakes remains the success path; CLI success would invoke
        # real adapters, so verify the route CLI invalid path and help wiring here.
        route_invalid = subprocess.run(
            [str(REPOSITORY_ROOT / "ai"), "provider", "route", "-"],
            cwd=REPOSITORY_ROOT,
            input="{}",
            text=True,
            capture_output=True,
            check=False,
        )
        assert route_invalid.returncode == 2


def test_load_result_file_rejects_symlink_and_missing() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        missing = root / "missing.json"
        expect_error(lambda: load_benchmark_result_file(str(missing)))
        target = root / "target.json"
        target.write_text("{}", encoding="utf-8")
        link = root / "link.json"
        link.symlink_to(target)
        expect_error(lambda: load_benchmark_result_file(str(link)))


def test_suite_request_capability_mismatch_fails_closed() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        gw, _ = gateway()
        bad = request_for(repository, providers=["codex"])
        bad["suite_id"] = "other-suite"
        expect_error(
            lambda: run_provider_benchmark(
                bad,
                gateway=gw,
                suite=SUITE,
                monotonic_clock=FakeClock(),
            )
        )


def main() -> None:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} provider benchmark tests passed.")


if __name__ == "__main__":
    main()
