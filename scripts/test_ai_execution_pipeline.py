#!/usr/bin/env python3
"""
Focused tests for scripts/ai_execution_pipeline.py.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from ai_execution_pipeline import run_execution_pipeline


PIPELINE_SCRIPT = (
    Path(__file__).resolve().parent
    / "ai_execution_pipeline.py"
)


def run_pipeline_cli(
    args: list[str],
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            str(PIPELINE_SCRIPT),
            *args,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def test_successful_execution_pipeline() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)
        record_path = cwd / "execution-record.json"
        package_path = cwd / "ai-task-package.json"

        result = run_execution_pipeline(
            command_argv=[
                sys.executable,
                "-c",
                (
                    "import sys; "
                    "print('pipeline-out'); "
                    "print('pipeline-err', file=sys.stderr)"
                ),
            ],
            cwd=cwd,
            record_output_path=record_path,
            package_output_path=package_path,
        )

        assert record_path.is_file()
        assert package_path.is_file()

        record = json.loads(record_path.read_text())
        package = json.loads(package_path.read_text())

        assert record == result["execution_record"]
        assert package == result["task_package"]

        assert record["exit_code"] == 0
        assert record["stdout"] == "pipeline-out\n"
        assert record["stderr"] == "pipeline-err\n"
        assert record["outcome"]["execution_status"] == "success"

        assert package["evidence"]["exit_code"] == 0
        assert package["evidence"]["stdout"] == "pipeline-out\n"
        assert (
            package["evidence"]["outcome"]["execution_status"]
            == "success"
        )


def test_failing_execution_pipeline() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)

        result = run_execution_pipeline(
            command_argv=[
                sys.executable,
                "-c",
                (
                    "import sys; "
                    "print('pipeline-failed', file=sys.stderr); "
                    "raise SystemExit(7)"
                ),
            ],
            cwd=cwd,
            record_output_path=cwd / "record.json",
            package_output_path=cwd / "package.json",
        )

        record = result["execution_record"]
        package = result["task_package"]

        assert record["exit_code"] == 7
        assert (
            record["outcome"]["execution_status"]
            == "command_failed"
        )
        assert (
            record["outcome"]["error_class"]
            == "nonzero_exit"
        )

        assert package["evidence"]["exit_code"] == 7
        assert (
            package["evidence"]["outcome"]["execution_status"]
            == "command_failed"
        )


def test_execution_error_pipeline() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)

        result = run_execution_pipeline(
            command_argv=[
                "__ai_workbench_missing_pipeline_command__",
            ],
            cwd=cwd,
            record_output_path=cwd / "record.json",
            package_output_path=cwd / "package.json",
        )

        record = result["execution_record"]
        package = result["task_package"]

        assert record["exit_code"] is None
        assert (
            record["execution_error_type"]
            == "FileNotFoundError"
        )
        assert (
            record["outcome"]["execution_status"]
            == "execution_error"
        )
        assert (
            package["evidence"]["outcome"]["error_class"]
            == "executable_not_found"
        )


def test_target_command_executes_exactly_once() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)
        marker_path = cwd / "execution-count.txt"

        result = run_execution_pipeline(
            command_argv=[
                sys.executable,
                "-c",
                (
                    "from pathlib import Path; "
                    "path = Path('execution-count.txt'); "
                    "existing = path.read_text() if path.exists() else ''; "
                    "path.write_text(existing + 'executed\\n')"
                ),
            ],
            cwd=cwd,
            record_output_path=cwd / "record.json",
            package_output_path=cwd / "package.json",
        )

        assert result["execution_record"]["exit_code"] == 0
        assert marker_path.read_text() == "executed\n"


def test_large_output_is_bounded_only_in_package() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)

        result = run_execution_pipeline(
            command_argv=[
                sys.executable,
                "-c",
                "print('X' * 5000, end='')",
            ],
            cwd=cwd,
            record_output_path=cwd / "record.json",
            package_output_path=cwd / "package.json",
            max_stream_chars=500,
        )

        record_stdout = result["execution_record"]["stdout"]
        package_stdout = result["task_package"]["evidence"]["stdout"]

        assert len(record_stdout) == 5000
        assert len(package_stdout) == 500

        projection = result["task_package"]["output_projection"]["stdout"]

        assert projection == {
            "original_char_count": 5000,
            "included_char_count": 500,
            "truncated": True,
        }


def test_cli_success_writes_both_artifacts() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)
        record_path = cwd / "cli-record.json"
        package_path = cwd / "cli-package.json"

        result = run_pipeline_cli(
            [
                "--record-output",
                str(record_path),
                "--package-output",
                str(package_path),
                "--cwd",
                str(cwd),
                "--",
                sys.executable,
                "-c",
                "print('cli-success')",
            ]
        )

        assert result.returncode == 0
        assert "EXIT_CODE=0" in result.stdout
        assert record_path.is_file()
        assert package_path.is_file()

        record = json.loads(record_path.read_text())
        package = json.loads(package_path.read_text())

        assert record["exit_code"] == 0
        assert record["stdout"] == "cli-success\n"
        assert package["evidence"]["exit_code"] == 0


def test_cli_preserves_nonzero_command_exit() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)
        record_path = cwd / "cli-record.json"
        package_path = cwd / "cli-package.json"

        result = run_pipeline_cli(
            [
                "--record-output",
                str(record_path),
                "--package-output",
                str(package_path),
                "--cwd",
                str(cwd),
                "--",
                sys.executable,
                "-c",
                "raise SystemExit(7)",
            ]
        )

        assert result.returncode == 7
        assert "EXIT_CODE=7" in result.stdout
        assert record_path.is_file()
        assert package_path.is_file()

        record = json.loads(record_path.read_text())

        assert record["exit_code"] == 7
        assert (
            record["outcome"]["execution_status"]
            == "command_failed"
        )


def test_cli_missing_executable_returns_127() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)
        record_path = cwd / "cli-record.json"
        package_path = cwd / "cli-package.json"

        result = run_pipeline_cli(
            [
                "--record-output",
                str(record_path),
                "--package-output",
                str(package_path),
                "--cwd",
                str(cwd),
                "--",
                "__ai_workbench_missing_cli_pipeline_command__",
            ]
        )

        assert result.returncode == 127
        assert "EXIT_CODE=unavailable" in result.stderr
        assert "EXECUTION_ERROR=" in result.stderr
        assert record_path.is_file()
        assert package_path.is_file()

        record = json.loads(record_path.read_text())

        assert record["exit_code"] is None
        assert (
            record["execution_error_type"]
            == "FileNotFoundError"
        )


def test_cli_rejects_same_output_path_before_execution() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        cwd = Path(temp_dir)
        shared_path = cwd / "shared.json"
        marker_path = cwd / "should-not-exist.txt"

        result = run_pipeline_cli(
            [
                "--record-output",
                str(shared_path),
                "--package-output",
                str(shared_path),
                "--cwd",
                str(cwd),
                "--",
                sys.executable,
                "-c",
                (
                    "from pathlib import Path; "
                    "Path('should-not-exist.txt').write_text('ran')"
                ),
            ]
        )

        assert result.returncode == 2
        assert (
            "must be different files"
            in result.stderr
        )
        assert not marker_path.exists()
        assert not shared_path.exists()


def test_cli_rejects_missing_cwd_before_execution() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        base = Path(temp_dir)
        missing_cwd = base / "missing-directory"
        record_path = base / "record.json"
        package_path = base / "package.json"

        result = run_pipeline_cli(
            [
                "--record-output",
                str(record_path),
                "--package-output",
                str(package_path),
                "--cwd",
                str(missing_cwd),
                "--",
                sys.executable,
                "-c",
                "print('must-not-run')",
            ]
        )

        assert result.returncode == 2
        assert (
            "working directory does not exist"
            in result.stderr
        )
        assert not record_path.exists()
        assert not package_path.exists()


def main() -> None:
    test_successful_execution_pipeline()
    test_failing_execution_pipeline()
    test_execution_error_pipeline()
    test_target_command_executes_exactly_once()
    test_large_output_is_bounded_only_in_package()
    test_cli_success_writes_both_artifacts()
    test_cli_preserves_nonzero_command_exit()
    test_cli_missing_executable_returns_127()
    test_cli_rejects_same_output_path_before_execution()
    test_cli_rejects_missing_cwd_before_execution()

    print("OK: ai execution pipeline tests passed")


if __name__ == "__main__":
    main()
