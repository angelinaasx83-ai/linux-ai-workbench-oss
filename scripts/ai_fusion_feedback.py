#!/usr/bin/env python3
"""Build bounded factual feedback from canonical Workflow and Task evidence."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from ai_coding_agent_runtime import MAX_PROMPT_BYTES, _digest
from ai_task_package import project_text_stream
from ai_task_verify import VERDICT_PASS, verify_task_capsule


SCHEMA_VERSION = 1
RECORD_TYPE = "fusion_feedback_packet"
MAX_STREAM_CHARS = 4000
MAX_PACKET_BYTES = 16 * 1024
SYSTEM_CRITERION_IDS = [
    "SYSTEM-AC-001",
    "SYSTEM-AC-002",
    "SYSTEM-AC-003",
    "SYSTEM-AC-004",
    "SYSTEM-AC-005",
]
FORBIDDEN_PACKET_KEYS = frozenset(
    {
        "usage",
        "cost",
        "tokens",
        "confidence",
        "security_assessment",
        "severity",
        "risk_score",
        "latency_estimate",
    }
)
PACKET_FIELDS = {
    "schema_version",
    "record_type",
    "session_id",
    "attempt_id",
    "outcome",
    "changed_files",
    "task_reports",
    "required_criteria",
    "system_criteria",
    "verifier",
    "stdout_excerpt",
    "stderr_excerpt",
    "risk_signals",
    "digests",
    "packet_digest",
    "artifact_digest",
}


class FusionFeedbackError(ValueError):
    """Malformed, unsupported, or non-factual feedback evidence."""


def _canonical(value: Any) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise FusionFeedbackError("Feedback must contain canonical JSON data.") from exc


def _read_object(path: Path, label: str) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise FusionFeedbackError(f"Unable to load {label}.") from exc
    if not isinstance(value, dict):
        raise FusionFeedbackError(f"{label} must contain one JSON object.")
    return value


def _reject_forbidden(value: Any, path: str = "packet") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in FORBIDDEN_PACKET_KEYS:
                raise FusionFeedbackError(f"Forbidden feedback key at {path}.{key}.")
            _reject_forbidden(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_forbidden(item, f"{path}[{index}]")


def _packet_fact_digest(packet: dict[str, Any]) -> str:
    facts = {
        key: value
        for key, value in packet.items()
        if key not in {"packet_digest", "artifact_digest"}
    }
    return _digest(facts)


def _artifact_digest(packet: dict[str, Any]) -> str:
    payload = dict(packet)
    payload.pop("artifact_digest", None)
    return _digest(payload)


def validate_feedback_packet(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != PACKET_FIELDS:
        raise FusionFeedbackError(
            "Feedback packet fields must be exactly: "
            + ", ".join(sorted(PACKET_FIELDS))
            + "."
        )
    _reject_forbidden(value)
    if value["schema_version"] != SCHEMA_VERSION or value["record_type"] != RECORD_TYPE:
        raise FusionFeedbackError("Unsupported feedback packet contract.")
    for field in ("session_id", "attempt_id"):
        if not isinstance(value[field], str) or not value[field]:
            raise FusionFeedbackError(f"{field} must be non-empty.")
    if value["changed_files"] != sorted(
        set(value["changed_files"]), key=lambda item: item.encode("utf-8")
    ):
        raise FusionFeedbackError("changed_files must be unique and UTF-8 byte sorted.")
    if [item.get("criterion_id") for item in value["system_criteria"]] != SYSTEM_CRITERION_IDS:
        raise FusionFeedbackError("System criteria must retain SYSTEM-AC-001..005 order.")
    for field in ("stdout_excerpt", "stderr_excerpt"):
        if not isinstance(value[field], str) or len(value[field]) > MAX_STREAM_CHARS:
            raise FusionFeedbackError(f"{field} exceeds the 4000-character bound.")
    if value["packet_digest"] != _packet_fact_digest(value):
        raise FusionFeedbackError("Feedback packet digest mismatch.")
    if value["artifact_digest"] != _artifact_digest(value):
        raise FusionFeedbackError("Feedback artifact digest mismatch.")
    if len(_canonical(value).encode("utf-8")) > MAX_PACKET_BYTES:
        raise FusionFeedbackError("Feedback packet exceeds the runtime-safe bound.")
    return json.loads(_canonical(value))


def _criterion_map(contract: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "criterion_id": criterion["criterion_id"],
            "argv": list(criterion["argv"]),
            "expected_exit_code": criterion["expected_exit_code"],
            "satisfied": False,
            "execution_status": None,
            "actual_exit_code": None,
        }
        for criterion in contract["required_criteria"]
    ]


def build_feedback_packet(
    *,
    repository_root: Path,
    session_id: str,
    attempt_id: str,
    workflow_result: dict[str, Any],
    contract: dict[str, Any],
    context_manifest: dict[str, Any],
    runtime_result: dict[str, Any],
    prior_packets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Copy bounded facts from canonical task capsules and verifier results."""
    required = _criterion_map(contract)
    for prior in prior_packets or []:
        validated_prior = validate_feedback_packet(prior)
        prior_by_id = {
            item["criterion_id"]: item
            for item in validated_prior["required_criteria"]
        }
        for criterion in required:
            earlier = prior_by_id.get(criterion["criterion_id"])
            if earlier is not None and earlier["execution_status"] is not None:
                criterion.update(
                    {
                        "satisfied": earlier["satisfied"],
                        "execution_status": earlier["execution_status"],
                        "actual_exit_code": earlier["actual_exit_code"],
                    }
                )
    task_reports: list[dict[str, Any]] = []
    system_observations: dict[str, list[bool]] = {
        criterion_id: [] for criterion_id in SYSTEM_CRITERION_IDS
    }
    verifier_checks_total = 0
    verifier_checks_passed = 0
    failed_check_ids: list[str] = []
    verifier_verdicts: list[str] = []
    stdout_parts: list[str] = []
    stderr_parts: list[str] = []
    rollback = False
    timeout = False
    incomplete = False

    for step in workflow_result.get("steps", []):
        capsule_value = step.get("capsule_dir")
        report_value = step.get("report_path")
        if not isinstance(capsule_value, str) or not isinstance(report_value, str):
            continue
        capsule = Path(capsule_value).resolve()
        try:
            capsule.relative_to(repository_root.resolve() / ".workbench" / "tasks")
        except ValueError as exc:
            raise FusionFeedbackError("Task capsule escapes the canonical task store.") from exc
        report = _read_object(Path(report_value), "task report")
        references = report.get("evidence_references", {})
        evidence = _read_object(capsule / references["acceptance"], "acceptance evidence")
        stdout_text = (capsule / references["stdout"]).read_text(encoding="utf-8")
        stderr_text = (capsule / references["stderr"]).read_text(encoding="utf-8")
        stdout_parts.append(stdout_text)
        stderr_parts.append(stderr_text)

        command = evidence["command"]
        outcome = evidence["outcome"]
        for criterion in required:
            if (
                command["argv"] == criterion["argv"]
                and evidence["criterion"]["expected_exit_code"]
                == criterion["expected_exit_code"]
            ):
                criterion["execution_status"] = outcome["execution_status"]
                criterion["actual_exit_code"] = outcome["exit_code"]
                criterion["satisfied"] = outcome["criterion_passed"] is True

        system_by_id = {
            item["criterion_id"]: item
            for item in report["criteria"]["system_criteria"]
        }
        for criterion_id in SYSTEM_CRITERION_IDS:
            system_observations[criterion_id].append(
                system_by_id[criterion_id]["criterion_passed"] is True
            )

        verdict = verify_task_capsule(capsule)
        verifier_verdicts.append(verdict["verdict"])
        verifier_checks_total += verdict["checks_total"]
        verifier_checks_passed += verdict["checks_passed"]
        failed_check_ids.extend(
            check["check_id"]
            for check in verdict["checks"]
            if check["status"] != VERDICT_PASS
        )

        edit = report["edit"]
        acceptance = report["acceptance_execution"]
        coverage = report["evidence_coverage"]
        rollback = rollback or edit["automatic_rollback_performed"] is True
        timeout = timeout or acceptance["execution_status"] == "timeout"
        incomplete = incomplete or coverage["complete"] is not True
        task_reports.append(
            {
                "task_id": report["task_id"],
                "terminal_outcome": report["terminal_outcome"],
                "task_success": report["task_success"],
                "target_file": report["target_file"]["path"],
                "target_sha256_after": report["target_file"]["target_sha256_after_acceptance"],
                "changed_files": sorted(
                    set(edit["changed_files"]), key=lambda item: item.encode("utf-8")
                ),
                "added_lines": edit["added_lines"],
                "removed_lines": edit["removed_lines"],
                "changed_lines": edit["changed_lines"],
                "automatic_rollback_performed": edit["automatic_rollback_performed"],
                "evidence_complete": coverage["complete"],
                "acceptance": {
                    "execution_status": acceptance["execution_status"],
                    "exit_code": acceptance["exit_code"],
                    "expected_exit_code": acceptance["expected_exit_code"],
                    "duration_ms": acceptance["duration_ms"],
                    "stdout_sha256": acceptance["stdout_sha256"],
                    "stderr_sha256": acceptance["stderr_sha256"],
                },
            }
        )

    system_criteria = [
        {
            "criterion_id": criterion_id,
            "passed": bool(system_observations[criterion_id])
            and all(system_observations[criterion_id]),
        }
        for criterion_id in SYSTEM_CRITERION_IDS
    ]
    verifier_verdict = (
        VERDICT_PASS
        if verifier_verdicts and all(item == VERDICT_PASS for item in verifier_verdicts)
        else "STOP"
    )
    changed_files = sorted(
        set(workflow_result.get("changed_files", [])),
        key=lambda item: item.encode("utf-8"),
    )
    risk_signals: list[str] = []
    if rollback:
        risk_signals.append("rollback")
    if timeout:
        risk_signals.append("timeout")
    if len(changed_files) > 1:
        risk_signals.append("multi-file")
    if incomplete:
        risk_signals.append("incomplete-evidence")
    risk_signals.extend(
        criterion["criterion_id"]
        for criterion in system_criteria
        if criterion["passed"] is False
    )

    packet: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_type": RECORD_TYPE,
        "session_id": session_id,
        "attempt_id": attempt_id,
        "outcome": {
            "terminal_outcome": workflow_result["terminal_outcome"],
            "workflow_success": workflow_result["workflow_success"],
            "steps_total": workflow_result["steps_total"],
            "steps_completed": workflow_result["steps_completed"],
            "stopped_at_step": workflow_result["stopped_at_step"],
        },
        "changed_files": changed_files,
        "task_reports": task_reports,
        "required_criteria": required,
        "system_criteria": system_criteria,
        "verifier": {
            "verdict": verifier_verdict,
            "checks_total": verifier_checks_total,
            "checks_passed": verifier_checks_passed,
            "failed_check_ids": sorted(set(failed_check_ids)),
        },
        "stdout_excerpt": project_text_stream(
            "\n".join(stdout_parts), max_chars=MAX_STREAM_CHARS
        )["text"],
        "stderr_excerpt": project_text_stream(
            "\n".join(stderr_parts), max_chars=MAX_STREAM_CHARS
        )["text"],
        "risk_signals": risk_signals,
        "digests": {
            "canonical_context": context_manifest["canonical_digest"],
            "provider_projection": context_manifest["projection_digest"],
            "provider_output": runtime_result["output_artifact_digest"],
            "runtime_context": runtime_result["context_digest"],
            "runtime_input": runtime_result["input_artifact_digest"],
        },
        "packet_digest": "",
        "artifact_digest": "",
    }
    packet["packet_digest"] = _packet_fact_digest(packet)
    packet["artifact_digest"] = _artifact_digest(packet)
    return validate_feedback_packet(packet)


def project_feedback_for_provider(packet: dict[str, Any]) -> str:
    validated = validate_feedback_packet(packet)
    projection = {
        key: validated[key]
        for key in (
            "outcome",
            "changed_files",
            "task_reports",
            "required_criteria",
            "system_criteria",
            "verifier",
            "stdout_excerpt",
            "stderr_excerpt",
            "risk_signals",
            "digests",
            "packet_digest",
        )
    }
    rendered = _canonical(projection)
    if len(rendered.encode("utf-8")) > MAX_PROMPT_BYTES:
        raise FusionFeedbackError("Feedback projection exceeds runtime prompt bounds.")
    return rendered
