#!/usr/bin/env python3

"""Structured AI analysis result contract for the local AI Workbench.

This module does not call an AI model, execute commands, edit files,
retry failed commands, apply patches, fix code, or create commits.

Its responsibility is deliberately narrow:

    structured analysis data
    -> deterministic contract validation
    -> immutable AI analysis result artifact
    -> human review
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


AI_ANALYSIS_RESULT_SCHEMA_VERSION = 2
AI_ANALYSIS_RESULT_RECORD_TYPE = "ai_analysis_result"

SUPPORTED_TASK_PACKAGE_SCHEMA_VERSION = 3
SUPPORTED_TASK_PACKAGE_TYPE = "ai_command_execution_task"
SUPPORTED_TASK_KIND = "command_execution_analysis"
SUPPORTED_SOURCE_RECORD_SCHEMA_VERSION = 1
SUPPORTED_SOURCE_RECORD_TYPE = "command_execution"
TASK_PACKAGE_FINGERPRINT_ALGORITHM = "sha256"

EXPECTED_TASK_PACKAGE_TOP_LEVEL_KEYS = {
    "schema_version",
    "package_type",
    "task",
    "source_record",
    "evidence",
    "output_projection",
    "safety",
    "package_policy",
}

EXPECTED_EVIDENCE_KEYS = {
    "command",
    "cwd",
    "exit_code",
    "stdout",
    "stderr",
    "execution_error",
    "execution_error_type",
    "outcome",
    "git",
    "execution_policy",
}

EXPECTED_PACKAGE_POLICY = {
    "analysis_only": True,
    "ai_call_performed": False,
    "auto_retry": False,
    "auto_patch": False,
    "auto_fix": False,
    "auto_commit": False,
}

SUPPORTED_CONFIDENCE_LEVELS = {
    "low",
    "medium",
    "high",
}


class AnalysisResultContractError(ValueError):
    """Raised when structured AI analysis violates the contract."""


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO 8601 format."""
    return datetime.now(timezone.utc).isoformat()


def _require_nonempty_string(
    value: Any,
    *,
    field_name: str,
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise AnalysisResultContractError(
            f"{field_name} must be a non-empty string"
        )

    return value.strip()


def _validate_evidence(evidence: Any) -> list[str]:
    if not isinstance(evidence, list):
        raise AnalysisResultContractError(
            "analysis.evidence must be a list"
        )

    validated: list[str] = []

    for index, item in enumerate(evidence):
        validated.append(
            _require_nonempty_string(
                item,
                field_name=f"analysis.evidence[{index}]",
            )
        )

    return validated


def _require_exact_keys(
    value: dict[str, Any],
    *,
    expected_keys: set[str],
    field_name: str,
) -> None:
    actual_keys = set(value)

    if actual_keys != expected_keys:
        raise AnalysisResultContractError(
            f"{field_name} keys do not match the expected contract"
        )


def _validate_projection_stream(
    stream_projection: Any,
    *,
    field_name: str,
) -> None:
    if not isinstance(stream_projection, dict):
        raise AnalysisResultContractError(
            f"{field_name} must be a dictionary"
        )

    _require_exact_keys(
        stream_projection,
        expected_keys={
            "original_char_count",
            "included_char_count",
            "truncated",
        },
        field_name=field_name,
    )

    original_char_count = stream_projection.get(
        "original_char_count"
    )
    included_char_count = stream_projection.get(
        "included_char_count"
    )
    truncated = stream_projection.get("truncated")

    for value, name in (
        (
            original_char_count,
            f"{field_name}.original_char_count",
        ),
        (
            included_char_count,
            f"{field_name}.included_char_count",
        ),
    ):
        if (
            not isinstance(value, int)
            or isinstance(value, bool)
            or value < 0
        ):
            raise AnalysisResultContractError(
                f"{name} must be a non-negative integer"
            )

    if included_char_count > original_char_count:
        raise AnalysisResultContractError(
            f"{field_name}.included_char_count cannot exceed "
            "original_char_count"
        )

    if not isinstance(truncated, bool):
        raise AnalysisResultContractError(
            f"{field_name}.truncated must be a boolean"
        )


def validate_task_package_source_contract(
    task_package: Any,
) -> None:
    """Validate the task-package contract accepted by analysis layer."""

    if not isinstance(task_package, dict):
        raise AnalysisResultContractError(
            "task package must be a dictionary"
        )

    _require_exact_keys(
        task_package,
        expected_keys=EXPECTED_TASK_PACKAGE_TOP_LEVEL_KEYS,
        field_name="task package",
    )

    if (
        task_package.get("schema_version")
        != SUPPORTED_TASK_PACKAGE_SCHEMA_VERSION
    ):
        raise AnalysisResultContractError(
            "unsupported task package schema_version: "
            f"{task_package.get('schema_version')!r}"
        )

    if (
        task_package.get("package_type")
        != SUPPORTED_TASK_PACKAGE_TYPE
    ):
        raise AnalysisResultContractError(
            "unsupported task package package_type: "
            f"{task_package.get('package_type')!r}"
        )

    task = task_package.get("task")

    if not isinstance(task, dict):
        raise AnalysisResultContractError(
            "task package task must be a dictionary"
        )

    _require_exact_keys(
        task,
        expected_keys={
            "kind",
            "goal",
        },
        field_name="task package task",
    )

    if task.get("kind") != SUPPORTED_TASK_KIND:
        raise AnalysisResultContractError(
            "unsupported task package task.kind: "
            f"{task.get('kind')!r}"
        )

    _require_nonempty_string(
        task.get("goal"),
        field_name="task package task.goal",
    )

    source_record = task_package.get("source_record")

    if not isinstance(source_record, dict):
        raise AnalysisResultContractError(
            "task package source_record must be a dictionary"
        )

    _require_exact_keys(
        source_record,
        expected_keys={
            "schema_version",
            "record_type",
        },
        field_name="task package source_record",
    )

    if (
        source_record.get("schema_version")
        != SUPPORTED_SOURCE_RECORD_SCHEMA_VERSION
    ):
        raise AnalysisResultContractError(
            "unsupported task package source_record schema_version: "
            f"{source_record.get('schema_version')!r}"
        )

    if (
        source_record.get("record_type")
        != SUPPORTED_SOURCE_RECORD_TYPE
    ):
        raise AnalysisResultContractError(
            "unsupported task package source_record record_type: "
            f"{source_record.get('record_type')!r}"
        )

    evidence = task_package.get("evidence")

    if not isinstance(evidence, dict):
        raise AnalysisResultContractError(
            "task package evidence must be a dictionary"
        )

    _require_exact_keys(
        evidence,
        expected_keys=EXPECTED_EVIDENCE_KEYS,
        field_name="task package evidence",
    )

    command = evidence.get("command")

    if not isinstance(command, dict):
        raise AnalysisResultContractError(
            "task package evidence.command must be a dictionary"
        )

    _require_exact_keys(
        command,
        expected_keys={
            "argv",
            "display",
        },
        field_name="task package evidence.command",
    )

    argv = command.get("argv")

    if (
        not isinstance(argv, list)
        or not argv
        or any(
            not isinstance(item, str) or not item
            for item in argv
        )
    ):
        raise AnalysisResultContractError(
            "task package evidence.command.argv "
            "must be a non-empty list of non-empty strings"
        )

    _require_nonempty_string(
        command.get("display"),
        field_name="task package evidence.command.display",
    )

    if not isinstance(evidence.get("cwd"), str):
        raise AnalysisResultContractError(
            "task package evidence.cwd must be a string"
        )

    exit_code = evidence.get("exit_code")

    if (
        exit_code is not None
        and (
            not isinstance(exit_code, int)
            or isinstance(exit_code, bool)
        )
    ):
        raise AnalysisResultContractError(
            "task package evidence.exit_code "
            "must be an integer or null"
        )

    for field_name in (
        "stdout",
        "stderr",
    ):
        if not isinstance(evidence.get(field_name), str):
            raise AnalysisResultContractError(
                f"task package evidence.{field_name} "
                "must be a string"
            )

    for field_name in (
        "execution_error",
        "execution_error_type",
    ):
        value = evidence.get(field_name)

        if value is not None and not isinstance(value, str):
            raise AnalysisResultContractError(
                f"task package evidence.{field_name} "
                "must be a string or null"
            )

    for field_name in (
        "outcome",
        "git",
        "execution_policy",
    ):
        if not isinstance(evidence.get(field_name), dict):
            raise AnalysisResultContractError(
                f"task package evidence.{field_name} "
                "must be a dictionary"
            )

    output_projection = task_package.get("output_projection")

    if not isinstance(output_projection, dict):
        raise AnalysisResultContractError(
            "task package output_projection must be a dictionary"
        )

    _require_exact_keys(
        output_projection,
        expected_keys={
            "max_stream_chars",
            "stdout",
            "stderr",
        },
        field_name="task package output_projection",
    )

    max_stream_chars = output_projection.get(
        "max_stream_chars"
    )

    if (
        not isinstance(max_stream_chars, int)
        or isinstance(max_stream_chars, bool)
        or max_stream_chars < 1
    ):
        raise AnalysisResultContractError(
            "task package output_projection.max_stream_chars "
            "must be a positive integer"
        )

    _validate_projection_stream(
        output_projection.get("stdout"),
        field_name="task package output_projection.stdout",
    )

    _validate_projection_stream(
        output_projection.get("stderr"),
        field_name="task package output_projection.stderr",
    )

    safety = task_package.get("safety")

    if not isinstance(safety, dict):
        raise AnalysisResultContractError(
            "task package safety must be a dictionary"
        )

    _require_exact_keys(
        safety,
        expected_keys={
            "external_share_review_required",
            "share_warning",
            "sensitive_data_review",
        },
        field_name="task package safety",
    )

    if safety.get("external_share_review_required") is not True:
        raise AnalysisResultContractError(
            "task package must require external share review"
        )

    if not isinstance(safety.get("share_warning"), str):
        raise AnalysisResultContractError(
            "task package safety.share_warning must be a string"
        )

    sensitive_data_review = safety.get(
        "sensitive_data_review"
    )

    if not isinstance(sensitive_data_review, dict):
        raise AnalysisResultContractError(
            "task package safety.sensitive_data_review "
            "must be a dictionary"
        )

    _require_exact_keys(
        sensitive_data_review,
        expected_keys={
            "required",
            "automatic_detection_performed",
            "automatic_redaction_performed",
            "fields_requiring_review",
            "reason",
        },
        field_name=(
            "task package safety.sensitive_data_review"
        ),
    )

    if sensitive_data_review.get("required") is not True:
        raise AnalysisResultContractError(
            "task package sensitive-data review must be required"
        )

    if (
        sensitive_data_review.get(
            "automatic_detection_performed"
        )
        is not False
    ):
        raise AnalysisResultContractError(
            "task package must not claim automatic "
            "sensitive-data detection"
        )

    if (
        sensitive_data_review.get(
            "automatic_redaction_performed"
        )
        is not False
    ):
        raise AnalysisResultContractError(
            "task package must not claim automatic redaction"
        )

    fields_requiring_review = sensitive_data_review.get(
        "fields_requiring_review"
    )

    if (
        not isinstance(fields_requiring_review, list)
        or any(
            not isinstance(item, str) or not item
            for item in fields_requiring_review
        )
    ):
        raise AnalysisResultContractError(
            "task package sensitive-data review fields "
            "must be a list of non-empty strings"
        )

    _require_nonempty_string(
        sensitive_data_review.get("reason"),
        field_name=(
            "task package safety.sensitive_data_review.reason"
        ),
    )

    if (
        task_package.get("package_policy")
        != EXPECTED_PACKAGE_POLICY
    ):
        raise AnalysisResultContractError(
            "task package package_policy does not match "
            "the analysis-only safety contract"
        )


def build_task_package_fingerprint(
    task_package: dict[str, Any],
) -> str:
    """Return SHA-256 of canonical JSON for a valid task package."""

    validate_task_package_source_contract(task_package)

    try:
        canonical_json = json.dumps(
            task_package,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError) as exc:
        raise AnalysisResultContractError(
            "task package must be JSON-serializable "
            "for deterministic fingerprinting"
        ) from exc

    return hashlib.sha256(
        canonical_json.encode("utf-8")
    ).hexdigest()


def build_ai_analysis_result(
    *,
    task_package: dict[str, Any],
    summary: str,
    diagnosis: str,
    evidence: list[str],
    recommended_next_step: str,
    confidence: str,
) -> dict[str, Any]:
    """Build and validate a structured AI analysis result artifact."""

    validate_task_package_source_contract(task_package)

    task_package_fingerprint = build_task_package_fingerprint(
        task_package
    )

    result: dict[str, Any] = {
        "schema_version": AI_ANALYSIS_RESULT_SCHEMA_VERSION,
        "record_type": AI_ANALYSIS_RESULT_RECORD_TYPE,
        "created_at": utc_now_iso(),
        "source": {
            "task_package_schema_version": task_package[
                "schema_version"
            ],
            "task_package_type": task_package[
                "package_type"
            ],
            "task_package_fingerprint": {
                "algorithm": TASK_PACKAGE_FINGERPRINT_ALGORITHM,
                "digest": task_package_fingerprint,
            },
        },
        "analysis": {
            "summary": summary,
            "diagnosis": diagnosis,
            "evidence": evidence,
            "recommended_next_step": recommended_next_step,
            "confidence": confidence,
        },
        "review": {
            "human_review_required": True,
        },
        "execution_policy": {
            "analysis_only": True,
            "command_execution_allowed": False,
            "file_edit_allowed": False,
            "auto_retry": False,
            "auto_patch": False,
            "auto_fix": False,
            "auto_commit": False,
        },
    }

    validate_ai_analysis_result_contract(result)
    validate_analysis_source_linkage(
        analysis_result=result,
        task_package=task_package,
    )

    return result


def validate_ai_analysis_result_contract(
    analysis_result: Any,
) -> None:
    """Deterministically validate an AI analysis result artifact."""

    if not isinstance(analysis_result, dict):
        raise AnalysisResultContractError(
            "analysis result must be a dictionary"
        )

    if (
        analysis_result.get("schema_version")
        != AI_ANALYSIS_RESULT_SCHEMA_VERSION
    ):
        raise AnalysisResultContractError(
            "unsupported analysis result schema_version: "
            f"{analysis_result.get('schema_version')!r}"
        )

    if (
        analysis_result.get("record_type")
        != AI_ANALYSIS_RESULT_RECORD_TYPE
    ):
        raise AnalysisResultContractError(
            "unsupported analysis result record_type: "
            f"{analysis_result.get('record_type')!r}"
        )

    _require_nonempty_string(
        analysis_result.get("created_at"),
        field_name="created_at",
    )

    source = analysis_result.get("source")

    if not isinstance(source, dict):
        raise AnalysisResultContractError(
            "source must be a dictionary"
        )

    _require_exact_keys(
        source,
        expected_keys={
            "task_package_schema_version",
            "task_package_type",
            "task_package_fingerprint",
        },
        field_name="source",
    )

    if (
        source.get("task_package_schema_version")
        != SUPPORTED_TASK_PACKAGE_SCHEMA_VERSION
    ):
        raise AnalysisResultContractError(
            "source.task_package_schema_version "
            "does not match the supported source contract"
        )

    if (
        source.get("task_package_type")
        != SUPPORTED_TASK_PACKAGE_TYPE
    ):
        raise AnalysisResultContractError(
            "source.task_package_type "
            "does not match the supported source contract"
        )

    fingerprint = source.get("task_package_fingerprint")

    if not isinstance(fingerprint, dict):
        raise AnalysisResultContractError(
            "source.task_package_fingerprint "
            "must be a dictionary"
        )

    _require_exact_keys(
        fingerprint,
        expected_keys={
            "algorithm",
            "digest",
        },
        field_name="source.task_package_fingerprint",
    )

    if (
        fingerprint.get("algorithm")
        != TASK_PACKAGE_FINGERPRINT_ALGORITHM
    ):
        raise AnalysisResultContractError(
            "unsupported task package fingerprint algorithm"
        )

    digest = fingerprint.get("digest")

    if (
        not isinstance(digest, str)
        or len(digest) != 64
        or any(
            character not in "0123456789abcdef"
            for character in digest
        )
    ):
        raise AnalysisResultContractError(
            "source task package fingerprint digest "
            "must be 64 lowercase hexadecimal characters"
        )

    analysis = analysis_result.get("analysis")

    if not isinstance(analysis, dict):
        raise AnalysisResultContractError(
            "analysis must be a dictionary"
        )

    _require_nonempty_string(
        analysis.get("summary"),
        field_name="analysis.summary",
    )

    _require_nonempty_string(
        analysis.get("diagnosis"),
        field_name="analysis.diagnosis",
    )

    _validate_evidence(
        analysis.get("evidence")
    )

    _require_nonempty_string(
        analysis.get("recommended_next_step"),
        field_name="analysis.recommended_next_step",
    )

    confidence = analysis.get("confidence")

    if confidence not in SUPPORTED_CONFIDENCE_LEVELS:
        raise AnalysisResultContractError(
            "analysis.confidence must be one of: "
            + ", ".join(
                sorted(SUPPORTED_CONFIDENCE_LEVELS)
            )
        )

    review = analysis_result.get("review")

    if review != {
        "human_review_required": True,
    }:
        raise AnalysisResultContractError(
            "review must require human review"
        )

    expected_execution_policy = {
        "analysis_only": True,
        "command_execution_allowed": False,
        "file_edit_allowed": False,
        "auto_retry": False,
        "auto_patch": False,
        "auto_fix": False,
        "auto_commit": False,
    }

    if (
        analysis_result.get("execution_policy")
        != expected_execution_policy
    ):
        raise AnalysisResultContractError(
            "execution_policy does not match "
            "the analysis-only safety contract"
        )

def validate_analysis_source_linkage(
    *,
    analysis_result: Any,
    task_package: Any,
) -> None:
    """Verify that analysis result is linked to exact package content."""

    validate_ai_analysis_result_contract(analysis_result)
    validate_task_package_source_contract(task_package)

    expected_fingerprint = build_task_package_fingerprint(
        task_package
    )

    source = analysis_result["source"]

    if (
        source["task_package_schema_version"]
        != task_package["schema_version"]
    ):
        raise AnalysisResultContractError(
            "analysis source schema_version does not match "
            "the supplied task package"
        )

    if (
        source["task_package_type"]
        != task_package["package_type"]
    ):
        raise AnalysisResultContractError(
            "analysis source package_type does not match "
            "the supplied task package"
        )

    actual_fingerprint = source[
        "task_package_fingerprint"
    ]["digest"]

    if actual_fingerprint != expected_fingerprint:
        raise AnalysisResultContractError(
            "analysis source fingerprint does not match "
            "the supplied task package"
        )

def write_ai_analysis_result(
    *,
    analysis_result: dict[str, Any],
    output_path: Path,
    task_package: dict[str, Any] | None = None,
) -> None:
    """Validate and atomically persist an AI analysis result."""

    validate_ai_analysis_result_contract(analysis_result)

    if task_package is not None:
        validate_analysis_source_linkage(
            analysis_result=analysis_result,
            task_package=task_package,
        )

    output_path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temporary_path = output_path.with_name(
        f"{output_path.name}.tmp"
    )

    temporary_path.write_text(
        json.dumps(
            analysis_result,
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    temporary_path.replace(output_path)


def load_ai_analysis_result(
    *,
    input_path: Path,
    task_package: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Load and validate a persisted AI analysis result."""

    analysis_result = json.loads(
        input_path.read_text(
            encoding="utf-8",
        )
    )

    validate_ai_analysis_result_contract(
        analysis_result
    )

    if task_package is not None:
        validate_analysis_source_linkage(
            analysis_result=analysis_result,
            task_package=task_package,
        )

    return analysis_result

def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Validate an externally supplied structured AI analysis "
            "result against one exact AI task package and persist "
            "the validated artifact."
        )
    )

    parser.add_argument(
        "--task-package",
        required=True,
        help="Path to the source AI task-package JSON file.",
    )

    parser.add_argument(
        "--analysis-input",
        required=True,
        help=(
            "Path to the externally supplied AI analysis-result "
            "JSON file."
        ),
    )

    parser.add_argument(
        "--output",
        required=True,
        help=(
            "Path to the validated AI analysis-result JSON output."
        ),
    )

    return parser.parse_args()


def main() -> int:
    args = parse_args()

    task_package_path = (
        Path(args.task_package)
        .expanduser()
        .resolve()
    )

    analysis_input_path = (
        Path(args.analysis_input)
        .expanduser()
        .resolve()
    )

    output_path = (
        Path(args.output)
        .expanduser()
        .resolve()
    )

    if not task_package_path.is_file():
        print(
            "ERROR: task package does not exist: "
            f"{task_package_path}",
            file=sys.stderr,
        )
        return 2

    if not analysis_input_path.is_file():
        print(
            "ERROR: analysis input does not exist: "
            f"{analysis_input_path}",
            file=sys.stderr,
        )
        return 2

    if output_path in {
        task_package_path,
        analysis_input_path,
    }:
        print(
            "ERROR: output path must differ from "
            "task package and analysis input paths.",
            file=sys.stderr,
        )
        return 2

    try:
        task_package = json.loads(
            task_package_path.read_text(
                encoding="utf-8",
            )
        )

        validate_task_package_source_contract(
            task_package
        )

        analysis_result = load_ai_analysis_result(
            input_path=analysis_input_path,
            task_package=task_package,
        )

        write_ai_analysis_result(
            analysis_result=analysis_result,
            output_path=output_path,
            task_package=task_package,
        )
    except (
        OSError,
        json.JSONDecodeError,
        ValueError,
    ) as exc:
        print(
            f"ERROR: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 2

    print(f"ANALYSIS_RESULT={output_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
