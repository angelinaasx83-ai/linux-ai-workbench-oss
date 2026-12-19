#!/usr/bin/env python3

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import ai_task_runner as task_runner


PROJECT_ROOT = (
    Path(__file__)
    .resolve()
    .parent
    .parent
)


def run_git(
    repository_root: Path,
    *args: str,
) -> str:
    completed = subprocess.run(
        [
            "git",
            "-C",
            str(repository_root),
            *args,
        ],
        text=True,
        capture_output=True,
        check=True,
    )

    return completed.stdout.strip()


def create_clean_git_repository(
    root: Path,
) -> tuple[Path, str]:
    repository_root = (
        root
        / "repository"
    )

    repository_root.mkdir()

    subprocess.run(
        [
            "git",
            "-C",
            str(repository_root),
            "init",
            "-q",
        ],
        check=True,
    )

    subprocess.run(
        [
            "git",
            "-C",
            str(repository_root),
            "config",
            "user.name",
            "Linux AI Workbench Test",
        ],
        check=True,
    )

    subprocess.run(
        [
            "git",
            "-C",
            str(repository_root),
            "config",
            "user.email",
            "workbench-test@example.invalid",
        ],
        check=True,
    )

    (
        repository_root
        / "example.txt"
    ).write_text(
        "old\n",
        encoding="utf-8",
    )

    subprocess.run(
        [
            "git",
            "-C",
            str(repository_root),
            "add",
            "--",
            "example.txt",
        ],
        check=True,
    )

    subprocess.run(
        [
            "git",
            "-C",
            str(repository_root),
            "commit",
            "-q",
            "-m",
            "Create test baseline",
        ],
        check=True,
    )

    head = run_git(
        repository_root,
        "rev-parse",
        "HEAD",
    )

    return (
        repository_root,
        head,
    )


def write_fake_qdbus(
    fake_bin: Path,
) -> None:
    fake_qdbus = (
        fake_bin
        / "qdbus"
    )

    fake_qdbus.write_text(
        r'''#!/usr/bin/env python3
import os
import sys
from pathlib import Path


args = sys.argv[1:]

mode = os.environ.get(
    "FAKE_QDBUS_MODE",
    "success",
)

clipboard_input = Path(
    os.environ[
        "FAKE_CLIPBOARD_INPUT"
    ]
)

clipboard_output = Path(
    os.environ[
        "FAKE_CLIPBOARD_OUTPUT"
    ]
)


if not args:
    if mode == "missing_service":
        print(
            "org.example.unrelated"
        )
    else:
        print(
            "org.kde.klipper"
        )

    raise SystemExit(0)


if args == [
    "org.kde.klipper",
    "/klipper",
]:
    if mode != "missing_read_method":
        print(
            "org.kde.klipper.klipper."
            "getClipboardContents"
        )

    if mode != "missing_write_method":
        print(
            "org.kde.klipper.klipper."
            "setClipboardContents(QString s)"
        )

    raise SystemExit(0)


if args == [
    "org.kde.klipper",
    "/klipper",
    (
        "org.kde.klipper.klipper."
        "getClipboardContents"
    ),
]:
    if mode == "read_failure":
        raise SystemExit(1)

    sys.stdout.write(
        clipboard_input.read_text(
            encoding="utf-8"
        )
    )

    raise SystemExit(0)


if (
    len(args) == 4
    and args[:3] == [
        "org.kde.klipper",
        "/klipper",
        (
            "org.kde.klipper.klipper."
            "setClipboardContents"
        ),
    ]
):
    if mode == "write_failure":
        raise SystemExit(1)

    clipboard_output.write_text(
        args[3],
        encoding="utf-8",
    )

    raise SystemExit(0)


raise SystemExit(1)
''',
        encoding="utf-8",
    )

    fake_qdbus.chmod(
        0o755
    )



ORIGINAL_OUTPUT_SENTINEL = (
    "ORIGINAL OUTPUT SENTINEL"
)


def build_valid_intent(
    repository_root: Path,
) -> dict[str, object]:
    return {
        "task_id": (
            "T-BUILD-PASTE-FAILURE-001"
        ),
        "goal": (
            "Replace exact text and "
            "verify the result."
        ),
        "repository_root": str(
            repository_root.resolve()
        ),
        "target_file": (
            "example.txt"
        ),
        "edit": {
            "type": (
                "exact_text_replace"
            ),
            "old_text": (
                "old\n"
            ),
            "new_text": (
                "new\n"
            ),
        },
        "acceptance_argv": [
            "python3",
            "-c",
            (
                "from pathlib import Path; "
                "raise SystemExit("
                "0 if Path('example.txt')."
                "read_text(encoding='utf-8') "
                "== 'new\\n' else 1"
                ")"
            ),
        ],
    }


def run_build_paste_with_fake_qdbus(
    temp_root: Path,
    clipboard_text: str,
    *,
    mode: str = "success",
) -> tuple[
    subprocess.CompletedProcess[str],
    Path,
]:
    clipboard_input = (
        temp_root
        / "clipboard-input.txt"
    )

    clipboard_output = (
        temp_root
        / "clipboard-output.txt"
    )

    fake_bin = (
        temp_root
        / "bin"
    )

    fake_bin.mkdir()

    write_fake_qdbus(
        fake_bin
    )

    clipboard_input.write_text(
        clipboard_text,
        encoding="utf-8",
    )

    clipboard_output.write_text(
        ORIGINAL_OUTPUT_SENTINEL,
        encoding="utf-8",
    )

    environment = (
        os.environ.copy()
    )

    environment["PATH"] = (
        str(fake_bin)
        + os.pathsep
        + environment.get(
            "PATH",
            "",
        )
    )

    environment[
        "FAKE_CLIPBOARD_INPUT"
    ] = str(
        clipboard_input
    )

    environment[
        "FAKE_CLIPBOARD_OUTPUT"
    ] = str(
        clipboard_output
    )

    environment[
        "FAKE_QDBUS_MODE"
    ] = mode

    completed = subprocess.run(
        [
            str(
                PROJECT_ROOT
                / "ai"
            ),
            "task",
            "build-paste",
        ],
        cwd=PROJECT_ROOT,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
    )

    return (
        completed,
        clipboard_output,
    )


def assert_transport_error(
    completed: subprocess.CompletedProcess[str],
    exception_type: str,
) -> None:
    assert (
        completed.returncode
        == 4
    )

    assert completed.stdout == ""

    error = json.loads(
        completed.stderr
    )

    assert (
        error["record_type"]
        == "task_cli_error"
    )

    assert (
        error["exception_type"]
        == exception_type
    )


def test_task_build_paste_invalid_intent_returns_two_and_preserves_clipboard() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        completed, clipboard_output = (
            run_build_paste_with_fake_qdbus(
                temp_root,
                "{",
            )
        )

        assert (
            completed.returncode
            == 2
        )

        assert completed.stdout == ""

        error = json.loads(
            completed.stderr
        )

        assert (
            error["record_type"]
            == "task_cli_error"
        )

        assert (
            clipboard_output.read_text(
                encoding="utf-8"
            )
            == ORIGINAL_OUTPUT_SENTINEL
        )


def test_task_build_paste_missing_qdbus_returns_four() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        fake_bin = (
            temp_root
            / "bin"
        )

        fake_bin.mkdir()

        for command_name in (
            "bash",
            "dirname",
            "python3",
        ):
            command_path = shutil.which(
                command_name
            )

            assert (
                command_path is not None
            )

            (
                fake_bin
                / command_name
            ).symlink_to(
                command_path
            )

        environment = (
            os.environ.copy()
        )

        environment["PATH"] = str(
            fake_bin
        )

        completed = subprocess.run(
            [
                str(
                    PROJECT_ROOT
                    / "ai"
                ),
                "task",
                "build-paste",
            ],
            cwd=PROJECT_ROOT,
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )

        assert_transport_error(
            completed,
            "ClipboardTransportError",
        )


def test_task_build_paste_missing_service_returns_four() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        completed, clipboard_output = (
            run_build_paste_with_fake_qdbus(
                Path(temp_dir),
                "{}",
                mode="missing_service",
            )
        )

        assert_transport_error(
            completed,
            "ClipboardTransportError",
        )

        assert (
            clipboard_output.read_text(
                encoding="utf-8"
            )
            == ORIGINAL_OUTPUT_SENTINEL
        )


def test_task_build_paste_missing_read_method_returns_four() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        completed, clipboard_output = (
            run_build_paste_with_fake_qdbus(
                Path(temp_dir),
                "{}",
                mode="missing_read_method",
            )
        )

        assert_transport_error(
            completed,
            "ClipboardTransportError",
        )

        assert (
            clipboard_output.read_text(
                encoding="utf-8"
            )
            == ORIGINAL_OUTPUT_SENTINEL
        )


def test_task_build_paste_missing_write_method_returns_four() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        completed, clipboard_output = (
            run_build_paste_with_fake_qdbus(
                Path(temp_dir),
                "{}",
                mode="missing_write_method",
            )
        )

        assert_transport_error(
            completed,
            "ClipboardReturnTransportError",
        )

        assert (
            clipboard_output.read_text(
                encoding="utf-8"
            )
            == ORIGINAL_OUTPUT_SENTINEL
        )


def test_task_build_paste_clipboard_read_failure_returns_four() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        completed, clipboard_output = (
            run_build_paste_with_fake_qdbus(
                Path(temp_dir),
                "{}",
                mode="read_failure",
            )
        )

        assert_transport_error(
            completed,
            "ClipboardTransportError",
        )

        assert (
            clipboard_output.read_text(
                encoding="utf-8"
            )
            == ORIGINAL_OUTPUT_SENTINEL
        )


def test_task_build_paste_clipboard_write_failure_returns_four() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        repository_root, _ = (
            create_clean_git_repository(
                temp_root
            )
        )

        intent = build_valid_intent(
            repository_root
        )

        completed, clipboard_output = (
            run_build_paste_with_fake_qdbus(
                temp_root,
                json.dumps(
                    intent,
                    ensure_ascii=False,
                ),
                mode="write_failure",
            )
        )

        assert_transport_error(
            completed,
            "ClipboardReturnTransportError",
        )

        assert (
            clipboard_output.read_text(
                encoding="utf-8"
            )
            == ORIGINAL_OUTPUT_SENTINEL
        )

        assert (
            (
                repository_root
                / "example.txt"
            ).read_text(
                encoding="utf-8"
            )
            == "old\n"
        )

        assert not (
            repository_root
            / ".workbench"
        ).exists()


def test_ai_help_lists_task_build_paste_command() -> None:
    completed = subprocess.run(
        [
            str(
                PROJECT_ROOT
                / "ai"
            ),
            "help",
        ],
        cwd=PROJECT_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )

    assert (
        completed.returncode
        == 0
    )

    assert completed.stderr == ""

    assert (
        "./ai task build-paste"
        in completed.stdout
    )


def test_task_build_paste_builds_canonical_spec_without_execution() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        (
            repository_root,
            head,
        ) = create_clean_git_repository(
            temp_root
        )

        clipboard_input = (
            temp_root
            / "clipboard-input.txt"
        )

        clipboard_output = (
            temp_root
            / "clipboard-output.txt"
        )

        fake_bin = (
            temp_root
            / "bin"
        )

        fake_bin.mkdir()

        write_fake_qdbus(
            fake_bin
        )

        intent = {
            "task_id": (
                "T-BUILD-PASTE-001"
            ),
            "goal": (
                "Replace exact text and "
                "verify the result."
            ),
            "repository_root": str(
                repository_root.resolve()
            ),
            "target_file": (
                "example.txt"
            ),
            "edit": {
                "type": (
                    "exact_text_replace"
                ),
                "old_text": (
                    "old\n"
                ),
                "new_text": (
                    "new\n"
                ),
            },
            "acceptance_argv": [
                "python3",
                "-c",
                (
                    "from pathlib import Path; "
                    "raise SystemExit("
                    "0 if Path('example.txt')."
                    "read_text(encoding='utf-8') "
                    "== 'new\\n' else 1"
                    ")"
                ),
            ],
        }

        clipboard_input.write_text(
            json.dumps(
                intent,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )

        clipboard_output.write_text(
            "ORIGINAL OUTPUT SENTINEL",
            encoding="utf-8",
        )

        target_path = (
            repository_root
            / "example.txt"
        )

        target_before = (
            target_path.read_text(
                encoding="utf-8"
            )
        )

        workbench_head_before = run_git(
            PROJECT_ROOT,
            "rev-parse",
            "HEAD",
        )

        workbench_status_before = run_git(
            PROJECT_ROOT,
            "status",
            "--porcelain=v1",
        )

        environment = (
            os.environ.copy()
        )

        environment["PATH"] = (
            str(fake_bin)
            + os.pathsep
            + environment.get(
                "PATH",
                "",
            )
        )

        environment[
            "FAKE_CLIPBOARD_INPUT"
        ] = str(
            clipboard_input
        )

        environment[
            "FAKE_CLIPBOARD_OUTPUT"
        ] = str(
            clipboard_output
        )

        completed = subprocess.run(
            [
                str(
                    PROJECT_ROOT
                    / "ai"
                ),
                "task",
                "build-paste",
            ],
            cwd=PROJECT_ROOT,
            env=environment,
            text=True,
            capture_output=True,
            check=False,
        )

        assert (
            completed.returncode
            == 0
        ), completed.stderr

        assert (
            completed.stdout
            == (
                "TASK BUILD PASTE: "
                "SUCCESS\n"
            )
        )

        assert (
            completed.stderr
            == ""
        )

        task_spec = json.loads(
            clipboard_output.read_text(
                encoding="utf-8"
            )
        )

        task_runner.validate_task_spec_contract(
            task_spec
        )

        assert (
            task_spec[
                "task_id"
            ]
            == "T-BUILD-PASTE-001"
        )

        assert (
            Path(
                task_spec[
                    "repository"
                ][
                    "root"
                ]
            ).resolve()
            == repository_root.resolve()
        )

        assert (
            task_spec[
                "repository"
            ][
                "created_from_head"
            ]
            == head
        )

        assert (
            task_spec[
                "target_file"
            ]
            == "example.txt"
        )

        assert (
            task_spec["edit"]
            == intent["edit"]
        )

        assert (
            target_path.read_text(
                encoding="utf-8"
            )
            == target_before
        )

        assert (
            run_git(
                repository_root,
                "rev-parse",
                "HEAD",
            )
            == head
        )

        assert not (
            repository_root
            / ".workbench"
        ).exists()

        assert (
            run_git(
                PROJECT_ROOT,
                "rev-parse",
                "HEAD",
            )
            == workbench_head_before
        )

        assert (
            run_git(
                PROJECT_ROOT,
                "status",
                "--porcelain=v1",
            )
            == workbench_status_before
        )


def main() -> None:
    tests = [
        test_ai_help_lists_task_build_paste_command,
        test_task_build_paste_builds_canonical_spec_without_execution,
        test_task_build_paste_invalid_intent_returns_two_and_preserves_clipboard,
        test_task_build_paste_missing_qdbus_returns_four,
        test_task_build_paste_missing_service_returns_four,
        test_task_build_paste_missing_read_method_returns_four,
        test_task_build_paste_missing_write_method_returns_four,
        test_task_build_paste_clipboard_read_failure_returns_four,
        test_task_build_paste_clipboard_write_failure_returns_four,
    ]

    for test in tests:
        test()

    print(
        "PASS: "
        f"{len(tests)}/{len(tests)} "
        "clipboard bounded-intent build "
        "bridge behavioral tests passed."
    )


if __name__ == "__main__":
    main()
