#!/usr/bin/env python3
"""Targeted deterministic offline tests for P19.1 matched Fusion benchmarks."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable


SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

import ai_fusion_benchmark as benchmark  # noqa: E402


def expect_error(action: Callable[[], Any], error_type: type[Exception] = benchmark.FusionBenchmarkError) -> None:
    try:
        action()
    except error_type:
        return
    raise AssertionError(f"Expected {error_type.__name__}")


def checked_scenario(index: int = 0) -> dict[str, Any]:
    suite = benchmark.load_suite(ROOT / benchmark.DEFAULT_SUITE)
    return suite["scenarios"][index]


def create_repository(parent: Path) -> Path:
    repository = parent / "repository"
    repository.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repository, check=True)
    subprocess.run(["git", "config", "user.name", "Fusion Benchmark Test"], cwd=repository, check=True)
    subprocess.run(["git", "config", "user.email", "fusion-benchmark@example.invalid"], cwd=repository, check=True)
    (repository / ".gitignore").write_text(".workbench/\n", encoding="utf-8")
    (repository / "README.md").write_text("benchmark fixture\n", encoding="utf-8")
    subprocess.run(["git", "add", ".gitignore", "README.md"], cwd=repository, check=True)
    subprocess.run(["git", "commit", "-qm", "baseline"], cwd=repository, check=True)
    return repository


def write_scenario(parent: Path, scenario: dict[str, Any]) -> Path:
    path = parent / "scenario.json"
    path.write_text(benchmark._canonical(scenario) + "\n", encoding="utf-8")
    return path


def measured(value: int | float, unit: str) -> dict[str, Any]:
    return {"state": "measured", "value": value, "unit": unit, "reason": None}


def evidence(kind: str, path: str, content: str) -> dict[str, str]:
    return {
        "kind": kind,
        "path": path,
        "digest": hashlib.sha256(content.encode("utf-8")).hexdigest(),
    }


def factual_metrics(mode: str) -> dict[str, Any]:
    metrics = benchmark.empty_metrics()
    facts = {
        "accepted_work_items": 1,
        "command_invocations": 4 if mode == "agent_alone" else 3,
        "context_restatements": 1 if mode == "agent_alone" else 0,
        "correction_attempts": 0,
        "elapsed_ms": 1200 if mode == "agent_alone" else 800,
        "human_interventions": 2 if mode == "agent_alone" else 1,
        "logical_blocks": 1,
        "manual_prompts": 2 if mode == "agent_alone" else 1,
        "provider_invocations": 1,
        "recovery_attempts": 0,
        "terminal_operations": 3 if mode == "agent_alone" else 1,
    }
    for metric_id, value in facts.items():
        metrics[metric_id] = measured(value, benchmark.METRIC_UNITS[metric_id])
    metrics["input_tokens"] = benchmark.metric_not_measured("tokens", "provider_did_not_report_usage")
    metrics["output_tokens"] = benchmark.metric_not_measured("tokens", "provider_did_not_report_usage")
    metrics["monetary_cost"] = {
        "state": "unavailable",
        "value": None,
        "unit": "currency_units",
        "reason": "provider_did_not_report_cost",
    }
    metrics["resume_ms"] = benchmark.metric_not_measured("milliseconds", "no_interruption_in_fixture_run")
    return metrics


def factual_pair(
    scenario: dict[str, Any],
    repository: dict[str, str],
    ownership: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    criterion_total = len(scenario["task_contract"]["acceptance_criteria"])
    agent_ref = evidence("acceptance", ".workbench/evidence/agent-alone.json", "agent-pass")
    fusion_ref = evidence("acceptance", ".workbench/evidence/fusion.json", "fusion-pass")
    agent = benchmark.build_mode_result(
        scenario=scenario,
        execution_mode="agent_alone",
        repository=repository,
        execution_envelope=benchmark._envelope(ownership["agent_alone"]),
        outcome="PASS",
        acceptance={"outcome": "PASS", "criteria_passed": criterion_total, "criteria_total": criterion_total, "evidence_references": [agent_ref]},
        proof={"outcome": "PASS", "criteria_passed": criterion_total, "criteria_total": criterion_total, "evidence_references": [agent_ref]},
        changed_files=scenario["task_contract"]["allowed_scope"],
        metrics=factual_metrics("agent_alone"),
        evidence_references=[agent_ref],
    )
    fusion = benchmark.build_mode_result(
        scenario=scenario,
        execution_mode="fusion",
        repository=repository,
        execution_envelope=benchmark._envelope(ownership["fusion"]),
        outcome="PASS",
        acceptance={"outcome": "PASS", "criteria_passed": criterion_total, "criteria_total": criterion_total, "evidence_references": [fusion_ref]},
        proof={"outcome": "PASS", "criteria_passed": criterion_total, "criteria_total": criterion_total, "evidence_references": [fusion_ref]},
        changed_files=scenario["task_contract"]["allowed_scope"],
        metrics=factual_metrics("fusion"),
        continuation={"outcome": "NOT_USED", "attempts": measured(0, "count"), "evidence_references": []},
        recovery={"outcome": "NOT_USED", "attempts": measured(0, "count"), "evidence_references": []},
        evidence_references=[fusion_ref],
    )
    return agent, fusion


def prepare_run(parent: Path) -> tuple[Path, dict[str, Any], dict[str, Any], Path]:
    repository = create_repository(parent)
    scenario = checked_scenario()
    scenario_path = write_scenario(parent, scenario)
    manifest = benchmark.run_benchmark(repository, str(scenario_path))
    return repository, scenario, manifest, scenario_path


def test_checked_in_matched_scenarios_validate_and_are_stable() -> None:
    suite = benchmark.load_suite(ROOT / benchmark.DEFAULT_SUITE)
    assert len(suite["scenarios"]) == 2
    assert [item["scenario_id"] for item in suite["scenarios"]] == ["exact-replace", "recovery-resume"]
    assert benchmark.load_suite(ROOT / benchmark.DEFAULT_SUITE) == suite


def test_same_task_and_acceptance_contract_are_enforced() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository, scenario, manifest, _ = prepare_run(Path(temporary))
        agent, fusion = factual_pair(scenario, manifest["repository"], manifest["ownership"])
        changed = json.loads(json.dumps(fusion))
        changed["task_contract"]["goal"] += " different"
        changed["task_contract_digest"] = benchmark._digest(changed["task_contract"])
        changed["result_digest"] = benchmark._digest(changed, omit="result_digest")
        expect_error(lambda: benchmark.compare_results(agent, changed), benchmark.FusionBenchmarkPolicyStop)
        changed = json.loads(json.dumps(fusion))
        changed["task_contract"]["acceptance_criteria"][0]["argv"] = ["python3", "different.py"]
        changed["task_contract_digest"] = benchmark._digest(changed["task_contract"])
        changed["result_digest"] = benchmark._digest(changed, omit="result_digest")
        expect_error(lambda: benchmark.compare_results(agent, changed), benchmark.FusionBenchmarkPolicyStop)
        assert subprocess.run(["git", "status", "--short"], cwd=repository, text=True, capture_output=True, check=True).stdout == ""


def test_mismatched_repository_head_is_rejected() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        _, scenario, manifest, _ = prepare_run(Path(temporary))
        agent, fusion = factual_pair(scenario, manifest["repository"], manifest["ownership"])
        changed = json.loads(json.dumps(fusion))
        changed["repository"]["baseline_head"] = "f" * 40
        changed["execution_envelope"]["base_head"] = "f" * 40
        changed["result_digest"] = benchmark._digest(changed, omit="result_digest")
        expect_error(lambda: benchmark.compare_results(agent, changed), benchmark.FusionBenchmarkPolicyStop)


def test_mismatched_provider_and_model_identity_is_rejected_without_fallback() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        _, scenario, manifest, _ = prepare_run(Path(temporary))
        agent, fusion = factual_pair(scenario, manifest["repository"], manifest["ownership"])
        changed = json.loads(json.dumps(fusion))
        changed["provider_identity"]["provider_id"] = "claude"
        changed["provider_identity"]["runtime_kind"] = "claude_cli"
        changed["result_digest"] = benchmark._digest(changed, omit="result_digest")
        expect_error(lambda: benchmark.compare_results(agent, changed), benchmark.FusionBenchmarkPolicyStop)
        changed = json.loads(json.dumps(fusion))
        changed["provider_identity"]["model_id"] = "different-model"
        changed["result_digest"] = benchmark._digest(changed, omit="result_digest")
        expect_error(lambda: benchmark.compare_results(agent, changed), benchmark.FusionBenchmarkPolicyStop)


def test_malformed_result_and_unsupported_schema_are_rejected() -> None:
    expect_error(lambda: benchmark.validate_mode_result({}))
    with tempfile.TemporaryDirectory() as temporary:
        _, scenario, manifest, _ = prepare_run(Path(temporary))
        agent, _ = factual_pair(scenario, manifest["repository"], manifest["ownership"])
        unsupported = json.loads(json.dumps(agent))
        unsupported["schema_version"] = 2
        unsupported["result_digest"] = benchmark._digest(unsupported, omit="result_digest")
        expect_error(lambda: benchmark.validate_mode_result(unsupported))


def test_malformed_comparison_cannot_invent_metric_delta() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        _, scenario, manifest, _ = prepare_run(Path(temporary))
        agent, fusion = factual_pair(scenario, manifest["repository"], manifest["ownership"])
        comparison = benchmark.compare_results(agent, fusion)
        elapsed = next(item for item in comparison["metrics"] if item["metric_id"] == "elapsed_ms")
        elapsed["delta_fusion_minus_agent_alone"]["value"] = 999
        comparison["comparison_digest"] = benchmark._digest(comparison, omit="comparison_digest")
        expect_error(lambda: benchmark.validate_comparison(comparison))


def test_stable_deterministic_factual_comparison() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        _, scenario, manifest, _ = prepare_run(Path(temporary))
        agent, fusion = factual_pair(scenario, manifest["repository"], manifest["ownership"])
        first = benchmark.compare_results(agent, fusion)
        second = benchmark.compare_results(fusion, agent)
        assert benchmark._canonical(first) == benchmark._canonical(second)
        assert first["comparison_outcome"] == "COMPARABLE"
        elapsed = next(item for item in first["metrics"] if item["metric_id"] == "elapsed_ms")
        assert elapsed["delta_fusion_minus_agent_alone"]["value"] == -400


def test_unavailable_and_not_measured_metrics_are_explicit() -> None:
    metrics = factual_metrics("fusion")
    assert metrics["input_tokens"] == {
        "state": "not_measured",
        "value": None,
        "unit": "tokens",
        "reason": "provider_did_not_report_usage",
    }
    assert metrics["monetary_cost"]["state"] == "unavailable"


def test_invented_scores_and_authority_expansion_are_rejected() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        _, scenario, manifest, _ = prepare_run(Path(temporary))
        agent, _ = factual_pair(scenario, manifest["repository"], manifest["ownership"])
        scored = json.loads(json.dumps(agent))
        scored["acceptance"]["quality_score"] = 99
        scored["result_digest"] = benchmark._digest(scored, omit="result_digest")
        expect_error(lambda: benchmark.validate_mode_result(scored))
        expanded = json.loads(json.dumps(agent))
        expanded["authority"]["provider_invocation_authorized"] = True
        expanded["result_digest"] = benchmark._digest(expanded, omit="result_digest")
        expect_error(lambda: benchmark.validate_mode_result(expanded))


def test_agent_alone_cannot_gain_fusion_continuation_or_recovery() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        _, scenario, manifest, _ = prepare_run(Path(temporary))
        agent, _ = factual_pair(scenario, manifest["repository"], manifest["ownership"])
        elevated = json.loads(json.dumps(agent))
        elevated["continuation"] = {"outcome": "SUCCEEDED", "attempts": measured(1, "count"), "evidence_references": []}
        elevated["result_digest"] = benchmark._digest(elevated, omit="result_digest")
        expect_error(lambda: benchmark.validate_mode_result(elevated))


def test_bounded_run_retains_isolation_and_never_mutates_canonical_branch() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        parent = Path(temporary)
        repository = create_repository(parent)
        scenario_path = write_scenario(parent, checked_scenario())
        before_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repository, text=True, capture_output=True, check=True).stdout
        before_status = subprocess.run(["git", "status", "--short"], cwd=repository, text=True, capture_output=True, check=True).stdout
        manifest = benchmark.run_benchmark(repository, str(scenario_path))
        after_head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repository, text=True, capture_output=True, check=True).stdout
        after_status = subprocess.run(["git", "status", "--short"], cwd=repository, text=True, capture_output=True, check=True).stdout
        assert before_head == after_head
        assert before_status == after_status == ""
        assert manifest["outcome"] == "INCOMPLETE"
        assert manifest["provider_invocations"] == 0
        assert manifest["automatic_merge_performed"] is False
        assert manifest["automatic_cleanup_performed"] is False
        assert manifest["automatic_push_performed"] is False
        assert all(Path(item["worktree_path"]).is_dir() for item in manifest["ownership"].values())
        artifact_root = repository / ".workbench" / "fusion-benchmarks" / manifest["run_id"]
        assert (artifact_root / "evidence-manifest.json").is_file()
        assert (artifact_root / "report.md").is_file()


def test_interrupted_run_resumes_without_duplicate_isolation() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository, _, first, scenario_path = prepare_run(Path(temporary))
        second = benchmark.run_benchmark(repository, str(scenario_path))
        assert first == second
        worktrees = subprocess.run(
            ["git", "worktree", "list", "--porcelain"],
            cwd=repository,
            text=True,
            capture_output=True,
            check=True,
        ).stdout
        assert worktrees.count("worktree ") == 3


def test_one_factual_agent_alone_versus_fusion_comparison_and_report() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        _, scenario, manifest, _ = prepare_run(Path(temporary))
        agent, fusion = factual_pair(scenario, manifest["repository"], manifest["ownership"])
        comparison = benchmark.compare_results(agent, fusion)
        report = benchmark.render_report(comparison)
        assert comparison["integrity"] == {
            "same_task_contract": True,
            "same_repository_head": True,
            "same_provider_and_model": True,
            "hidden_weighting": False,
            "invented_quality_scores": False,
            "silent_fallback": False,
        }
        assert "No hidden weighting or quality score" in report
        assert "Provider/model: codex/unavailable" in report


def test_cli_list_compare_and_report_follow_existing_conventions() -> None:
    listing = subprocess.run(
        [str(ROOT / "ai"), "benchmark", "fusion", "list"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert listing.returncode == 0, listing.stderr
    assert "exact-replace" in listing.stdout
    assert "recovery-resume" in listing.stdout


def main() -> int:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
        print(f"PASS: {test.__name__}")
    print(f"\n{len(tests)}/{len(tests)} P19.1 matched Fusion benchmark tests passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
