#!/usr/bin/env python3

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any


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


def run_ai(
    *arguments: str,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            str(AI_ENTRYPOINT),
            *arguments,
        ],
        cwd=PROJECT_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def run_git(
    repository_root: Path,
    *arguments: str,
) -> str:
    result = subprocess.run(
        [
            "git",
            *arguments,
        ],
        cwd=repository_root,
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode == 0, (
        f"Git command failed: git {' '.join(arguments)}\n"
        f"stdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )

    return result.stdout.strip()


def create_clean_git_repository(
    parent: Path,
) -> tuple[Path, Path, str]:
    repository_root = parent / "repository"
    repository_root.mkdir()

    subprocess.run(
        [
            "git",
            "init",
            "-q",
        ],
        cwd=repository_root,
        check=True,
    )

    subprocess.run(
        [
            "git",
            "config",
            "user.email",
            "workbench-test@example.invalid",
        ],
        cwd=repository_root,
        check=True,
    )

    subprocess.run(
        [
            "git",
            "config",
            "user.name",
            "Linux AI Workbench Test",
        ],
        cwd=repository_root,
        check=True,
    )

    target_file = repository_root / "target.txt"
    target_file.write_text(
        "old\n",
        encoding="utf-8",
    )

    subprocess.run(
        [
            "git",
            "add",
            "target.txt",
        ],
        cwd=repository_root,
        check=True,
    )

    subprocess.run(
        [
            "git",
            "commit",
            "-q",
            "-m",
            "Initial target",
        ],
        cwd=repository_root,
        check=True,
    )

    head = run_git(
        repository_root,
        "rev-parse",
        "HEAD",
    )

    return repository_root, target_file, head


def build_exact_text_intent(
    repository_root: Path,
    target_file: Path,
    *,
    task_id: str,
    new_text: str,
    acceptance_argv: list[str],
) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "goal": (
            "Exercise the clipboard bounded intent "
            "execution bridge."
        ),
        "repository_root": str(repository_root),
        "target_file": "target.txt",
        "edit": {
            "type": "exact_text_replace",
            "old_text": "old\n",
            "new_text": new_text,
        },
        "acceptance_argv": acceptance_argv,
    }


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


def run_execute_paste_with_fake_qdbus(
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

    fake_bin.mkdir(
        exist_ok=True
    )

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

    completed = run_ai(
        "task",
        "execute-paste",
        env=environment,
    )

    return (
        completed,
        clipboard_output,
    )


def assert_transport_error(
    completed: subprocess.CompletedProcess[str],
    exception_type: str,
) -> None:
    assert completed.returncode == 4, (
        f"Expected transport exit 4, got "
        f"{completed.returncode}.\n"
        f"stdout:\n{completed.stdout}\n"
        f"stderr:\n{completed.stderr}"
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


def assert_clipboard_not_written(
    clipboard_output: Path,
) -> None:
    assert (
        clipboard_output.read_text(
            encoding="utf-8"
        )
        == ORIGINAL_OUTPUT_SENTINEL
    ), (
        "execute-paste must not write to the clipboard "
        "in this minimal milestone; --return is out of "
        "scope for this bridge."
    )


# ---------------------------------------------------------------------------
# 1. Help contract
# ---------------------------------------------------------------------------

def test_ai_help_lists_task_execute_paste_command() -> None:
    completed = run_ai(
        "help",
    )

    assert completed.returncode == 0
    assert completed.stderr == ""

    assert (
        "./ai task execute-paste"
        in completed.stdout
    )


# ---------------------------------------------------------------------------
# 2-5. Clipboard transport failures -> exit 4
# ---------------------------------------------------------------------------

def test_task_execute_paste_missing_qdbus_returns_four() -> None:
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

        completed = run_ai(
            "task",
            "execute-paste",
            env=environment,
        )

        assert_transport_error(
            completed,
            "ClipboardTransportError",
        )


def test_task_execute_paste_missing_service_returns_four() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        completed, clipboard_output = (
            run_execute_paste_with_fake_qdbus(
                Path(temp_dir),
                "{}",
                mode="missing_service",
            )
        )

        assert_transport_error(
            completed,
            "ClipboardTransportError",
        )

        assert_clipboard_not_written(
            clipboard_output
        )


def test_task_execute_paste_missing_read_method_returns_four() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        completed, clipboard_output = (
            run_execute_paste_with_fake_qdbus(
                Path(temp_dir),
                "{}",
                mode="missing_read_method",
            )
        )

        assert_transport_error(
            completed,
            "ClipboardTransportError",
        )

        assert_clipboard_not_written(
            clipboard_output
        )


def test_task_execute_paste_clipboard_read_failure_returns_four() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        completed, clipboard_output = (
            run_execute_paste_with_fake_qdbus(
                Path(temp_dir),
                "{}",
                mode="read_failure",
            )
        )

        assert_transport_error(
            completed,
            "ClipboardTransportError",
        )

        assert_clipboard_not_written(
            clipboard_output
        )


# ---------------------------------------------------------------------------
# 6. Invalid bounded intent -> exit 2
# ---------------------------------------------------------------------------

def test_task_execute_paste_invalid_intent_returns_two_and_preserves_repository() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        (
            repository_root,
            target_file,
            head,
        ) = create_clean_git_repository(
            temp_root
        )

        completed, clipboard_output = (
            run_execute_paste_with_fake_qdbus(
                temp_root,
                "{",
            )
        )

        assert completed.returncode == 2, (
            "Expected invalid-input exit 2, got "
            f"{completed.returncode}.\n"
            f"stdout:\n{completed.stdout}\n"
            f"stderr:\n{completed.stderr}"
        )

        assert completed.stdout == ""

        error = json.loads(
            completed.stderr
        )

        assert (
            error["record_type"]
            == "task_cli_error"
        )

        assert_clipboard_not_written(
            clipboard_output
        )

        assert (
            run_git(
                repository_root,
                "rev-parse",
                "HEAD",
            )
            == head
        )

        assert (
            target_file.read_text(
                encoding="utf-8",
            )
            == "old\n"
        )

        assert not (
            repository_root
            / ".workbench"
        ).exists()


# ---------------------------------------------------------------------------
# 7. Real success -> exit 0 / DONE_SUCCESS
# ---------------------------------------------------------------------------

def test_task_execute_paste_success_executes_real_task() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        (
            repository_root,
            target_file,
            head_before,
        ) = create_clean_git_repository(
            temp_root
        )

        task_id = "T-EXECUTE-PASTE-SUCCESS-001"

        intent = build_exact_text_intent(
            repository_root,
            target_file,
            task_id=task_id,
            new_text="new\n",
            acceptance_argv=[
                "python3",
                "-c",
                (
                    "from pathlib import Path; "
                    "raise SystemExit("
                    "0 if Path('target.txt')."
                    "read_text(encoding='utf-8') "
                    "== 'new\\n' else 1"
                    ")"
                ),
            ],
        )

        completed, clipboard_output = (
            run_execute_paste_with_fake_qdbus(
                temp_root,
                json.dumps(
                    intent,
                    ensure_ascii=False,
                ),
            )
        )

        assert completed.stderr == "", (
            "Expected no stderr on success.\n"
            f"stderr:\n{completed.stderr}"
        )

        assert completed.returncode == 0, (
            "Expected DONE_SUCCESS exit 0, got "
            f"{completed.returncode}.\n"
            f"stdout:\n{completed.stdout}\n"
            f"stderr:\n{completed.stderr}"
        )

        summary = json.loads(
            completed.stdout
        )

        assert (
            summary["record_type"]
            == "task_cli_result"
        )

        assert (
            summary["task_id"]
            == task_id
        )

        assert (
            summary["terminal_outcome"]
            == "DONE_SUCCESS"
        )

        assert (
            summary["task_success"]
            is True
        )

        assert (
            target_file.read_text(
                encoding="utf-8",
            )
            == "new\n"
        )

        capsule = (
            repository_root
            / ".workbench"
            / "tasks"
            / task_id
        )

        assert (capsule / "report.json").is_file()
        assert (capsule / "digest.md").is_file()
        assert (capsule / "journal.jsonl").is_file()
        assert (capsule / "state.json").is_file()

        assert_clipboard_not_written(
            clipboard_output
        )

        assert (
            run_git(
                repository_root,
                "rev-parse",
                "HEAD",
            )
            == head_before
        )


# ---------------------------------------------------------------------------
# 8. Acceptance failure -> exit 1 / ACCEPTANCE_FAILED
# ---------------------------------------------------------------------------

def test_task_execute_paste_acceptance_failed_returns_one() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        (
            repository_root,
            target_file,
            head_before,
        ) = create_clean_git_repository(
            temp_root
        )

        task_id = "T-EXECUTE-PASTE-ACCEPTANCE-FAILED-001"

        intent = build_exact_text_intent(
            repository_root,
            target_file,
            task_id=task_id,
            new_text="new\n",
            acceptance_argv=[
                "python3",
                "-c",
                "raise SystemExit(1)",
            ],
        )

        completed, clipboard_output = (
            run_execute_paste_with_fake_qdbus(
                temp_root,
                json.dumps(
                    intent,
                    ensure_ascii=False,
                ),
            )
        )

        assert completed.returncode == 1, (
            "Expected ACCEPTANCE_FAILED exit 1, got "
            f"{completed.returncode}.\n"
            f"stdout:\n{completed.stdout}\n"
            f"stderr:\n{completed.stderr}"
        )

        summary = json.loads(
            completed.stdout
        )

        assert (
            summary["record_type"]
            == "task_cli_result"
        )

        assert (
            summary["terminal_outcome"]
            == "ACCEPTANCE_FAILED"
        )

        assert (
            summary["task_success"]
            is False
        )

        assert_clipboard_not_written(
            clipboard_output
        )

        assert (
            run_git(
                repository_root,
                "rev-parse",
                "HEAD",
            )
            == head_before
        )


# ---------------------------------------------------------------------------
# 9. Policy stop -> exit 3 / POLICY_STOP
# ---------------------------------------------------------------------------

def test_task_execute_paste_policy_stop_returns_three() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        (
            repository_root,
            target_file,
            head,
        ) = create_clean_git_repository(
            temp_root
        )

        task_id = "T-EXECUTE-PASTE-POLICY-STOP-001"

        over_budget_text = "".join(
            f"line-{index}\n"
            for index in range(41)
        )

        intent = build_exact_text_intent(
            repository_root,
            target_file,
            task_id=task_id,
            new_text=over_budget_text,
            acceptance_argv=[
                "python3",
                "-c",
                "raise SystemExit(0)",
            ],
        )

        completed, clipboard_output = (
            run_execute_paste_with_fake_qdbus(
                temp_root,
                json.dumps(
                    intent,
                    ensure_ascii=False,
                ),
            )
        )

        assert completed.returncode == 3, (
            "Expected task execute-paste to preserve "
            "POLICY_STOP exit 3, got "
            f"{completed.returncode}.\n"
            f"stdout:\n{completed.stdout}\n"
            f"stderr:\n{completed.stderr}"
        )

        assert (
            "POLICY_STOP" in completed.stderr
            or "PatchBudgetError" in completed.stderr
        ), (
            "Expected structured policy-stop diagnostic "
            "on stderr.\n"
            f"Actual stderr:\n{completed.stderr}"
        )

        assert (
            target_file.read_text(
                encoding="utf-8",
            )
            == "old\n"
        )

        assert (
            run_git(
                repository_root,
                "rev-parse",
                "HEAD",
            )
            == head
        )

        assert_clipboard_not_written(
            clipboard_output
        )



# ---------------------------------------------------------------------------
# 10-15. execute-paste --return contract
# ---------------------------------------------------------------------------

def run_execute_paste_return_with_fake_qdbus(
    temp_root: Path,
    clipboard_text: str,
    *,
    mode: str = "normal",
) -> tuple[
    subprocess.CompletedProcess[str],
    Path,
]:
    fake_bin = (
        temp_root
        / "return-fake-bin"
    )

    fake_bin.mkdir(
        exist_ok=True
    )

    clipboard_input = (
        temp_root
        / "return-clipboard-input.txt"
    )

    clipboard_output = (
        temp_root
        / "return-clipboard-output.txt"
    )

    clipboard_input.write_text(
        clipboard_text,
        encoding="utf-8",
    )

    clipboard_output.write_text(
        ORIGINAL_OUTPUT_SENTINEL,
        encoding="utf-8",
    )

    fake_qdbus = (
        fake_bin
        / "qdbus"
    )

    fake_qdbus.write_text(
        """#!/usr/bin/env python3
from pathlib import Path
import os
import sys


mode = os.environ.get(
    "WORKBENCH_RETURN_TEST_QDBUS_MODE",
    "normal",
)

clipboard_input = Path(
    os.environ[
        "WORKBENCH_RETURN_TEST_CLIPBOARD_INPUT"
    ]
)

clipboard_output = Path(
    os.environ[
        "WORKBENCH_RETURN_TEST_CLIPBOARD_OUTPUT"
    ]
)

args = sys.argv[1:]


if not args:
    print("org.kde.klipper")
    raise SystemExit(0)


if args == [
    "org.kde.klipper",
    "/klipper",
]:
    print(
        "QString "
        "org.kde.klipper.klipper."
        "getClipboardContents()"
    )

    if mode != "missing_write_method":
        print(
            "void "
            "org.kde.klipper.klipper."
            "setClipboardContents(QString)"
        )

    raise SystemExit(0)


if (
    len(args) >= 3
    and args[2].endswith(
        "getClipboardContents"
    )
):
    clipboard_text = (
        clipboard_input.read_text(
            encoding="utf-8"
        )
    )

    print(
        clipboard_text,
        end="\\n",
    )

    raise SystemExit(0)


if (
    len(args) >= 3
    and args[2].endswith(
        "setClipboardContents"
    )
):
    if mode == "write_failure":
        raise SystemExit(1)

    return_text = (
        args[3]
        if len(args) >= 4
        else ""
    )

    clipboard_output.write_text(
        return_text,
        encoding="utf-8",
    )

    raise SystemExit(0)


raise SystemExit(1)
""",
        encoding="utf-8",
    )

    fake_qdbus.chmod(
        0o755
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
        "WORKBENCH_RETURN_TEST_QDBUS_MODE"
    ] = mode

    environment[
        "WORKBENCH_RETURN_TEST_CLIPBOARD_INPUT"
    ] = str(
        clipboard_input
    )

    environment[
        "WORKBENCH_RETURN_TEST_CLIPBOARD_OUTPUT"
    ] = str(
        clipboard_output
    )

    project_root = (
        Path(__file__)
        .resolve()
        .parent
        .parent
    )

    completed = subprocess.run(
        [
            str(
                project_root
                / "ai"
            ),
            "task",
            "execute-paste",
            "--return",
        ],
        cwd=project_root,
        text=True,
        capture_output=True,
        env=environment,
        check=False,
    )

    return (
        completed,
        clipboard_output,
    )


def assert_execute_paste_return_transport_error(
    completed: subprocess.CompletedProcess[str],
) -> dict[str, object]:
    assert completed.returncode == 4

    error = json.loads(
        completed.stderr
    )

    assert (
        error["record_type"]
        == "task_cli_error"
    )

    assert (
        error["exception_type"]
        == "ClipboardReturnTransportError"
    )

    return error


def test_task_execute_paste_return_success_writes_proof_package() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        (
            repository_root,
            target_file,
            head_before,
        ) = create_clean_git_repository(
            temp_root
        )

        task_id = (
            "T-EXECUTE-PASTE-RETURN-SUCCESS-001"
        )

        intent = build_exact_text_intent(
            repository_root,
            target_file,
            task_id=task_id,
            new_text="new\n",
            acceptance_argv=[
                "python3",
                "-c",
                (
                    "from pathlib import Path; "
                    "raise SystemExit("
                    "0 if Path('target.txt')."
                    "read_text(encoding='utf-8') "
                    "== 'new\\n' else 1"
                    ")"
                ),
            ],
        )

        (
            completed,
            clipboard_output,
        ) = run_execute_paste_return_with_fake_qdbus(
            temp_root,
            json.dumps(
                intent,
                ensure_ascii=False,
            ),
        )

        assert completed.returncode == 0
        assert completed.stderr == ""

        summary = json.loads(
            completed.stdout
        )

        assert (
            summary["terminal_outcome"]
            == "DONE_SUCCESS"
        )

        assert (
            summary["task_success"]
            is True
        )

        return_text = (
            clipboard_output.read_text(
                encoding="utf-8"
            )
        )

        assert (
            "# Linux AI Workbench Task Result"
            in return_text
        )

        assert (
            f"- Task ID: `{task_id}`"
            in return_text
        )

        assert (
            "- Terminal outcome: `DONE_SUCCESS`"
            in return_text
        )

        assert (
            "## Proof digest"
            in return_text
        )

        assert (
            target_file.read_text(
                encoding="utf-8"
            )
            == "new\n"
        )

        assert (
            run_git(
                repository_root,
                "rev-parse",
                "HEAD",
            )
            == head_before
        )


def test_task_execute_paste_return_acceptance_failure_writes_proof_package() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        (
            repository_root,
            target_file,
            head_before,
        ) = create_clean_git_repository(
            temp_root
        )

        task_id = (
            "T-EXECUTE-PASTE-RETURN-ACCEPTANCE-001"
        )

        intent = build_exact_text_intent(
            repository_root,
            target_file,
            task_id=task_id,
            new_text="new\n",
            acceptance_argv=[
                "python3",
                "-c",
                "raise SystemExit(1)",
            ],
        )

        (
            completed,
            clipboard_output,
        ) = run_execute_paste_return_with_fake_qdbus(
            temp_root,
            json.dumps(
                intent,
                ensure_ascii=False,
            ),
        )

        assert completed.returncode == 1
        assert completed.stderr == ""

        summary = json.loads(
            completed.stdout
        )

        assert (
            summary["terminal_outcome"]
            == "ACCEPTANCE_FAILED"
        )

        assert (
            summary["task_success"]
            is False
        )

        return_text = (
            clipboard_output.read_text(
                encoding="utf-8"
            )
        )

        assert (
            "# Linux AI Workbench Task Result"
            in return_text
        )

        assert (
            f"- Task ID: `{task_id}`"
            in return_text
        )

        assert (
            "- Terminal outcome: `ACCEPTANCE_FAILED`"
            in return_text
        )

        assert (
            "## Proof digest"
            in return_text
        )

        assert (
            run_git(
                repository_root,
                "rev-parse",
                "HEAD",
            )
            == head_before
        )


def test_task_execute_paste_return_invalid_input_writes_diagnostic_package() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        (
            completed,
            clipboard_output,
        ) = run_execute_paste_return_with_fake_qdbus(
            temp_root,
            "{not-json",
        )

        assert completed.returncode == 2
        assert completed.stdout == ""

        error = json.loads(
            completed.stderr
        )

        assert (
            error["record_type"]
            == "task_cli_error"
        )

        return_text = (
            clipboard_output.read_text(
                encoding="utf-8"
            )
        )

        assert (
            "# Linux AI Workbench Task Diagnostic"
            in return_text
        )

        assert (
            "- Exit code: `2`"
            in return_text
        )

        assert (
            "## Diagnostic"
            in return_text
        )


def test_task_execute_paste_return_policy_stop_writes_diagnostic_package() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        (
            repository_root,
            target_file,
            head_before,
        ) = create_clean_git_repository(
            temp_root
        )

        task_id = (
            "T-EXECUTE-PASTE-RETURN-POLICY-001"
        )

        over_budget_text = "".join(
            f"line-{index:02d}\n"
            for index in range(50)
        )

        intent = build_exact_text_intent(
            repository_root,
            target_file,
            task_id=task_id,
            new_text=over_budget_text,
            acceptance_argv=[
                "python3",
                "-c",
                "print('must-not-run')",
            ],
        )

        (
            completed,
            clipboard_output,
        ) = run_execute_paste_return_with_fake_qdbus(
            temp_root,
            json.dumps(
                intent,
                ensure_ascii=False,
            ),
        )

        assert completed.returncode == 3
        assert completed.stdout == ""

        error = json.loads(
            completed.stderr
        )

        assert (
            error["record_type"]
            == "task_cli_error"
        )

        return_text = (
            clipboard_output.read_text(
                encoding="utf-8"
            )
        )

        assert (
            "# Linux AI Workbench Task Diagnostic"
            in return_text
        )

        assert (
            "- Exit code: `3`"
            in return_text
        )

        assert (
            "## Diagnostic"
            in return_text
        )

        assert (
            target_file.read_text(
                encoding="utf-8"
            )
            == "old\n"
        )

        assert (
            run_git(
                repository_root,
                "rev-parse",
                "HEAD",
            )
            == head_before
        )


def test_task_execute_paste_return_missing_write_method_returns_four() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        (
            repository_root,
            target_file,
            head_before,
        ) = create_clean_git_repository(
            temp_root
        )

        intent = build_exact_text_intent(
            repository_root,
            target_file,
            task_id=(
                "T-EXECUTE-PASTE-RETURN-"
                "MISSING-WRITE-001"
            ),
            new_text="new\n",
            acceptance_argv=[
                "python3",
                "-c",
                "print('must-not-run')",
            ],
        )

        (
            completed,
            clipboard_output,
        ) = run_execute_paste_return_with_fake_qdbus(
            temp_root,
            json.dumps(
                intent,
                ensure_ascii=False,
            ),
            mode="missing_write_method",
        )

        assert completed.stdout == ""

        error = (
            assert_execute_paste_return_transport_error(
                completed
            )
        )

        assert (
            "setClipboardContents"
            in str(
                error["message"]
            )
        )

        assert (
            clipboard_output.read_text(
                encoding="utf-8"
            )
            == ORIGINAL_OUTPUT_SENTINEL
        )

        assert (
            target_file.read_text(
                encoding="utf-8"
            )
            == "old\n"
        )

        assert not (
            repository_root
            / ".workbench"
        ).exists()

        assert (
            run_git(
                repository_root,
                "rev-parse",
                "HEAD",
            )
            == head_before
        )


def test_task_execute_paste_return_write_failure_preserves_executor_result() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(
            temp_dir
        )

        (
            repository_root,
            target_file,
            head_before,
        ) = create_clean_git_repository(
            temp_root
        )

        task_id = (
            "T-EXECUTE-PASTE-RETURN-WRITE-FAILURE-001"
        )

        intent = build_exact_text_intent(
            repository_root,
            target_file,
            task_id=task_id,
            new_text="new\n",
            acceptance_argv=[
                "python3",
                "-c",
                (
                    "from pathlib import Path; "
                    "raise SystemExit("
                    "0 if Path('target.txt')."
                    "read_text(encoding='utf-8') "
                    "== 'new\\n' else 1"
                    ")"
                ),
            ],
        )

        (
            completed,
            clipboard_output,
        ) = run_execute_paste_return_with_fake_qdbus(
            temp_root,
            json.dumps(
                intent,
                ensure_ascii=False,
            ),
            mode="write_failure",
        )

        assert completed.returncode == 4

        summary = json.loads(
            completed.stdout
        )

        assert (
            summary["record_type"]
            == "task_cli_result"
        )

        assert (
            summary["terminal_outcome"]
            == "DONE_SUCCESS"
        )

        assert (
            summary["task_success"]
            is True
        )

        error = json.loads(
            completed.stderr
        )

        assert (
            error["record_type"]
            == "task_cli_error"
        )

        assert (
            error["exception_type"]
            == "ClipboardReturnTransportError"
        )

        assert (
            clipboard_output.read_text(
                encoding="utf-8"
            )
            == ORIGINAL_OUTPUT_SENTINEL
        )

        assert (
            target_file.read_text(
                encoding="utf-8"
            )
            == "new\n"
        )

        capsule = (
            repository_root
            / ".workbench"
            / "tasks"
            / task_id
        )

        assert (
            capsule
            / "report.json"
        ).is_file()

        assert (
            run_git(
                repository_root,
                "rev-parse",
                "HEAD",
            )
            == head_before
        )

def main() -> None:
    tests = [
        test_ai_help_lists_task_execute_paste_command,
        test_task_execute_paste_missing_qdbus_returns_four,
        test_task_execute_paste_missing_service_returns_four,
        test_task_execute_paste_missing_read_method_returns_four,
        test_task_execute_paste_clipboard_read_failure_returns_four,
        test_task_execute_paste_invalid_intent_returns_two_and_preserves_repository,
        test_task_execute_paste_success_executes_real_task,
        test_task_execute_paste_acceptance_failed_returns_one,
        test_task_execute_paste_policy_stop_returns_three,
        test_task_execute_paste_return_success_writes_proof_package,
        test_task_execute_paste_return_acceptance_failure_writes_proof_package,
        test_task_execute_paste_return_invalid_input_writes_diagnostic_package,
        test_task_execute_paste_return_policy_stop_writes_diagnostic_package,
        test_task_execute_paste_return_missing_write_method_returns_four,
        test_task_execute_paste_return_write_failure_preserves_executor_result,
    ]

    for test in tests:
        test()

    print(
        "PASS: "
        f"{len(tests)}/{len(tests)} "
        "clipboard bounded-intent execute "
        "bridge behavioral tests passed."
    )


if __name__ == "__main__":
    main()
