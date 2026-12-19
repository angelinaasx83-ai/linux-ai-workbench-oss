#!/usr/bin/env python3
"""
Focused behavioral tests for scripts/ai_task_runner.py.
"""

from __future__ import annotations

import hashlib
import json
import copy
import subprocess
import tempfile
import sys
from pathlib import Path
from unittest.mock import patch as mock_object

import ai_task_runner as task_runner_module

import ai_task_runner as task_runner

from ai_task_runner import (
    LOCAL_BUDGET_CEILINGS,
    TASK_SPEC_RECORD_TYPE,
    TASK_SPEC_SCHEMA_VERSION,
    DirtyRepositoryBaselineError,
    ExternalChangeDetectedError,
    PatchApplicationError,
    TaskCapsuleError,
    TaskStateTransitionError,
    PatchBudgetError,
    PatchScopeError,
    PatchValidationError,
    RepoDriftDetectedError,
    RepositoryIdentityError,
    TargetFileDriftDetectedError,
    TargetFilePolicyError,
    TaskSpecContractError,
    apply_bounded_unified_diff,
    calculate_effective_budgets,
    calculate_file_sha256,
    capture_repository_baseline,
    capture_task_target_identity,
    capture_worktree_changed_paths,
    append_task_journal_event,
    prepare_task_capsule,
    run_bounded_task_execution_flow,
    transition_task_state,
    validate_bounded_unified_diff,
    validate_task_spec_contract,
    verify_task_repository_baseline,
    write_task_state,
)


VALID_HEAD = "a" * 40


def build_valid_task_spec() -> dict:
    return {
        "schema_version": TASK_SPEC_SCHEMA_VERSION,
        "record_type": TASK_SPEC_RECORD_TYPE,
        "task_id": "T-001",
        "goal": "Apply one bounded change and verify it.",
        "repository": {
            "root": "/tmp/example-repository",
            "created_from_head": VALID_HEAD,
        },
        "target_file": "scripts/example.py",
        "edit": {
            "type": "unified_diff",
            "patch": (
                "--- a/scripts/example.py\n"
                "+++ b/scripts/example.py\n"
                "@@ -1 +1 @@\n"
                "-old\n"
                "+new\n"
            ),
        },
        "acceptance_criteria": [
            {
                "criterion_id": "AC-001",
                "type": "command_exit",
                "argv": [
                    "python3",
                    "scripts/test_example.py",
                ],
                "expected_exit_code": 0,
            }
        ],
        "budgets": {
            "max_files_changed": 1,
            "max_lines_changed": 20,
            "max_commands": 1,
            "max_retries": 0,
            "timeout_seconds": 30,
        },
    }


def build_valid_exact_text_replace_task_spec() -> dict:
    task_spec = build_valid_task_spec()

    task_spec["edit"] = {
        "type": "exact_text_replace",
        "old_text": "old\n",
        "new_text": "new\n",
    }

    return task_spec


def assert_contract_error(
    task_spec: dict,
    expected_fragment: str,
) -> None:
    try:
        validate_task_spec_contract(task_spec)
    except TaskSpecContractError as exc:
        assert expected_fragment in str(exc)
    else:
        raise AssertionError(
            "Expected TaskSpecContractError."
        )


def test_valid_task_spec_is_accepted() -> None:
    task_spec = build_valid_task_spec()

    validate_task_spec_contract(task_spec)


def test_valid_exact_text_replace_task_spec_is_accepted() -> None:
    task_spec = build_valid_exact_text_replace_task_spec()

    validate_task_spec_contract(task_spec)


def test_valid_bounded_exact_text_replace_is_accepted() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        target_path = (
            repository_root
            / task_spec["target_file"]
        )

        source_text = target_path.read_text(
            encoding="utf-8"
        )

        task_spec["edit"] = {
            "type": "exact_text_replace",
            "old_text": source_text,
            "new_text": "updated\n",
        }

        repository_baseline = verify_task_repository_baseline(
            task_spec
        )

        target_identity = capture_task_target_identity(
            task_spec,
            repository_baseline=repository_baseline,
        )

        result = (
            task_runner_module
            .validate_bounded_exact_text_replace(
                task_spec,
                repository_baseline=repository_baseline,
                target_identity=target_identity,
            )
        )

        assert result["edit_type"] == "exact_text_replace"
        assert result["match_count"] == 1
        assert result["target_file"] == task_spec["target_file"]
        assert result["changed_lines"] >= 1


def test_exact_text_replace_missing_source_is_rejected() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        task_spec["edit"] = {
            "type": "exact_text_replace",
            "old_text": "definitely-not-present",
            "new_text": "updated\n",
        }

        repository_baseline = verify_task_repository_baseline(
            task_spec
        )

        target_identity = capture_task_target_identity(
            task_spec,
            repository_baseline=repository_baseline,
        )

        try:
            (
                task_runner_module
                .validate_bounded_exact_text_replace(
                    task_spec,
                    repository_baseline=repository_baseline,
                    target_identity=target_identity,
                )
            )
        except PatchValidationError as exc:
            assert "EXACT_TEXT_NOT_FOUND" in str(exc)
        else:
            raise AssertionError(
                "Expected PatchValidationError."
            )


def test_exact_text_replace_ambiguous_source_is_rejected() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        initial_task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        target_path = (
            repository_root
            / initial_task_spec["target_file"]
        )

        target_path.write_text(
            "duplicate-marker\nduplicate-marker\n",
            encoding="utf-8",
        )

        subprocess.run(
            [
                "git",
                "add",
                initial_task_spec["target_file"],
            ],
            cwd=repository_root,
            check=True,
            capture_output=True,
            text=True,
        )

        subprocess.run(
            [
                "git",
                "commit",
                "-m",
                "Prepare ambiguous exact text fixture",
            ],
            cwd=repository_root,
            check=True,
            capture_output=True,
            text=True,
        )

        new_head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repository_root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

        task_spec = build_target_task_spec(
            repository_root,
            new_head,
        )

        task_spec["edit"] = {
            "type": "exact_text_replace",
            "old_text": "duplicate-marker",
            "new_text": "updated-marker",
        }

        repository_baseline = verify_task_repository_baseline(
            task_spec
        )

        target_identity = capture_task_target_identity(
            task_spec,
            repository_baseline=repository_baseline,
        )

        try:
            (
                task_runner_module
                .validate_bounded_exact_text_replace(
                    task_spec,
                    repository_baseline=repository_baseline,
                    target_identity=target_identity,
                )
            )
        except PatchValidationError as exc:
            assert "EXACT_TEXT_AMBIGUOUS" in str(exc)
        else:
            raise AssertionError(
                "Expected PatchValidationError."
            )


def test_exact_text_replace_changed_line_budget_is_enforced() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        target_path = (
            repository_root
            / task_spec["target_file"]
        )

        source_text = target_path.read_text(
            encoding="utf-8"
        )

        task_spec["edit"] = {
            "type": "exact_text_replace",
            "old_text": source_text,
            "new_text": "one\ntwo\nthree\n",
        }

        task_spec["budgets"]["max_lines_changed"] = 1

        repository_baseline = verify_task_repository_baseline(
            task_spec
        )

        target_identity = capture_task_target_identity(
            task_spec,
            repository_baseline=repository_baseline,
        )

        try:
            (
                task_runner_module
                .validate_bounded_exact_text_replace(
                    task_spec,
                    repository_baseline=repository_baseline,
                    target_identity=target_identity,
                )
            )
        except PatchBudgetError as exc:
            assert "EXACT_TEXT_BUDGET_EXCEEDED" in str(exc)
        else:
            raise AssertionError(
                "Expected PatchBudgetError."
            )


def test_bounded_exact_text_replace_application_changes_exact_target() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        target_path = (
            repository_root
            / task_spec["target_file"]
        )

        source_text = target_path.read_text(
            encoding="utf-8"
        )

        task_spec["edit"] = {
            "type": "exact_text_replace",
            "old_text": source_text,
            "new_text": "updated\n",
        }

        repository_baseline = verify_task_repository_baseline(
            task_spec
        )

        target_identity = capture_task_target_identity(
            task_spec,
            repository_baseline=repository_baseline,
        )

        result = (
            task_runner_module
            .apply_bounded_exact_text_replace(
                task_spec,
                repository_baseline=repository_baseline,
                target_identity=target_identity,
            )
        )

        assert target_path.read_text(
            encoding="utf-8"
        ) == "updated\n"

        assert result["edit_type"] == "exact_text_replace"
        assert result["target_file"] == task_spec["target_file"]
        assert result["changed_lines"] >= 1

        current_head = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repository_root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

        assert current_head == head


def test_exact_text_write_failure_is_patch_application_error() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        run_git(
            repository_root,
            "config",
            "core.fileMode",
            "false",
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        target_path = (
            repository_root
            / task_spec["target_file"]
        )

        source_text = target_path.read_text(
            encoding="utf-8"
        )

        task_spec["edit"] = {
            "type": "exact_text_replace",
            "old_text": source_text,
            "new_text": "updated\n",
        }

        repository_baseline = verify_task_repository_baseline(
            task_spec
        )

        target_identity = capture_task_target_identity(
            task_spec,
            repository_baseline=repository_baseline,
        )

        target_path.chmod(0o444)

        try:
            try:
                (
                    task_runner_module
                    .apply_bounded_exact_text_replace(
                        task_spec,
                        repository_baseline=repository_baseline,
                        target_identity=target_identity,
                    )
                )
            except PatchApplicationError as exc:
                assert "EXACT_TEXT_WRITE_FAILED" in str(exc)
            except PatchValidationError as exc:
                raise AssertionError(
                    "Exact-text write failure must not be "
                    "classified as PatchValidationError."
                ) from exc
            else:
                raise AssertionError(
                    "Expected PatchApplicationError."
                )
        finally:
            target_path.chmod(0o644)

        assert target_path.read_text(
            encoding="utf-8"
        ) == source_text

        assert run_git(
            repository_root,
            "status",
            "--short",
        ) == ""


def test_execution_flow_exact_text_replace_succeeds() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        target_path = (
            repository_root
            / task_spec["target_file"]
        )

        source_text = target_path.read_text(
            encoding="utf-8"
        )

        task_spec["edit"] = {
            "type": "exact_text_replace",
            "old_text": source_text,
            "new_text": "updated\n",
        }

        target_file = task_spec["target_file"]

        task_spec["acceptance_criteria"] = [
            {
                "criterion_id": "AC-001",
                "type": "command_exit",
                "argv": [
                    "python3",
                    "-c",
                    (
                        "from pathlib import Path; "
                        f"assert Path({target_file!r}).read_text("
                        "encoding='utf-8') == 'updated\\n'"
                    ),
                ],
                "expected_exit_code": 0,
            }
        ]

        result = run_bounded_task_execution_flow(
            task_spec
        )

        assert result["terminal_outcome"] == "DONE_SUCCESS"
        assert result["task_success"] is True
        assert result["current_state"]["state"] == "DONE_SUCCESS"

        assert target_path.read_text(
            encoding="utf-8"
        ) == "updated\n"


def test_validation_does_not_mutate_source() -> None:
    task_spec = build_valid_task_spec()
    source_before = copy.deepcopy(task_spec)

    validate_task_spec_contract(task_spec)

    assert task_spec == source_before


def test_unexpected_top_level_key_is_rejected() -> None:
    task_spec = build_valid_task_spec()
    task_spec["priority"] = "high"

    assert_contract_error(
        task_spec,
        "unexpected keys: priority",
    )


def test_unsupported_schema_version_is_rejected() -> None:
    task_spec = build_valid_task_spec()
    task_spec["schema_version"] = 999

    assert_contract_error(
        task_spec,
        "Unsupported TaskSpec schema version",
    )


def test_non_full_git_sha_is_rejected() -> None:
    task_spec = build_valid_task_spec()
    task_spec["repository"]["created_from_head"] = "abc123"

    assert_contract_error(
        task_spec,
        "40-character lowercase hexadecimal Git SHA",
    )


def test_absolute_target_file_is_rejected() -> None:
    task_spec = build_valid_task_spec()
    task_spec["target_file"] = "/etc/passwd"

    assert_contract_error(
        task_spec,
        "repository-relative",
    )


def test_parent_traversal_target_is_rejected() -> None:
    task_spec = build_valid_task_spec()
    task_spec["target_file"] = "../outside.py"

    assert_contract_error(
        task_spec,
        "must not contain '..' traversal",
    )


def test_unsupported_edit_type_is_rejected() -> None:
    task_spec = build_valid_task_spec()
    task_spec["edit"]["type"] = "freeform_rewrite"

    assert_contract_error(
        task_spec,
        "edit.type must be 'unified_diff'",
    )


def test_v1_requires_exactly_one_acceptance_criterion() -> None:
    task_spec = build_valid_task_spec()
    task_spec["acceptance_criteria"] = []

    assert_contract_error(
        task_spec,
        "requires exactly one acceptance criterion",
    )


def test_empty_acceptance_argv_is_rejected() -> None:
    task_spec = build_valid_task_spec()
    task_spec["acceptance_criteria"][0]["argv"] = []

    assert_contract_error(
        task_spec,
        "must be a non-empty list of strings",
    )


def test_boolean_budget_is_rejected_as_non_integer() -> None:
    task_spec = build_valid_task_spec()
    task_spec["budgets"]["max_commands"] = True

    assert_contract_error(
        task_spec,
        "budgets.max_commands must be an integer",
    )


def test_effective_budgets_preserve_lower_requests() -> None:
    task_spec = build_valid_task_spec()

    effective = calculate_effective_budgets(task_spec)

    assert effective == {
        "max_files_changed": 1,
        "max_lines_changed": 20,
        "max_commands": 1,
        "max_retries": 0,
        "timeout_seconds": 30,
    }


def test_effective_budgets_are_clamped_to_local_ceilings() -> None:
    task_spec = build_valid_task_spec()

    task_spec["budgets"] = {
        "max_files_changed": 999,
        "max_lines_changed": 999,
        "max_commands": 999,
        "max_retries": 999,
        "timeout_seconds": 999,
    }

    effective = calculate_effective_budgets(task_spec)

    assert effective == LOCAL_BUDGET_CEILINGS




def run_git(
    cwd: Path,
    *args: str,
) -> str:
    result = subprocess.run(
        [
            "git",
            *args,
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )

    if result.returncode != 0:
        raise AssertionError(
            "Git command failed: "
            f"git {' '.join(args)}\n"
            f"stdout={result.stdout!r}\n"
            f"stderr={result.stderr!r}"
        )

    return result.stdout.strip()


def create_clean_git_repository(
    parent: Path,
) -> tuple[Path, str]:
    repository_root = parent / "repository"
    repository_root.mkdir()

    run_git(
        repository_root,
        "init",
        "-b",
        "main",
    )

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

    tracked_file = repository_root / "example.txt"

    tracked_file.write_text(
        "baseline\n",
        encoding="utf-8",
    )

    run_git(
        repository_root,
        "add",
        "example.txt",
    )

    run_git(
        repository_root,
        "commit",
        "-m",
        "Create test baseline",
    )

    head = run_git(
        repository_root,
        "rev-parse",
        "HEAD",
    )

    return repository_root, head


def build_repository_task_spec(
    repository_root: Path,
    head: str,
) -> dict:
    task_spec = build_valid_task_spec()

    task_spec["repository"] = {
        "root": str(repository_root.resolve()),
        "created_from_head": head,
    }

    return task_spec


def test_clean_repository_baseline_is_accepted() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_repository_task_spec(
            repository_root,
            head,
        )

        baseline = verify_task_repository_baseline(
            task_spec
        )

        assert baseline == {
            "repository_root": str(
                repository_root.resolve()
            ),
            "head": head,
            "status_short": "",
            "dirty": False,
        }


def test_repository_baseline_uses_full_git_sha() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        baseline = capture_repository_baseline(
            repository_root
        )

        assert len(baseline["head"]) == 40
        assert baseline["head"] == head


def test_nested_path_is_not_accepted_as_exact_repository_root() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, _ = create_clean_git_repository(
            Path(temp_dir)
        )

        nested_directory = repository_root / "nested"
        nested_directory.mkdir()

        try:
            capture_repository_baseline(
                nested_directory
            )
        except RepositoryIdentityError as exc:
            assert (
                "does not match the exact Git top-level directory"
                in str(exc)
            )
        else:
            raise AssertionError(
                "Expected RepositoryIdentityError."
            )


def test_repo_drift_is_rejected() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, _ = create_clean_git_repository(
            Path(temp_dir)
        )

        stale_head = "b" * 40

        task_spec = build_repository_task_spec(
            repository_root,
            stale_head,
        )

        try:
            verify_task_repository_baseline(
                task_spec
            )
        except RepoDriftDetectedError as exc:
            assert "REPO_DRIFT_DETECTED" in str(exc)
        else:
            raise AssertionError(
                "Expected RepoDriftDetectedError."
            )


def test_dirty_repository_baseline_is_rejected() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_repository_task_spec(
            repository_root,
            head,
        )

        tracked_file = repository_root / "example.txt"

        tracked_file.write_text(
            "unexpected external change\n",
            encoding="utf-8",
        )

        try:
            verify_task_repository_baseline(
                task_spec
            )
        except DirtyRepositoryBaselineError as exc:
            assert (
                "DIRTY_REPOSITORY_BASELINE"
                in str(exc)
            )
        else:
            raise AssertionError(
                "Expected DirtyRepositoryBaselineError."
            )




def build_target_task_spec(
    repository_root: Path,
    head: str,
    *,
    target_file: str = "example.txt",
) -> dict:
    task_spec = build_repository_task_spec(
        repository_root,
        head,
    )

    task_spec["target_file"] = target_file

    return task_spec


def test_build_bounded_task_spec_constructs_canonical_valid_spec() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        edit = {
            "type": "exact_text_replace",
            "old_text": "baseline\\n",
            "new_text": "updated\\n",
        }

        acceptance_argv = [
            "python3",
            "-c",
            (
                "from pathlib import Path; "
                "raise SystemExit("
                "0 if Path('example.txt').read_text("
                "encoding='utf-8') == 'updated\\\\n' else 1"
                ")"
            ),
        ]

        task_spec = task_runner.build_bounded_task_spec(
            task_id="T-CONSTRUCTOR-001",
            goal="Replace exact text and verify it.",
            repository_root=repository_root,
            target_file="example.txt",
            edit=edit,
            acceptance_argv=acceptance_argv,
        )

        assert task_spec == {
            "schema_version": (
                task_runner.TASK_SPEC_SCHEMA_VERSION
            ),
            "record_type": (
                task_runner.TASK_SPEC_RECORD_TYPE
            ),
            "task_id": "T-CONSTRUCTOR-001",
            "goal": "Replace exact text and verify it.",
            "repository": {
                "root": str(repository_root.resolve()),
                "created_from_head": head,
            },
            "target_file": "example.txt",
            "edit": edit,
            "acceptance_criteria": [
                {
                    "criterion_id": "AC-001",
                    "type": "command_exit",
                    "argv": acceptance_argv,
                    "expected_exit_code": 0,
                }
            ],
            "budgets": dict(
                task_runner.LOCAL_BUDGET_CEILINGS
            ),
        }

        validate_task_spec_contract(task_spec)


def test_ai_task_build_cli_stdin_outputs_canonical_spec_without_execution() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        workbench_root = (
            Path(__file__)
            .resolve()
            .parent
            .parent
        )

        target_path = (
            repository_root
            / "example.txt"
        )

        target_before = target_path.read_text(
            encoding="utf-8"
        )

        intent = {
            "task_id": "T-BUILD-CLI-001",
            "goal": (
                "Build one canonical bounded TaskSpec "
                "without executing it."
            ),
            "repository_root": str(
                repository_root.resolve()
            ),
            "target_file": "example.txt",
            "edit": {
                "type": "exact_text_replace",
                "old_text": "baseline\\n",
                "new_text": "updated\\n",
            },
            "acceptance_argv": [
                "python3",
                "-c",
                (
                    "from pathlib import Path; "
                    "raise SystemExit("
                    "0 if Path('example.txt').read_text("
                    "encoding='utf-8') == 'updated\\\\n' else 1"
                    ")"
                ),
            ],
        }

        result = subprocess.run(
            [
                str(
                    workbench_root
                    / "ai"
                ),
                "task",
                "build",
                "-",
            ],
            input=json.dumps(
                intent
            ),
            text=True,
            capture_output=True,
            cwd=workbench_root,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        assert result.stderr == ""

        task_spec = json.loads(
            result.stdout
        )

        assert task_spec == {
            "schema_version": (
                task_runner.TASK_SPEC_SCHEMA_VERSION
            ),
            "record_type": (
                task_runner.TASK_SPEC_RECORD_TYPE
            ),
            "task_id": "T-BUILD-CLI-001",
            "goal": (
                "Build one canonical bounded TaskSpec "
                "without executing it."
            ),
            "repository": {
                "root": str(
                    repository_root.resolve()
                ),
                "created_from_head": head,
            },
            "target_file": "example.txt",
            "edit": intent["edit"],
            "acceptance_criteria": [
                {
                    "criterion_id": "AC-001",
                    "type": "command_exit",
                    "argv": intent[
                        "acceptance_argv"
                    ],
                    "expected_exit_code": 0,
                }
            ],
            "budgets": dict(
                task_runner.LOCAL_BUDGET_CEILINGS
            ),
        }

        task_runner.validate_task_spec_contract(
            task_spec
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


def test_existing_target_file_identity_is_captured() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        baseline = verify_task_repository_baseline(
            task_spec
        )

        identity = capture_task_target_identity(
            task_spec,
            repository_baseline=baseline,
        )

        expected_target = (
            repository_root
            / "example.txt"
        ).resolve()

        assert identity["declared_relative_path"] == "example.txt"
        assert identity["resolved_path"] == str(expected_target)
        assert identity["repository_root"] == str(
            repository_root.resolve()
        )
        assert identity["size_bytes"] == len(b"baseline\n")
        assert identity["declared_path_is_symlink"] is False


def test_target_file_sha256_matches_exact_content() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        sample_file = Path(temp_dir) / "sample.bin"
        sample_content = b"exact-workbench-content\n"

        sample_file.write_bytes(sample_content)

        actual = calculate_file_sha256(
            sample_file
        )

        expected = hashlib.sha256(
            sample_content
        ).hexdigest()

        assert actual == expected
        assert len(actual) == 64


def test_missing_target_file_is_rejected() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
            target_file="missing.txt",
        )

        baseline = verify_task_repository_baseline(
            task_spec
        )

        try:
            capture_task_target_identity(
                task_spec,
                repository_baseline=baseline,
            )
        except TargetFilePolicyError as exc:
            assert "TARGET_FILE_NOT_FOUND" in str(exc)
        else:
            raise AssertionError(
                "Expected TargetFilePolicyError."
            )


def test_directory_target_is_rejected() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        target_directory = repository_root / "target-dir"
        target_directory.mkdir()

        task_spec = build_target_task_spec(
            repository_root,
            head,
            target_file="target-dir",
        )

        baseline = verify_task_repository_baseline(
            task_spec
        )

        try:
            capture_task_target_identity(
                task_spec,
                repository_baseline=baseline,
            )
        except TargetFilePolicyError as exc:
            assert "TARGET_NOT_REGULAR_FILE" in str(exc)
        else:
            raise AssertionError(
                "Expected TargetFilePolicyError."
            )


def test_symlink_escape_outside_repository_is_rejected() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(temp_dir)

        repository_root, head = create_clean_git_repository(
            temp_root
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
            target_file="escape.txt",
        )

        baseline = verify_task_repository_baseline(
            task_spec
        )

        outside_file = temp_root / "outside.txt"

        outside_file.write_text(
            "outside repository\n",
            encoding="utf-8",
        )

        symlink_file = repository_root / "escape.txt"

        symlink_file.symlink_to(
            outside_file
        )

        try:
            capture_task_target_identity(
                task_spec,
                repository_baseline=baseline,
            )
        except TargetFilePolicyError as exc:
            assert "TARGET_PATH_ESCAPE" in str(exc)
        else:
            raise AssertionError(
                "Expected TargetFilePolicyError."
            )




def build_example_patch(
    *,
    old_text: str = "baseline",
    new_text: str = "updated",
    target_file: str = "example.txt",
) -> str:
    return (
        f"diff --git a/{target_file} b/{target_file}\n"
        f"--- a/{target_file}\n"
        f"+++ b/{target_file}\n"
        "@@ -1 +1 @@\n"
        f"-{old_text}\n"
        f"+{new_text}\n"
    )


def prepare_patch_validation_context(
    temp_root: Path,
) -> tuple[
    Path,
    dict,
    dict,
    dict,
]:
    repository_root, head = create_clean_git_repository(
        temp_root
    )

    task_spec = build_target_task_spec(
        repository_root,
        head,
    )

    task_spec["edit"]["patch"] = build_example_patch()

    baseline = verify_task_repository_baseline(
        task_spec
    )

    target_identity = capture_task_target_identity(
        task_spec,
        repository_baseline=baseline,
    )

    return (
        repository_root,
        task_spec,
        baseline,
        target_identity,
    )


def test_valid_bounded_unified_diff_is_accepted() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        (
            _,
            task_spec,
            baseline,
            target_identity,
        ) = prepare_patch_validation_context(
            Path(temp_dir)
        )

        result = validate_bounded_unified_diff(
            task_spec,
            repository_baseline=baseline,
            target_identity=target_identity,
        )

        assert result["target_file"] == "example.txt"
        assert result["added_lines"] == 1
        assert result["removed_lines"] == 1
        assert result["changed_lines"] == 2
        assert result["effective_max_lines_changed"] == 20
        assert result["pre_apply_sha256_verified"] is True
        assert result["git_apply_check_passed"] is True


def test_multi_file_patch_is_rejected() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(temp_dir)

        (
            repository_root,
            task_spec,
            _,
            _,
        ) = prepare_patch_validation_context(
            temp_root
        )

        second_file = repository_root / "second.txt"
        second_file.write_text(
            "second-baseline\n",
            encoding="utf-8",
        )

        run_git(
            repository_root,
            "add",
            "second.txt",
        )

        run_git(
            repository_root,
            "commit",
            "-m",
            "Add second test file",
        )

        new_head = run_git(
            repository_root,
            "rev-parse",
            "HEAD",
        )

        task_spec["repository"]["created_from_head"] = new_head

        baseline = verify_task_repository_baseline(
            task_spec
        )

        target_identity = capture_task_target_identity(
            task_spec,
            repository_baseline=baseline,
        )

        task_spec["edit"]["patch"] = (
            build_example_patch()
            + build_example_patch(
                old_text="second-baseline",
                new_text="second-updated",
                target_file="second.txt",
            )
        )

        try:
            validate_bounded_unified_diff(
                task_spec,
                repository_baseline=baseline,
                target_identity=target_identity,
            )
        except PatchScopeError as exc:
            assert "requires exactly one patched file" in str(exc)
        else:
            raise AssertionError(
                "Expected PatchScopeError."
            )


def test_patch_for_wrong_target_is_rejected() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_root = Path(temp_dir)

        (
            repository_root,
            task_spec,
            _,
            _,
        ) = prepare_patch_validation_context(
            temp_root
        )

        second_file = repository_root / "second.txt"
        second_file.write_text(
            "second-baseline\n",
            encoding="utf-8",
        )

        run_git(
            repository_root,
            "add",
            "second.txt",
        )

        run_git(
            repository_root,
            "commit",
            "-m",
            "Add second test file",
        )

        new_head = run_git(
            repository_root,
            "rev-parse",
            "HEAD",
        )

        task_spec["repository"]["created_from_head"] = new_head

        baseline = verify_task_repository_baseline(
            task_spec
        )

        target_identity = capture_task_target_identity(
            task_spec,
            repository_baseline=baseline,
        )

        task_spec["edit"]["patch"] = build_example_patch(
            old_text="second-baseline",
            new_text="second-updated",
            target_file="second.txt",
        )

        try:
            validate_bounded_unified_diff(
                task_spec,
                repository_baseline=baseline,
                target_identity=target_identity,
            )
        except PatchScopeError as exc:
            assert "patch target does not match" in str(exc)
        else:
            raise AssertionError(
                "Expected PatchScopeError."
            )


def test_patch_changed_line_budget_is_enforced() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        (
            _,
            task_spec,
            baseline,
            target_identity,
        ) = prepare_patch_validation_context(
            Path(temp_dir)
        )

        task_spec["budgets"]["max_lines_changed"] = 1

        try:
            validate_bounded_unified_diff(
                task_spec,
                repository_baseline=baseline,
                target_identity=target_identity,
            )
        except PatchBudgetError as exc:
            assert "PATCH_BUDGET_EXCEEDED" in str(exc)
        else:
            raise AssertionError(
                "Expected PatchBudgetError."
            )


def test_malformed_patch_is_rejected() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        (
            _,
            task_spec,
            baseline,
            target_identity,
        ) = prepare_patch_validation_context(
            Path(temp_dir)
        )

        task_spec["edit"]["patch"] = (
            "this is not a unified diff\n"
        )

        try:
            validate_bounded_unified_diff(
                task_spec,
                repository_baseline=baseline,
                target_identity=target_identity,
            )
        except PatchValidationError as exc:
            assert "MALFORMED_PATCH" in str(exc)
        else:
            raise AssertionError(
                "Expected PatchValidationError."
            )


def test_target_hash_drift_before_apply_is_rejected() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        (
            repository_root,
            task_spec,
            baseline,
            target_identity,
        ) = prepare_patch_validation_context(
            Path(temp_dir)
        )

        target_file = repository_root / "example.txt"

        target_file.write_text(
            "external-change-after-identity\n",
            encoding="utf-8",
        )

        try:
            validate_bounded_unified_diff(
                task_spec,
                repository_baseline=baseline,
                target_identity=target_identity,
            )
        except TargetFileDriftDetectedError as exc:
            assert "TARGET_FILE_DRIFT_DETECTED" in str(exc)
        else:
            raise AssertionError(
                "Expected TargetFileDriftDetectedError."
            )




def test_bounded_patch_application_changes_exact_target() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        (
            repository_root,
            task_spec,
            baseline,
            target_identity,
        ) = prepare_patch_validation_context(
            Path(temp_dir)
        )

        result = apply_bounded_unified_diff(
            task_spec,
            repository_baseline=baseline,
            target_identity=target_identity,
        )

        target_file = repository_root / "example.txt"

        assert target_file.read_text(
            encoding="utf-8"
        ) == "updated\n"

        assert result["patch_applied"] is True
        assert result["target_file"] == "example.txt"
        assert result["changed_files"] == [
            "example.txt"
        ]
        assert result["unexpected_files"] == []
        assert result["added_lines"] == 1
        assert result["removed_lines"] == 1
        assert result["changed_lines"] == 2
        assert result["git_head_unchanged"] is True
        assert result["target_hash_changed"] is True
        assert (
            result["pre_apply_sha256"]
            != result["post_apply_sha256"]
        )
        assert (
            result["automatic_rollback_performed"]
            is False
        )

        assert capture_worktree_changed_paths(
            repository_root
        ) == ["example.txt"]


def test_bounded_patch_application_does_not_create_commit() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        (
            repository_root,
            task_spec,
            baseline,
            target_identity,
        ) = prepare_patch_validation_context(
            Path(temp_dir)
        )

        head_before = run_git(
            repository_root,
            "rev-parse",
            "HEAD",
        )

        result = apply_bounded_unified_diff(
            task_spec,
            repository_baseline=baseline,
            target_identity=target_identity,
        )

        head_after = run_git(
            repository_root,
            "rev-parse",
            "HEAD",
        )

        assert head_after == head_before
        assert result["git_head_before"] == head_before
        assert result["git_head_after"] == head_after


def test_external_change_before_apply_is_rejected_and_preserved() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        (
            repository_root,
            task_spec,
            baseline,
            target_identity,
        ) = prepare_patch_validation_context(
            Path(temp_dir)
        )

        unexpected_file = (
            repository_root
            / "unexpected.txt"
        )

        unexpected_file.write_text(
            "external work\n",
            encoding="utf-8",
        )

        try:
            apply_bounded_unified_diff(
                task_spec,
                repository_baseline=baseline,
                target_identity=target_identity,
            )
        except ExternalChangeDetectedError as exc:
            assert "EXTERNAL_CHANGE_DETECTED" in str(exc)
        else:
            raise AssertionError(
                "Expected ExternalChangeDetectedError."
            )

        assert unexpected_file.read_text(
            encoding="utf-8"
        ) == "external work\n"

        assert (
            repository_root
            / "example.txt"
        ).read_text(
            encoding="utf-8"
        ) == "baseline\n"


def test_unexpected_post_apply_change_is_detected_and_preserved() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        (
            repository_root,
            task_spec,
            baseline,
            target_identity,
        ) = prepare_patch_validation_context(
            Path(temp_dir)
        )

        original_git_input_runner = (
            task_runner_module._run_git_with_text_input
        )

        injected = {
            "done": False,
        }

        def run_with_injected_external_change(
            *,
            argv: list[str],
            cwd: Path,
            input_text: str,
        ) -> dict:
            result = original_git_input_runner(
                argv=argv,
                cwd=cwd,
                input_text=input_text,
            )

            is_real_apply = (
                len(argv) >= 2
                and argv[0] == "git"
                and argv[1] == "apply"
                and "--check" not in argv
                and "--numstat" not in argv
            )

            if (
                is_real_apply
                and result["ok"]
                and not injected["done"]
            ):
                unexpected_file = (
                    repository_root
                    / "concurrent-external.txt"
                )

                unexpected_file.write_text(
                    "concurrent external work\n",
                    encoding="utf-8",
                )

                injected["done"] = True

            return result

        with mock_object.object(
            task_runner_module,
            "_run_git_with_text_input",
            side_effect=run_with_injected_external_change,
        ):
            try:
                apply_bounded_unified_diff(
                    task_spec,
                    repository_baseline=baseline,
                    target_identity=target_identity,
                )
            except ExternalChangeDetectedError as exc:
                assert "EXTERNAL_CHANGE_DETECTED" in str(exc)
                assert "no automatic rollback" in str(exc)
            else:
                raise AssertionError(
                    "Expected ExternalChangeDetectedError."
                )

        assert (
            repository_root
            / "example.txt"
        ).read_text(
            encoding="utf-8"
        ) == "updated\n"

        assert (
            repository_root
            / "concurrent-external.txt"
        ).read_text(
            encoding="utf-8"
        ) == "concurrent external work\n"

        assert capture_worktree_changed_paths(
            repository_root
        ) == [
            "concurrent-external.txt",
            "example.txt",
        ]




def test_unsafe_task_id_is_rejected() -> None:
    task_spec = build_valid_task_spec()
    task_spec["task_id"] = "../outside"

    assert_contract_error(
        task_spec,
        "task_id must match",
    )


def test_workbench_internal_target_is_rejected() -> None:
    task_spec = build_valid_task_spec()
    task_spec["target_file"] = (
        ".workbench/tasks/T-001/state.json"
    )

    assert_contract_error(
        task_spec,
        "reserved .workbench internal state",
    )




def test_task_capsule_creation_writes_initial_artifacts() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        baseline = verify_task_repository_baseline(
            task_spec
        )

        result = prepare_task_capsule(
            task_spec,
            repository_baseline=baseline,
        )

        capsule_dir = Path(
            result["capsule_dir"]
        )

        assert capsule_dir == (
            repository_root
            / ".workbench"
            / "tasks"
            / "T-001"
        )

        assert (
            capsule_dir
            / "evidence"
        ).is_dir()

        assert (
            capsule_dir
            / "artifacts"
        ).is_dir()

        assert (
            capsule_dir
            / "candidates"
        ).is_dir()

        saved_task = json.loads(
            (
                capsule_dir
                / "task.json"
            ).read_text(
                encoding="utf-8"
            )
        )

        assert saved_task == task_spec

        state = json.loads(
            (
                capsule_dir
                / "state.json"
            ).read_text(
                encoding="utf-8"
            )
        )

        assert state["schema_version"] == 1
        assert state["task_id"] == "T-001"
        assert state["state"] == "RECEIVED"
        assert (
            state["last_journal_event_id"]
            == "evt-000001"
        )

        journal_lines = [
            line
            for line in (
                capsule_dir
                / "journal.jsonl"
            ).read_text(
                encoding="utf-8"
            ).splitlines()
            if line
        ]

        assert len(journal_lines) == 1

        first_event = json.loads(
            journal_lines[0]
        )

        assert first_event["event_id"] == "evt-000001"
        assert first_event["task_id"] == "T-001"
        assert first_event["state"] == "RECEIVED"
        assert (
            first_event["event_type"]
            == "task_received"
        )

        post_capsule_baseline = capture_repository_baseline(
            repository_root
        )

        assert post_capsule_baseline["dirty"] is False

        assert capture_worktree_changed_paths(
            repository_root
        ) == []


def test_duplicate_task_capsule_is_rejected_without_overwrite() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        baseline = verify_task_repository_baseline(
            task_spec
        )

        first_result = prepare_task_capsule(
            task_spec,
            repository_baseline=baseline,
        )

        task_path = Path(
            first_result["task_path"]
        )

        task_before = task_path.read_text(
            encoding="utf-8"
        )

        try:
            prepare_task_capsule(
                task_spec,
                repository_baseline=baseline,
            )
        except TaskCapsuleError as exc:
            assert "TASK_CAPSULE_EXISTS" in str(exc)
        else:
            raise AssertionError(
                "Expected TaskCapsuleError."
            )

        assert task_path.read_text(
            encoding="utf-8"
        ) == task_before


def test_task_state_write_is_atomic_and_leaves_no_temp_file() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        baseline = verify_task_repository_baseline(
            task_spec
        )

        result = prepare_task_capsule(
            task_spec,
            repository_baseline=baseline,
        )

        capsule_dir = Path(
            result["capsule_dir"]
        )

        updated_state = dict(
            result["initial_state"]
        )

        updated_state["state"] = "VALIDATING"
        updated_state["last_journal_event_id"] = (
            "evt-000002"
        )

        state_path = write_task_state(
            capsule_dir=capsule_dir,
            state_record=updated_state,
        )

        saved_state = json.loads(
            state_path.read_text(
                encoding="utf-8"
            )
        )

        assert saved_state == updated_state

        assert not (
            capsule_dir
            / ".state.json.tmp"
        ).exists()


def test_task_journal_append_preserves_previous_events() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        baseline = verify_task_repository_baseline(
            task_spec
        )

        result = prepare_task_capsule(
            task_spec,
            repository_baseline=baseline,
        )

        capsule_dir = Path(
            result["capsule_dir"]
        )

        second_event = append_task_journal_event(
            capsule_dir=capsule_dir,
            task_id="T-001",
            state="VALIDATING",
            event_type="validation_started",
            decision_reason=(
                "Repository and target validation started."
            ),
        )

        assert second_event["event_id"] == "evt-000002"

        journal_lines = [
            line
            for line in (
                capsule_dir
                / "journal.jsonl"
            ).read_text(
                encoding="utf-8"
            ).splitlines()
            if line
        ]

        assert len(journal_lines) == 2

        first_event = json.loads(
            journal_lines[0]
        )

        saved_second_event = json.loads(
            journal_lines[1]
        )

        assert first_event["event_id"] == "evt-000001"
        assert (
            first_event["event_type"]
            == "task_received"
        )

        assert (
            saved_second_event
            == second_event
        )




def test_invalid_task_state_transition_is_rejected() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        baseline = verify_task_repository_baseline(
            task_spec
        )

        result = prepare_task_capsule(
            task_spec,
            repository_baseline=baseline,
        )

        capsule_dir = Path(
            result["capsule_dir"]
        )

        try:
            transition_task_state(
                capsule_dir=capsule_dir,
                state_record=result["initial_state"],
                new_state="EXECUTING",
                event_type="invalid_test_transition",
                decision_reason=(
                    "Test must reject skipping required states."
                ),
            )
        except TaskStateTransitionError as exc:
            assert (
                "INVALID_TASK_STATE_TRANSITION"
                in str(exc)
            )
        else:
            raise AssertionError(
                "Expected TaskStateTransitionError."
            )

        state = json.loads(
            (
                capsule_dir
                / "state.json"
            ).read_text(
                encoding="utf-8"
            )
        )

        assert state["state"] == "RECEIVED"

        journal_lines = [
            line
            for line in (
                capsule_dir
                / "journal.jsonl"
            ).read_text(
                encoding="utf-8"
            ).splitlines()
            if line
        ]

        assert len(journal_lines) == 1


def test_bounded_execution_flow_records_exact_state_progression() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        task_spec["edit"]["patch"] = build_example_patch()

        task_spec["acceptance_criteria"][0]["argv"] = [
            sys.executable,
            "-c",
            "print('integrated-acceptance-ok')",
        ]

        result = run_bounded_task_execution_flow(
            task_spec
        )

        capsule_dir = Path(
            result["capsule"]["capsule_dir"]
        )

        assert (
            repository_root
            / "example.txt"
        ).read_text(
            encoding="utf-8"
        ) == "updated\n"

        journal_events = [
            json.loads(line)
            for line in (
                capsule_dir
                / "journal.jsonl"
            ).read_text(
                encoding="utf-8"
            ).splitlines()
            if line
        ]

        assert [
            event["state"]
            for event in journal_events
        ] == [
            "RECEIVED",
            "VALIDATING",
            "PREPARING",
            "EXECUTING",
            "CAPTURING",
            "CHECKING",
            "CHECKING",
            "CHECKING",
            "FINALIZING",
            "DONE_SUCCESS",
        ]

        assert [
            event["event_id"]
            for event in journal_events
        ] == [
            "evt-000001",
            "evt-000002",
            "evt-000003",
            "evt-000004",
            "evt-000005",
            "evt-000006",
            "evt-000007",
            "evt-000008",
            "evt-000009",
            "evt-000010",
        ]

        state = json.loads(
            (
                capsule_dir
                / "state.json"
            ).read_text(
                encoding="utf-8"
            )
        )

        assert state["state"] == "DONE_SUCCESS"
        assert (
            state["last_journal_event_id"]
            == "evt-000010"
        )

        assert (
            result["current_state"]["state"]
            == "DONE_SUCCESS"
        )

        assert (
            result["application_result"]["patch_applied"]
            is True
        )

        assert result["acceptance_executed"] is True

        assert (
            result["acceptance_result"]["criterion_status"]
            == "passed"
        )

        assert (
            result["acceptance_result"]["criterion_passed"]
            is True
        )

        assert result["task_success_decided"] is True
        assert result["task_success"] is True
        assert result["terminal_outcome"] == "DONE_SUCCESS"

        criteria = result["criteria_result"]

        assert criteria["all_task_criteria_passed"] is True
        assert criteria["all_system_criteria_passed"] is True

        assert [
            criterion["criterion_id"]
            for criterion in criteria["system_criteria"]
        ] == [
            "SYSTEM-AC-001",
            "SYSTEM-AC-002",
            "SYSTEM-AC-003",
            "SYSTEM-AC-004",
            "SYSTEM-AC-005",
        ]

        assert result["report_generated"] is True

        report_path = Path(
            result[
                "report_result"
            ][
                "report_path"
            ]
        )

        digest_path = Path(
            result[
                "digest_result"
            ][
                "digest_path"
            ]
        )

        assert report_path.is_file()
        assert digest_path.is_file()

        report = json.loads(
            report_path.read_text(
                encoding="utf-8"
            )
        )

        assert (
            report["record_type"]
            == "task_execution_report"
        )

        assert (
            report["terminal_outcome"]
            == "DONE_SUCCESS"
        )

        assert report["task_success"] is True

        assert (
            report["state"]["current_state"]
            == "DONE_SUCCESS"
        )

        assert (
            report[
                "evidence_coverage"
            ][
                "complete"
            ]
            is True
        )

        assert (
            report[
                "evidence_coverage"
            ][
                "criteria_total"
            ]
            == 6
        )

        assert (
            report[
                "evidence_coverage"
            ][
                "criteria_with_factual_status"
            ]
            == 6
        )

        assert (
            report[
                "evidence_references"
            ][
                "task_spec"
            ]
            == "task.json"
        )

        assert (
            report[
                "evidence_references"
            ][
                "journal"
            ]
            == "journal.jsonl"
        )

        digest = digest_path.read_text(
            encoding="utf-8"
        )

        assert (
            "# Linux AI Workbench task digest"
            in digest
        )

        assert "DONE_SUCCESS" in digest
        assert "SYSTEM-AC-005" in digest
        assert "report.json" in digest


def test_corrected_structural_patch_retry_with_same_id_succeeds() -> None:
    """
    Define the desired safe-retry contract for structural patch rejection.

    Desired behavior:
        malformed structural patch
        -> rejected before task capsule creation
        -> target remains unchanged
        -> corrected TaskSpec keeps the same task_id
        -> corrected retry succeeds normally

    Policy-budget rejection semantics remain independently protected by
    test_execution_flow_policy_stop_is_journaled.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        configure_acceptance_command(
            task_spec,
            python_code=(
                "from pathlib import Path; "
                "assert Path('example.txt').read_text("
                "encoding='utf-8') == 'updated\\n'"
            ),
        )

        task_spec["edit"]["patch"] = (
            "--- a/example.txt\n"
            "+++ b/example.txt\n"
            "@@ -1 +1 @@\n"
            "-baseline\n"
            "+updated\n"
        )

        try:
            run_bounded_task_execution_flow(
                task_spec
            )
        except PatchValidationError as exc:
            assert "MALFORMED_PATCH" in str(exc)
        else:
            raise AssertionError(
                "Expected PatchValidationError for malformed "
                "structural patch."
            )

        capsule_dir = (
            repository_root
            / ".workbench"
            / "tasks"
            / task_spec["task_id"]
        )

        assert not capsule_dir.exists()

        target_file = (
            repository_root
            / "example.txt"
        )

        assert target_file.read_text(
            encoding="utf-8"
        ) == "baseline\n"

        task_spec["edit"]["patch"] = build_example_patch()

        result = run_bounded_task_execution_flow(
            task_spec
        )

        assert result["terminal_outcome"] == "DONE_SUCCESS"
        assert result["task_success"] is True
        assert capsule_dir.is_dir()

        assert target_file.read_text(
            encoding="utf-8"
        ) == "updated\n"


def test_execution_flow_policy_stop_is_journaled() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        task_spec["edit"]["patch"] = build_example_patch()

        task_spec["budgets"]["max_lines_changed"] = 1

        try:
            run_bounded_task_execution_flow(
                task_spec
            )
        except PatchBudgetError as exc:
            assert "PATCH_BUDGET_EXCEEDED" in str(exc)
        else:
            raise AssertionError(
                "Expected PatchBudgetError."
            )

        capsule_dir = (
            repository_root
            / ".workbench"
            / "tasks"
            / "T-001"
        )

        state = json.loads(
            (
                capsule_dir
                / "state.json"
            ).read_text(
                encoding="utf-8"
            )
        )

        assert state["state"] == "POLICY_STOP"
        assert (
            state["last_journal_event_id"]
            == "evt-000003"
        )

        journal_events = [
            json.loads(line)
            for line in (
                capsule_dir
                / "journal.jsonl"
            ).read_text(
                encoding="utf-8"
            ).splitlines()
            if line
        ]

        assert [
            event["state"]
            for event in journal_events
        ] == [
            "RECEIVED",
            "VALIDATING",
            "POLICY_STOP",
        ]

        assert (
            journal_events[-1]["event_type"]
            == "policy_stop"
        )

        assert (
            "PatchBudgetError"
            in journal_events[-1]["decision_reason"]
        )

        assert (
            repository_root
            / "example.txt"
        ).read_text(
            encoding="utf-8"
        ) == "baseline\n"




def test_unsafe_acceptance_criterion_id_is_rejected() -> None:
    task_spec = build_valid_task_spec()

    task_spec["acceptance_criteria"][0][
        "criterion_id"
    ] = "../outside"

    assert_contract_error(
        task_spec,
        "criterion_id must match",
    )




def configure_acceptance_command(
    task_spec: dict,
    *,
    python_code: str,
    expected_exit_code: int = 0,
) -> None:
    task_spec["acceptance_criteria"][0]["argv"] = [
        sys.executable,
        "-c",
        python_code,
    ]

    task_spec["acceptance_criteria"][0][
        "expected_exit_code"
    ] = expected_exit_code


def test_acceptance_success_persists_raw_and_hashed_evidence() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        task_spec["edit"]["patch"] = build_example_patch()

        configure_acceptance_command(
            task_spec,
            python_code=(
                "import sys; "
                "print('acceptance-out'); "
                "print('acceptance-err', file=sys.stderr)"
            ),
        )

        result = run_bounded_task_execution_flow(
            task_spec
        )

        acceptance = result[
            "acceptance_result"
        ]

        assert result["acceptance_executed"] is True
        assert acceptance["criterion_status"] == "passed"
        assert acceptance["criterion_passed"] is True
        assert acceptance["execution_status"] == "success"
        assert acceptance["exit_code"] == 0

        stdout_path = Path(
            acceptance["stdout_path"]
        )
        stderr_path = Path(
            acceptance["stderr_path"]
        )
        evidence_path = Path(
            acceptance["evidence_path"]
        )

        assert stdout_path.read_text(
            encoding="utf-8"
        ) == "acceptance-out\n"

        assert stderr_path.read_text(
            encoding="utf-8"
        ) == "acceptance-err\n"

        assert evidence_path.is_file()

        assert acceptance["stdout_sha256"] == (
            hashlib.sha256(
                stdout_path.read_bytes()
            ).hexdigest()
        )

        assert acceptance["stderr_sha256"] == (
            hashlib.sha256(
                stderr_path.read_bytes()
            ).hexdigest()
        )

        evidence = json.loads(
            evidence_path.read_text(
                encoding="utf-8"
            )
        )

        assert (
            evidence["record_type"]
            == "acceptance_command_evidence"
        )

        assert (
            evidence["outcome"]["criterion_status"]
            == "passed"
        )

        assert (
            evidence["stdout"]["sha256"]
            == acceptance["stdout_sha256"]
        )

        assert (
            evidence["stderr"]["sha256"]
            == acceptance["stderr_sha256"]
        )

        assert (
            result["current_state"]["state"]
            == "DONE_SUCCESS"
        )
        assert result["task_success_decided"] is True
        assert result["task_success"] is True
        assert result["terminal_outcome"] == "DONE_SUCCESS"
        assert result["report_generated"] is True

        assert Path(
            result[
                "report_result"
            ][
                "report_path"
            ]
        ).is_file()

        assert Path(
            result[
                "digest_result"
            ][
                "digest_path"
            ]
        ).is_file()


def test_acceptance_exit_mismatch_is_factual_failed_result() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        task_spec["edit"]["patch"] = build_example_patch()

        configure_acceptance_command(
            task_spec,
            python_code="raise SystemExit(7)",
            expected_exit_code=0,
        )

        result = run_bounded_task_execution_flow(
            task_spec
        )

        acceptance = result[
            "acceptance_result"
        ]

        assert result["acceptance_executed"] is True
        assert acceptance["execution_status"] == "command_failed"
        assert acceptance["exit_code"] == 7
        assert acceptance["expected_exit_code"] == 0
        assert acceptance["criterion_status"] == "failed"
        assert acceptance["criterion_passed"] is False

        assert (
            result["current_state"]["state"]
            == "ACCEPTANCE_FAILED"
        )
        assert result["task_success_decided"] is True
        assert result["task_success"] is False
        assert (
            result["terminal_outcome"]
            == "ACCEPTANCE_FAILED"
        )
        assert result["report_generated"] is True

        failed_report = json.loads(
            Path(
                result[
                    "report_result"
                ][
                    "report_path"
                ]
            ).read_text(
                encoding="utf-8"
            )
        )

        assert (
            failed_report[
                "terminal_outcome"
            ]
            == "ACCEPTANCE_FAILED"
        )

        assert (
            failed_report[
                "task_success"
            ]
            is False
        )

        assert (
            failed_report[
                "criteria"
            ][
                "all_task_criteria_passed"
            ]
            is False
        )

        assert (
            failed_report[
                "evidence_coverage"
            ][
                "complete"
            ]
            is True
        )

        failed_digest = Path(
            result[
                "digest_result"
            ][
                "digest_path"
            ]
        ).read_text(
            encoding="utf-8"
        )

        assert (
            "ACCEPTANCE_FAILED"
            in failed_digest
        )

        assert Path(
            acceptance["evidence_path"]
        ).is_file()


def test_acceptance_timeout_is_captured_without_success_claim() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        task_spec["edit"]["patch"] = build_example_patch()

        task_spec["budgets"]["timeout_seconds"] = 1

        configure_acceptance_command(
            task_spec,
            python_code=(
                "import time; "
                "time.sleep(2)"
            ),
        )

        result = run_bounded_task_execution_flow(
            task_spec
        )

        acceptance = result[
            "acceptance_result"
        ]

        assert result["acceptance_executed"] is True
        assert acceptance["execution_status"] == "timeout"
        assert acceptance["exit_code"] is None
        assert acceptance["criterion_status"] == "failed"
        assert acceptance["criterion_passed"] is False

        evidence = json.loads(
            Path(
                acceptance["evidence_path"]
            ).read_text(
                encoding="utf-8"
            )
        )

        assert (
            evidence["outcome"]["execution_error_type"]
            == "TimeoutExpired"
        )

        assert (
            result["current_state"]["state"]
            == "ACCEPTANCE_FAILED"
        )
        assert result["task_success_decided"] is True
        assert result["task_success"] is False
        assert (
            result["terminal_outcome"]
            == "ACCEPTANCE_FAILED"
        )
        assert result["report_generated"] is True

        timeout_report = json.loads(
            Path(
                result[
                    "report_result"
                ][
                    "report_path"
                ]
            ).read_text(
                encoding="utf-8"
            )
        )

        assert (
            timeout_report[
                "terminal_outcome"
            ]
            == "ACCEPTANCE_FAILED"
        )

        assert (
            timeout_report[
                "acceptance_execution"
            ][
                "execution_status"
            ]
            == "timeout"
        )


def test_acceptance_pass_with_unexpected_file_fails_system_criteria() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        task_spec["edit"]["patch"] = build_example_patch()

        configure_acceptance_command(
            task_spec,
            python_code=(
                "from pathlib import Path; "
                "Path('unexpected.txt').write_text("
                "'unexpected\\n', encoding='utf-8')"
            ),
        )

        result = run_bounded_task_execution_flow(
            task_spec
        )

        assert (
            result["acceptance_result"]["criterion_passed"]
            is True
        )

        assert result["task_success_decided"] is True
        assert result["task_success"] is False

        assert (
            result["terminal_outcome"]
            == "ACCEPTANCE_FAILED"
        )

        assert (
            result["current_state"]["state"]
            == "ACCEPTANCE_FAILED"
        )

        system_criterion = next(
            criterion
            for criterion in result[
                "criteria_result"
            ][
                "system_criteria"
            ]
            if criterion["criterion_id"]
            == "SYSTEM-AC-002"
        )

        assert (
            system_criterion[
                "criterion_status"
            ]
            == "failed"
        )

        assert (
            system_criterion[
                "criterion_passed"
            ]
            is False
        )

        assert (
            "unexpected.txt"
            in system_criterion[
                "evidence"
            ][
                "changed_paths_after_acceptance"
            ]
        )


def run_ai_task_cli_process(
    task_json_input: str | Path,
    *,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    project_root = (
        Path(__file__)
        .resolve()
        .parent
        .parent
    )

    return subprocess.run(
        [
            str(
                project_root
                / "ai"
            ),
            "task",
            "run",
            str(
                task_json_input
            ),
        ],
        cwd=project_root,
        input=stdin_text,
        text=True,
        capture_output=True,
        check=False,
    )


def write_task_json_for_cli_test(
    task_json_path: Path,
    task_spec: dict,
) -> None:
    task_json_path.write_text(
        (
            json.dumps(
                task_spec,
                ensure_ascii=False,
                indent=2,
            )
            + "\n"
        ),
        encoding="utf-8",
    )


def test_ai_task_run_cli_success_returns_zero_and_artifacts() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        task_spec["edit"]["patch"] = build_example_patch()

        configure_acceptance_command(
            task_spec,
            python_code=(
                "print('cli-success')"
            ),
        )

        task_json_path = (
            Path(temp_dir)
            / "task-success.json"
        )

        write_task_json_for_cli_test(
            task_json_path,
            task_spec,
        )

        completed = run_ai_task_cli_process(
            task_json_path
        )

        assert completed.returncode == 0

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


def test_ai_task_run_cli_acceptance_failure_returns_one() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        task_spec["edit"]["patch"] = build_example_patch()

        configure_acceptance_command(
            task_spec,
            python_code=(
                "raise SystemExit(7)"
            ),
            expected_exit_code=0,
        )

        task_json_path = (
            Path(temp_dir)
            / "task-failed.json"
        )

        write_task_json_for_cli_test(
            task_json_path,
            task_spec,
        )

        completed = run_ai_task_cli_process(
            task_json_path
        )

        assert completed.returncode == 1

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


def test_ai_task_run_cli_invalid_json_returns_two() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        task_json_path = (
            Path(temp_dir)
            / "invalid-task.json"
        )

        task_json_path.write_text(
            "{invalid-json",
            encoding="utf-8",
        )

        completed = run_ai_task_cli_process(
            task_json_path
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


def test_ai_task_run_cli_stdin_success_returns_zero_and_artifacts() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        task_spec["edit"]["patch"] = build_example_patch()

        configure_acceptance_command(
            task_spec,
            python_code=(
                "print('stdin-cli-success')"
            ),
        )

        completed = run_ai_task_cli_process(
            "-",
            stdin_text=(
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


def test_ai_task_run_cli_stdin_acceptance_failure_returns_one() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        task_spec["edit"]["patch"] = build_example_patch()

        configure_acceptance_command(
            task_spec,
            python_code=(
                "raise SystemExit(7)"
            ),
            expected_exit_code=0,
        )

        completed = run_ai_task_cli_process(
            "-",
            stdin_text=(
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


def test_ai_task_run_cli_stdin_invalid_json_returns_two() -> None:
    completed = run_ai_task_cli_process(
        "-",
        stdin_text="{invalid-json",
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


def test_ai_task_run_cli_stdin_empty_returns_two() -> None:
    completed = run_ai_task_cli_process(
        "-",
        stdin_text="",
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
        == "TaskSpec stdin input must not be empty."
    )


def test_ai_task_run_cli_file_path_mode_remains_unchanged() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        task_spec["edit"]["patch"] = build_example_patch()

        configure_acceptance_command(
            task_spec,
            python_code=(
                "print('file-path-regression-success')"
            ),
        )

        task_json_path = (
            Path(temp_dir)
            / "task-file-path-regression.json"
        )

        write_task_json_for_cli_test(
            task_json_path,
            task_spec,
        )

        completed = run_ai_task_cli_process(
            task_json_path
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


def test_ai_task_run_cli_repo_drift_returns_policy_stop_three() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        repository_root, head = create_clean_git_repository(
            Path(temp_dir)
        )

        task_spec = build_target_task_spec(
            repository_root,
            head,
        )

        task_spec[
            "repository"
        ][
            "created_from_head"
        ] = "b" * 40

        task_json_path = (
            Path(temp_dir)
            / "task-drift.json"
        )

        write_task_json_for_cli_test(
            task_json_path,
            task_spec,
        )

        completed = run_ai_task_cli_process(
            task_json_path
        )

        assert completed.returncode == 3
        assert completed.stdout == ""

        error = json.loads(
            completed.stderr
        )

        assert (
            error[
                "error_category"
            ]
            == "policy_stop"
        )

        assert (
            error[
                "exception_type"
            ]
            == "RepoDriftDetectedError"
        )


def test_ai_selftest_cli_proves_real_e2e_vertical_slice() -> None:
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
            "selftest",
        ],
        cwd=project_root,
        text=True,
        capture_output=True,
        check=False,
    )

    assert completed.returncode == 0
    assert completed.stderr == ""

    assert (
        "PASS: real ./ai task build returned exit code 0 "
        "and preserved pre-run state."
        in completed.stdout
    )

    assert (
        "PASS: real ./ai task run returned exit code 0."
        in completed.stdout
    )

    assert (
        "PASS: terminal outcome is DONE_SUCCESS."
        in completed.stdout
    )

    assert (
        "PASS: all 5 system criteria passed."
        in completed.stdout
    )

    assert (
        "PASS: evidence coverage is complete at 6/6."
        in completed.stdout
    )

    assert (
        "PASS: Workbench repository remained unchanged."
        in completed.stdout
    )

    assert "FAILED CHECKS: 0" in completed.stdout
    assert "SELFTEST: PASS" in completed.stdout


def main() -> None:
    tests = [
        test_valid_task_spec_is_accepted,
        test_build_bounded_task_spec_constructs_canonical_valid_spec,
        test_ai_task_build_cli_stdin_outputs_canonical_spec_without_execution,
        test_valid_exact_text_replace_task_spec_is_accepted,
        test_valid_bounded_exact_text_replace_is_accepted,
        test_exact_text_replace_missing_source_is_rejected,
        test_exact_text_replace_ambiguous_source_is_rejected,
        test_exact_text_replace_changed_line_budget_is_enforced,
        test_bounded_exact_text_replace_application_changes_exact_target,
        test_exact_text_write_failure_is_patch_application_error,
        test_execution_flow_exact_text_replace_succeeds,
        test_validation_does_not_mutate_source,
        test_unsafe_task_id_is_rejected,
        test_unsafe_acceptance_criterion_id_is_rejected,
        test_workbench_internal_target_is_rejected,
        test_unexpected_top_level_key_is_rejected,
        test_unsupported_schema_version_is_rejected,
        test_non_full_git_sha_is_rejected,
        test_absolute_target_file_is_rejected,
        test_parent_traversal_target_is_rejected,
        test_unsupported_edit_type_is_rejected,
        test_v1_requires_exactly_one_acceptance_criterion,
        test_empty_acceptance_argv_is_rejected,
        test_boolean_budget_is_rejected_as_non_integer,
        test_effective_budgets_preserve_lower_requests,
        test_effective_budgets_are_clamped_to_local_ceilings,
        test_clean_repository_baseline_is_accepted,
        test_repository_baseline_uses_full_git_sha,
        test_nested_path_is_not_accepted_as_exact_repository_root,
        test_repo_drift_is_rejected,
        test_dirty_repository_baseline_is_rejected,
        test_existing_target_file_identity_is_captured,
        test_target_file_sha256_matches_exact_content,
        test_missing_target_file_is_rejected,
        test_directory_target_is_rejected,
        test_symlink_escape_outside_repository_is_rejected,
        test_valid_bounded_unified_diff_is_accepted,
        test_multi_file_patch_is_rejected,
        test_patch_for_wrong_target_is_rejected,
        test_patch_changed_line_budget_is_enforced,
        test_malformed_patch_is_rejected,
        test_target_hash_drift_before_apply_is_rejected,
        test_bounded_patch_application_changes_exact_target,
        test_bounded_patch_application_does_not_create_commit,
        test_external_change_before_apply_is_rejected_and_preserved,
        test_unexpected_post_apply_change_is_detected_and_preserved,
        test_task_capsule_creation_writes_initial_artifacts,
        test_duplicate_task_capsule_is_rejected_without_overwrite,
        test_task_state_write_is_atomic_and_leaves_no_temp_file,
        test_task_journal_append_preserves_previous_events,
        test_invalid_task_state_transition_is_rejected,
        test_bounded_execution_flow_records_exact_state_progression,
        test_corrected_structural_patch_retry_with_same_id_succeeds,
        test_execution_flow_policy_stop_is_journaled,
        test_acceptance_success_persists_raw_and_hashed_evidence,
        test_acceptance_exit_mismatch_is_factual_failed_result,
        test_acceptance_timeout_is_captured_without_success_claim,
        test_acceptance_pass_with_unexpected_file_fails_system_criteria,
        test_ai_task_run_cli_success_returns_zero_and_artifacts,
        test_ai_task_run_cli_acceptance_failure_returns_one,
        test_ai_task_run_cli_invalid_json_returns_two,
        test_ai_task_run_cli_stdin_success_returns_zero_and_artifacts,
        test_ai_task_run_cli_stdin_acceptance_failure_returns_one,
        test_ai_task_run_cli_stdin_invalid_json_returns_two,
        test_ai_task_run_cli_stdin_empty_returns_two,
        test_ai_task_run_cli_file_path_mode_remains_unchanged,
        test_ai_task_run_cli_repo_drift_returns_policy_stop_three,
        test_ai_selftest_cli_proves_real_e2e_vertical_slice,
    ]

    for test in tests:
        test()

    print(
        "PASS: "
        f"{len(tests)}/{len(tests)} "
        "TaskSpec v1 behavioral tests passed."
    )


if __name__ == "__main__":
    main()
