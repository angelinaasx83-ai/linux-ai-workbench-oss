#!/usr/bin/env python3
"""
Focused tests for scripts/ai_task_package.py.
"""

from __future__ import annotations

import copy
import sys
import tempfile
from pathlib import Path

from ai_command_record import build_execution_record
from ai_task_package import (
    DEFAULT_MAX_STREAM_CHARS,
    TASK_PACKAGE_SCHEMA_VERSION,
    TRUNCATION_MARKER,
    build_ai_task_package,
    build_sensitive_data_review,
    validate_execution_record_contract,
    write_ai_task_package,
)


def test_successful_execution_task_package() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)

        execution_record = build_execution_record(
            command_argv=[
                sys.executable,
                "-c",
                "print('hello-package')",
            ],
            cwd=cwd,
        )

        source_before = copy.deepcopy(execution_record)

        package = build_ai_task_package(
            execution_record=execution_record,
        )

        assert execution_record == source_before

        assert (
            package["schema_version"]
            == TASK_PACKAGE_SCHEMA_VERSION
        )
        assert (
            package["package_type"]
            == "ai_command_execution_task"
        )
        assert package["task"] == {
            "kind": "command_execution_analysis",
            "goal": (
                "Explain the observed command outcome and identify "
                "safe next diagnostic steps using only supplied evidence."
            ),
        }

        assert package["source_record"] == {
            "schema_version": execution_record[
                "schema_version"
            ],
            "record_type": "command_execution",
        }

        evidence = package["evidence"]

        assert evidence["command"] == execution_record["command"]
        assert evidence["cwd"] == str(cwd.resolve())
        assert evidence["exit_code"] == 0
        assert evidence["stdout"] == "hello-package\n"
        assert evidence["stderr"] == ""
        assert evidence["execution_error"] is None
        assert evidence["execution_error_type"] is None
        assert evidence["outcome"] == {
            "execution_status": "success",
            "git_snapshot_change": "unavailable",
            "error_class": None,
        }

        assert package["output_projection"] == {
            "max_stream_chars": DEFAULT_MAX_STREAM_CHARS,
            "stdout": {
                "original_char_count": len("hello-package\n"),
                "included_char_count": len("hello-package\n"),
                "truncated": False,
            },
            "stderr": {
                "original_char_count": 0,
                "included_char_count": 0,
                "truncated": False,
            },
        }

        assert package["safety"] == {
            "external_share_review_required": True,
            "share_warning": execution_record[
                "share_warning"
            ],
            "sensitive_data_review": {
                "required": True,
                "automatic_detection_performed": False,
                "automatic_redaction_performed": False,
                "fields_requiring_review": [
                    "evidence.command.argv",
                    "evidence.cwd",
                    "evidence.stdout",
                ],
                "reason": (
                    "Review these fields for secrets or sensitive data "
                    "before sharing the package externally."
                ),
            },
        }

        assert package["package_policy"] == {
            "analysis_only": True,
            "ai_call_performed": False,
            "auto_retry": False,
            "auto_patch": False,
            "auto_fix": False,
            "auto_commit": False,
        }


def test_failed_execution_task_package() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)

        execution_record = build_execution_record(
            command_argv=[
                sys.executable,
                "-c",
                (
                    "import sys; "
                    "print('failed-package', file=sys.stderr); "
                    "raise SystemExit(7)"
                ),
            ],
            cwd=cwd,
        )

        package = build_ai_task_package(
            execution_record=execution_record,
        )

        evidence = package["evidence"]

        assert evidence["exit_code"] == 7
        assert evidence["stderr"] == "failed-package\n"
        assert evidence["execution_error"] is None
        assert evidence["execution_error_type"] is None
        assert evidence["outcome"] == {
            "execution_status": "command_failed",
            "git_snapshot_change": "unavailable",
            "error_class": "nonzero_exit",
        }


def test_execution_error_task_package() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)

        execution_record = build_execution_record(
            command_argv=[
                "__ai_workbench_missing_package_command__",
            ],
            cwd=cwd,
        )

        package = build_ai_task_package(
            execution_record=execution_record,
        )

        evidence = package["evidence"]

        assert evidence["exit_code"] is None
        assert evidence["execution_error"]
        assert (
            evidence["execution_error_type"]
            == "FileNotFoundError"
        )
        assert evidence["outcome"] == {
            "execution_status": "execution_error",
            "git_snapshot_change": "unavailable",
            "error_class": "executable_not_found",
        }


def test_sensitive_data_review_markers_are_deterministic() -> None:
    execution_record = {
        "command": {
            "argv": [
                "example-command",
                "--token",
                "example-value",
            ],
        },
        "cwd": "/tmp/example-project",
        "stdout": "visible output",
        "stderr": "visible error",
        "execution_error": "example execution error",
        "git": {
            "before": {
                "available": True,
            },
            "after": {
                "available": True,
            },
        },
    }

    review = build_sensitive_data_review(
        execution_record=execution_record,
    )

    assert review == {
        "required": True,
        "automatic_detection_performed": False,
        "automatic_redaction_performed": False,
        "fields_requiring_review": [
            "evidence.command.argv",
            "evidence.cwd",
            "evidence.stdout",
            "evidence.stderr",
            "evidence.execution_error",
            "evidence.git",
        ],
        "reason": (
            "Review these fields for secrets or sensitive data "
            "before sharing the package externally."
        ),
    }


def test_minimal_sensitive_data_review_markers() -> None:
    execution_record = {
        "command": {
            "argv": [
                "example-command",
            ],
        },
        "cwd": "",
        "stdout": "",
        "stderr": "",
        "execution_error": None,
        "git": {
            "before": {
                "available": False,
            },
            "after": {
                "available": False,
            },
        },
    }

    review = build_sensitive_data_review(
        execution_record=execution_record,
    )

    assert review["fields_requiring_review"] == [
        "evidence.command.argv",
    ]

    assert review["required"] is True
    assert review["automatic_detection_performed"] is False
    assert review["automatic_redaction_performed"] is False


def test_large_output_projection_is_deterministic() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)

        execution_record = build_execution_record(
            command_argv=[
                sys.executable,
                "-c",
                "print('small-source')",
            ],
            cwd=cwd,
        )

        original_stdout = (
            "A" * 7_000
            + "MIDDLE"
            + "B" * 7_000
        )
        original_stderr = "E" * 15_000

        execution_record["stdout"] = original_stdout
        execution_record["stderr"] = original_stderr

        source_before = copy.deepcopy(execution_record)

        max_stream_chars = 1_000

        package = build_ai_task_package(
            execution_record=execution_record,
            max_stream_chars=max_stream_chars,
        )

        assert execution_record == source_before

        stdout = package["evidence"]["stdout"]
        stderr = package["evidence"]["stderr"]

        assert len(stdout) == max_stream_chars
        assert len(stderr) == max_stream_chars

        assert stdout.startswith("A")
        assert stdout.endswith("B")
        assert stderr.startswith("E")
        assert stderr.endswith("E")

        assert TRUNCATION_MARKER in stdout
        assert TRUNCATION_MARKER in stderr

        assert package["output_projection"] == {
            "max_stream_chars": max_stream_chars,
            "stdout": {
                "original_char_count": len(original_stdout),
                "included_char_count": max_stream_chars,
                "truncated": True,
            },
            "stderr": {
                "original_char_count": len(original_stderr),
                "included_char_count": max_stream_chars,
                "truncated": True,
            },
        }


def test_invalid_stream_limit_rejected() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)

        execution_record = build_execution_record(
            command_argv=[
                sys.executable,
                "-c",
                "print('invalid-limit')",
            ],
            cwd=cwd,
        )

        try:
            build_ai_task_package(
                execution_record=execution_record,
                max_stream_chars=len(TRUNCATION_MARKER),
            )
        except ValueError as exc:
            assert "larger than the truncation marker" in str(exc)
        else:
            raise AssertionError(
                "Expected invalid stream limit to be rejected."
            )


def test_valid_source_record_contract_accepted() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)

        execution_record = build_execution_record(
            command_argv=[
                sys.executable,
                "-c",
                "print('valid-contract')",
            ],
            cwd=cwd,
        )

        validate_execution_record_contract(
            execution_record=execution_record,
        )


def test_inconsistent_success_record_rejected() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)

        execution_record = build_execution_record(
            command_argv=[
                sys.executable,
                "-c",
                "print('invalid-success-contract')",
            ],
            cwd=cwd,
        )

        execution_record["exit_code"] = 7

        try:
            validate_execution_record_contract(
                execution_record=execution_record,
            )
        except ValueError as exc:
            assert "requires exit_code 0" in str(exc)
        else:
            raise AssertionError(
                "Expected inconsistent success record to be rejected."
            )


def test_inconsistent_failed_record_rejected() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)

        execution_record = build_execution_record(
            command_argv=[
                sys.executable,
                "-c",
                "raise SystemExit(7)",
            ],
            cwd=cwd,
        )

        execution_record["outcome"]["error_class"] = None

        try:
            validate_execution_record_contract(
                execution_record=execution_record,
            )
        except ValueError as exc:
            assert "requires error_class 'nonzero_exit'" in str(exc)
        else:
            raise AssertionError(
                "Expected inconsistent failed record to be rejected."
            )


def test_inconsistent_execution_error_record_rejected() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)

        execution_record = build_execution_record(
            command_argv=[
                "__ai_workbench_missing_validation_command__",
            ],
            cwd=cwd,
        )

        execution_record["execution_error_type"] = None

        try:
            validate_execution_record_contract(
                execution_record=execution_record,
            )
        except ValueError as exc:
            assert "requires execution_error_type" in str(exc)
        else:
            raise AssertionError(
                "Expected inconsistent execution-error record "
                "to be rejected."
            )


def test_invalid_source_record_rejected() -> None:
    try:
        build_ai_task_package(
            execution_record={
                "schema_version": 1,
                "record_type": "unsupported_record",
            },
        )
    except ValueError as exc:
        assert "Unsupported source record type" in str(exc)
    else:
        raise AssertionError(
            "Expected invalid source record to be rejected."
        )


def test_task_package_write() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)

        execution_record = build_execution_record(
            command_argv=[
                sys.executable,
                "-c",
                "print('write-package')",
            ],
            cwd=cwd,
        )

        package = build_ai_task_package(
            execution_record=execution_record,
        )

        output_path = cwd / "ai-task-package.json"

        write_ai_task_package(
            package=package,
            output_path=output_path,
        )

        assert output_path.is_file()
        assert '"ai_command_execution_task"' in (
            output_path.read_text()
        )


def main() -> None:
    test_successful_execution_task_package()
    test_failed_execution_task_package()
    test_execution_error_task_package()
    test_sensitive_data_review_markers_are_deterministic()
    test_minimal_sensitive_data_review_markers()
    test_large_output_projection_is_deterministic()
    test_invalid_stream_limit_rejected()
    test_valid_source_record_contract_accepted()
    test_inconsistent_success_record_rejected()
    test_inconsistent_failed_record_rejected()
    test_inconsistent_execution_error_record_rejected()
    test_invalid_source_record_rejected()
    test_task_package_write()

    print("OK: ai task package tests passed")


if __name__ == "__main__":
    main()
