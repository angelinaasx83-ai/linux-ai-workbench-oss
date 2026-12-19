#!/usr/bin/env python3
"""Focused deterministic tests for bounded create_text_file TaskSpec v1."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from ai_agent_runner import (  # noqa: E402
    WorkflowContractError,
    _proposal_schema,
    _validate_proposal,
)
from ai_role_workflow import _builder_output_schema  # noqa: E402
from ai_task_runner import (  # noqa: E402
    CREATE_TEXT_FILE_MAX_BYTES,
    CREATE_TEXT_FILE_MAX_LINES,
    LOCAL_BUDGET_CEILINGS,
    ExternalChangeDetectedError,
    PatchBudgetError,
    PatchValidationError,
    TargetFilePolicyError,
    TaskSpecContractError,
    apply_bounded_create_text_file,
    apply_bounded_exact_text_replace,
    build_bounded_task_spec,
    calculate_effective_budgets,
    calculate_file_sha256,
    capture_create_text_file_target_state,
    capture_repository_baseline,
    capture_task_target_identity,
    capture_worktree_changed_paths,
    run_bounded_task_execution_flow,
    validate_bounded_create_text_file,
    validate_bounded_unified_diff,
    validate_task_spec_contract,
    verify_task_repository_baseline,
)
from ai_task_verify import VERDICT_PASS, verify_task_capsule  # noqa: E402
from ai_workflow_runner import (  # noqa: E402
    build_bounded_workflow,
    run_workflow,
)


def run_git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"git {' '.join(args)} failed: {result.stderr!r}"
        )
    return result.stdout.strip()


def create_clean_git_repository(parent: Path) -> tuple[Path, str]:
    repository_root = parent / "repository"
    repository_root.mkdir()
    run_git(repository_root, "init", "-b", "main")
    run_git(
        repository_root,
        "config",
        "user.email",
        "workbench-test@example.invalid",
    )
    run_git(
        repository_root,
        "config",
        "user.name",
        "Linux AI Workbench Test",
    )
    tracked = repository_root / "example.txt"
    tracked.write_text("baseline\n", encoding="utf-8")
    run_git(repository_root, "add", "example.txt")
    run_git(repository_root, "commit", "-m", "Create test baseline")
    head = run_git(repository_root, "rev-parse", "HEAD")
    return repository_root, head


def build_create_task_spec(
    repository_root: Path,
    head: str,
    *,
    target_file: str = "src/pkg/module.py",
    content: str = "VALUE = 1\n",
    max_lines_changed: int = CREATE_TEXT_FILE_MAX_LINES,
    acceptance_argv: list[str] | None = None,
) -> dict:
    if acceptance_argv is None:
        acceptance_argv = [
            "python3",
            "-c",
            (
                "from pathlib import Path; "
                f"text = Path({target_file!r}).read_text(encoding='utf-8'); "
                f"raise SystemExit(0 if text == {content!r} else 1)"
            ),
        ]
    return {
        "schema_version": 1,
        "record_type": "workbench_task",
        "task_id": "CREATE-001",
        "goal": f"Create {target_file}.",
        "repository": {
            "root": str(repository_root.resolve()),
            "created_from_head": head,
        },
        "target_file": target_file,
        "edit": {
            "type": "create_text_file",
            "content": content,
        },
        "acceptance_criteria": [
            {
                "criterion_id": "AC-001",
                "type": "command_exit",
                "argv": acceptance_argv,
                "expected_exit_code": 0,
            }
        ],
        "budgets": {
            "max_files_changed": 1,
            "max_lines_changed": max_lines_changed,
            "max_commands": 1,
            "max_retries": 0,
            "timeout_seconds": 30,
        },
    }


def test_valid_create_text_file_task_spec_contract() -> None:
    task_spec = build_create_task_spec(
        Path("/tmp/unused-create-contract"),
        "a" * 40,
        target_file="new_module.py",
    )
    # Contract validation is path-policy only at this stage.
    task_spec["repository"]["root"] = "/tmp/unused-create-contract"
    validate_task_spec_contract(task_spec)


def test_unknown_create_edit_key_rejected() -> None:
    task_spec = build_create_task_spec(
        Path("/tmp/unused"),
        "a" * 40,
        target_file="new_module.py",
    )
    task_spec["repository"]["root"] = "/tmp/unused"
    task_spec["edit"]["mode"] = "w"
    try:
        validate_task_spec_contract(task_spec)
    except TaskSpecContractError as exc:
        assert "unexpected keys: mode" in str(exc)
    else:
        raise AssertionError("Expected unknown create edit key rejection.")


def test_empty_content_rejected() -> None:
    task_spec = build_create_task_spec(
        Path("/tmp/unused"),
        "a" * 40,
        target_file="new_module.py",
        content="",
    )
    task_spec["repository"]["root"] = "/tmp/unused"
    try:
        validate_task_spec_contract(task_spec)
    except TaskSpecContractError as exc:
        assert "non-empty" in str(exc)
    else:
        raise AssertionError("Expected empty content rejection.")


def test_nul_content_rejected() -> None:
    task_spec = build_create_task_spec(
        Path("/tmp/unused"),
        "a" * 40,
        target_file="new_module.py",
        content="a\x00b\n",
    )
    task_spec["repository"]["root"] = "/tmp/unused"
    try:
        validate_task_spec_contract(task_spec)
    except TaskSpecContractError as exc:
        assert "NUL" in str(exc)
    else:
        raise AssertionError("Expected NUL content rejection.")


def test_over_byte_content_rejected() -> None:
    content = "x" * (CREATE_TEXT_FILE_MAX_BYTES + 1)
    task_spec = build_create_task_spec(
        Path("/tmp/unused"),
        "a" * 40,
        target_file="new_module.py",
        content=content,
    )
    task_spec["repository"]["root"] = "/tmp/unused"
    try:
        validate_task_spec_contract(task_spec)
    except TaskSpecContractError as exc:
        assert "byte ceiling" in str(exc)
    else:
        raise AssertionError("Expected over-byte content rejection.")


def test_over_line_content_rejected() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(Path(temp_dir))
        content = "".join(f"line_{index}\n" for index in range(401))
        task_spec = build_create_task_spec(
            repository_root,
            head,
            target_file="too_many_lines.py",
            content=content,
        )
        baseline = verify_task_repository_baseline(task_spec)
        identity = capture_create_text_file_target_state(
            task_spec,
            repository_baseline=baseline,
        )
        try:
            validate_bounded_create_text_file(
                task_spec,
                repository_baseline=baseline,
                target_identity=identity,
            )
        except PatchBudgetError as exc:
            assert "LINE_BUDGET_EXCEEDED" in str(exc)
        else:
            raise AssertionError("Expected over-line content rejection.")


def test_absolute_target_rejected() -> None:
    task_spec = build_create_task_spec(
        Path("/tmp/unused"),
        "a" * 40,
        target_file="/etc/passwd",
    )
    task_spec["repository"]["root"] = "/tmp/unused"
    try:
        validate_task_spec_contract(task_spec)
    except TaskSpecContractError as exc:
        assert "repository-relative" in str(exc)
    else:
        raise AssertionError("Expected absolute target rejection.")


def test_traversal_target_rejected() -> None:
    task_spec = build_create_task_spec(
        Path("/tmp/unused"),
        "a" * 40,
        target_file="../outside.py",
    )
    task_spec["repository"]["root"] = "/tmp/unused"
    try:
        validate_task_spec_contract(task_spec)
    except TaskSpecContractError as exc:
        assert "traversal" in str(exc)
    else:
        raise AssertionError("Expected traversal rejection.")


def test_git_target_rejected() -> None:
    task_spec = build_create_task_spec(
        Path("/tmp/unused"),
        "a" * 40,
        target_file=".git/config",
    )
    task_spec["repository"]["root"] = "/tmp/unused"
    try:
        validate_task_spec_contract(task_spec)
    except TaskSpecContractError as exc:
        assert ".git" in str(exc)
    else:
        raise AssertionError("Expected .git target rejection.")


def test_workbench_target_rejected() -> None:
    task_spec = build_create_task_spec(
        Path("/tmp/unused"),
        "a" * 40,
        target_file=".workbench/tasks/x/task.json",
    )
    task_spec["repository"]["root"] = "/tmp/unused"
    try:
        validate_task_spec_contract(task_spec)
    except TaskSpecContractError as exc:
        assert ".workbench" in str(exc)
    else:
        raise AssertionError("Expected .workbench target rejection.")


def test_existing_target_rejected_before_mutation() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(Path(temp_dir))
        task_spec = build_create_task_spec(
            repository_root,
            head,
            target_file="example.txt",
            content="new\n",
        )
        baseline = verify_task_repository_baseline(task_spec)
        try:
            capture_create_text_file_target_state(
                task_spec,
                repository_baseline=baseline,
            )
        except TargetFilePolicyError as exc:
            assert "TARGET_EXISTS" in str(exc)
        else:
            raise AssertionError("Expected existing target rejection.")
        assert (repository_root / "example.txt").read_text(
            encoding="utf-8"
        ) == "baseline\n"


def test_existing_directory_target_rejected() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(Path(temp_dir))
        (repository_root / "src").mkdir()
        task_spec = build_create_task_spec(
            repository_root,
            head,
            target_file="src",
            content="x\n",
        )
        baseline = verify_task_repository_baseline(task_spec)
        try:
            capture_create_text_file_target_state(
                task_spec,
                repository_baseline=baseline,
            )
        except TargetFilePolicyError as exc:
            assert "directory" in str(exc).lower() or "TARGET_EXISTS" in str(exc)
        else:
            raise AssertionError("Expected directory target rejection.")


def test_symlink_target_rejected() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(Path(temp_dir))
        link = repository_root / "link.py"
        link.symlink_to("example.txt")
        task_spec = build_create_task_spec(
            repository_root,
            head,
            target_file="link.py",
            content="x\n",
        )
        # Status is dirty due to untracked symlink; use expected dirty status.
        status = capture_repository_baseline(repository_root)["status_short"]
        baseline = verify_task_repository_baseline(
            task_spec,
            expected_status_short=status,
        )
        try:
            capture_create_text_file_target_state(
                task_spec,
                repository_baseline=baseline,
            )
        except TargetFilePolicyError as exc:
            assert "symlink" in str(exc).lower() or "TARGET_EXISTS" in str(exc)
        else:
            raise AssertionError("Expected symlink target rejection.")


def test_symlink_parent_component_rejected() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(Path(temp_dir))
        real_dir = repository_root / "real"
        real_dir.mkdir()
        link_dir = repository_root / "linked"
        link_dir.symlink_to("real")
        task_spec = build_create_task_spec(
            repository_root,
            head,
            target_file="linked/new.py",
            content="x\n",
        )
        status = capture_repository_baseline(repository_root)["status_short"]
        baseline = verify_task_repository_baseline(
            task_spec,
            expected_status_short=status,
        )
        try:
            capture_create_text_file_target_state(
                task_spec,
                repository_baseline=baseline,
            )
        except TargetFilePolicyError as exc:
            assert "symlink" in str(exc).lower()
        else:
            raise AssertionError("Expected symlink parent rejection.")


def test_missing_safe_parents_supported() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(Path(temp_dir))
        content = "print('ok')\n"
        task_spec = build_create_task_spec(
            repository_root,
            head,
            target_file="src/nested/pkg/mod.py",
            content=content,
        )
        baseline = verify_task_repository_baseline(task_spec)
        identity = capture_create_text_file_target_state(
            task_spec,
            repository_baseline=baseline,
        )
        assert identity["missing_parent_directories"] == [
            "src",
            "src/nested",
            "src/nested/pkg",
        ]
        validation = validate_bounded_create_text_file(
            task_spec,
            repository_baseline=baseline,
            target_identity=identity,
        )
        assert validation["missing_parent_directories"] == [
            "src",
            "src/nested",
            "src/nested/pkg",
        ]
        result = apply_bounded_create_text_file(
            task_spec,
            repository_baseline=baseline,
            target_identity=identity,
        )
        assert result["created_parent_directories"] == [
            "src",
            "src/nested",
            "src/nested/pkg",
        ]
        assert (repository_root / "src/nested/pkg/mod.py").read_text(
            encoding="utf-8"
        ) == content


def test_preview_creates_no_file_or_directory() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(Path(temp_dir))
        content = "preview only\n"
        task_spec = build_create_task_spec(
            repository_root,
            head,
            target_file="src/preview.py",
            content=content,
        )
        baseline = verify_task_repository_baseline(task_spec)
        identity = capture_create_text_file_target_state(
            task_spec,
            repository_baseline=baseline,
        )
        validation = validate_bounded_create_text_file(
            task_spec,
            repository_baseline=baseline,
            target_identity=identity,
        )
        assert validation["edit_type"] == "create_text_file"
        assert validation["target_previously_absent"] is True
        assert not (repository_root / "src").exists()
        assert not (repository_root / "src/preview.py").exists()
        assert capture_worktree_changed_paths(repository_root) == []
        assert run_git(repository_root, "rev-parse", "HEAD") == head


def test_deterministic_projected_sha256() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(Path(temp_dir))
        content = "abc\n"
        expected = hashlib.sha256(content.encode("utf-8")).hexdigest()
        task_spec = build_create_task_spec(
            repository_root,
            head,
            target_file="hash.py",
            content=content,
        )
        baseline = verify_task_repository_baseline(task_spec)
        identity = capture_create_text_file_target_state(
            task_spec,
            repository_baseline=baseline,
        )
        validation = validate_bounded_create_text_file(
            task_spec,
            repository_baseline=baseline,
            target_identity=identity,
        )
        assert validation["projected_post_edit_sha256"] == expected
        assert validation["pre_edit_sha256"] is None


def test_exclusive_create_prevents_overwrite_race() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(Path(temp_dir))
        content = "created\n"
        task_spec = build_create_task_spec(
            repository_root,
            head,
            target_file="race.py",
            content=content,
        )
        baseline = verify_task_repository_baseline(task_spec)
        identity = capture_create_text_file_target_state(
            task_spec,
            repository_baseline=baseline,
        )
        # Competing path appears after validation capture.
        (repository_root / "race.py").write_text("competitor\n", encoding="utf-8")
        status = capture_repository_baseline(repository_root)["status_short"]
        baseline["expected_status_short"] = ""
        try:
            apply_bounded_create_text_file(
                task_spec,
                repository_baseline=baseline,
                target_identity=identity,
            )
        except (ExternalChangeDetectedError, TargetFilePolicyError) as exc:
            assert "RACE" in str(exc) or "TARGET_EXISTS" in str(exc) or "EXTERNAL" in str(exc)
        else:
            raise AssertionError("Expected exclusive create race rejection.")
        assert (repository_root / "race.py").read_text(encoding="utf-8") == "competitor\n"
        # Keep lint reference for status inspection path.
        assert "race.py" in status


def test_application_creates_exactly_one_target() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(Path(temp_dir))
        content = "only-one\n"
        task_spec = build_create_task_spec(
            repository_root,
            head,
            target_file="only.py",
            content=content,
        )
        baseline = verify_task_repository_baseline(task_spec)
        identity = capture_create_text_file_target_state(
            task_spec,
            repository_baseline=baseline,
        )
        result = apply_bounded_create_text_file(
            task_spec,
            repository_baseline=baseline,
            target_identity=identity,
        )
        assert result["changed_files"] == ["only.py"]
        assert result["target_created"] is True
        assert result["overwrite_performed"] is False
        assert capture_worktree_changed_paths(repository_root) == ["only.py"]


def test_git_head_remains_unchanged() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(Path(temp_dir))
        task_spec = build_create_task_spec(
            repository_root,
            head,
            target_file="head.py",
            content="x\n",
        )
        baseline = verify_task_repository_baseline(task_spec)
        identity = capture_create_text_file_target_state(
            task_spec,
            repository_baseline=baseline,
        )
        result = apply_bounded_create_text_file(
            task_spec,
            repository_baseline=baseline,
            target_identity=identity,
        )
        assert result["git_head_before"] == head
        assert result["git_head_after"] == head
        assert result["git_head_unchanged"] is True
        assert run_git(repository_root, "rev-parse", "HEAD") == head


def test_git_status_reports_only_authorized_new_file() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(Path(temp_dir))
        task_spec = build_create_task_spec(
            repository_root,
            head,
            target_file="status_only.py",
            content="x\n",
        )
        baseline = verify_task_repository_baseline(task_spec)
        identity = capture_create_text_file_target_state(
            task_spec,
            repository_baseline=baseline,
        )
        apply_bounded_create_text_file(
            task_spec,
            repository_baseline=baseline,
            target_identity=identity,
        )
        status = run_git(
            repository_root,
            "status",
            "--short",
            "--untracked-files=all",
        )
        assert status == "?? status_only.py"


def test_post_write_sha_equals_projected_sha() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(Path(temp_dir))
        content = "hash-me\n"
        task_spec = build_create_task_spec(
            repository_root,
            head,
            target_file="sha.py",
            content=content,
        )
        baseline = verify_task_repository_baseline(task_spec)
        identity = capture_create_text_file_target_state(
            task_spec,
            repository_baseline=baseline,
        )
        validation = validate_bounded_create_text_file(
            task_spec,
            repository_baseline=baseline,
            target_identity=identity,
        )
        result = apply_bounded_create_text_file(
            task_spec,
            repository_baseline=baseline,
            target_identity=identity,
        )
        actual = calculate_file_sha256(repository_root / "sha.py")
        assert actual == validation["projected_post_edit_sha256"]
        assert result["post_apply_sha256"] == actual
        assert result["pre_apply_sha256"] is None


def test_line_and_byte_facts_are_correct() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(Path(temp_dir))
        content = "one\ntwo\nthree"
        task_spec = build_create_task_spec(
            repository_root,
            head,
            target_file="facts.py",
            content=content,
        )
        baseline = verify_task_repository_baseline(task_spec)
        identity = capture_create_text_file_target_state(
            task_spec,
            repository_baseline=baseline,
        )
        validation = validate_bounded_create_text_file(
            task_spec,
            repository_baseline=baseline,
            target_identity=identity,
        )
        result = apply_bounded_create_text_file(
            task_spec,
            repository_baseline=baseline,
            target_identity=identity,
        )
        assert validation["added_lines"] == 3
        assert validation["removed_lines"] == 0
        assert validation["changed_lines"] == 3
        assert validation["content_bytes"] == len(content.encode("utf-8"))
        assert result["added_lines"] == 3
        assert result["removed_lines"] == 0
        assert result["changed_lines"] == 3
        assert result["content_bytes"] == len(content.encode("utf-8"))


def test_acceptance_and_proof_through_task_runner() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(Path(temp_dir))
        content = "accepted = True\n"
        task_spec = build_create_task_spec(
            repository_root,
            head,
            target_file="accepted.py",
            content=content,
        )
        result = run_bounded_task_execution_flow(task_spec)
        assert result["terminal_outcome"] == "DONE_SUCCESS"
        assert result["task_success"] is True
        assert result["application_result"]["pre_apply_sha256"] is None
        assert result["application_result"]["target_created"] is True
        verification = verify_task_capsule(Path(result["capsule"]["capsule_dir"]))
        assert verification["verdict"] == VERDICT_PASS
        report = json.loads(
            Path(result["report_result"]["report_path"]).read_text(encoding="utf-8")
        )
        assert report["target_file"]["pre_apply_sha256"] is None
        assert report["target_file"]["post_apply_sha256"] == hashlib.sha256(
            content.encode("utf-8")
        ).hexdigest()


def test_existing_exact_text_replace_behavior_unchanged() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(Path(temp_dir))
        task_spec = {
            "schema_version": 1,
            "record_type": "workbench_task",
            "task_id": "EXACT-REG-001",
            "goal": "Replace text.",
            "repository": {
                "root": str(repository_root.resolve()),
                "created_from_head": head,
            },
            "target_file": "example.txt",
            "edit": {
                "type": "exact_text_replace",
                "old_text": "baseline\n",
                "new_text": "updated\n",
            },
            "acceptance_criteria": [
                {
                    "criterion_id": "AC-001",
                    "type": "command_exit",
                    "argv": [
                        "python3",
                        "-c",
                        "from pathlib import Path; "
                        "assert Path('example.txt').read_text() == 'updated\\n'",
                    ],
                    "expected_exit_code": 0,
                }
            ],
            "budgets": dict(LOCAL_BUDGET_CEILINGS),
        }
        result = run_bounded_task_execution_flow(task_spec)
        assert result["terminal_outcome"] == "DONE_SUCCESS"
        assert (repository_root / "example.txt").read_text(encoding="utf-8") == "updated\n"


def test_unified_diff_new_file_prohibition_unchanged() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(Path(temp_dir))
        task_spec = {
            "schema_version": 1,
            "record_type": "workbench_task",
            "task_id": "UD-NEW-001",
            "goal": "Reject new file patch.",
            "repository": {
                "root": str(repository_root.resolve()),
                "created_from_head": head,
            },
            "target_file": "example.txt",
            "edit": {
                "type": "unified_diff",
                "patch": (
                    "diff --git a/example.txt b/example.txt\n"
                    "new file mode 100644\n"
                    "--- /dev/null\n"
                    "+++ b/example.txt\n"
                    "@@ -0,0 +1 @@\n"
                    "+new\n"
                ),
            },
            "acceptance_criteria": [
                {
                    "criterion_id": "AC-001",
                    "type": "command_exit",
                    "argv": ["true"],
                    "expected_exit_code": 0,
                }
            ],
            "budgets": dict(LOCAL_BUDGET_CEILINGS),
        }
        baseline = verify_task_repository_baseline(task_spec)
        identity = capture_task_target_identity(
            task_spec,
            repository_baseline=baseline,
        )
        try:
            validate_bounded_unified_diff(
                task_spec,
                repository_baseline=baseline,
                target_identity=identity,
            )
        except Exception as exc:
            assert "new-file" in str(exc) or "/dev/null" in str(exc) or "PATCH_SCOPE" in str(exc)
        else:
            raise AssertionError("Expected unified_diff new-file prohibition.")


def test_existing_edit_types_remain_capped_at_40_lines() -> None:
    task_spec = {
        "schema_version": 1,
        "record_type": "workbench_task",
        "task_id": "BUDGET-40",
        "goal": "Clamp replace budget.",
        "repository": {
            "root": "/tmp/budget-40",
            "created_from_head": "a" * 40,
        },
        "target_file": "example.txt",
        "edit": {
            "type": "exact_text_replace",
            "old_text": "old\n",
            "new_text": "new\n",
        },
        "acceptance_criteria": [
            {
                "criterion_id": "AC-001",
                "type": "command_exit",
                "argv": ["true"],
                "expected_exit_code": 0,
            }
        ],
        "budgets": {
            "max_files_changed": 1,
            "max_lines_changed": 999,
            "max_commands": 1,
            "max_retries": 0,
            "timeout_seconds": 30,
        },
    }
    effective = calculate_effective_budgets(task_spec)
    assert effective["max_lines_changed"] == 40


def test_create_text_file_capped_at_400_lines() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(Path(temp_dir))
        task_spec = build_bounded_task_spec(
            task_id="BUDGET-400",
            goal="Create bounded module.",
            repository_root=repository_root,
            target_file="budget.py",
            edit={"type": "create_text_file", "content": "x = 1\n"},
            acceptance_argv=["true"],
        )
        assert task_spec["budgets"]["max_lines_changed"] == CREATE_TEXT_FILE_MAX_LINES
        effective = calculate_effective_budgets(task_spec)
        assert effective["max_lines_changed"] == CREATE_TEXT_FILE_MAX_LINES
        task_spec["budgets"]["max_lines_changed"] = 9999
        effective = calculate_effective_budgets(task_spec)
        assert effective["max_lines_changed"] == CREATE_TEXT_FILE_MAX_LINES


def test_agent_proposal_schema_accepts_create_text_file() -> None:
    schema = _proposal_schema()
    edit_schema = schema["properties"]["steps"]["items"]["properties"]["edit"]
    assert "oneOf" not in edit_schema
    assert "anyOf" not in edit_schema
    assert "allOf" not in edit_schema
    assert set(edit_schema["required"]) == {
        "type",
        "old_text",
        "new_text",
        "content",
    }
    assert edit_schema["properties"]["type"]["enum"] == [
        "exact_text_replace",
        "create_text_file",
    ]
    steps = _validate_proposal(
        {
            "steps": [
                {
                    "task_id": "A-CREATE-1",
                    "target_file": "new.py",
                    "edit": {
                        "type": "create_text_file",
                        "old_text": "",
                        "new_text": "",
                        "content": "print(1)\n",
                    },
                    "acceptance_argv": ["true"],
                    "verify_proof": True,
                }
            ]
        }
    )
    assert steps[0]["edit"] == {
        "type": "create_text_file",
        "content": "print(1)\n",
    }
    assert set(steps[0]["edit"]) == {"type", "content"}


def test_agent_proposal_rejects_mixed_create_replace_fields() -> None:
    try:
        _validate_proposal(
            {
                "steps": [
                    {
                        "task_id": "A-MIXED-1",
                        "target_file": "new.py",
                        "edit": {
                            "type": "create_text_file",
                            "content": "x\n",
                            "old_text": "nope",
                            "new_text": "",
                        },
                        "acceptance_argv": ["true"],
                        "verify_proof": True,
                    }
                ]
            }
        )
    except WorkflowContractError as exc:
        assert "old_text" in str(exc) or "create_text_file" in str(exc)
    else:
        raise AssertionError("Expected mixed create/replace field rejection.")


def test_role_builder_schema_accepts_create_text_file() -> None:
    schema = _builder_output_schema()
    edit_schema = schema["properties"]["steps"]["items"]["properties"]["edit"]
    assert "oneOf" not in edit_schema
    assert "anyOf" not in edit_schema
    assert "allOf" not in edit_schema
    assert set(edit_schema["required"]) == {
        "type",
        "old_text",
        "new_text",
        "content",
    }
    assert set(edit_schema["properties"]["type"]["enum"]) == {
        "exact_text_replace",
        "create_text_file",
    }


def test_role_builder_rejects_missing_acceptance_argv() -> None:
    try:
        _validate_proposal(
            {
                "steps": [
                    {
                        "task_id": "R-1",
                        "target_file": "new.py",
                        "edit": {
                            "type": "create_text_file",
                            "old_text": "",
                            "new_text": "",
                            "content": "x\n",
                        },
                        "verify_proof": True,
                    }
                ]
            }
        )
    except WorkflowContractError as exc:
        assert "malformed" in str(exc).lower() or "acceptance_argv" in str(exc)
    else:
        raise AssertionError("Expected missing acceptance_argv rejection.")


def test_workflow_preview_with_create_steps_is_mutation_free() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(Path(temp_dir))
        goal = {
            "schema_version": 1,
            "record_type": "bounded_workflow_goal",
            "workflow_id": "WF-CREATE-PREVIEW",
            "goal": "Preview three create steps.",
            "repository_root": str(repository_root),
            "steps": [
                {
                    "task_id": "WF-C1",
                    "target_file": "a.py",
                    "edit": {"type": "create_text_file", "content": "A = 1\n"},
                    "acceptance_argv": ["true"],
                    "verify_proof": True,
                },
                {
                    "task_id": "WF-C2",
                    "target_file": "b.py",
                    "edit": {"type": "create_text_file", "content": "B = 2\n"},
                    "acceptance_argv": ["true"],
                    "verify_proof": True,
                },
            ],
        }
        workflow = build_bounded_workflow(goal)
        assert workflow["steps"][0]["task_spec"]["edit"]["type"] == "create_text_file"
        assert not (repository_root / "a.py").exists()
        assert not (repository_root / "b.py").exists()
        assert run_git(repository_root, "rev-parse", "HEAD") == head
        assert capture_worktree_changed_paths(repository_root) == []


def test_workflow_execution_runs_create_steps() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, _ = create_clean_git_repository(Path(temp_dir))
        goal = {
            "schema_version": 1,
            "record_type": "bounded_workflow_goal",
            "workflow_id": "WF-CREATE-RUN",
            "goal": "Create one file through workflow runner.",
            "repository_root": str(repository_root),
            "steps": [
                {
                    "task_id": "WF-RUN-1",
                    "target_file": "created.py",
                    "edit": {
                        "type": "create_text_file",
                        "content": "CREATED = True\n",
                    },
                    "acceptance_argv": [
                        "python3",
                        "-c",
                        "from pathlib import Path; "
                        "assert Path('created.py').read_text() == 'CREATED = True\\n'",
                    ],
                    "verify_proof": True,
                }
            ],
        }
        workflow = build_bounded_workflow(goal)
        result, exit_code = run_workflow(workflow)
        assert exit_code == 0
        assert result["terminal_outcome"] == "DONE_SUCCESS"
        assert result["changed_files"] == ["created.py"]
        assert (repository_root / "created.py").read_text(
            encoding="utf-8"
        ) == "CREATED = True\n"
        assert result["steps"][0]["proof_verification"]["verdict"] == "PASS"


def test_three_step_greenfield_workflow_creates_distinct_files() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(Path(temp_dir))
        targets = {
            "src/pkg/__init__.py": '"""package"""\n',
            "src/pkg/slice.py": "def slice_main():\n    return 1\n",
            "src/pkg/acceptance.py": "def accept():\n    return True\n",
        }
        steps = []
        for index, (target, content) in enumerate(targets.items(), start=1):
            steps.append(
                {
                    "task_id": f"GREEN-{index}",
                    "target_file": target,
                    "edit": {
                        "type": "create_text_file",
                        "content": content,
                    },
                    "acceptance_argv": [
                        "python3",
                        "-c",
                        (
                            "from pathlib import Path; "
                            f"assert Path({target!r}).read_text(encoding='utf-8') "
                            f"== {content!r}"
                        ),
                    ],
                    "verify_proof": True,
                }
            )
        goal = {
            "schema_version": 1,
            "record_type": "bounded_workflow_goal",
            "workflow_id": "WF-GREENFIELD-3",
            "goal": "Create three greenfield files in order.",
            "repository_root": str(repository_root),
            "steps": steps,
        }
        workflow = build_bounded_workflow(goal)
        result, exit_code = run_workflow(workflow)
        assert exit_code == 0, result
        assert result["terminal_outcome"] == "DONE_SUCCESS"
        assert result["steps_completed"] == 3
        assert result["changed_files"] == sorted(targets)
        for target, content in targets.items():
            assert (repository_root / target).read_text(encoding="utf-8") == content
        assert run_git(repository_root, "rev-parse", "HEAD") == head
        assert result["proof_summary"]["verdict"] == "PASS"


def test_no_second_executor_surface() -> None:
    import ai_task_runner
    import ai_workflow_runner

    assert hasattr(ai_task_runner, "run_bounded_task_execution_flow")
    assert hasattr(ai_workflow_runner, "run_workflow")
    assert not hasattr(ai_task_runner, "run_create_text_file_executor")
    assert not hasattr(ai_workflow_runner, "run_create_workflow_executor")


def main() -> None:
    tests = [
        test_valid_create_text_file_task_spec_contract,
        test_unknown_create_edit_key_rejected,
        test_empty_content_rejected,
        test_nul_content_rejected,
        test_over_byte_content_rejected,
        test_over_line_content_rejected,
        test_absolute_target_rejected,
        test_traversal_target_rejected,
        test_git_target_rejected,
        test_workbench_target_rejected,
        test_existing_target_rejected_before_mutation,
        test_existing_directory_target_rejected,
        test_symlink_target_rejected,
        test_symlink_parent_component_rejected,
        test_missing_safe_parents_supported,
        test_preview_creates_no_file_or_directory,
        test_deterministic_projected_sha256,
        test_exclusive_create_prevents_overwrite_race,
        test_application_creates_exactly_one_target,
        test_git_head_remains_unchanged,
        test_git_status_reports_only_authorized_new_file,
        test_post_write_sha_equals_projected_sha,
        test_line_and_byte_facts_are_correct,
        test_acceptance_and_proof_through_task_runner,
        test_existing_exact_text_replace_behavior_unchanged,
        test_unified_diff_new_file_prohibition_unchanged,
        test_existing_edit_types_remain_capped_at_40_lines,
        test_create_text_file_capped_at_400_lines,
        test_agent_proposal_schema_accepts_create_text_file,
        test_agent_proposal_rejects_mixed_create_replace_fields,
        test_role_builder_schema_accepts_create_text_file,
        test_role_builder_rejects_missing_acceptance_argv,
        test_workflow_preview_with_create_steps_is_mutation_free,
        test_workflow_execution_runs_create_steps,
        test_three_step_greenfield_workflow_creates_distinct_files,
        test_no_second_executor_surface,
    ]

    for test in tests:
        test()

    print(f"PASS: {len(tests)}/{len(tests)} create_text_file tests passed.")


if __name__ == "__main__":
    main()
