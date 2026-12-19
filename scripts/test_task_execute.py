#!/usr/bin/env python3

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path
from typing import Any


PROJECT_ROOT = Path(__file__).resolve().parent.parent
AI_ENTRYPOINT = PROJECT_ROOT / "ai"

EXECUTE_HELP_MARKER = "./ai task execute <intent.json|->"
UNKNOWN_EXECUTE_ERROR = "ERROR: unknown task command: execute"

SYSTEM_CRITERIA = (
    "SYSTEM-AC-001",
    "SYSTEM-AC-002",
    "SYSTEM-AC-003",
    "SYSTEM-AC-004",
    "SYSTEM-AC-005",
)


def run_ai(
    *arguments: str,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            str(AI_ENTRYPOINT),
            *arguments,
        ],
        cwd=PROJECT_ROOT,
        input=input_text,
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


def contains_json_value(
    value: Any,
    expected: Any,
) -> bool:
    if value == expected:
        return True

    if isinstance(value, dict):
        return any(
            contains_json_value(
                child,
                expected,
            )
            for child in value.values()
        )

    if isinstance(value, list):
        return any(
            contains_json_value(
                child,
                expected,
            )
            for child in value
        )

    return False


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
            "Exercise the one-command bounded intent "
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


def write_intent(
    path: Path,
    intent: dict[str, Any],
) -> None:
    path.write_text(
        json.dumps(
            intent,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


def test_task_execute_is_recognized_by_cli_dispatch() -> None:
    result = run_ai(
        "task",
        "execute",
        "-",
        input_text="{}\n",
    )

    if UNKNOWN_EXECUTE_ERROR in result.stderr:
        raise AssertionError(
            "task execute is still missing from CLI dispatch:\n"
            f"{result.stderr}"
        )

    assert result.returncode == 2, (
        "Invalid empty bounded intent should preserve "
        "invalid-input exit code 2, but returned "
        f"{result.returncode}.\n"
        f"stdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )


def test_ai_help_lists_task_execute_command() -> None:
    result = run_ai("help")

    assert result.returncode == 0, (
        "Expected ./ai help exit code 0, got "
        f"{result.returncode}."
    )

    assert EXECUTE_HELP_MARKER in result.stdout, (
        "Expected ./ai help to list:\n"
        f"{EXECUTE_HELP_MARKER}\n"
        "Actual stdout:\n"
        f"{result.stdout}"
    )


def test_task_execute_runs_real_intent_to_proof_chain() -> None:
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

    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(temp_dir)

        repository_root, target_file, head = (
            create_clean_git_repository(temp_root)
        )

        task_id = "T-TASK-EXECUTE-SUCCESS-001"

        intent_path = temp_root / "intent.json"

        acceptance_script = (
            "from pathlib import Path; "
            "import sys; "
            "raise SystemExit("
            "0 if Path(sys.argv[1]).read_text("
            "encoding='utf-8'"
            ") == 'new\\n' else 1"
            ")"
        )

        intent = {
            "task_id": task_id,
            "goal": (
                "Replace the exact target text through the "
                "one-command bounded intent execution bridge."
            ),
            "repository_root": str(repository_root),
            "target_file": "target.txt",
            "edit": {
                "type": "exact_text_replace",
                "old_text": "old\n",
                "new_text": "new\n",
            },
            "acceptance_argv": [
                "python3",
                "-c",
                acceptance_script,
                str(target_file),
            ],
        }

        intent_path.write_text(
            json.dumps(
                intent,
                indent=2,
                sort_keys=True,
            )
            + "\n",
            encoding="utf-8",
        )

        result = run_ai(
            "task",
            "execute",
            str(intent_path),
        )

        assert result.returncode == 0, (
            "Expected real ./ai task execute success exit 0, "
            f"got {result.returncode}.\n"
            f"stdout:\n{result.stdout}\n"
            f"stderr:\n{result.stderr}"
        )

        assert result.stderr == "", (
            "Successful task execute should preserve clean "
            "runner stderr.\n"
            f"Actual stderr:\n{result.stderr}"
        )

        assert result.stdout.strip(), (
            "Successful task execute returned empty stdout."
        )

        stdout_payload = json.loads(result.stdout)

        assert contains_json_value(
            stdout_payload,
            "DONE_SUCCESS",
        ), (
            "Runner stdout JSON does not contain "
            "DONE_SUCCESS."
        )

        assert target_file.read_text(
            encoding="utf-8",
        ) == "new\n"

        assert (
            run_git(
                repository_root,
                "rev-parse",
                "HEAD",
            )
            == head
        )

        changed_files = run_git(
            repository_root,
            "status",
            "--short",
            "--untracked-files=normal",
        )

        expected_status = "\n".join(
            [
                "M target.txt",
                "?? .workbench/",
            ]
        )

        assert changed_files == expected_status, (
            "Expected exactly the bounded target modification "
            "plus the Workbench runtime capsule directory.\n"
            f"Expected status:\n{expected_status}\n"
            f"Actual status:\n{changed_files}"
        )

        capsule = (
            repository_root
            / ".workbench"
            / "tasks"
            / task_id
        )

        report_path = capsule / "report.json"
        digest_path = capsule / "digest.md"
        journal_path = capsule / "journal.jsonl"
        state_path = capsule / "state.json"

        assert report_path.is_file()
        assert digest_path.is_file()
        assert journal_path.is_file()
        assert state_path.is_file()

        report = json.loads(
            report_path.read_text(
                encoding="utf-8",
            )
        )

        assert contains_json_value(
            report,
            "DONE_SUCCESS",
        )

        report_text = json.dumps(
            report,
            sort_keys=True,
        )

        for criterion_id in SYSTEM_CRITERIA:
            assert criterion_id in report_text, (
                "Missing system criterion from report.json: "
                f"{criterion_id}"
            )

        digest_text = digest_path.read_text(
            encoding="utf-8",
        )

        assert "DONE_SUCCESS" in digest_text

        for criterion_id in SYSTEM_CRITERIA:
            assert criterion_id in digest_text, (
                "Missing system criterion from digest.md: "
                f"{criterion_id}"
            )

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


def test_task_execute_runs_successfully_from_stdin() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(temp_dir)

        repository_root, target_file, head = (
            create_clean_git_repository(temp_root)
        )

        intent = build_exact_text_intent(
            repository_root,
            target_file,
            task_id="T-TASK-EXECUTE-STDIN-SUCCESS-001",
            new_text="new\n",
            acceptance_argv=[
                "python3",
                "-c",
                (
                    "from pathlib import Path; "
                    "import sys; "
                    "raise SystemExit("
                    "0 if Path(sys.argv[1]).read_text("
                    "encoding='utf-8'"
                    ") == 'new\\n' else 1"
                    ")"
                ),
                str(target_file),
            ],
        )

        result = run_ai(
            "task",
            "execute",
            "-",
            input_text=json.dumps(intent) + "\n",
        )

        assert result.returncode == 0, (
            "Expected stdin task execute success exit 0, "
            f"got {result.returncode}.\n"
            f"stdout:\n{result.stdout}\n"
            f"stderr:\n{result.stderr}"
        )

        assert result.stderr == ""

        payload = json.loads(result.stdout)

        assert contains_json_value(
            payload,
            "DONE_SUCCESS",
        )

        assert target_file.read_text(
            encoding="utf-8",
        ) == "new\n"

        assert (
            run_git(
                repository_root,
                "rev-parse",
                "HEAD",
            )
            == head
        )


def test_task_execute_preserves_acceptance_failed_exit_one() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(temp_dir)

        repository_root, target_file, head = (
            create_clean_git_repository(temp_root)
        )

        task_id = "T-TASK-EXECUTE-ACCEPTANCE-FAIL-001"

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

        intent_path = temp_root / "acceptance-fail-intent.json"

        write_intent(
            intent_path,
            intent,
        )

        result = run_ai(
            "task",
            "execute",
            str(intent_path),
        )

        assert result.returncode == 1, (
            "Expected task execute to preserve "
            "ACCEPTANCE_FAILED exit 1, got "
            f"{result.returncode}.\n"
            f"stdout:\n{result.stdout}\n"
            f"stderr:\n{result.stderr}"
        )

        assert result.stdout.strip(), (
            "Expected proof-carrying stdout for "
            "ACCEPTANCE_FAILED."
        )

        payload = json.loads(result.stdout)

        assert contains_json_value(
            payload,
            "ACCEPTANCE_FAILED",
        )

        assert target_file.read_text(
            encoding="utf-8",
        ) == "new\n"

        assert (
            run_git(
                repository_root,
                "rev-parse",
                "HEAD",
            )
            == head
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


def test_task_execute_preserves_policy_stop_exit_three() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(temp_dir)

        repository_root, target_file, head = (
            create_clean_git_repository(temp_root)
        )

        task_id = "T-TASK-EXECUTE-POLICY-STOP-001"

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

        intent_path = temp_root / "policy-stop-intent.json"

        write_intent(
            intent_path,
            intent,
        )

        result = run_ai(
            "task",
            "execute",
            str(intent_path),
        )

        assert result.returncode == 3, (
            "Expected task execute to preserve "
            "POLICY_STOP exit 3, got "
            f"{result.returncode}.\n"
            f"stdout:\n{result.stdout}\n"
            f"stderr:\n{result.stderr}"
        )

        assert (
            "POLICY_STOP" in result.stderr
            or "PatchBudgetError" in result.stderr
        ), (
            "Expected structured policy-stop diagnostic "
            "on stderr.\n"
            f"Actual stderr:\n{result.stderr}"
        )

        assert target_file.read_text(
            encoding="utf-8",
        ) == "old\n"

        assert (
            run_git(
                repository_root,
                "rev-parse",
                "HEAD",
            )
            == head
        )

        capsule = (
            repository_root
            / ".workbench"
            / "tasks"
            / task_id
        )

        assert capsule.is_dir()
        assert (capsule / "journal.jsonl").is_file()
        assert (capsule / "state.json").is_file()


def main() -> None:
    tests = [
        test_task_execute_is_recognized_by_cli_dispatch,
        test_ai_help_lists_task_execute_command,
        test_task_execute_runs_real_intent_to_proof_chain,
        test_task_execute_runs_successfully_from_stdin,
        test_task_execute_preserves_acceptance_failed_exit_one,
        test_task_execute_preserves_policy_stop_exit_three,
    ]

    for test in tests:
        test()

    print(
        "PASS: "
        f"{len(tests)}/{len(tests)} "
        "bounded-intent execution bridge "
        "behavioral tests passed."
    )


if __name__ == "__main__":
    main()
