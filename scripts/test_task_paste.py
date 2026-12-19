#!/usr/bin/env python3

"""
Behavioral tests for the Linux AI Workbench clipboard TaskSpec bridge.

The tests use a fake qdbus executable in a temporary PATH and never
read or modify the user's real clipboard.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

import test_ai_task_runner as task_tests


PROJECT_ROOT = (
    Path(__file__)
    .resolve()
    .parent
    .parent
)

AI_ENTRYPOINT = (
    PROJECT_ROOT
    / "ai"
)


def write_executable(
    file_name: Path,
    content: str,
) -> None:
    file_name.write_text(
        content,
        encoding="utf-8",
    )

    file_name.chmod(0o755)


def create_fake_qdbus(
    temp_root: Path,
) -> Path:
    """
    Create one deterministic fake qdbus executable.

    Controlled by:
    - FAKE_QDBUS_MODE
    - FAKE_QDBUS_CLIPBOARD_FILE
    """

    fake_bin = (
        temp_root
        / "fake-bin"
    )

    fake_bin.mkdir()

    qdbus_file = (
        fake_bin
        / "qdbus"
    )

    write_executable(
        qdbus_file,
        r'''#!/usr/bin/env bash
set -u

mode="${FAKE_QDBUS_MODE:-success}"

if [[ "$#" -eq 0 ]]; then

    if [[ "$mode" == "missing_service" ]]; then
        printf '%s\n' ' org.example.other'
    else
        printf '%s\n' ' org.kde.klipper'
    fi

    exit 0
fi

if \
    [[ "$#" -eq 2 ]] \
    && [[ "$1" == "org.kde.klipper" ]] \
    && [[ "$2" == "/klipper" ]]
then

    if [[ "$mode" == "method_list_failure" ]]; then
        exit 21
    fi

    if [[ "$mode" == "missing_method" ]]; then
        printf '%s\n' \
            'method void org.kde.klipper.klipper.otherMethod()'
    else
        printf '%s\n' \
            'method QString org.kde.klipper.klipper.getClipboardContents()'

        if [[ "$mode" != "missing_write_method" ]]; then
            printf '%s\n' \
                'method void org.kde.klipper.klipper.setClipboardContents(QString s)'
        fi
    fi

    exit 0
fi

if \
    [[ "$#" -eq 3 ]] \
    && [[ "$1" == "org.kde.klipper" ]] \
    && [[ "$2" == "/klipper" ]] \
    && [[ "$3" == "org.kde.klipper.klipper.getClipboardContents" ]]
then

    if [[ "$mode" == "read_failure" ]]; then
        exit 23
    fi

    cat -- "${FAKE_QDBUS_CLIPBOARD_FILE:?}"

    exit 0
fi

if \
    [[ "$#" -eq 4 ]] \
    && [[ "$1" == "org.kde.klipper" ]] \
    && [[ "$2" == "/klipper" ]] \
    && [[ "$3" == "org.kde.klipper.klipper.setClipboardContents" ]]
then

    if [[ "$mode" == "write_failure" ]]; then
        exit 24
    fi

    printf '%s' "$4" > "${FAKE_QDBUS_RETURN_FILE:?}"

    exit 0
fi

exit 64
''',
    )

    return fake_bin


def create_path_without_qdbus(
    temp_root: Path,
) -> Path:
    """
    Create an isolated PATH containing only commands needed before
    the wrapper confirms that qdbus is unavailable.
    """

    isolated_bin = (
        temp_root
        / "isolated-bin"
    )

    isolated_bin.mkdir()

    required_commands = (
        "bash",
        "dirname",
        "python3",
    )

    for command_name in required_commands:
        source = shutil.which(
            command_name
        )

        if source is None:
            raise AssertionError(
                "Required test command unavailable: "
                f"{command_name}"
            )

        (
            isolated_bin
            / command_name
        ).symlink_to(
            source
        )

    return isolated_bin


def run_task_paste_process(
    *,
    temp_root: Path,
    clipboard_text: str,
    mode: str = "success",
    return_mode: bool = False,
) -> subprocess.CompletedProcess[str]:
    fake_bin = create_fake_qdbus(
        temp_root
    )

    clipboard_file = (
        temp_root
        / "clipboard.txt"
    )

    clipboard_file.write_text(
        clipboard_text,
        encoding="utf-8",
    )

    env = os.environ.copy()

    env["PATH"] = (
        str(fake_bin)
        + os.pathsep
        + env.get("PATH", "")
    )

    env["FAKE_QDBUS_MODE"] = mode

    env[
        "FAKE_QDBUS_CLIPBOARD_FILE"
    ] = str(
        clipboard_file
    )

    env[
        "FAKE_QDBUS_RETURN_FILE"
    ] = str(
        temp_root
        / "clipboard-return.txt"
    )

    command = [
        str(
            AI_ENTRYPOINT
        ),
        "task",
        "paste",
    ]

    if return_mode:
        command.append(
            "--return"
        )

    return subprocess.run(
        command,
        cwd=PROJECT_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def test_task_paste_success_returns_zero_and_artifacts() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        repository_root, head = (
            task_tests.create_clean_git_repository(
                temp_root
            )
        )

        task_spec = (
            task_tests.build_target_task_spec(
                repository_root,
                head,
            )
        )

        task_spec[
            "edit"
        ][
            "patch"
        ] = task_tests.build_example_patch()

        task_tests.configure_acceptance_command(
            task_spec,
            python_code=(
                "print('clipboard-success')"
            ),
        )

        completed = run_task_paste_process(
            temp_root=temp_root,
            clipboard_text=(
                json.dumps(
                    task_spec,
                    ensure_ascii=False,
                )
                + "\n"
            ),
        )

        assert completed.returncode == 0
        assert completed.stderr == ""

        summary = json.loads(
            completed.stdout
        )

        assert (
            summary[
                "record_type"
            ]
            == "task_cli_result"
        )

        assert (
            summary[
                "terminal_outcome"
            ]
            == "DONE_SUCCESS"
        )

        assert (
            summary[
                "task_success"
            ]
            is True
        )

        assert (
            summary[
                "report_generated"
            ]
            is True
        )

        assert Path(
            summary[
                "report_path"
            ]
        ).is_file()

        assert Path(
            summary[
                "digest_path"
            ]
        ).is_file()

        target_file = (
            repository_root
            / task_spec[
                "target_file"
            ]
        )

        assert (
            target_file.read_text(
                encoding="utf-8"
            )
            == "updated\n"
        )


def test_task_paste_acceptance_failure_returns_one() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        repository_root, head = (
            task_tests.create_clean_git_repository(
                temp_root
            )
        )

        task_spec = (
            task_tests.build_target_task_spec(
                repository_root,
                head,
            )
        )

        task_spec[
            "edit"
        ][
            "patch"
        ] = task_tests.build_example_patch()

        task_tests.configure_acceptance_command(
            task_spec,
            python_code=(
                "raise SystemExit(7)"
            ),
            expected_exit_code=0,
        )

        completed = run_task_paste_process(
            temp_root=temp_root,
            clipboard_text=(
                json.dumps(
                    task_spec,
                    ensure_ascii=False,
                )
                + "\n"
            ),
        )

        assert completed.returncode == 1
        assert completed.stderr == ""

        summary = json.loads(
            completed.stdout
        )

        assert (
            summary[
                "terminal_outcome"
            ]
            == "ACCEPTANCE_FAILED"
        )

        assert (
            summary[
                "task_success"
            ]
            is False
        )

        assert Path(
            summary[
                "report_path"
            ]
        ).is_file()

        assert Path(
            summary[
                "digest_path"
            ]
        ).is_file()


def test_task_paste_invalid_json_returns_two_without_content_leak() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        secret_marker = (
            "SECRET-CLIPBOARD-MARKER-7C91"
        )

        completed = run_task_paste_process(
            temp_root=temp_root,
            clipboard_text=(
                secret_marker
                + "{invalid-json"
            ),
        )

        assert completed.returncode == 2
        assert completed.stdout == ""

        error = json.loads(
            completed.stderr
        )

        assert (
            error[
                "record_type"
            ]
            == "task_cli_error"
        )

        assert (
            error[
                "error_category"
            ]
            == "invalid_input"
        )

        assert (
            error[
                "exception_type"
            ]
            == "JSONDecodeError"
        )

        assert (
            secret_marker
            not in completed.stdout
        )

        assert (
            secret_marker
            not in completed.stderr
        )


def test_task_paste_empty_clipboard_returns_two() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        completed = run_task_paste_process(
            temp_root=temp_root,
            clipboard_text="",
        )

        assert completed.returncode == 2
        assert completed.stdout == ""

        error = json.loads(
            completed.stderr
        )

        assert (
            error[
                "record_type"
            ]
            == "task_cli_error"
        )

        assert (
            error[
                "error_category"
            ]
            == "invalid_input"
        )

        assert (
            error[
                "exception_type"
            ]
            == "TaskSpecContractError"
        )

        assert (
            error[
                "message"
            ]
            == (
                "TaskSpec stdin input "
                "must not be empty."
            )
        )


def test_task_paste_missing_qdbus_returns_four() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        isolated_bin = (
            create_path_without_qdbus(
                temp_root
            )
        )

        env = os.environ.copy()

        env["PATH"] = str(
            isolated_bin
        )

        completed = subprocess.run(
            [
                str(
                    AI_ENTRYPOINT
                ),
                "task",
                "paste",
            ],
            cwd=PROJECT_ROOT,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

        assert completed.returncode == 4
        assert completed.stdout == ""

        error = json.loads(
            completed.stderr
        )

        assert (
            error[
                "record_type"
            ]
            == "task_cli_error"
        )

        assert (
            error[
                "error_category"
            ]
            == "execution_error"
        )

        assert (
            error[
                "exception_type"
            ]
            == "ClipboardTransportError"
        )

        assert (
            "qdbus is required"
            in error[
                "message"
            ]
        )


def test_task_paste_missing_klipper_service_returns_four() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        completed = run_task_paste_process(
            temp_root=temp_root,
            clipboard_text="unused",
            mode="missing_service",
        )

        assert completed.returncode == 4
        assert completed.stdout == ""

        error = json.loads(
            completed.stderr
        )

        assert (
            error[
                "exception_type"
            ]
            == "ClipboardTransportError"
        )

        assert (
            "org.kde.klipper is not available"
            in error[
                "message"
            ]
        )


def test_task_paste_missing_method_returns_four() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        completed = run_task_paste_process(
            temp_root=temp_root,
            clipboard_text="unused",
            mode="missing_method",
        )

        assert completed.returncode == 4
        assert completed.stdout == ""

        error = json.loads(
            completed.stderr
        )

        assert (
            error[
                "exception_type"
            ]
            == "ClipboardTransportError"
        )

        assert (
            "getClipboardContents is not available"
            in error[
                "message"
            ]
        )


def test_task_paste_clipboard_read_failure_returns_four() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        completed = run_task_paste_process(
            temp_root=temp_root,
            clipboard_text="unused",
            mode="read_failure",
        )

        assert completed.returncode == 4
        assert completed.stdout == ""

        error = json.loads(
            completed.stderr
        )

        assert (
            error[
                "exception_type"
            ]
            == "ClipboardTransportError"
        )

        assert (
            "Unable to read clipboard text"
            in error[
                "message"
            ]
        )



def test_task_paste_return_success_writes_proof_package() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(temp_dir)

        repository_root, head = (
            task_tests.create_clean_git_repository(
                temp_root
            )
        )

        task_spec = (
            task_tests.build_target_task_spec(
                repository_root,
                head,
            )
        )

        task_spec["edit"]["patch"] = (
            task_tests.build_example_patch()
        )

        task_tests.configure_acceptance_command(
            task_spec,
            python_code="print('return-success')",
        )

        completed = run_task_paste_process(
            temp_root=temp_root,
            clipboard_text=json.dumps(task_spec),
            return_mode=True,
        )

        assert completed.returncode == 0
        assert completed.stderr == ""

        summary = json.loads(completed.stdout)

        assert summary["record_type"] == "task_cli_result"
        assert summary["terminal_outcome"] == "DONE_SUCCESS"
        assert summary["task_success"] is True

        return_file = (
            temp_root
            / "clipboard-return.txt"
        )

        assert return_file.is_file()

        return_text = return_file.read_text(
            encoding="utf-8"
        )

        assert "# Linux AI Workbench Task Result" in return_text
        assert "## Execution summary" in return_text
        assert "## Proof digest" in return_text
        assert str(task_spec["task_id"]) in return_text
        assert "DONE_SUCCESS" in return_text
        assert str(summary["report_path"]) in return_text
        assert str(summary["digest_path"]) in return_text


def test_task_paste_return_acceptance_failure_writes_proof_package() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(temp_dir)

        repository_root, head = (
            task_tests.create_clean_git_repository(
                temp_root
            )
        )

        task_spec = (
            task_tests.build_target_task_spec(
                repository_root,
                head,
            )
        )

        task_spec["edit"]["patch"] = (
            task_tests.build_example_patch()
        )

        task_tests.configure_acceptance_command(
            task_spec,
            python_code="raise SystemExit(7)",
            expected_exit_code=0,
        )

        completed = run_task_paste_process(
            temp_root=temp_root,
            clipboard_text=json.dumps(task_spec),
            return_mode=True,
        )

        assert completed.returncode == 1
        assert completed.stderr == ""

        summary = json.loads(completed.stdout)

        assert summary["record_type"] == "task_cli_result"
        assert (
            summary["terminal_outcome"]
            == "ACCEPTANCE_FAILED"
        )
        assert summary["task_success"] is False

        return_file = (
            temp_root
            / "clipboard-return.txt"
        )

        assert return_file.is_file()

        return_text = return_file.read_text(
            encoding="utf-8"
        )

        assert str(task_spec["task_id"]) in return_text
        assert "ACCEPTANCE_FAILED" in return_text
        assert "## Proof digest" in return_text



def test_task_paste_return_invalid_input_writes_diagnostic_package() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        return_file = (
            temp_root
            / "clipboard-return.txt"
        )

        raw_invalid_input = "{invalid-json"

        completed = run_task_paste_process(
            temp_root=temp_root,
            clipboard_text=raw_invalid_input,
            return_mode=True,
        )

        assert completed.returncode == 2
        assert completed.stdout == ""

        error = json.loads(
            completed.stderr
        )

        assert (
            error[
                "record_type"
            ]
            == "task_cli_error"
        )

        assert (
            error[
                "error_category"
            ]
            == "invalid_input"
        )

        assert return_file.is_file()

        return_text = return_file.read_text(
            encoding="utf-8"
        )

        assert (
            "# Linux AI Workbench Task Diagnostic"
            in return_text
        )

        assert "## Execution summary" in return_text
        assert "- Exit code: `2`" in return_text
        assert (
            "- Error category: `invalid_input`"
            in return_text
        )

        assert (
            str(
                error[
                    "exception_type"
                ]
            )
            in return_text
        )

        assert (
            str(
                error[
                    "message"
                ]
            )
            in return_text
        )

        assert raw_invalid_input not in return_text


def test_task_paste_return_policy_stop_writes_diagnostic_package() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        repository_root, head = (
            task_tests.create_clean_git_repository(
                temp_root
            )
        )

        task_spec = (
            task_tests.build_target_task_spec(
                repository_root,
                head,
            )
        )

        task_spec[
            "edit"
        ][
            "patch"
        ] = task_tests.build_example_patch()

        task_tests.configure_acceptance_command(
            task_spec,
            python_code=(
                "print('must-not-run')"
            ),
        )

        advance_head = subprocess.run(
            [
                "git",
                "commit",
                "--allow-empty",
                "-m",
                "Advance HEAD for policy-stop test",
            ],
            cwd=repository_root,
            text=True,
            capture_output=True,
            check=False,
        )

        assert advance_head.returncode == 0

        return_file = (
            temp_root
            / "clipboard-return.txt"
        )

        completed = run_task_paste_process(
            temp_root=temp_root,
            clipboard_text=json.dumps(
                task_spec
            ),
            return_mode=True,
        )

        assert completed.returncode == 3
        assert completed.stdout == ""

        error = json.loads(
            completed.stderr
        )

        assert (
            error[
                "record_type"
            ]
            == "task_cli_error"
        )

        assert (
            error[
                "error_category"
            ]
            == "policy_stop"
        )

        assert return_file.is_file()

        return_text = return_file.read_text(
            encoding="utf-8"
        )

        assert (
            "# Linux AI Workbench Task Diagnostic"
            in return_text
        )

        assert "## Execution summary" in return_text
        assert "- Exit code: `3`" in return_text
        assert (
            "- Error category: `policy_stop`"
            in return_text
        )

        assert (
            str(
                error[
                    "exception_type"
                ]
            )
            in return_text
        )

        assert (
            str(
                error[
                    "message"
                ]
            )
            in return_text
        )


def test_task_paste_return_missing_write_method_returns_four() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        repository_root, head = (
            task_tests.create_clean_git_repository(
                temp_root
            )
        )

        task_spec = (
            task_tests.build_target_task_spec(
                repository_root,
                head,
            )
        )

        task_spec[
            "edit"
        ][
            "patch"
        ] = task_tests.build_example_patch()

        task_tests.configure_acceptance_command(
            task_spec,
            python_code=(
                "print('must-not-run')"
            ),
        )

        completed = run_task_paste_process(
            temp_root=temp_root,
            clipboard_text=json.dumps(
                task_spec
            ),
            mode="missing_write_method",
            return_mode=True,
        )

        assert completed.returncode == 4
        assert completed.stdout == ""

        error = json.loads(
            completed.stderr
        )

        assert (
            error[
                "record_type"
            ]
            == "task_cli_error"
        )

        assert (
            error[
                "exception_type"
            ]
            == "ClipboardReturnTransportError"
        )

        assert (
            "setClipboardContents"
            in error[
                "message"
            ]
        )

        assert not (
            temp_root
            / "clipboard-return.txt"
        ).exists()


def test_task_paste_return_write_failure_preserves_runner_result() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        repository_root, head = (
            task_tests.create_clean_git_repository(
                temp_root
            )
        )

        task_spec = (
            task_tests.build_target_task_spec(
                repository_root,
                head,
            )
        )

        task_spec[
            "edit"
        ][
            "patch"
        ] = task_tests.build_example_patch()

        task_tests.configure_acceptance_command(
            task_spec,
            python_code=(
                "print('return-write-failure')"
            ),
        )

        completed = run_task_paste_process(
            temp_root=temp_root,
            clipboard_text=json.dumps(
                task_spec
            ),
            mode="write_failure",
            return_mode=True,
        )

        assert completed.returncode == 4

        summary = json.loads(
            completed.stdout
        )

        assert (
            summary[
                "record_type"
            ]
            == "task_cli_result"
        )

        assert (
            summary[
                "terminal_outcome"
            ]
            == "DONE_SUCCESS"
        )

        assert (
            summary[
                "task_success"
            ]
            is True
        )

        assert (
            summary[
                "report_generated"
            ]
            is True
        )

        error = json.loads(
            completed.stderr
        )

        assert (
            error[
                "record_type"
            ]
            == "task_cli_error"
        )

        assert (
            error[
                "exception_type"
            ]
            == "ClipboardReturnTransportError"
        )

        target_file = (
            repository_root
            / "example.txt"
        )

        assert (
            target_file.read_text(
                encoding="utf-8"
            )
            == "updated\n"
        )

        assert Path(
            summary[
                "report_path"
            ]
        ).is_file()

        assert Path(
            summary[
                "digest_path"
            ]
        ).is_file()

        assert not (
            temp_root
            / "clipboard-return.txt"
        ).exists()


def main() -> None:
    tests = [
        test_task_paste_success_returns_zero_and_artifacts,
        test_task_paste_acceptance_failure_returns_one,
        test_task_paste_invalid_json_returns_two_without_content_leak,
        test_task_paste_empty_clipboard_returns_two,
        test_task_paste_missing_qdbus_returns_four,
        test_task_paste_missing_klipper_service_returns_four,
        test_task_paste_missing_method_returns_four,
        test_task_paste_clipboard_read_failure_returns_four,
        test_task_paste_return_success_writes_proof_package,
        test_task_paste_return_acceptance_failure_writes_proof_package,
        test_task_paste_return_invalid_input_writes_diagnostic_package,
        test_task_paste_return_policy_stop_writes_diagnostic_package,
        test_task_paste_return_missing_write_method_returns_four,
        test_task_paste_return_write_failure_preserves_runner_result,
    ]

    for test in tests:
        test()

    print(
        "PASS: "
        f"{len(tests)}/{len(tests)} "
        "clipboard TaskSpec bridge behavioral tests passed."
    )


if __name__ == "__main__":
    main()
