#!/usr/bin/env python3
"""P19.1 matched agent-alone versus Fusion amplification benchmarks.

This module prepares two exact-head isolated envelopes and validates factual
result evidence. It never invokes a provider, executes Fusion, merges, cleans,
pushes, or mutates the canonical checkout.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from ai_bounded_operations import (
    BoundedOperationError,
    BoundedOperationInfrastructureError,
    BoundedOperationPolicyError,
    default_create_worktree,
    derive_job_ownership,
)
from ai_provider_handoff import ProviderHandoffError, validate_provider_identity
from ai_task_runner import FULL_GIT_SHA_PATTERN, capture_repository_baseline


SCHEMA_VERSION = 1
SUITE_TYPE = "matched_fusion_benchmark_suite"
SCENARIO_TYPE = "matched_fusion_benchmark_scenario"
RESULT_TYPE = "matched_fusion_benchmark_result"
COMPARISON_TYPE = "matched_fusion_benchmark_comparison"
RUN_TYPE = "matched_fusion_benchmark_run"
EVIDENCE_MANIFEST_TYPE = "matched_fusion_benchmark_evidence_manifest"
DEFAULT_SUITE = Path("benchmarks/fusion-amplification-v1.json")
MODES = ("agent_alone", "fusion")
RESULT_OUTCOMES = {"PASS", "FAIL", "INTERRUPTED", "POLICY_STOP"}
COMPARISON_OUTCOMES = {"COMPARABLE", "INCOMPLETE", "POLICY_STOP"}
MEASUREMENT_STATES = {"measured", "not_measured", "unavailable"}
MAX_JSON_BYTES = 256 * 1024
MAX_CHANGED_FILES = 32
MAX_EVIDENCE_REFERENCES = 32
MAX_CRITERIA = 8
MAX_CONTEXT_REFERENCES = 16
MAX_TEXT = 2048
SAFE_ID = re.compile(r"\A[a-z][a-z0-9.-]{0,63}\Z")
HEX_DIGEST = re.compile(r"\A[0-9a-f]{64}\Z")

SUITE_FIELDS = {
    "schema_version", "record_type", "suite_id", "description", "scenarios", "suite_digest",
}
SCENARIO_FIELDS = {
    "schema_version", "record_type", "scenario_id", "title", "description",
    "provider_identity", "task_contract", "mutation_required", "safety", "scenario_digest",
}
TASK_FIELDS = {"goal", "allowed_scope", "acceptance_criteria", "shared_context"}
CRITERION_FIELDS = {"criterion_id", "description", "argv", "expected_exit_code"}
EVIDENCE_FIELDS = {"kind", "path", "digest"}
METRIC_FIELDS = {"state", "value", "unit", "reason"}
RESULT_FIELDS = {
    "schema_version", "record_type", "scenario_id", "scenario_digest", "execution_mode",
    "provider_identity", "repository", "execution_envelope", "task_contract",
    "task_contract_digest", "acceptance", "proof", "changed_files", "metrics",
    "continuation", "recovery", "evidence_references", "mode_capabilities", "authority",
    "safety", "outcome", "result_digest",
}
COMPARISON_FIELDS = {
    "schema_version", "record_type", "scenario_id", "scenario_digest", "provider_identity",
    "repository", "task_contract", "task_contract_digest", "comparison_outcome",
    "result_digests", "acceptance", "proof", "changed_file_scope", "metrics",
    "continuation", "recovery", "evidence_references", "authority", "integrity",
    "comparison_digest",
}

SCENARIO_SAFETY = {
    "isolation_required": True,
    "canonical_branch_mutation_authorized": False,
    "automatic_merge_authorized": False,
    "automatic_cleanup_authorized": False,
    "automatic_push_authorized": False,
    "authority_expansion_authorized": False,
}
RESULT_SAFETY = {
    "canonical_branch_mutated": False,
    "automatic_merge_performed": False,
    "automatic_cleanup_performed": False,
    "automatic_push_performed": False,
}
BENCHMARK_AUTHORITY = {
    "mode": "matched_evidence_only",
    "provider_output_authority": "proposal_only",
    "provider_invocation_authorized": False,
    "workflow_execution_authorized": False,
    "repository_mutation_authorized": False,
    "approval_expansion_authorized": False,
}
AGENT_ALONE_CAPABILITIES = {
    "context_compiler": False,
    "deterministic_routing": False,
    "grounded_handoff": False,
    "factual_feedback": False,
    "automatic_continuation": False,
    "correction": False,
    "recovery": False,
    "bounded_isolation": True,
    "acceptance_and_proof_evaluation": True,
}
FUSION_CAPABILITIES = {
    "context_compiler": True,
    "deterministic_routing": True,
    "grounded_handoff": True,
    "factual_feedback": True,
    "automatic_continuation": True,
    "correction": True,
    "recovery": True,
    "bounded_isolation": True,
    "acceptance_and_proof_evaluation": True,
}
METRIC_UNITS = {
    "accepted_work_items": "count",
    "command_invocations": "count",
    "context_restatements": "count",
    "correction_attempts": "count",
    "elapsed_ms": "milliseconds",
    "human_interventions": "count",
    "input_tokens": "tokens",
    "logical_blocks": "count",
    "manual_prompts": "count",
    "monetary_cost": "currency_units",
    "output_tokens": "tokens",
    "provider_invocations": "count",
    "recovery_attempts": "count",
    "resume_ms": "milliseconds",
    "terminal_operations": "count",
}
FORBIDDEN_KEYS = frozenset(
    {"score", "quality_score", "rating", "confidence", "weight", "weighted_score"}
)

EXIT_OK = 0
EXIT_INCOMPLETE = 1
EXIT_INVALID = 2
EXIT_POLICY_STOP = 3
EXIT_INFRASTRUCTURE = 4


class FusionBenchmarkError(ValueError):
    """Malformed or mismatched benchmark evidence."""


class FusionBenchmarkPolicyStop(FusionBenchmarkError):
    """A repository, authority, or matching boundary stopped the benchmark."""


class FusionBenchmarkInfrastructureError(RuntimeError):
    """Persistence or isolation preparation failed."""


def _canonical(value: Any) -> str:
    try:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        )
    except (TypeError, ValueError) as exc:
        raise FusionBenchmarkError("Benchmark artifacts must contain canonical JSON values.") from exc


def _digest(value: Any, *, omit: str | None = None) -> str:
    payload = value if omit is None else {key: item for key, item in value.items() if key != omit}
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _exact(value: Any, fields: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        raise FusionBenchmarkError(f"{label} fields are invalid or incomplete.")
    return value


def _text(value: Any, label: str, maximum: int = MAX_TEXT) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > maximum or "\0" in value:
        raise FusionBenchmarkError(f"{label} must be non-empty and bounded.")
    return value.strip()


def _identifier(value: Any, label: str) -> str:
    if not isinstance(value, str) or SAFE_ID.fullmatch(value) is None:
        raise FusionBenchmarkError(f"{label} must be a canonical identifier.")
    return value


def _relative_path(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value or "\0" in value or "\\" in value:
        raise FusionBenchmarkError(f"{label} must be a safe relative path.")
    path = PurePosixPath(value)
    if path.is_absolute() or path.as_posix() != value or any(
        part in {"", ".", ".."} for part in value.split("/")
    ):
        raise FusionBenchmarkError(f"{label} must be a canonical relative path.")
    return value


def _reject_forbidden(value: Any, path: str = "artifact") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in FORBIDDEN_KEYS or key.endswith("_score"):
                raise FusionBenchmarkError(f"Invented score or hidden weighting is forbidden at {path}.{key}.")
            _reject_forbidden(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_forbidden(item, f"{path}[{index}]")


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, item in pairs:
        if key in result:
            raise FusionBenchmarkError(f"Duplicate JSON field is not allowed: {key}.")
        result[key] = item
    return result


def _load_json(path_value: str, label: str) -> dict[str, Any]:
    if path_value == "-":
        text = sys.stdin.read(MAX_JSON_BYTES + 1)
    else:
        path = Path(path_value).expanduser()
        if path.is_symlink() or not path.is_file():
            raise FusionBenchmarkError(f"{label} must be a regular non-symlink file.")
        if path.stat().st_size > MAX_JSON_BYTES:
            raise FusionBenchmarkError(f"{label} exceeds {MAX_JSON_BYTES} bytes.")
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise FusionBenchmarkError(f"Unable to read {label}.") from exc
    if not text.strip() or len(text.encode("utf-8")) > MAX_JSON_BYTES:
        raise FusionBenchmarkError(f"{label} is empty or oversized.")
    try:
        value = json.loads(text, object_pairs_hook=_reject_duplicates)
    except json.JSONDecodeError as exc:
        raise FusionBenchmarkError(f"{label} JSON is invalid at line {exc.lineno} column {exc.colno}.") from exc
    if not isinstance(value, dict):
        raise FusionBenchmarkError(f"{label} must contain one object.")
    return value


def _atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary.write_text(_canonical(value) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        raise FusionBenchmarkInfrastructureError(f"Unable to persist {path.name}.") from exc


def _atomic_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        temporary.write_text(value, encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        raise FusionBenchmarkInfrastructureError(f"Unable to persist {path.name}.") from exc


def validate_task_contract(value: Any) -> dict[str, Any]:
    task = _exact(value, TASK_FIELDS, "task_contract")
    goal = _text(task["goal"], "task goal")
    allowed = task["allowed_scope"]
    if (
        not isinstance(allowed, list)
        or not allowed
        or len(allowed) > 8
        or [_relative_path(item, "allowed_scope entry") for item in allowed]
        != sorted(set(allowed), key=lambda item: item.encode("utf-8"))
    ):
        raise FusionBenchmarkError("allowed_scope must contain 1-8 unique UTF-8 sorted paths.")
    criteria = task["acceptance_criteria"]
    if not isinstance(criteria, list) or not 1 <= len(criteria) <= MAX_CRITERIA:
        raise FusionBenchmarkError("acceptance_criteria must contain 1-8 entries.")
    normalized_criteria: list[dict[str, Any]] = []
    criterion_ids: list[str] = []
    for item in criteria:
        criterion = _exact(item, CRITERION_FIELDS, "acceptance criterion")
        criterion_id = _identifier(criterion["criterion_id"], "criterion_id")
        argv = criterion["argv"]
        if (
            not isinstance(argv, list)
            or not 1 <= len(argv) <= 16
            or any(not isinstance(argument, str) or not argument or "\0" in argument for argument in argv)
            or criterion["expected_exit_code"] != 0
        ):
            raise FusionBenchmarkError("Acceptance argv must be bounded and require exit 0.")
        criterion_ids.append(criterion_id)
        normalized_criteria.append(
            {
                "criterion_id": criterion_id,
                "description": _text(criterion["description"], "criterion description", 512),
                "argv": list(argv),
                "expected_exit_code": 0,
            }
        )
    if criterion_ids != sorted(set(criterion_ids)):
        raise FusionBenchmarkError("Acceptance criterion IDs must be unique and sorted.")
    context = task["shared_context"]
    if (
        not isinstance(context, list)
        or not 1 <= len(context) <= MAX_CONTEXT_REFERENCES
        or [_relative_path(item, "shared_context entry") for item in context]
        != sorted(set(context), key=lambda item: item.encode("utf-8"))
    ):
        raise FusionBenchmarkError("shared_context must contain unique UTF-8 sorted paths.")
    return {
        "goal": goal,
        "allowed_scope": list(allowed),
        "acceptance_criteria": normalized_criteria,
        "shared_context": list(context),
    }


def validate_scenario(value: Any) -> dict[str, Any]:
    scenario = _exact(value, SCENARIO_FIELDS, "Benchmark scenario")
    _reject_forbidden(scenario)
    if scenario["schema_version"] != SCHEMA_VERSION or scenario["record_type"] != SCENARIO_TYPE:
        raise FusionBenchmarkError("Unsupported matched benchmark scenario contract.")
    scenario_id = _identifier(scenario["scenario_id"], "scenario_id")
    try:
        identity = validate_provider_identity(scenario["provider_identity"], label="benchmark provider")
    except ProviderHandoffError as exc:
        raise FusionBenchmarkError(f"Invalid benchmark provider identity: {exc}") from exc
    task = validate_task_contract(scenario["task_contract"])
    if scenario["mutation_required"] is not True or scenario["safety"] != SCENARIO_SAFETY:
        raise FusionBenchmarkError("Matched mutation scenarios require exact retained-isolation safety.")
    normalized = {
        "schema_version": SCHEMA_VERSION,
        "record_type": SCENARIO_TYPE,
        "scenario_id": scenario_id,
        "title": _text(scenario["title"], "scenario title", 256),
        "description": _text(scenario["description"], "scenario description", 1024),
        "provider_identity": identity,
        "task_contract": task,
        "mutation_required": True,
        "safety": dict(SCENARIO_SAFETY),
        "scenario_digest": scenario["scenario_digest"],
    }
    if not isinstance(normalized["scenario_digest"], str) or not HEX_DIGEST.fullmatch(normalized["scenario_digest"]):
        raise FusionBenchmarkError("scenario_digest must be a lowercase SHA-256 digest.")
    if normalized["scenario_digest"] != _digest(normalized, omit="scenario_digest"):
        raise FusionBenchmarkError("Scenario digest mismatch.")
    return json.loads(_canonical(normalized))


def validate_suite(value: Any) -> dict[str, Any]:
    suite = _exact(value, SUITE_FIELDS, "Benchmark suite")
    if suite["schema_version"] != SCHEMA_VERSION or suite["record_type"] != SUITE_TYPE:
        raise FusionBenchmarkError("Unsupported matched benchmark suite contract.")
    scenarios = suite["scenarios"]
    if not isinstance(scenarios, list) or not scenarios:
        raise FusionBenchmarkError("Benchmark suite requires checked-in scenarios.")
    normalized = [validate_scenario(item) for item in scenarios]
    ids = [item["scenario_id"] for item in normalized]
    if ids != sorted(set(ids)):
        raise FusionBenchmarkError("Benchmark scenarios must be unique and sorted.")
    result = {
        "schema_version": SCHEMA_VERSION,
        "record_type": SUITE_TYPE,
        "suite_id": _identifier(suite["suite_id"], "suite_id"),
        "description": _text(suite["description"], "suite description", 1024),
        "scenarios": normalized,
        "suite_digest": suite["suite_digest"],
    }
    if not isinstance(result["suite_digest"], str) or not HEX_DIGEST.fullmatch(result["suite_digest"]):
        raise FusionBenchmarkError("suite_digest must be a lowercase SHA-256 digest.")
    if result["suite_digest"] != _digest(result, omit="suite_digest"):
        raise FusionBenchmarkError("Benchmark suite digest mismatch.")
    return json.loads(_canonical(result))


def load_suite(path: Path) -> dict[str, Any]:
    return validate_suite(_load_json(str(path), "benchmark suite"))


def _validate_evidence(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list) or len(value) > MAX_EVIDENCE_REFERENCES:
        raise FusionBenchmarkError("evidence_references must be a bounded array.")
    result: list[dict[str, str]] = []
    for item in value:
        reference = _exact(item, EVIDENCE_FIELDS, "evidence reference")
        digest = reference["digest"]
        if not isinstance(digest, str) or HEX_DIGEST.fullmatch(digest) is None:
            raise FusionBenchmarkError("Evidence digest must be a lowercase SHA-256 digest.")
        result.append(
            {
                "kind": _identifier(reference["kind"], "evidence kind"),
                "path": _relative_path(reference["path"], "evidence path"),
                "digest": digest,
            }
        )
    keys = [(item["kind"], item["path"], item["digest"]) for item in result]
    if keys != sorted(set(keys)):
        raise FusionBenchmarkError("Evidence references must be unique and sorted.")
    return result


def metric_not_measured(unit: str, reason: str = "not_measured_by_source_artifacts") -> dict[str, Any]:
    return {"state": "not_measured", "value": None, "unit": unit, "reason": reason}


def _validate_metric(value: Any, metric_id: str, *, delta: bool = False) -> dict[str, Any]:
    metric = _exact(value, METRIC_FIELDS, f"metric {metric_id}")
    state = metric["state"]
    if state not in MEASUREMENT_STATES or metric["unit"] != METRIC_UNITS[metric_id]:
        raise FusionBenchmarkError(f"Metric {metric_id} state or unit is invalid.")
    if state == "measured":
        number = metric["value"]
        if isinstance(number, bool) or not isinstance(number, (int, float)) or (not delta and number < 0):
            raise FusionBenchmarkError(f"Metric {metric_id} measured value is invalid.")
        if metric["reason"] is not None:
            raise FusionBenchmarkError(f"Metric {metric_id} measured value must use reason null.")
    else:
        if metric["value"] is not None or not isinstance(metric["reason"], str) or not metric["reason"]:
            raise FusionBenchmarkError(f"Metric {metric_id} unavailable state requires an explicit reason.")
    return dict(metric)


def validate_metrics(value: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(value, dict) or set(value) != set(METRIC_UNITS):
        raise FusionBenchmarkError("Metrics must contain the exact factual metric registry.")
    return {metric_id: _validate_metric(value[metric_id], metric_id) for metric_id in sorted(METRIC_UNITS)}


def empty_metrics() -> dict[str, dict[str, Any]]:
    return {metric_id: metric_not_measured(METRIC_UNITS[metric_id]) for metric_id in sorted(METRIC_UNITS)}


def _validate_repository(value: Any) -> dict[str, str]:
    repository = _exact(value, {"canonical_root", "baseline_head", "baseline_branch"}, "repository")
    root = repository["canonical_root"]
    if not isinstance(root, str) or not Path(root).is_absolute():
        raise FusionBenchmarkError("repository.canonical_root must be absolute.")
    if not isinstance(repository["baseline_head"], str) or FULL_GIT_SHA_PATTERN.fullmatch(repository["baseline_head"]) is None:
        raise FusionBenchmarkError("repository.baseline_head must be an exact Git SHA.")
    return {
        "canonical_root": str(Path(root).resolve()),
        "baseline_head": repository["baseline_head"],
        "baseline_branch": _text(repository["baseline_branch"], "baseline_branch", 256),
    }


def _validate_envelope(value: Any, repository: dict[str, str]) -> dict[str, Any]:
    envelope = _exact(
        value,
        {"branch", "worktree_path", "base_head", "main_checkout_used", "ownership_digest"},
        "execution_envelope",
    )
    if (
        not isinstance(envelope["worktree_path"], str)
        or not Path(envelope["worktree_path"]).is_absolute()
        or envelope["base_head"] != repository["baseline_head"]
        or envelope["main_checkout_used"] is not False
        or not isinstance(envelope["ownership_digest"], str)
        or HEX_DIGEST.fullmatch(envelope["ownership_digest"]) is None
    ):
        raise FusionBenchmarkError("Execution envelope is malformed or not isolated at the exact baseline.")
    return dict(envelope)


def _validate_assessment(value: Any, label: str, criteria_total: int) -> dict[str, Any]:
    assessment = _exact(
        value,
        {"outcome", "criteria_passed", "criteria_total", "evidence_references"},
        label,
    )
    if assessment["outcome"] not in {"PASS", "FAIL", "NOT_MEASURED"}:
        raise FusionBenchmarkError(f"{label} outcome is invalid.")
    if assessment["criteria_total"] != criteria_total:
        raise FusionBenchmarkError(f"{label} criteria_total does not match the task contract.")
    passed = assessment["criteria_passed"]
    if assessment["outcome"] == "NOT_MEASURED":
        if passed is not None:
            raise FusionBenchmarkError(f"{label} not measured must use criteria_passed null.")
    elif isinstance(passed, bool) or not isinstance(passed, int) or not 0 <= passed <= criteria_total:
        raise FusionBenchmarkError(f"{label} criteria_passed is invalid.")
    elif assessment["outcome"] == "PASS" and passed != criteria_total:
        raise FusionBenchmarkError(f"{label} PASS requires every criterion to pass.")
    references = _validate_evidence(assessment["evidence_references"])
    if assessment["outcome"] != "NOT_MEASURED" and not references:
        raise FusionBenchmarkError(f"{label} measured outcome requires evidence references.")
    return {
        "outcome": assessment["outcome"],
        "criteria_passed": passed,
        "criteria_total": criteria_total,
        "evidence_references": references,
    }


def _validate_transition(value: Any, label: str, mode: str) -> dict[str, Any]:
    transition = _exact(value, {"outcome", "attempts", "evidence_references"}, label)
    allowed = {"NOT_AVAILABLE", "NOT_USED", "SUCCEEDED", "FAILED", "INTERRUPTED"}
    if transition["outcome"] not in allowed:
        raise FusionBenchmarkError(f"{label} outcome is invalid.")
    if mode == "agent_alone" and transition["outcome"] != "NOT_AVAILABLE":
        raise FusionBenchmarkError(f"Agent-alone {label} must remain NOT_AVAILABLE.")
    attempts = _validate_metric(transition["attempts"], "recovery_attempts" if label == "recovery" else "correction_attempts")
    if mode == "agent_alone" and (attempts["state"] != "unavailable" or attempts["value"] is not None):
        raise FusionBenchmarkError(f"Agent-alone {label} attempts must be explicitly unavailable.")
    return {
        "outcome": transition["outcome"],
        "attempts": attempts,
        "evidence_references": _validate_evidence(transition["evidence_references"]),
    }


def validate_mode_result(value: Any) -> dict[str, Any]:
    result = _exact(value, RESULT_FIELDS, "Benchmark result")
    _reject_forbidden(result)
    if result["schema_version"] != SCHEMA_VERSION or result["record_type"] != RESULT_TYPE:
        raise FusionBenchmarkError("Unsupported benchmark result contract.")
    mode = result["execution_mode"]
    if mode not in MODES:
        raise FusionBenchmarkError("execution_mode must be agent_alone or fusion.")
    scenario_id = _identifier(result["scenario_id"], "scenario_id")
    if not isinstance(result["scenario_digest"], str) or HEX_DIGEST.fullmatch(result["scenario_digest"]) is None:
        raise FusionBenchmarkError("scenario_digest is invalid.")
    try:
        identity = validate_provider_identity(result["provider_identity"], label="result provider")
    except ProviderHandoffError as exc:
        raise FusionBenchmarkError(f"Invalid result provider identity: {exc}") from exc
    repository = _validate_repository(result["repository"])
    envelope = _validate_envelope(result["execution_envelope"], repository)
    task = validate_task_contract(result["task_contract"])
    task_digest = _digest(task)
    if result["task_contract_digest"] != task_digest:
        raise FusionBenchmarkError("Result task contract digest mismatch.")
    criteria_total = len(task["acceptance_criteria"])
    acceptance = _validate_assessment(result["acceptance"], "acceptance", criteria_total)
    proof = _validate_assessment(result["proof"], "proof", criteria_total)
    changed = result["changed_files"]
    if (
        not isinstance(changed, list)
        or len(changed) > MAX_CHANGED_FILES
        or [_relative_path(item, "changed file") for item in changed]
        != sorted(set(changed), key=lambda item: item.encode("utf-8"))
        or not set(changed) <= set(task["allowed_scope"])
    ):
        raise FusionBenchmarkError("changed_files must be sorted and inside the exact allowed scope.")
    metrics = validate_metrics(result["metrics"])
    continuation = _validate_transition(result["continuation"], "continuation", mode)
    recovery = _validate_transition(result["recovery"], "recovery", mode)
    expected_capabilities = AGENT_ALONE_CAPABILITIES if mode == "agent_alone" else FUSION_CAPABILITIES
    if result["mode_capabilities"] != expected_capabilities:
        raise FusionBenchmarkError("Mode capabilities are mismatched or silently expanded.")
    if result["authority"] != BENCHMARK_AUTHORITY or result["safety"] != RESULT_SAFETY:
        raise FusionBenchmarkError("Benchmark authority or repository safety was expanded.")
    if result["outcome"] not in RESULT_OUTCOMES:
        raise FusionBenchmarkError("Benchmark result outcome is invalid.")
    if result["outcome"] == "PASS" and (
        acceptance["outcome"] != "PASS" or proof["outcome"] != "PASS"
    ):
        raise FusionBenchmarkError("PASS requires factual acceptance and proof PASS.")
    evidence = _validate_evidence(result["evidence_references"])
    if result["outcome"] in {"PASS", "FAIL"} and not evidence:
        raise FusionBenchmarkError("Terminal benchmark result requires evidence references.")
    normalized = {
        **result,
        "scenario_id": scenario_id,
        "provider_identity": identity,
        "repository": repository,
        "execution_envelope": envelope,
        "task_contract": task,
        "task_contract_digest": task_digest,
        "acceptance": acceptance,
        "proof": proof,
        "changed_files": list(changed),
        "metrics": metrics,
        "continuation": continuation,
        "recovery": recovery,
        "evidence_references": evidence,
        "mode_capabilities": dict(expected_capabilities),
        "authority": dict(BENCHMARK_AUTHORITY),
        "safety": dict(RESULT_SAFETY),
    }
    if not isinstance(normalized["result_digest"], str) or normalized["result_digest"] != _digest(normalized, omit="result_digest"):
        raise FusionBenchmarkError("Benchmark result digest mismatch.")
    return json.loads(_canonical(normalized))


def _unavailable_attempts(metric_id: str) -> dict[str, Any]:
    return {"state": "unavailable", "value": None, "unit": METRIC_UNITS[metric_id], "reason": "capability_not_available_in_agent_alone_mode"}


def build_mode_result(
    *,
    scenario: dict[str, Any],
    execution_mode: str,
    repository: dict[str, str],
    execution_envelope: dict[str, Any],
    outcome: str = "INTERRUPTED",
    acceptance: dict[str, Any] | None = None,
    proof: dict[str, Any] | None = None,
    changed_files: list[str] | None = None,
    metrics: dict[str, Any] | None = None,
    continuation: dict[str, Any] | None = None,
    recovery: dict[str, Any] | None = None,
    evidence_references: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    scenario = validate_scenario(scenario)
    if execution_mode not in MODES:
        raise FusionBenchmarkError("Unknown execution mode.")
    total = len(scenario["task_contract"]["acceptance_criteria"])
    if acceptance is None:
        acceptance = {"outcome": "NOT_MEASURED", "criteria_passed": None, "criteria_total": total, "evidence_references": []}
    if proof is None:
        proof = {"outcome": "NOT_MEASURED", "criteria_passed": None, "criteria_total": total, "evidence_references": []}
    if execution_mode == "agent_alone":
        default_continuation = {"outcome": "NOT_AVAILABLE", "attempts": _unavailable_attempts("correction_attempts"), "evidence_references": []}
        default_recovery = {"outcome": "NOT_AVAILABLE", "attempts": _unavailable_attempts("recovery_attempts"), "evidence_references": []}
    else:
        default_continuation = {"outcome": "INTERRUPTED", "attempts": metric_not_measured("count"), "evidence_references": []}
        default_recovery = {"outcome": "INTERRUPTED", "attempts": metric_not_measured("count"), "evidence_references": []}
    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_type": RESULT_TYPE,
        "scenario_id": scenario["scenario_id"],
        "scenario_digest": scenario["scenario_digest"],
        "execution_mode": execution_mode,
        "provider_identity": scenario["provider_identity"],
        "repository": repository,
        "execution_envelope": execution_envelope,
        "task_contract": scenario["task_contract"],
        "task_contract_digest": _digest(scenario["task_contract"]),
        "acceptance": acceptance,
        "proof": proof,
        "changed_files": changed_files or [],
        "metrics": metrics or empty_metrics(),
        "continuation": continuation or default_continuation,
        "recovery": recovery or default_recovery,
        "evidence_references": evidence_references or [],
        "mode_capabilities": AGENT_ALONE_CAPABILITIES if execution_mode == "agent_alone" else FUSION_CAPABILITIES,
        "authority": BENCHMARK_AUTHORITY,
        "safety": RESULT_SAFETY,
        "outcome": outcome,
        "result_digest": "",
    }
    result["result_digest"] = _digest(result, omit="result_digest")
    return validate_mode_result(result)


def _comparison_metric(metric_id: str, agent: dict[str, Any], fusion: dict[str, Any]) -> dict[str, Any]:
    if agent["state"] == fusion["state"] == "measured":
        delta = {"state": "measured", "value": fusion["value"] - agent["value"], "unit": METRIC_UNITS[metric_id], "reason": None}
    else:
        delta = metric_not_measured(METRIC_UNITS[metric_id], "both_mode_measurements_required_for_delta")
    return {
        "metric_id": metric_id,
        "agent_alone": agent,
        "fusion": fusion,
        "delta_fusion_minus_agent_alone": delta,
    }


def compare_results(first: Any, second: Any) -> dict[str, Any]:
    left = validate_mode_result(first)
    right = validate_mode_result(second)
    by_mode = {left["execution_mode"]: left, right["execution_mode"]: right}
    if set(by_mode) != set(MODES):
        raise FusionBenchmarkError("Comparison requires exactly one agent_alone and one fusion result.")
    agent, fusion = by_mode["agent_alone"], by_mode["fusion"]
    for field in ("scenario_id", "scenario_digest", "provider_identity", "repository", "task_contract", "task_contract_digest"):
        if agent[field] != fusion[field]:
            raise FusionBenchmarkPolicyStop(f"Matched comparison rejected mismatched {field}.")
    if "POLICY_STOP" in {agent["outcome"], fusion["outcome"]}:
        comparison_outcome = "POLICY_STOP"
    elif "INTERRUPTED" in {agent["outcome"], fusion["outcome"]}:
        comparison_outcome = "INCOMPLETE"
    else:
        comparison_outcome = "COMPARABLE"
    references = agent["evidence_references"] + fusion["evidence_references"]
    references = sorted(
        {(_canonical(item), item["kind"], item["path"]): item for item in references}.values(),
        key=lambda item: (item["kind"], item["path"], item["digest"]),
    )
    comparison: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_type": COMPARISON_TYPE,
        "scenario_id": agent["scenario_id"],
        "scenario_digest": agent["scenario_digest"],
        "provider_identity": agent["provider_identity"],
        "repository": agent["repository"],
        "task_contract": agent["task_contract"],
        "task_contract_digest": agent["task_contract_digest"],
        "comparison_outcome": comparison_outcome,
        "result_digests": {"agent_alone": agent["result_digest"], "fusion": fusion["result_digest"]},
        "acceptance": {"agent_alone": agent["acceptance"], "fusion": fusion["acceptance"]},
        "proof": {"agent_alone": agent["proof"], "fusion": fusion["proof"]},
        "changed_file_scope": {"agent_alone": agent["changed_files"], "fusion": fusion["changed_files"]},
        "metrics": [
            _comparison_metric(metric_id, agent["metrics"][metric_id], fusion["metrics"][metric_id])
            for metric_id in sorted(METRIC_UNITS)
        ],
        "continuation": {"agent_alone": agent["continuation"], "fusion": fusion["continuation"]},
        "recovery": {"agent_alone": agent["recovery"], "fusion": fusion["recovery"]},
        "evidence_references": references,
        "authority": BENCHMARK_AUTHORITY,
        "integrity": {
            "same_task_contract": True,
            "same_repository_head": True,
            "same_provider_and_model": True,
            "hidden_weighting": False,
            "invented_quality_scores": False,
            "silent_fallback": False,
        },
        "comparison_digest": "",
    }
    comparison["comparison_digest"] = _digest(comparison, omit="comparison_digest")
    return validate_comparison(comparison)


def validate_comparison(value: Any) -> dict[str, Any]:
    comparison = _exact(value, COMPARISON_FIELDS, "Benchmark comparison")
    _reject_forbidden(comparison)
    if comparison["schema_version"] != SCHEMA_VERSION or comparison["record_type"] != COMPARISON_TYPE:
        raise FusionBenchmarkError("Unsupported benchmark comparison contract.")
    _identifier(comparison["scenario_id"], "scenario_id")
    if not isinstance(comparison["scenario_digest"], str) or HEX_DIGEST.fullmatch(comparison["scenario_digest"]) is None:
        raise FusionBenchmarkError("Comparison scenario_digest is invalid.")
    try:
        validate_provider_identity(comparison["provider_identity"], label="comparison provider")
    except ProviderHandoffError as exc:
        raise FusionBenchmarkError(f"Invalid comparison provider identity: {exc}") from exc
    _validate_repository(comparison["repository"])
    task = validate_task_contract(comparison["task_contract"])
    if comparison["task_contract_digest"] != _digest(task):
        raise FusionBenchmarkError("Comparison task contract digest mismatch.")
    if comparison["comparison_outcome"] not in COMPARISON_OUTCOMES:
        raise FusionBenchmarkError("Comparison outcome is invalid.")
    if set(comparison["result_digests"]) != set(MODES) or any(
        not isinstance(item, str) or HEX_DIGEST.fullmatch(item) is None
        for item in comparison["result_digests"].values()
    ):
        raise FusionBenchmarkError("Comparison result digests are invalid.")
    metrics = comparison["metrics"]
    if not isinstance(metrics, list) or [item.get("metric_id") for item in metrics] != sorted(METRIC_UNITS):
        raise FusionBenchmarkError("Comparison metrics must use the stable metric registry order.")
    for item in metrics:
        _exact(item, {"metric_id", "agent_alone", "fusion", "delta_fusion_minus_agent_alone"}, "comparison metric")
        metric_id = item["metric_id"]
        agent_metric = _validate_metric(item["agent_alone"], metric_id)
        fusion_metric = _validate_metric(item["fusion"], metric_id)
        delta_metric = _validate_metric(item["delta_fusion_minus_agent_alone"], metric_id, delta=True)
        expected_delta = _comparison_metric(metric_id, agent_metric, fusion_metric)["delta_fusion_minus_agent_alone"]
        if delta_metric != expected_delta:
            raise FusionBenchmarkError(f"Comparison metric {metric_id} delta is not factual.")
    criteria_total = len(task["acceptance_criteria"])
    for label in ("acceptance", "proof"):
        assessments = _exact(comparison[label], set(MODES), f"comparison {label}")
        for mode in MODES:
            _validate_assessment(assessments[mode], f"comparison {label} {mode}", criteria_total)
    changed_scope = _exact(comparison["changed_file_scope"], set(MODES), "comparison changed_file_scope")
    for mode in MODES:
        changed = changed_scope[mode]
        if (
            not isinstance(changed, list)
            or len(changed) > MAX_CHANGED_FILES
            or [_relative_path(item, f"comparison changed file {mode}") for item in changed]
            != sorted(set(changed), key=lambda item: item.encode("utf-8"))
            or not set(changed) <= set(task["allowed_scope"])
        ):
            raise FusionBenchmarkError("Comparison changed-file scope is invalid.")
    for label in ("continuation", "recovery"):
        transitions = _exact(comparison[label], set(MODES), f"comparison {label}")
        for mode in MODES:
            _validate_transition(transitions[mode], label, mode)
    if comparison["authority"] != BENCHMARK_AUTHORITY or comparison["integrity"] != {
        "same_task_contract": True,
        "same_repository_head": True,
        "same_provider_and_model": True,
        "hidden_weighting": False,
        "invented_quality_scores": False,
        "silent_fallback": False,
    }:
        raise FusionBenchmarkError("Comparison integrity or authority boundary is invalid.")
    _validate_evidence(comparison["evidence_references"])
    if comparison["comparison_digest"] != _digest(comparison, omit="comparison_digest"):
        raise FusionBenchmarkError("Comparison digest mismatch.")
    return json.loads(_canonical(comparison))


def render_report(value: Any) -> str:
    comparison = validate_comparison(value)
    identity = comparison["provider_identity"]
    lines = [
        f"Matched Fusion benchmark: {comparison['scenario_id']}",
        f"Outcome: {comparison['comparison_outcome']}",
        f"Provider/model: {identity['provider_id']}/{identity['model_id'] or 'unavailable'}",
        f"Repository HEAD: {comparison['repository']['baseline_head']}",
        f"Acceptance: agent_alone={comparison['acceptance']['agent_alone']['outcome']} fusion={comparison['acceptance']['fusion']['outcome']}",
        f"Proof: agent_alone={comparison['proof']['agent_alone']['outcome']} fusion={comparison['proof']['fusion']['outcome']}",
        "Changed scope: agent_alone=" + (",".join(comparison["changed_file_scope"]["agent_alone"]) or "none"),
        "Changed scope: fusion=" + (",".join(comparison["changed_file_scope"]["fusion"]) or "none"),
    ]
    for item in comparison["metrics"]:
        left, right, delta = item["agent_alone"], item["fusion"], item["delta_fusion_minus_agent_alone"]
        left_value = str(left["value"]) if left["state"] == "measured" else left["state"]
        right_value = str(right["value"]) if right["state"] == "measured" else right["state"]
        delta_value = str(delta["value"]) if delta["state"] == "measured" else delta["state"]
        lines.append(f"Metric {item['metric_id']}: agent_alone={left_value} fusion={right_value} delta={delta_value} {left['unit']}")
    lines.extend(
        [
            "No hidden weighting or quality score is applied.",
            "Negative delta means Fusion used less for that metric; interpretation remains factual and metric-specific.",
            f"Comparison digest: {comparison['comparison_digest']}",
        ]
    )
    return "\n".join(lines) + "\n"


def _git(repository: Path, *arguments: str) -> str:
    completed = subprocess.run(["git", *arguments], cwd=repository, text=True, capture_output=True, check=False)
    if completed.returncode:
        raise FusionBenchmarkInfrastructureError(completed.stderr.strip() or "Git command failed.")
    return completed.stdout.strip()


def _branch(repository: Path) -> str:
    branch = _git(repository, "branch", "--show-current")
    if not branch:
        raise FusionBenchmarkPolicyStop("Benchmark repository must use a named branch.")
    return branch


def _repository_facts(repository: Path) -> dict[str, str]:
    baseline = capture_repository_baseline(repository)
    if baseline["status_short"]:
        raise FusionBenchmarkPolicyStop("Canonical benchmark repository must be clean.")
    return {
        "canonical_root": str(repository.resolve()),
        "baseline_head": baseline["head"],
        "baseline_branch": _branch(repository),
    }


def _envelope(ownership: dict[str, Any]) -> dict[str, Any]:
    return {
        "branch": ownership["branch"],
        "worktree_path": ownership["worktree_path"],
        "base_head": ownership["base_head"],
        "main_checkout_used": ownership["main_checkout_used"],
        "ownership_digest": ownership["ownership_digest"],
    }


def _ensure_isolation(
    repository: Path,
    ownership: dict[str, Any],
    create_worktree: Callable[[Path, str, str, str], None],
) -> None:
    path = Path(ownership["worktree_path"])
    if not path.exists():
        try:
            create_worktree(repository, ownership["branch"], ownership["worktree_path"], ownership["base_head"])
        except (BoundedOperationError, BoundedOperationPolicyError) as exc:
            raise FusionBenchmarkPolicyStop(f"Isolation preparation stopped: {exc}") from exc
        except BoundedOperationInfrastructureError as exc:
            raise FusionBenchmarkInfrastructureError(f"Isolation preparation failed: {exc}") from exc
    if (
        _git(path, "rev-parse", "HEAD") != ownership["base_head"]
        or _branch(path) != ownership["branch"]
        or Path(_git(path, "rev-parse", "--git-common-dir")).resolve() != (repository / ".git").resolve()
    ):
        raise FusionBenchmarkPolicyStop("Retained benchmark isolation does not match ownership.")


def _find_scenario(repository: Path, value: str) -> dict[str, Any]:
    candidate = Path(value).expanduser()
    if candidate.is_file():
        return validate_scenario(_load_json(str(candidate), "benchmark scenario"))
    suite = load_suite(repository / DEFAULT_SUITE)
    for scenario in suite["scenarios"]:
        if scenario["scenario_id"] == value:
            return scenario
    raise FusionBenchmarkError(f"Unknown benchmark scenario: {value}.")


def _validate_result_for_run(
    result: dict[str, Any],
    scenario: dict[str, Any],
    mode: str,
    repository: dict[str, str],
    envelope: dict[str, Any],
) -> dict[str, Any]:
    validated = validate_mode_result(result)
    if (
        validated["execution_mode"] != mode
        or validated["scenario_id"] != scenario["scenario_id"]
        or validated["scenario_digest"] != scenario["scenario_digest"]
        or validated["provider_identity"] != scenario["provider_identity"]
        or validated["task_contract"] != scenario["task_contract"]
        or validated["repository"] != repository
        or validated["execution_envelope"] != envelope
    ):
        raise FusionBenchmarkPolicyStop("Imported mode result does not match the prepared run envelope.")
    return validated


def run_benchmark(
    repository: Path,
    scenario_value: str,
    *,
    agent_result_path: str | None = None,
    fusion_result_path: str | None = None,
    create_worktree: Callable[[Path, str, str, str], None] = default_create_worktree,
) -> dict[str, Any]:
    if (agent_result_path is None) != (fusion_result_path is None):
        raise FusionBenchmarkError("Both --agent-result and --fusion-result are required together.")
    repository = repository.resolve()
    scenario = _find_scenario(repository, scenario_value)
    facts = _repository_facts(repository)
    run_id = f"fusion-bench-{scenario['scenario_id']}-{facts['baseline_head'][:12]}"
    ownership = {
        mode: derive_job_ownership(
            operation_id=run_id,
            job_id=mode.replace("_", "-"),
            base_head=facts["baseline_head"],
            repository_root=repository,
        )
        for mode in MODES
    }
    for mode in MODES:
        _ensure_isolation(repository, ownership[mode], create_worktree)
        if _repository_facts(repository) != facts:
            raise FusionBenchmarkPolicyStop("Canonical repository changed during isolation preparation.")
    directory = repository / ".workbench" / "fusion-benchmarks" / run_id
    _atomic_json(directory / "scenario.json", scenario)
    results: dict[str, dict[str, Any]] = {}
    for mode, path_value in (("agent_alone", agent_result_path), ("fusion", fusion_result_path)):
        envelope = _envelope(ownership[mode])
        if path_value is None:
            existing = directory / "results" / f"{mode}.json"
            if existing.is_file():
                result = _validate_result_for_run(
                    _load_json(str(existing), f"{mode} result"), scenario, mode, facts, envelope
                )
            else:
                result = build_mode_result(
                    scenario=scenario,
                    execution_mode=mode,
                    repository=facts,
                    execution_envelope=envelope,
                )
        else:
            result = _validate_result_for_run(
                _load_json(path_value, f"{mode} result"), scenario, mode, facts, envelope
            )
        results[mode] = result
        _atomic_json(directory / "results" / f"{mode}.json", result)
    comparison = compare_results(results["agent_alone"], results["fusion"])
    _atomic_json(directory / "comparison.json", comparison)
    _atomic_text(directory / "report.md", render_report(comparison))
    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_type": RUN_TYPE,
        "run_id": run_id,
        "scenario_id": scenario["scenario_id"],
        "scenario_digest": scenario["scenario_digest"],
        "repository": facts,
        "ownership": ownership,
        "result_digests": {mode: results[mode]["result_digest"] for mode in MODES},
        "comparison_digest": comparison["comparison_digest"],
        "outcome": comparison["comparison_outcome"],
        "interruption_safe": True,
        "artifacts_retained": True,
        "automatic_merge_performed": False,
        "automatic_cleanup_performed": False,
        "automatic_push_performed": False,
        "provider_invocations": 0,
        "manifest_digest": "",
    }
    manifest["manifest_digest"] = _digest(manifest, omit="manifest_digest")
    _atomic_json(directory / "run.json", manifest)
    evidence_manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_type": EVIDENCE_MANIFEST_TYPE,
        "run_id": run_id,
        "artifacts": [
            {"path": "scenario.json", "digest": scenario["scenario_digest"]},
            {"path": "results/agent_alone.json", "digest": results["agent_alone"]["result_digest"]},
            {"path": "results/fusion.json", "digest": results["fusion"]["result_digest"]},
            {"path": "comparison.json", "digest": comparison["comparison_digest"]},
            {"path": "run.json", "digest": manifest["manifest_digest"]},
        ],
        "manifest_digest": "",
    }
    evidence_manifest["manifest_digest"] = _digest(evidence_manifest, omit="manifest_digest")
    _atomic_json(directory / "evidence-manifest.json", evidence_manifest)
    if _repository_facts(repository) != facts:
        raise FusionBenchmarkPolicyStop("Canonical repository changed while benchmark artifacts were persisted.")
    return manifest


def _exit_for(outcome: str) -> int:
    if outcome == "POLICY_STOP":
        return EXIT_POLICY_STOP
    if outcome in {"INCOMPLETE", "INTERRUPTED"}:
        return EXIT_INCOMPLETE
    return EXIT_OK


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Matched agent-alone versus Fusion benchmarks.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    listing = subparsers.add_parser("list")
    listing.add_argument("--json", action="store_true")
    run = subparsers.add_parser("run")
    run.add_argument("scenario")
    run.add_argument("--agent-result")
    run.add_argument("--fusion-result")
    compare = subparsers.add_parser("compare")
    compare.add_argument("agent_result")
    compare.add_argument("fusion_result")
    report = subparsers.add_parser("report")
    report.add_argument("comparison")
    args = parser.parse_args(argv)
    try:
        root = Path.cwd().resolve()
        if args.command == "list":
            suite = load_suite(root / DEFAULT_SUITE)
            if args.json:
                print(_canonical(suite))
            else:
                for scenario in suite["scenarios"]:
                    print(f"{scenario['scenario_id']}\t{scenario['title']}")
            return EXIT_OK
        if args.command == "run":
            result = run_benchmark(
                root,
                args.scenario,
                agent_result_path=args.agent_result,
                fusion_result_path=args.fusion_result,
            )
            print(_canonical(result))
            return _exit_for(result["outcome"])
        if args.command == "compare":
            comparison = compare_results(
                _load_json(args.agent_result, "agent-alone result"),
                _load_json(args.fusion_result, "Fusion result"),
            )
            print(_canonical(comparison))
            return _exit_for(comparison["comparison_outcome"])
        comparison = validate_comparison(_load_json(args.comparison, "benchmark comparison"))
        print(render_report(comparison), end="")
        return _exit_for(comparison["comparison_outcome"])
    except FusionBenchmarkPolicyStop as exc:
        print(f"POLICY_STOP: {exc}", file=sys.stderr)
        return EXIT_POLICY_STOP
    except FusionBenchmarkError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_INVALID
    except (FusionBenchmarkInfrastructureError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_INFRASTRUCTURE


if __name__ == "__main__":
    raise SystemExit(main())
