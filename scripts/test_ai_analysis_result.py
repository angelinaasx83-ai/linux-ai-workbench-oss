#!/usr/bin/env python3

"""Focused tests for the structured AI analysis result contract."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from ai_analysis_result import (
    AI_ANALYSIS_RESULT_RECORD_TYPE,
    AI_ANALYSIS_RESULT_SCHEMA_VERSION,
    AnalysisResultContractError,
    build_ai_analysis_result,
    build_task_package_fingerprint,
    load_ai_analysis_result,
    validate_ai_analysis_result_contract,
    validate_analysis_source_linkage,
    validate_task_package_source_contract,
    write_ai_analysis_result,
)

from ai_command_record import build_execution_record
from ai_task_package import build_ai_task_package


def run_analysis_cli(
    *args: str,
) -> subprocess.CompletedProcess[str]:
    script_path = (
        Path(__file__).resolve().parent
        / "ai_analysis_result.py"
    )

    return subprocess.run(
        [
            sys.executable,
            str(script_path),
            *args,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def build_valid_task_package() -> dict:
    return {
        "schema_version": 3,
        "package_type": "ai_command_execution_task",
        "task": {
            "kind": "command_execution_analysis",
            "goal": (
                "Explain the observed command outcome and identify "
                "safe next diagnostic steps using only supplied evidence."
            ),
        },
        "source_record": {
            "schema_version": 1,
            "record_type": "command_execution",
        },
        "evidence": {
            "command": {
                "argv": [
                    "python",
                    "-c",
                    "raise SystemExit(7)",
                ],
                "display": "python -c 'raise SystemExit(7)'",
            },
            "cwd": "/tmp/ai-workbench-test",
            "exit_code": 7,
            "stdout": "",
            "stderr": "example failure",
            "execution_error": None,
            "execution_error_type": None,
            "outcome": {
                "status": "command_failed",
                "error_class": "nonzero_exit",
                "git_change": "unchanged",
            },
            "git": {
                "before": {
                    "available": True,
                },
                "after": {
                    "available": True,
                },
            },
            "execution_policy": {
                "mode": "explicit_argv_no_shell",
                "shell": False,
                "auto_retry": False,
                "auto_patch": False,
                "auto_fix": False,
                "auto_commit": False,
                "destructive_command_classification": False,
            },
        },
        "output_projection": {
            "max_stream_chars": 12_000,
            "stdout": {
                "original_char_count": 0,
                "included_char_count": 0,
                "truncated": False,
            },
            "stderr": {
                "original_char_count": 15,
                "included_char_count": 15,
                "truncated": False,
            },
        },
        "safety": {
            "external_share_review_required": True,
            "share_warning": (
                "Review structured evidence before external sharing."
            ),
            "sensitive_data_review": {
                "required": True,
                "automatic_detection_performed": False,
                "automatic_redaction_performed": False,
                "fields_requiring_review": [
                    "command.argv",
                    "cwd",
                    "stderr",
                ],
                "reason": (
                    "Review these fields for secrets or sensitive "
                    "data before sharing the package externally."
                ),
            },
        },
        "package_policy": {
            "analysis_only": True,
            "ai_call_performed": False,
            "auto_retry": False,
            "auto_patch": False,
            "auto_fix": False,
            "auto_commit": False,
        },
    }


def build_valid_result() -> dict:
    return build_ai_analysis_result(
        task_package=build_valid_task_package(),
        summary="The target command failed with a nonzero exit code.",
        diagnosis=(
            "The structured evidence proves command failure, "
            "but no automatic fix is authorized."
        ),
        evidence=[
            "execution status is command_failed",
            "exit code is nonzero",
        ],
        recommended_next_step=(
            "Review the bounded stderr evidence before proposing any action."
        ),
        confidence="high",
    )


def assert_contract_error(
    result: dict,
    expected_message: str,
) -> None:
    try:
        validate_ai_analysis_result_contract(result)
    except AnalysisResultContractError as exc:
        assert expected_message in str(exc), str(exc)
    else:
        raise AssertionError(
            "expected AnalysisResultContractError"
        )


def test_valid_analysis_result() -> None:
    result = build_valid_result()

    assert (
        result["schema_version"]
        == AI_ANALYSIS_RESULT_SCHEMA_VERSION
    )
    assert (
        result["record_type"]
        == AI_ANALYSIS_RESULT_RECORD_TYPE
    )

    task_package = build_valid_task_package()

    assert result["source"] == {
        "task_package_schema_version": 3,
        "task_package_type": "ai_command_execution_task",
        "task_package_fingerprint": {
            "algorithm": "sha256",
            "digest": build_task_package_fingerprint(
                task_package
            ),
        },
    }

    validate_analysis_source_linkage(
        analysis_result=result,
        task_package=task_package,
    )

    assert result["analysis"]["confidence"] == "high"

    assert result["review"] == {
        "human_review_required": True,
    }

    assert result["execution_policy"] == {
        "analysis_only": True,
        "command_execution_allowed": False,
        "file_edit_allowed": False,
        "auto_retry": False,
        "auto_patch": False,
        "auto_fix": False,
        "auto_commit": False,
    }

    validate_ai_analysis_result_contract(result)


def test_rejects_wrong_schema_version() -> None:
    result = deepcopy(build_valid_result())
    result["schema_version"] = 999

    assert_contract_error(
        result,
        "unsupported analysis result schema_version",
    )


def test_rejects_wrong_record_type() -> None:
    result = deepcopy(build_valid_result())
    result["record_type"] = "command_execution"

    assert_contract_error(
        result,
        "unsupported analysis result record_type",
    )


def test_rejects_empty_summary() -> None:
    result = deepcopy(build_valid_result())
    result["analysis"]["summary"] = "   "

    assert_contract_error(
        result,
        "analysis.summary must be a non-empty string",
    )


def test_rejects_invalid_evidence_type() -> None:
    result = deepcopy(build_valid_result())
    result["analysis"]["evidence"] = "not-a-list"

    assert_contract_error(
        result,
        "analysis.evidence must be a list",
    )


def test_rejects_empty_evidence_item() -> None:
    result = deepcopy(build_valid_result())
    result["analysis"]["evidence"] = [
        "valid evidence",
        "",
    ]

    assert_contract_error(
        result,
        "analysis.evidence[1] must be a non-empty string",
    )


def test_rejects_invalid_confidence() -> None:
    result = deepcopy(build_valid_result())
    result["analysis"]["confidence"] = "certain"

    assert_contract_error(
        result,
        "analysis.confidence must be one of",
    )


def test_rejects_disabled_human_review() -> None:
    result = deepcopy(build_valid_result())
    result["review"]["human_review_required"] = False

    assert_contract_error(
        result,
        "review must require human review",
    )


def test_rejects_command_execution_permission() -> None:
    result = deepcopy(build_valid_result())
    result["execution_policy"][
        "command_execution_allowed"
    ] = True

    assert_contract_error(
        result,
        "execution_policy does not match",
    )


def test_rejects_file_edit_permission() -> None:
    result = deepcopy(build_valid_result())
    result["execution_policy"][
        "file_edit_allowed"
    ] = True

    assert_contract_error(
        result,
        "execution_policy does not match",
    )


def test_rejects_auto_retry() -> None:
    result = deepcopy(build_valid_result())
    result["execution_policy"]["auto_retry"] = True

    assert_contract_error(
        result,
        "execution_policy does not match",
    )


def test_rejects_auto_patch() -> None:
    result = deepcopy(build_valid_result())
    result["execution_policy"]["auto_patch"] = True

    assert_contract_error(
        result,
        "execution_policy does not match",
    )


def test_rejects_auto_fix() -> None:
    result = deepcopy(build_valid_result())
    result["execution_policy"]["auto_fix"] = True

    assert_contract_error(
        result,
        "execution_policy does not match",
    )


def test_rejects_auto_commit() -> None:
    result = deepcopy(build_valid_result())
    result["execution_policy"]["auto_commit"] = True

    assert_contract_error(
        result,
        "execution_policy does not match",
    )


def test_accepts_valid_task_package_source_contract() -> None:
    task_package = build_valid_task_package()

    validate_task_package_source_contract(task_package)


def test_rejects_wrong_task_package_schema_version() -> None:
    task_package = deepcopy(build_valid_task_package())
    task_package["schema_version"] = 999

    try:
        build_ai_analysis_result(
            task_package=task_package,
            summary="Summary",
            diagnosis="Diagnosis",
            evidence=["Evidence"],
            recommended_next_step="Review manually.",
            confidence="medium",
        )
    except AnalysisResultContractError as exc:
        assert (
            "unsupported task package schema_version"
            in str(exc)
        ), str(exc)
    else:
        raise AssertionError(
            "expected invalid task package schema to be rejected"
        )


def test_rejects_wrong_task_package_type() -> None:
    task_package = deepcopy(build_valid_task_package())
    task_package["package_type"] = "invented_package"

    try:
        build_ai_analysis_result(
            task_package=task_package,
            summary="Summary",
            diagnosis="Diagnosis",
            evidence=["Evidence"],
            recommended_next_step="Review manually.",
            confidence="medium",
        )
    except AnalysisResultContractError as exc:
        assert (
            "unsupported task package package_type"
            in str(exc)
        ), str(exc)
    else:
        raise AssertionError(
            "expected invalid task package type to be rejected"
        )


def test_rejects_wrong_task_kind() -> None:
    task_package = deepcopy(build_valid_task_package())
    task_package["task"]["kind"] = "automatic_fix"

    try:
        build_ai_analysis_result(
            task_package=task_package,
            summary="Summary",
            diagnosis="Diagnosis",
            evidence=["Evidence"],
            recommended_next_step="Review manually.",
            confidence="medium",
        )
    except AnalysisResultContractError as exc:
        assert (
            "unsupported task package task.kind"
            in str(exc)
        ), str(exc)
    else:
        raise AssertionError(
            "expected unsupported task kind to be rejected"
        )


def test_rejects_unsafe_task_package_policy() -> None:
    task_package = deepcopy(build_valid_task_package())
    task_package["package_policy"]["auto_patch"] = True

    try:
        build_ai_analysis_result(
            task_package=task_package,
            summary="Summary",
            diagnosis="Diagnosis",
            evidence=["Evidence"],
            recommended_next_step="Review manually.",
            confidence="medium",
        )
    except AnalysisResultContractError as exc:
        assert (
            "package_policy does not match"
            in str(exc)
        ), str(exc)
    else:
        raise AssertionError(
            "expected unsafe task package policy to be rejected"
        )


def test_fingerprint_is_deterministic() -> None:
    task_package = build_valid_task_package()

    first = build_task_package_fingerprint(task_package)
    second = build_task_package_fingerprint(
        deepcopy(task_package)
    )

    assert first == second
    assert len(first) == 64


def test_fingerprint_changes_with_source_content() -> None:
    original = build_valid_task_package()
    changed = deepcopy(original)

    changed["evidence"]["stderr"] = "different failure"

    assert (
        build_task_package_fingerprint(original)
        != build_task_package_fingerprint(changed)
    )


def test_rejects_linkage_to_different_task_package() -> None:
    original = build_valid_task_package()

    result = build_ai_analysis_result(
        task_package=original,
        summary="Summary",
        diagnosis="Diagnosis",
        evidence=["Evidence"],
        recommended_next_step="Review manually.",
        confidence="high",
    )

    different = deepcopy(original)
    different["evidence"]["stderr"] = "different failure"

    try:
        validate_analysis_source_linkage(
            analysis_result=result,
            task_package=different,
        )
    except AnalysisResultContractError as exc:
        assert (
            "source fingerprint does not match"
            in str(exc)
        ), str(exc)
    else:
        raise AssertionError(
            "expected source fingerprint mismatch to be rejected"
        )


def test_rejects_malformed_source_fingerprint() -> None:
    result = deepcopy(build_valid_result())

    result["source"]["task_package_fingerprint"][
        "digest"
    ] = "not-a-valid-sha256"

    assert_contract_error(
        result,
        "fingerprint digest must be 64 lowercase",
    )


def test_real_builder_package_integrates_with_analysis_layer() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)

        execution_record = build_execution_record(
            command_argv=[
                sys.executable,
                "-c",
                "print('analysis-integration-proof')",
            ],
            cwd=cwd,
        )

        task_package = build_ai_task_package(
            execution_record=execution_record,
        )

        validate_task_package_source_contract(task_package)

        analysis_result = build_ai_analysis_result(
            task_package=task_package,
            summary=(
                "The real command execution completed successfully."
            ),
            diagnosis=(
                "The execution record and task package show "
                "a successful command outcome."
            ),
            evidence=[
                "execution status is success",
                "exit code is zero",
                "stdout contains analysis-integration-proof",
            ],
            recommended_next_step=(
                "Review the structured analysis result manually."
            ),
            confidence="high",
        )

        validate_ai_analysis_result_contract(
            analysis_result
        )

        validate_analysis_source_linkage(
            analysis_result=analysis_result,
            task_package=task_package,
        )

        assert (
            analysis_result["source"][
                "task_package_schema_version"
            ]
            == task_package["schema_version"]
        )

        assert (
            analysis_result["source"][
                "task_package_type"
            ]
            == task_package["package_type"]
        )

        assert (
            analysis_result["source"][
                "task_package_fingerprint"
            ]["digest"]
            == build_task_package_fingerprint(
                task_package
            )
        )


def test_write_and_load_ai_analysis_result_round_trip() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)

        task_package = build_valid_task_package()

        analysis_result = build_ai_analysis_result(
            task_package=task_package,
            summary="Round-trip persistence proof.",
            diagnosis=(
                "The structured analysis result should survive "
                "JSON persistence without contract loss."
            ),
            evidence=[
                "source package is valid",
                "source fingerprint is deterministic",
            ],
            recommended_next_step=(
                "Review the loaded artifact manually."
            ),
            confidence="high",
        )

        output_path = (
            temp_path
            / "artifacts"
            / "analysis-result.json"
        )

        write_ai_analysis_result(
            analysis_result=analysis_result,
            output_path=output_path,
            task_package=task_package,
        )

        assert output_path.exists()

        temporary_path = output_path.with_name(
            f"{output_path.name}.tmp"
        )

        assert not temporary_path.exists()

        persisted_text = output_path.read_text(
            encoding="utf-8"
        )

        assert persisted_text.endswith("\n")

        loaded = load_ai_analysis_result(
            input_path=output_path,
            task_package=task_package,
        )

        assert loaded == analysis_result


def test_write_rejects_wrong_source_linkage() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        output_path = (
            Path(temp_dir)
            / "analysis-result.json"
        )

        original_package = build_valid_task_package()

        analysis_result = build_ai_analysis_result(
            task_package=original_package,
            summary="Original source analysis.",
            diagnosis="Linked to the original package.",
            evidence=["original package evidence"],
            recommended_next_step="Review manually.",
            confidence="high",
        )

        different_package = deepcopy(original_package)
        different_package["evidence"]["stderr"] = (
            "different source content"
        )

        try:
            write_ai_analysis_result(
                analysis_result=analysis_result,
                output_path=output_path,
                task_package=different_package,
            )
        except AnalysisResultContractError as exc:
            assert (
                "source fingerprint does not match"
                in str(exc)
            ), str(exc)
        else:
            raise AssertionError(
                "expected mismatched source linkage "
                "to block persistence"
            )

        assert not output_path.exists()


def test_load_validates_analysis_result_contract() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        input_path = (
            Path(temp_dir)
            / "invalid-analysis-result.json"
        )

        invalid_result = deepcopy(build_valid_result())
        invalid_result["schema_version"] = 999

        input_path.write_text(
            json.dumps(
                invalid_result,
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        try:
            load_ai_analysis_result(
                input_path=input_path,
            )
        except AnalysisResultContractError as exc:
            assert (
                "unsupported analysis result schema_version"
                in str(exc)
            ), str(exc)
        else:
            raise AssertionError(
                "expected invalid loaded analysis contract "
                "to be rejected"
            )


def test_load_rejects_wrong_source_linkage() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        input_path = (
            Path(temp_dir)
            / "analysis-result.json"
        )

        original_package = build_valid_task_package()

        analysis_result = build_ai_analysis_result(
            task_package=original_package,
            summary="Persisted source linkage proof.",
            diagnosis="Linked to one exact source package.",
            evidence=["exact package fingerprint"],
            recommended_next_step="Review manually.",
            confidence="high",
        )

        write_ai_analysis_result(
            analysis_result=analysis_result,
            output_path=input_path,
            task_package=original_package,
        )

        different_package = deepcopy(original_package)
        different_package["evidence"]["stdout"] = (
            "different source content"
        )

        try:
            load_ai_analysis_result(
                input_path=input_path,
                task_package=different_package,
            )
        except AnalysisResultContractError as exc:
            assert (
                "source fingerprint does not match"
                in str(exc)
            ), str(exc)
        else:
            raise AssertionError(
                "expected mismatched source linkage "
                "to be rejected on load"
            )


def test_load_missing_file_preserves_file_not_found_error() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        input_path = (
            Path(temp_dir)
            / "missing-analysis-result.json"
        )

        try:
            load_ai_analysis_result(
                input_path=input_path,
            )
        except FileNotFoundError:
            pass
        else:
            raise AssertionError(
                "expected missing analysis file to preserve "
                "FileNotFoundError"
            )


def test_load_invalid_json_preserves_json_decode_error() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        input_path = (
            Path(temp_dir)
            / "invalid-json-analysis-result.json"
        )

        input_path.write_text(
            '{"schema_version": ',
            encoding="utf-8",
        )

        try:
            load_ai_analysis_result(
                input_path=input_path,
            )
        except json.JSONDecodeError:
            pass
        else:
            raise AssertionError(
                "expected malformed analysis JSON to preserve "
                "JSONDecodeError"
            )


def test_load_rejects_non_dictionary_json() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        input_path = (
            Path(temp_dir)
            / "list-analysis-result.json"
        )

        input_path.write_text(
            json.dumps(
                [
                    "not",
                    "an",
                    "analysis",
                    "dictionary",
                ],
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        try:
            load_ai_analysis_result(
                input_path=input_path,
            )
        except AnalysisResultContractError as exc:
            assert (
                "analysis result must be a dictionary"
                in str(exc)
            ), str(exc)
        else:
            raise AssertionError(
                "expected non-dictionary analysis JSON "
                "to be rejected"
            )


def test_load_preserves_permission_error() -> None:
    input_path = Path(
        "/virtual/permission-denied-analysis-result.json"
    )

    with patch.object(
        Path,
        "read_text",
        side_effect=PermissionError(
            "permission denied for deterministic test"
        ),
    ):
        try:
            load_ai_analysis_result(
                input_path=input_path,
            )
        except PermissionError as exc:
            assert "permission denied" in str(exc)
        else:
            raise AssertionError(
                "expected analysis load to preserve "
                "PermissionError"
            )


def test_load_preserves_os_error() -> None:
    input_path = Path(
        "/virtual/os-error-analysis-result.json"
    )

    with patch.object(
        Path,
        "read_text",
        side_effect=OSError(
            "simulated read failure"
        ),
    ):
        try:
            load_ai_analysis_result(
                input_path=input_path,
            )
        except OSError as exc:
            assert "simulated read failure" in str(exc)
        else:
            raise AssertionError(
                "expected analysis load to preserve OSError"
            )


def test_analysis_cli_validates_and_persists_linked_result() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)

        task_package = build_valid_task_package()

        analysis_result = build_ai_analysis_result(
            task_package=task_package,
            summary="Controlled CLI success proof.",
            diagnosis=(
                "The external structured analysis is linked "
                "to the exact supplied task package."
            ),
            evidence=[
                "task package contract is valid",
                "source fingerprint matches exactly",
            ],
            recommended_next_step=(
                "Review the validated artifact manually."
            ),
            confidence="high",
        )

        task_package_path = (
            temp_path
            / "ai-task-package.json"
        )

        analysis_input_path = (
            temp_path
            / "external-analysis-result.json"
        )

        output_path = (
            temp_path
            / "validated"
            / "ai-analysis-result.json"
        )

        task_package_path.write_text(
            json.dumps(
                task_package,
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        analysis_input_path.write_text(
            json.dumps(
                analysis_result,
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        result = run_analysis_cli(
            "--task-package",
            str(task_package_path),
            "--analysis-input",
            str(analysis_input_path),
            "--output",
            str(output_path),
        )

        assert result.returncode == 0, result.stderr
        assert (
            f"ANALYSIS_RESULT={output_path.resolve()}"
            in result.stdout
        )
        assert result.stderr == ""

        loaded = json.loads(
            output_path.read_text(
                encoding="utf-8",
            )
        )

        assert loaded == analysis_result

        validate_analysis_source_linkage(
            analysis_result=loaded,
            task_package=task_package,
        )


def test_analysis_cli_rejects_missing_task_package() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)

        missing_task_package_path = (
            temp_path
            / "missing-task-package.json"
        )

        analysis_input_path = (
            temp_path
            / "analysis-input.json"
        )

        output_path = (
            temp_path
            / "validated-analysis-result.json"
        )

        analysis_input_path.write_text(
            "{}\n",
            encoding="utf-8",
        )

        result = run_analysis_cli(
            "--task-package",
            str(missing_task_package_path),
            "--analysis-input",
            str(analysis_input_path),
            "--output",
            str(output_path),
        )

        assert result.returncode == 2
        assert (
            "ERROR: task package does not exist:"
            in result.stderr
        )
        assert not output_path.exists()


def test_analysis_cli_rejects_invalid_analysis_json() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)

        task_package = build_valid_task_package()

        task_package_path = (
            temp_path
            / "ai-task-package.json"
        )

        analysis_input_path = (
            temp_path
            / "invalid-analysis-result.json"
        )

        output_path = (
            temp_path
            / "validated-analysis-result.json"
        )

        task_package_path.write_text(
            json.dumps(
                task_package,
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        analysis_input_path.write_text(
            '{"schema_version": ',
            encoding="utf-8",
        )

        result = run_analysis_cli(
            "--task-package",
            str(task_package_path),
            "--analysis-input",
            str(analysis_input_path),
            "--output",
            str(output_path),
        )

        assert result.returncode == 2
        assert "JSONDecodeError" in result.stderr
        assert not output_path.exists()


def test_analysis_cli_rejects_wrong_source_linkage() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)

        original_package = build_valid_task_package()

        analysis_result = build_ai_analysis_result(
            task_package=original_package,
            summary="Original source analysis.",
            diagnosis=(
                "This artifact belongs to the original "
                "task package only."
            ),
            evidence=[
                "exact original fingerprint",
            ],
            recommended_next_step="Review manually.",
            confidence="high",
        )

        different_package = deepcopy(original_package)

        different_package["evidence"]["stderr"] = (
            "different package content"
        )

        task_package_path = (
            temp_path
            / "different-task-package.json"
        )

        analysis_input_path = (
            temp_path
            / "original-analysis-result.json"
        )

        output_path = (
            temp_path
            / "validated-analysis-result.json"
        )

        task_package_path.write_text(
            json.dumps(
                different_package,
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        analysis_input_path.write_text(
            json.dumps(
                analysis_result,
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        result = run_analysis_cli(
            "--task-package",
            str(task_package_path),
            "--analysis-input",
            str(analysis_input_path),
            "--output",
            str(output_path),
        )

        assert result.returncode == 2
        assert (
            "source fingerprint does not match"
            in result.stderr
        )
        assert not output_path.exists()


def test_analysis_cli_rejects_output_path_collision() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)

        task_package = build_valid_task_package()

        analysis_result = build_ai_analysis_result(
            task_package=task_package,
            summary="Path-collision protection proof.",
            diagnosis=(
                "The external input artifact must not be "
                "overwritten in place."
            ),
            evidence=[
                "input and output paths are identical",
            ],
            recommended_next_step=(
                "Choose a separate validated output path."
            ),
            confidence="high",
        )

        task_package_path = (
            temp_path
            / "ai-task-package.json"
        )

        analysis_input_path = (
            temp_path
            / "external-analysis-result.json"
        )

        task_package_path.write_text(
            json.dumps(
                task_package,
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        original_analysis_text = (
            json.dumps(
                analysis_result,
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        )

        analysis_input_path.write_text(
            original_analysis_text,
            encoding="utf-8",
        )

        result = run_analysis_cli(
            "--task-package",
            str(task_package_path),
            "--analysis-input",
            str(analysis_input_path),
            "--output",
            str(analysis_input_path),
        )

        assert result.returncode == 2
        assert (
            "output path must differ from "
            "task package and analysis input paths"
            in result.stderr
        )

        assert (
            analysis_input_path.read_text(
                encoding="utf-8",
            )
            == original_analysis_text
        )


def main() -> None:
    test_valid_analysis_result()
    test_rejects_wrong_schema_version()
    test_rejects_wrong_record_type()
    test_rejects_empty_summary()
    test_rejects_invalid_evidence_type()
    test_rejects_empty_evidence_item()
    test_rejects_invalid_confidence()
    test_rejects_disabled_human_review()
    test_rejects_command_execution_permission()
    test_rejects_file_edit_permission()
    test_rejects_auto_retry()
    test_rejects_auto_patch()
    test_rejects_auto_fix()
    test_rejects_auto_commit()
    test_accepts_valid_task_package_source_contract()
    test_rejects_wrong_task_package_schema_version()
    test_rejects_wrong_task_package_type()
    test_rejects_wrong_task_kind()
    test_rejects_unsafe_task_package_policy()
    test_fingerprint_is_deterministic()
    test_fingerprint_changes_with_source_content()
    test_rejects_linkage_to_different_task_package()
    test_rejects_malformed_source_fingerprint()
    test_real_builder_package_integrates_with_analysis_layer()
    test_write_and_load_ai_analysis_result_round_trip()
    test_write_rejects_wrong_source_linkage()
    test_load_validates_analysis_result_contract()
    test_load_rejects_wrong_source_linkage()
    test_load_missing_file_preserves_file_not_found_error()
    test_load_invalid_json_preserves_json_decode_error()
    test_load_rejects_non_dictionary_json()
    test_load_preserves_permission_error()
    test_load_preserves_os_error()
    test_analysis_cli_validates_and_persists_linked_result()
    test_analysis_cli_rejects_missing_task_package()
    test_analysis_cli_rejects_invalid_analysis_json()
    test_analysis_cli_rejects_wrong_source_linkage()
    test_analysis_cli_rejects_output_path_collision()

    print("OK: ai analysis result tests passed")


if __name__ == "__main__":
    main()
