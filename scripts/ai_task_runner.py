#!/usr/bin/env python3
"""
Validate the minimal executable TaskSpec v1 contract for the
Linux AI Workbench bounded single-file task runner.

This module intentionally does not yet:
- execute a task;
- apply a patch;
- run acceptance commands;
- create a journal or report;
- retry, commit, push, use sudo, or access the network.

Its current responsibility is the deterministic pre-execution boundary:
validate one minimal TaskSpec, calculate effective local budgets,
verify the exact repository baseline, and capture the exact safe
target-file identity before any edit is attempted.
"""

from __future__ import annotations

import argparse
import sys

import difflib
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path, PurePosixPath
from typing import Any

from ai_command_record import run_text_command, utc_now_iso


TASK_SPEC_SCHEMA_VERSION = 1
TASK_SPEC_RECORD_TYPE = "workbench_task"

LOCAL_BUDGET_CEILINGS = {
    "max_files_changed": 1,
    "max_lines_changed": 40,
    "max_commands": 1,
    "max_retries": 0,
    "timeout_seconds": 120,
}

# Primitive-specific hard ceilings for bounded new-file creation only.
# Existing exact_text_replace and unified_diff remain capped by LOCAL_BUDGET_CEILINGS.
CREATE_TEXT_FILE_MAX_BYTES = 65536
CREATE_TEXT_FILE_MAX_LINES = 400

RESERVED_MEMORY_TARGET_FILES = frozenset(
    {
        "AGENTS.md",
        "ROADMAP.md",
        "STATE.md",
    }
)

EXPECTED_TOP_LEVEL_KEYS = {
    "schema_version",
    "record_type",
    "task_id",
    "goal",
    "repository",
    "target_file",
    "edit",
    "acceptance_criteria",
    "budgets",
}

EXPECTED_REPOSITORY_KEYS = {
    "root",
    "created_from_head",
}

EXPECTED_EDIT_KEYS = {
    "type",
    "patch",
}

EXPECTED_ACCEPTANCE_KEYS = {
    "criterion_id",
    "type",
    "argv",
    "expected_exit_code",
}

EXPECTED_BUDGET_KEYS = set(LOCAL_BUDGET_CEILINGS)

FULL_GIT_SHA_PATTERN = re.compile(r"^[0-9a-f]{40}$")

TASK_STATE_SCHEMA_VERSION = 1
TASK_JOURNAL_SCHEMA_VERSION = 1

WORKBENCH_INTERNAL_DIR = ".workbench"

TASK_ID_PATTERN = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
)

CRITERION_ID_PATTERN = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
)

ACCEPTANCE_EVIDENCE_SCHEMA_VERSION = 1
TASK_REPORT_SCHEMA_VERSION = 1
TASK_REPORT_RECORD_TYPE = "task_execution_report"

TASK_CLI_EXIT_DONE_SUCCESS = 0
TASK_CLI_EXIT_ACCEPTANCE_FAILED = 1
TASK_CLI_EXIT_INVALID_INPUT = 2
TASK_CLI_EXIT_POLICY_STOP = 3
TASK_CLI_EXIT_EXECUTION_ERROR = 4

TASK_STATE_TRANSITIONS = {
    "RECEIVED": {
        "VALIDATING",
        "POLICY_STOP",
        "ABORTED",
    },
    "VALIDATING": {
        "PREPARING",
        "POLICY_STOP",
        "ABORTED",
    },
    "PREPARING": {
        "EXECUTING",
        "POLICY_STOP",
        "ABORTED",
    },
    "EXECUTING": {
        "CAPTURING",
        "POLICY_STOP",
        "ABORTED",
    },
    "CAPTURING": {
        "CHECKING",
        "POLICY_STOP",
        "ABORTED",
    },
    "CHECKING": {
        "FINALIZING",
        "POLICY_STOP",
        "ABORTED",
    },
    "FINALIZING": {
        "DONE_SUCCESS",
        "ACCEPTANCE_FAILED",
        "POLICY_STOP",
        "ABORTED",
    },
    "DONE_SUCCESS": set(),
    "ACCEPTANCE_FAILED": set(),
    "POLICY_STOP": set(),
    "ABORTED": set(),
}


class TaskSpecContractError(ValueError):
    """Raised when a TaskSpec does not satisfy the v1 contract."""


class RepositoryBaselineError(RuntimeError):
    """Base error for strict repository baseline failures."""


class RepositoryIdentityError(RepositoryBaselineError):
    """Raised when the declared repository identity is not valid."""


class RepoDriftDetectedError(RepositoryBaselineError):
    """Raised when live HEAD differs from TaskSpec created_from_head."""


class DirtyRepositoryBaselineError(RepositoryBaselineError):
    """Raised when v1 execution starts from a dirty worktree."""


class TargetFilePolicyError(RuntimeError):
    """Raised when the declared target file violates v1 path policy."""


class PatchValidationError(RuntimeError):
    """Base error for deterministic unified-diff validation failures."""


class PatchScopeError(PatchValidationError):
    """Raised when a patch exceeds the exact authorized target scope."""


class PatchBudgetError(PatchValidationError):
    """Raised when a patch exceeds an effective Workbench budget."""


class TargetFileDriftDetectedError(PatchValidationError):
    """Raised when target content changed after identity capture."""


class PatchApplicationError(RuntimeError):
    """Base error for bounded patch-application failures."""


class ExternalChangeDetectedError(PatchApplicationError):
    """Raised when repository changes exceed task-owned scope."""


class PostApplyVerificationError(PatchApplicationError):
    """Raised when post-apply evidence violates expected invariants."""


class TaskCapsuleError(RuntimeError):
    """Raised when task execution capsule state is invalid or unsafe."""


class TaskStateTransitionError(TaskCapsuleError):
    """Raised when task execution attempts an invalid state transition."""


class AcceptanceExecutionError(RuntimeError):
    """Raised when acceptance execution evidence cannot be produced safely."""


def _require_exact_keys(
    value: dict[str, Any],
    *,
    expected: set[str],
    context: str,
) -> None:
    actual = set(value)

    missing = sorted(expected - actual)
    unexpected = sorted(actual - expected)

    if missing or unexpected:
        details: list[str] = []

        if missing:
            details.append(
                "missing keys: " + ", ".join(missing)
            )

        if unexpected:
            details.append(
                "unexpected keys: " + ", ".join(unexpected)
            )

        raise TaskSpecContractError(
            f"{context} must contain exactly the supported keys; "
            + "; ".join(details)
            + "."
        )


def _require_nonempty_string(
    value: Any,
    *,
    field_name: str,
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise TaskSpecContractError(
            f"{field_name} must be a non-empty string."
        )

    return value


def _require_integer(
    value: Any,
    *,
    field_name: str,
    minimum: int,
    maximum: int | None = None,
) -> int:
    if type(value) is not int:
        raise TaskSpecContractError(
            f"{field_name} must be an integer."
        )

    if value < minimum:
        raise TaskSpecContractError(
            f"{field_name} must be >= {minimum}."
        )

    if maximum is not None and value > maximum:
        raise TaskSpecContractError(
            f"{field_name} must be <= {maximum}."
        )

    return value


def _validate_task_id(
    task_id: Any,
) -> None:
    """
    Validate one path-safe bounded TaskSpec identifier.

    The task ID becomes part of:
        .workbench/tasks/<task_id>/

    Therefore path separators, traversal, whitespace, and arbitrary
    shell-like content are intentionally rejected.
    """

    task_id_value = _require_nonempty_string(
        task_id,
        field_name="task_id",
    )

    if not TASK_ID_PATTERN.fullmatch(task_id_value):
        raise TaskSpecContractError(
            "task_id must match "
            "[A-Za-z0-9][A-Za-z0-9._-]{0,63}."
        )


def _validate_repository_contract(
    repository: Any,
) -> None:
    if not isinstance(repository, dict):
        raise TaskSpecContractError(
            "repository must be a JSON object."
        )

    _require_exact_keys(
        repository,
        expected=EXPECTED_REPOSITORY_KEYS,
        context="repository",
    )

    repository_root = _require_nonempty_string(
        repository["root"],
        field_name="repository.root",
    )

    if not Path(repository_root).is_absolute():
        raise TaskSpecContractError(
            "repository.root must be an absolute path."
        )

    created_from_head = _require_nonempty_string(
        repository["created_from_head"],
        field_name="repository.created_from_head",
    )

    if not FULL_GIT_SHA_PATTERN.fullmatch(created_from_head):
        raise TaskSpecContractError(
            "repository.created_from_head must be a "
            "40-character lowercase hexadecimal Git SHA."
        )


def _validate_target_file(
    target_file: Any,
) -> None:
    target_value = _require_nonempty_string(
        target_file,
        field_name="target_file",
    )

    target = PurePosixPath(target_value)

    if target.is_absolute():
        raise TaskSpecContractError(
            "target_file must be repository-relative."
        )

    if target_value.endswith("/"):
        raise TaskSpecContractError(
            "target_file must identify a file, not a directory."
        )

    if not target.parts:
        raise TaskSpecContractError(
            "target_file must identify a file, not a directory."
        )

    for part in target.parts:
        if part == "..":
            raise TaskSpecContractError(
                "target_file must not contain '..' traversal."
            )

        if part in ("", "."):
            raise TaskSpecContractError(
                "target_file must not contain empty segments or '.'."
            )

        if part == WORKBENCH_INTERNAL_DIR:
            raise TaskSpecContractError(
                "target_file must not target reserved "
                ".workbench internal state."
            )

        if part == ".git":
            raise TaskSpecContractError(
                "target_file must not target reserved .git paths."
            )

    if target_value in RESERVED_MEMORY_TARGET_FILES:
        raise TaskSpecContractError(
            "target_file must not target repository Memory files "
            "(AGENTS.md, ROADMAP.md, STATE.md)."
        )


def _validate_edit_contract(
    edit: Any,
) -> None:
    if not isinstance(edit, dict):
        raise TaskSpecContractError(
            "edit must be a JSON object."
        )

    edit_type = edit.get("type")

    if edit_type == "unified_diff":
        _require_exact_keys(
            edit,
            expected=EXPECTED_EDIT_KEYS,
            context="edit",
        )

        _require_nonempty_string(
            edit["patch"],
            field_name="edit.patch",
        )

        return

    if edit_type == "exact_text_replace":
        _require_exact_keys(
            edit,
            expected={
                "type",
                "old_text",
                "new_text",
            },
            context="edit",
        )

        _require_nonempty_string(
            edit["old_text"],
            field_name="edit.old_text",
        )

        if not isinstance(edit["new_text"], str):
            raise TaskSpecContractError(
                "edit.new_text must be a string."
            )

        return

    if edit_type == "create_text_file":
        _require_exact_keys(
            edit,
            expected={
                "type",
                "content",
            },
            context="edit",
        )

        content = edit["content"]

        if not isinstance(content, str):
            raise TaskSpecContractError(
                "edit.content must be a string."
            )

        if content == "":
            raise TaskSpecContractError(
                "edit.content must be a non-empty string."
            )

        if "\x00" in content:
            raise TaskSpecContractError(
                "edit.content must not contain NUL bytes."
            )

        try:
            content_bytes = content.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise TaskSpecContractError(
                "edit.content must be valid UTF-8 text."
            ) from exc

        if len(content_bytes) > CREATE_TEXT_FILE_MAX_BYTES:
            raise TaskSpecContractError(
                "edit.content exceeds the fixed create_text_file "
                f"byte ceiling: size={len(content_bytes)}; "
                f"allowed={CREATE_TEXT_FILE_MAX_BYTES}."
            )

        return

    raise TaskSpecContractError(
        "edit.type must be 'unified_diff', "
        "'exact_text_replace', or 'create_text_file'."
    )


def _validate_acceptance_criteria(
    acceptance_criteria: Any,
) -> None:
    if not isinstance(acceptance_criteria, list):
        raise TaskSpecContractError(
            "acceptance_criteria must be a JSON array."
        )

    if len(acceptance_criteria) != 1:
        raise TaskSpecContractError(
            "TaskSpec v1 requires exactly one acceptance criterion."
        )

    criterion = acceptance_criteria[0]

    if not isinstance(criterion, dict):
        raise TaskSpecContractError(
            "acceptance_criteria[0] must be a JSON object."
        )

    _require_exact_keys(
        criterion,
        expected=EXPECTED_ACCEPTANCE_KEYS,
        context="acceptance_criteria[0]",
    )

    criterion_id = _require_nonempty_string(
        criterion["criterion_id"],
        field_name="acceptance_criteria[0].criterion_id",
    )

    if not CRITERION_ID_PATTERN.fullmatch(
        criterion_id
    ):
        raise TaskSpecContractError(
            "acceptance_criteria[0].criterion_id must match "
            "[A-Za-z0-9][A-Za-z0-9._-]{0,63}."
        )

    if criterion["type"] != "command_exit":
        raise TaskSpecContractError(
            "acceptance_criteria[0].type must be 'command_exit'."
        )

    argv = criterion["argv"]

    if (
        not isinstance(argv, list)
        or not argv
        or not all(isinstance(argument, str) for argument in argv)
    ):
        raise TaskSpecContractError(
            "acceptance_criteria[0].argv must be a "
            "non-empty list of strings."
        )

    _require_integer(
        criterion["expected_exit_code"],
        field_name=(
            "acceptance_criteria[0].expected_exit_code"
        ),
        minimum=0,
        maximum=255,
    )


def _validate_budgets(
    budgets: Any,
) -> None:
    if not isinstance(budgets, dict):
        raise TaskSpecContractError(
            "budgets must be a JSON object."
        )

    _require_exact_keys(
        budgets,
        expected=EXPECTED_BUDGET_KEYS,
        context="budgets",
    )

    _require_integer(
        budgets["max_files_changed"],
        field_name="budgets.max_files_changed",
        minimum=1,
    )

    _require_integer(
        budgets["max_lines_changed"],
        field_name="budgets.max_lines_changed",
        minimum=1,
    )

    _require_integer(
        budgets["max_commands"],
        field_name="budgets.max_commands",
        minimum=1,
    )

    _require_integer(
        budgets["max_retries"],
        field_name="budgets.max_retries",
        minimum=0,
    )

    _require_integer(
        budgets["timeout_seconds"],
        field_name="budgets.timeout_seconds",
        minimum=1,
    )


def validate_task_spec_contract(
    task_spec: dict[str, Any],
) -> None:
    """
    Validate the exact minimal TaskSpec v1 contract.

    Validation proves only contract shape and supported values.
    It does not prove repository identity, live Git state, path safety,
    patch applicability, acceptance success, or task completion.
    """

    if not isinstance(task_spec, dict):
        raise TaskSpecContractError(
            "TaskSpec must be a JSON object."
        )

    _require_exact_keys(
        task_spec,
        expected=EXPECTED_TOP_LEVEL_KEYS,
        context="TaskSpec",
    )

    if (
        task_spec["schema_version"]
        != TASK_SPEC_SCHEMA_VERSION
    ):
        raise TaskSpecContractError(
            "Unsupported TaskSpec schema version: "
            f"{task_spec['schema_version']!r}"
        )

    if task_spec["record_type"] != TASK_SPEC_RECORD_TYPE:
        raise TaskSpecContractError(
            "Unsupported TaskSpec record type: "
            f"{task_spec['record_type']!r}"
        )

    _validate_task_id(
        task_spec["task_id"]
    )

    _require_nonempty_string(
        task_spec["goal"],
        field_name="goal",
    )

    _validate_repository_contract(
        task_spec["repository"]
    )

    _validate_target_file(
        task_spec["target_file"]
    )

    _validate_edit_contract(
        task_spec["edit"]
    )

    _validate_acceptance_criteria(
        task_spec["acceptance_criteria"]
    )

    _validate_budgets(
        task_spec["budgets"]
    )




def build_bounded_task_spec(
    *,
    task_id: str,
    goal: str,
    repository_root: str | Path,
    target_file: str,
    edit: dict[str, Any],
    acceptance_argv: list[str],
) -> dict[str, Any]:
    """
    Construct one canonical bounded TaskSpec v1.

    The caller explicitly owns task intent:
    task ID, goal, repository, target, edit, and acceptance command.

    The Workbench deterministically supplies the protocol envelope:
    schema identity, live repository HEAD, one AC-001 command-exit
    criterion, and a copy of the local bounded budget ceilings.

    This constructor does not execute the task, guess intent, discover
    targets, commit changes, push changes, or weaken existing validation.
    """

    resolved_repository_root = (
        Path(repository_root)
        .expanduser()
        .resolve()
    )

    repository_baseline = capture_repository_baseline(
        resolved_repository_root
    )

    budgets = dict(LOCAL_BUDGET_CEILINGS)
    if isinstance(edit, dict) and edit.get("type") == "create_text_file":
        # Primitive-specific hard ceiling for bounded greenfield modules.
        # Existing edit types remain at LOCAL_BUDGET_CEILINGS.max_lines_changed.
        budgets["max_lines_changed"] = CREATE_TEXT_FILE_MAX_LINES

    task_spec = {
        "schema_version": TASK_SPEC_SCHEMA_VERSION,
        "record_type": TASK_SPEC_RECORD_TYPE,
        "task_id": task_id,
        "goal": goal,
        "repository": {
            "root": str(
                resolved_repository_root
            ),
            "created_from_head": (
                repository_baseline["head"]
            ),
        },
        "target_file": target_file,
        "edit": dict(edit),
        "acceptance_criteria": [
            {
                "criterion_id": "AC-001",
                "type": "command_exit",
                "argv": list(
                    acceptance_argv
                ),
                "expected_exit_code": 0,
            }
        ],
        "budgets": budgets,
    }

    validate_task_spec_contract(
        task_spec
    )

    return task_spec


def capture_repository_baseline(
    repository_root: Path,
) -> dict[str, Any]:
    """
    Capture the strict live Git baseline for one exact repository root.

    This function requires:
    - an existing directory;
    - a valid Git work tree;
    - the supplied path to be the exact Git top-level directory;
    - a valid full 40-character lowercase hexadecimal HEAD SHA;
    - readable short Git status output.
    """

    requested_root = (
        repository_root
        .expanduser()
        .resolve()
    )

    if not requested_root.is_dir():
        raise RepositoryIdentityError(
            "Declared repository root does not exist "
            f"or is not a directory: {requested_root}"
        )

    top_level_result = run_text_command(
        [
            "git",
            "rev-parse",
            "--show-toplevel",
        ],
        requested_root,
    )

    if not top_level_result["ok"]:
        raise RepositoryIdentityError(
            "Declared repository root is not inside "
            "a valid Git work tree."
        )

    top_level_text = top_level_result["stdout"].strip()

    if not top_level_text:
        raise RepositoryIdentityError(
            "Git returned an empty repository top-level path."
        )

    actual_root = (
        Path(top_level_text)
        .expanduser()
        .resolve()
    )

    if actual_root != requested_root:
        raise RepositoryIdentityError(
            "Declared repository root does not match "
            "the exact Git top-level directory: "
            f"declared={requested_root}; actual={actual_root}"
        )

    head_result = run_text_command(
        [
            "git",
            "rev-parse",
            "HEAD",
        ],
        actual_root,
    )

    if not head_result["ok"]:
        raise RepositoryBaselineError(
            "Unable to read the current Git HEAD."
        )

    head = head_result["stdout"].strip()

    if not FULL_GIT_SHA_PATTERN.fullmatch(head):
        raise RepositoryBaselineError(
            "Live Git HEAD is not a valid 40-character "
            "lowercase hexadecimal SHA."
        )

    status_result = run_text_command(
        [
            "git",
            "status",
            "--short",
            "--untracked-files=all",
            "--",
            ".",
            ":(exclude).workbench/**",
        ],
        actual_root,
    )

    if not status_result["ok"]:
        raise RepositoryBaselineError(
            "Unable to read the current Git status."
        )

    status_short = status_result["stdout"]

    return {
        "repository_root": str(actual_root),
        "head": head,
        "status_short": status_short,
        "dirty": bool(status_short.strip()),
    }


def verify_task_repository_baseline(
    task_spec: dict[str, Any],
    *,
    expected_status_short: str = "",
) -> dict[str, Any]:
    """
    Validate TaskSpec and verify its exact live repository baseline.

    Current strict v1 policy:
    - declared root must be the exact Git top-level directory;
    - live HEAD must equal repository.created_from_head;
    - worktree must be clean before task execution begins.

    Dirty baseline support requires future ownership-aware logic and is
    intentionally rejected for the first bounded execution slice.
    """

    validate_task_spec_contract(task_spec)

    declared_root = Path(
        task_spec["repository"]["root"]
    )

    baseline = capture_repository_baseline(
        repository_root=declared_root,
    )

    declared_head = task_spec[
        "repository"
    ]["created_from_head"]

    if baseline["head"] != declared_head:
        raise RepoDriftDetectedError(
            "REPO_DRIFT_DETECTED: live Git HEAD does not match "
            "TaskSpec repository.created_from_head: "
            f"expected={declared_head}; actual={baseline['head']}"
        )

    if baseline["status_short"] != expected_status_short:
        raise DirtyRepositoryBaselineError(
            "DIRTY_REPOSITORY_BASELINE: live worktree status does not "
            "match the exact authorized execution baseline."
        )

    return baseline




def calculate_file_sha256(
    file_path: Path,
) -> str:
    """
    Calculate the SHA-256 digest of one existing regular file.
    """

    digest = hashlib.sha256()

    with file_path.open("rb") as input_file:
        while True:
            chunk = input_file.read(64 * 1024)

            if not chunk:
                break

            digest.update(chunk)

    return digest.hexdigest()


def capture_task_target_identity(
    task_spec: dict[str, Any],
    *,
    repository_baseline: dict[str, Any],
) -> dict[str, Any]:
    """
    Resolve and capture the exact target-file identity.

    This function requires a previously captured repository baseline.
    It verifies:
    - the baseline root matches the TaskSpec repository root;
    - the target resolves successfully;
    - the resolved target remains inside the verified repository root;
    - symlink/path escapes outside the repository are rejected;
    - the target is an existing regular file.

    It returns factual pre-edit identity evidence, including SHA-256.
    """

    validate_task_spec_contract(task_spec)

    baseline_root_value = repository_baseline.get(
        "repository_root"
    )

    if (
        not isinstance(baseline_root_value, str)
        or not baseline_root_value
    ):
        raise TargetFilePolicyError(
            "Repository baseline must contain a non-empty "
            "repository_root string."
        )

    verified_root = (
        Path(baseline_root_value)
        .expanduser()
        .resolve()
    )

    declared_root = (
        Path(task_spec["repository"]["root"])
        .expanduser()
        .resolve()
    )

    if verified_root != declared_root:
        raise TargetFilePolicyError(
            "TARGET_REPOSITORY_MISMATCH: repository baseline root "
            "does not match TaskSpec repository.root."
        )

    target_value = task_spec["target_file"]
    target_parts = PurePosixPath(target_value).parts

    declared_target = verified_root.joinpath(
        *target_parts
    )

    try:
        resolved_target = declared_target.resolve(
            strict=True
        )
    except FileNotFoundError as exc:
        raise TargetFilePolicyError(
            "TARGET_FILE_NOT_FOUND: declared target file "
            f"does not exist: {target_value}"
        ) from exc
    except (OSError, RuntimeError) as exc:
        raise TargetFilePolicyError(
            "TARGET_PATH_RESOLUTION_FAILED: unable to safely "
            f"resolve target file: {target_value}"
        ) from exc

    try:
        resolved_target.relative_to(verified_root)
    except ValueError as exc:
        raise TargetFilePolicyError(
            "TARGET_PATH_ESCAPE: resolved target escapes "
            "the verified repository root."
        ) from exc

    if not resolved_target.is_file():
        raise TargetFilePolicyError(
            "TARGET_NOT_REGULAR_FILE: declared target must resolve "
            "to an existing regular file."
        )

    file_sha256 = calculate_file_sha256(
        resolved_target
    )

    return {
        "declared_relative_path": target_value,
        "declared_path": str(declared_target),
        "resolved_path": str(resolved_target),
        "repository_root": str(verified_root),
        "sha256": file_sha256,
        "size_bytes": resolved_target.stat().st_size,
        "declared_path_is_symlink": (
            declared_target.is_symlink()
        ),
    }




def _run_git_with_text_input(
    *,
    argv: list[str],
    cwd: Path,
    input_text: str,
) -> dict[str, Any]:
    """
    Run one explicit Git argv with text supplied on stdin.

    This helper is intentionally narrow and is currently used only for
    read-only unified-diff inspection and applicability checks.
    """

    try:
        result = subprocess.run(
            argv,
            cwd=cwd,
            input=input_text,
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )
    except OSError as exc:
        return {
            "ok": False,
            "exit_code": None,
            "stdout": "",
            "stderr": "",
            "error": f"{type(exc).__name__}: {exc}",
        }

    return {
        "ok": result.returncode == 0,
        "exit_code": result.returncode,
        "stdout": result.stdout,
        "stderr": result.stderr,
        "error": None,
    }


def _reject_forbidden_patch_metadata(
    patch: str,
) -> None:
    """
    Reject patch forms outside the first single-file v1 slice.

    New files, deletion, rename, copy, and binary patches are not
    authorized by the current bounded existing-file edit contract.
    """

    forbidden_prefixes = (
        "new file mode ",
        "deleted file mode ",
        "rename from ",
        "rename to ",
        "copy from ",
        "copy to ",
        "GIT binary patch",
        "Binary files ",
    )

    for patch_line in patch.splitlines():
        if patch_line.startswith(forbidden_prefixes):
            raise PatchScopeError(
                "PATCH_SCOPE_VIOLATION: TaskSpec v1 does not "
                "allow new-file, deletion, rename, copy, or binary "
                "patch operations."
            )

    if (
        "--- /dev/null" in patch
        or "+++ /dev/null" in patch
    ):
        raise PatchScopeError(
            "PATCH_SCOPE_VIOLATION: TaskSpec v1 requires "
            "one existing target file and does not allow "
            "/dev/null patch endpoints."
        )


def _validate_exact_git_patch_header(
    patch: str,
    *,
    expected_target: str,
) -> None:
    """
    Require exactly one explicit Git-style diff header.

    Strict TaskSpec v1 intentionally rejects ambiguous bare concatenated
    unified diffs. The single authorized patch must contain exactly one:

        diff --git a/<target> b/<target>

    header matching TaskSpec target_file exactly.
    """

    git_headers = [
        line
        for line in patch.splitlines()
        if line.startswith("diff --git ")
    ]

    if not git_headers:
        raise PatchValidationError(
            "MALFORMED_PATCH: TaskSpec v1 requires exactly one "
            "explicit Git-style 'diff --git' header."
        )

    if len(git_headers) != 1:
        raise PatchScopeError(
            "PATCH_SCOPE_VIOLATION: TaskSpec v1 requires exactly "
            f"one patched file; detected={len(git_headers)}."
        )

    expected_header = (
        f"diff --git a/{expected_target} b/{expected_target}"
    )

    actual_header = git_headers[0]

    if actual_header != expected_header:
        raise PatchScopeError(
            "PATCH_SCOPE_VIOLATION: patch target does not match "
            "TaskSpec target_file: "
            f"expected_header={expected_header!r}; "
            f"actual_header={actual_header!r}"
        )


def _parse_git_numstat(
    numstat_output: str,
) -> list[dict[str, Any]]:
    """
    Parse text-mode git apply --numstat output.

    Binary patches are intentionally rejected because v1 supports only
    bounded textual unified diffs against one existing regular file.
    """

    entries: list[dict[str, Any]] = []

    for raw_line in numstat_output.splitlines():
        if not raw_line:
            continue

        parts = raw_line.split("\t", 2)

        if len(parts) != 3:
            raise PatchValidationError(
                "MALFORMED_PATCH: unable to parse Git numstat output."
            )

        added_text, removed_text, patch_path = parts

        if added_text == "-" or removed_text == "-":
            raise PatchScopeError(
                "PATCH_SCOPE_VIOLATION: binary patches are "
                "not supported by TaskSpec v1."
            )

        try:
            added_lines = int(added_text)
            removed_lines = int(removed_text)
        except ValueError as exc:
            raise PatchValidationError(
                "MALFORMED_PATCH: Git returned non-integer "
                "text diff statistics."
            ) from exc

        entries.append(
            {
                "path": patch_path,
                "added_lines": added_lines,
                "removed_lines": removed_lines,
                "changed_lines": (
                    added_lines
                    + removed_lines
                ),
            }
        )

    return entries


def validate_task_patch_structure(
    task_spec: dict[str, Any],
) -> str:
    """
    Validate capsule-independent structural patch requirements.

    This preflight intentionally runs before task capsule creation so a
    corrected TaskSpec may safely reuse the same task_id after a purely
    structural patch rejection.

    Policy-budget and repository-aware checks remain in the full bounded
    patch validator and therefore retain existing journaled POLICY_STOP
    semantics.
    """

    validate_task_spec_contract(
        task_spec
    )

    patch = task_spec["edit"]["patch"]

    _reject_forbidden_patch_metadata(
        patch
    )

    _validate_exact_git_patch_header(
        patch,
        expected_target=task_spec["target_file"],
    )

    return patch


def _calculate_exact_text_replace_line_changes(
    before_text: str,
    after_text: str,
) -> dict[str, int]:
    """
    Count factual added and removed text lines between two contents.

    The calculation uses exact line sequences with no fuzzy matching.
    """

    before_lines = before_text.splitlines(
        keepends=True
    )

    after_lines = after_text.splitlines(
        keepends=True
    )

    matcher = difflib.SequenceMatcher(
        a=before_lines,
        b=after_lines,
        autojunk=False,
    )

    added_lines = 0
    removed_lines = 0

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue

        removed_lines += i2 - i1
        added_lines += j2 - j1

    return {
        "added_lines": added_lines,
        "removed_lines": removed_lines,
        "changed_lines": (
            added_lines
            + removed_lines
        ),
    }


def validate_bounded_exact_text_replace(
    task_spec: dict[str, Any],
    *,
    repository_baseline: dict[str, Any],
    target_identity: dict[str, Any],
) -> dict[str, Any]:
    """
    Validate one exact bounded text replacement without applying it.

    Safety invariants:
    - exact_text_replace contract only;
    - verified repository and target identity;
    - target SHA-256 unchanged since identity capture;
    - old_text must occur exactly once;
    - no regex or fuzzy matching;
    - projected changed-line count must fit the effective budget.
    """

    validate_task_spec_contract(task_spec)

    if task_spec["edit"]["type"] != "exact_text_replace":
        raise TaskSpecContractError(
            "validate_bounded_exact_text_replace requires "
            "edit.type 'exact_text_replace'."
        )

    baseline_root_value = repository_baseline.get(
        "repository_root"
    )

    target_root_value = target_identity.get(
        "repository_root"
    )

    if (
        not isinstance(baseline_root_value, str)
        or not baseline_root_value
        or not isinstance(target_root_value, str)
        or not target_root_value
    ):
        raise PatchValidationError(
            "EXACT_TEXT_PRECONDITION_FAILED: repository and target "
            "identity evidence must contain repository_root."
        )

    repository_root = (
        Path(baseline_root_value)
        .expanduser()
        .resolve()
    )

    target_repository_root = (
        Path(target_root_value)
        .expanduser()
        .resolve()
    )

    if repository_root != target_repository_root:
        raise PatchScopeError(
            "EXACT_TEXT_SCOPE_VIOLATION: target identity repository "
            "does not match verified repository baseline."
        )

    expected_target = task_spec["target_file"]

    if (
        target_identity.get("declared_relative_path")
        != expected_target
    ):
        raise PatchScopeError(
            "EXACT_TEXT_SCOPE_VIOLATION: target identity does not "
            "match TaskSpec target_file."
        )

    resolved_path_value = target_identity.get(
        "resolved_path"
    )

    expected_sha256 = target_identity.get(
        "sha256"
    )

    if (
        not isinstance(resolved_path_value, str)
        or not resolved_path_value
        or not isinstance(expected_sha256, str)
        or not expected_sha256
    ):
        raise PatchValidationError(
            "EXACT_TEXT_PRECONDITION_FAILED: target identity must "
            "contain resolved_path and sha256."
        )

    target_path = Path(
        resolved_path_value
    )

    current_sha256 = calculate_file_sha256(
        target_path
    )

    if current_sha256 != expected_sha256:
        raise TargetFileDriftDetectedError(
            "TARGET_FILE_DRIFT_DETECTED: target SHA-256 changed "
            "after identity capture."
        )

    try:
        source_text = target_path.read_text(
            encoding="utf-8"
        )
    except (OSError, UnicodeError) as exc:
        raise PatchValidationError(
            "EXACT_TEXT_READ_FAILED: unable to read target as UTF-8."
        ) from exc

    old_text = task_spec["edit"]["old_text"]
    new_text = task_spec["edit"]["new_text"]

    match_count = source_text.count(
        old_text
    )

    if match_count == 0:
        raise PatchValidationError(
            "EXACT_TEXT_NOT_FOUND: edit.old_text does not occur "
            "in the verified target file."
        )

    if match_count != 1:
        raise PatchValidationError(
            "EXACT_TEXT_AMBIGUOUS: edit.old_text must occur exactly "
            f"once; matches={match_count}."
        )

    projected_text = source_text.replace(
        old_text,
        new_text,
        1,
    )

    if projected_text == source_text:
        raise PatchValidationError(
            "EXACT_TEXT_NO_CHANGE: replacement would not change "
            "the verified target file."
        )

    line_changes = (
        _calculate_exact_text_replace_line_changes(
            source_text,
            projected_text,
        )
    )

    effective_budgets = calculate_effective_budgets(
        task_spec
    )

    allowed_changed_lines = effective_budgets[
        "max_lines_changed"
    ]

    if (
        line_changes["changed_lines"]
        > allowed_changed_lines
    ):
        raise PatchBudgetError(
            "EXACT_TEXT_BUDGET_EXCEEDED: projected changed-line "
            "count exceeds effective Workbench budget: "
            f"projected={line_changes['changed_lines']}; "
            f"allowed={allowed_changed_lines}"
        )

    projected_sha256 = hashlib.sha256(
        projected_text.encode("utf-8")
    ).hexdigest()

    return {
        "edit_type": "exact_text_replace",
        "target_file": expected_target,
        "match_count": match_count,
        "added_lines": line_changes["added_lines"],
        "removed_lines": line_changes["removed_lines"],
        "changed_lines": line_changes["changed_lines"],
        "effective_max_lines_changed": (
            allowed_changed_lines
        ),
        "pre_edit_sha256": current_sha256,
        "projected_post_edit_sha256": projected_sha256,
    }


def apply_bounded_exact_text_replace(
    task_spec: dict[str, Any],
    *,
    repository_baseline: dict[str, Any],
    target_identity: dict[str, Any],
) -> dict[str, Any]:
    """
    Apply one previously validatable exact bounded text replacement.

    The operation revalidates immediately before writing, performs
    one literal replacement only, and independently verifies the
    resulting Git HEAD, changed-file scope, target identity, diff
    statistics, and effective line budget.
    """

    validation = validate_bounded_exact_text_replace(
        task_spec,
        repository_baseline=repository_baseline,
        target_identity=target_identity,
    )

    baseline_root_value = repository_baseline.get(
        "repository_root"
    )
    baseline_head = repository_baseline.get(
        "head"
    )

    if (
        not isinstance(baseline_root_value, str)
        or not baseline_root_value
        or not isinstance(baseline_head, str)
        or not FULL_GIT_SHA_PATTERN.fullmatch(baseline_head)
    ):
        raise PatchApplicationError(
            "EXACT_TEXT_APPLICATION_PRECONDITION_FAILED: repository "
            "baseline must contain exact repository_root and "
            "full 40-character Git HEAD."
        )

    repository_root = (
        Path(baseline_root_value)
        .expanduser()
        .resolve()
    )

    live_baseline = capture_repository_baseline(
        repository_root
    )

    if live_baseline["head"] != baseline_head:
        raise RepoDriftDetectedError(
            "REPO_DRIFT_DETECTED: Git HEAD changed after "
            "repository baseline capture and before exact-text "
            "application: "
            f"expected={baseline_head}; "
            f"actual={live_baseline['head']}"
        )

    if (
        live_baseline["status_short"]
        != repository_baseline.get("expected_status_short", "")
    ):
        changed_paths = capture_worktree_changed_paths(repository_root)
        raise ExternalChangeDetectedError(
            "EXTERNAL_CHANGE_DETECTED: repository status changed "
            "after the authorized exact-text baseline: "
            f"changed_paths={changed_paths!r}"
        )

    target_path = Path(
        target_identity["resolved_path"]
    )
    target_file = task_spec["target_file"]

    pre_write_sha256 = calculate_file_sha256(
        target_path
    )

    if (
        pre_write_sha256
        != validation["pre_edit_sha256"]
    ):
        raise TargetFileDriftDetectedError(
            "TARGET_FILE_DRIFT_DETECTED: target SHA-256 changed "
            "between exact-text validation and application."
        )

    try:
        source_text = target_path.read_text(
            encoding="utf-8"
        )
    except (OSError, UnicodeError) as exc:
        raise PatchValidationError(
            "EXACT_TEXT_READ_FAILED: unable to read target as UTF-8."
        ) from exc

    old_text = task_spec["edit"]["old_text"]
    new_text = task_spec["edit"]["new_text"]

    if source_text.count(old_text) != 1:
        raise TargetFileDriftDetectedError(
            "TARGET_FILE_DRIFT_DETECTED: exact source occurrence "
            "count changed before application."
        )

    updated_text = source_text.replace(
        old_text,
        new_text,
        1,
    )

    try:
        target_path.write_text(
            updated_text,
            encoding="utf-8",
        )
    except OSError as exc:
        raise PatchApplicationError(
            "EXACT_TEXT_WRITE_FAILED: unable to write verified target."
        ) from exc

    post_edit_sha256 = calculate_file_sha256(
        target_path
    )

    if (
        post_edit_sha256
        != validation["projected_post_edit_sha256"]
    ):
        raise PatchValidationError(
            "EXACT_TEXT_POST_WRITE_MISMATCH: written target SHA-256 "
            "does not match the validated projection."
        )

    head_after_result = run_text_command(
        [
            "git",
            "rev-parse",
            "HEAD",
        ],
        repository_root,
    )

    if not head_after_result["ok"]:
        raise PostApplyVerificationError(
            "POST_APPLY_HEAD_CHECK_FAILED: unable to read Git HEAD "
            "after exact-text application. Repository state has "
            "been preserved."
        )

    head_after = head_after_result[
        "stdout"
    ].strip()

    if head_after != baseline_head:
        raise PostApplyVerificationError(
            "POST_APPLY_HEAD_CHANGED: bounded exact-text application "
            "must not create or move a Git commit: "
            f"before={baseline_head}; after={head_after}. "
            "Repository state has been preserved."
        )

    changed_paths = capture_worktree_changed_paths(
        repository_root
    )

    expected_changed_paths = sorted(set(
        repository_baseline.get("expected_changed_paths", [])
        + [target_file]
    ))

    if changed_paths != expected_changed_paths:
        raise ExternalChangeDetectedError(
            "EXTERNAL_CHANGE_DETECTED: post-apply changed-file "
            "scope does not exactly match the authorized target: "
            f"expected={expected_changed_paths!r}; "
            f"actual={changed_paths!r}. "
            "Repository state has been preserved; no automatic "
            "rollback was performed."
        )

    post_identity = capture_task_target_identity(
        task_spec,
        repository_baseline=repository_baseline,
    )

    pre_apply_sha256 = target_identity.get(
        "sha256"
    )
    post_apply_sha256 = post_identity[
        "sha256"
    ]

    if post_apply_sha256 == pre_apply_sha256:
        raise PostApplyVerificationError(
            "NO_OP_EDIT: exact-text application produced no target "
            "content hash change. Repository state has been preserved."
        )

    if (
        post_apply_sha256
        != validation["projected_post_edit_sha256"]
    ):
        raise PostApplyVerificationError(
            "POST_APPLY_TARGET_HASH_MISMATCH: actual target SHA-256 "
            "does not match the validated exact-text projection. "
            "Repository state has been preserved."
        )

    actual_numstat_result = run_text_command(
        [
            "git",
            "diff",
            "--numstat",
            "--",
            target_file,
        ],
        repository_root,
    )

    if not actual_numstat_result["ok"]:
        detail = (
            actual_numstat_result["stderr"].strip()
            or actual_numstat_result["error"]
            or "unknown Git diff evidence error"
        )

        raise PostApplyVerificationError(
            "POST_APPLY_DIFF_CAPTURE_FAILED: unable to capture "
            f"actual diff evidence: {detail}"
        )

    actual_entries = _parse_git_numstat(
        actual_numstat_result["stdout"]
    )

    if len(actual_entries) != 1:
        raise PostApplyVerificationError(
            "POST_APPLY_DIFF_SCOPE_MISMATCH: expected exactly "
            f"one actual diff entry; detected={len(actual_entries)}."
        )

    actual_entry = actual_entries[0]

    if actual_entry["path"] != target_file:
        raise ExternalChangeDetectedError(
            "EXTERNAL_CHANGE_DETECTED: actual Git diff target "
            "does not match authorized target_file: "
            f"expected={target_file!r}; "
            f"actual={actual_entry['path']!r}. "
            "Repository state has been preserved."
        )

    effective_max_lines_changed = validation[
        "effective_max_lines_changed"
    ]

    if (
        actual_entry["changed_lines"]
        > effective_max_lines_changed
    ):
        raise PostApplyVerificationError(
            "POST_APPLY_BUDGET_EXCEEDED: actual changed-line "
            "count exceeds effective Workbench budget: "
            f"actual={actual_entry['changed_lines']}; "
            f"allowed={effective_max_lines_changed}. "
            "Repository state has been preserved."
        )

    projected_tuple = (
        validation["added_lines"],
        validation["removed_lines"],
        validation["changed_lines"],
    )

    actual_tuple = (
        actual_entry["added_lines"],
        actual_entry["removed_lines"],
        actual_entry["changed_lines"],
    )

    if actual_tuple != projected_tuple:
        raise PostApplyVerificationError(
            "POST_APPLY_DIFF_MISMATCH: actual Git diff statistics "
            "do not match validated exact-text statistics: "
            f"projected={projected_tuple!r}; "
            f"actual={actual_tuple!r}. "
            "Repository state has been preserved."
        )

    return {
        "edit_type": "exact_text_replace",
        "patch_applied": True,
        "target_file": target_file,
        "changed_files": changed_paths,
        "match_count": validation["match_count"],
        "git_head_before": baseline_head,
        "git_head_after": head_after,
        "git_head_unchanged": True,
        "pre_apply_sha256": pre_apply_sha256,
        "post_apply_sha256": post_apply_sha256,
        "pre_edit_sha256": validation["pre_edit_sha256"],
        "post_edit_sha256": post_edit_sha256,
        "target_hash_changed": True,
        "added_lines": actual_entry["added_lines"],
        "removed_lines": actual_entry["removed_lines"],
        "changed_lines": actual_entry["changed_lines"],
        "effective_max_lines_changed": (
            effective_max_lines_changed
        ),
        "unexpected_files": [],
        "automatic_rollback_performed": False,
    }


def _count_created_logical_lines(content: str) -> int:
    """
    Count factual logical lines in one created UTF-8 text body.

    A non-empty body that does not end with a newline still counts its
    final incomplete line. Empty content is zero lines.
    """

    if content == "":
        return 0

    return content.count("\n") + (
        0 if content.endswith("\n") else 1
    )


def _inspect_create_text_file_target(
    *,
    verified_root: Path,
    target_value: str,
) -> dict[str, Any]:
    """
    Lexically inspect one create_text_file target without mutation.

    Proves repository-relative containment, absence of the target, and
    that every existing parent component is a non-symlink directory.
    """

    target_parts = PurePosixPath(target_value).parts
    declared_target = verified_root.joinpath(*target_parts)

    try:
        declared_target.relative_to(verified_root)
    except ValueError as exc:
        raise TargetFilePolicyError(
            "TARGET_PATH_ESCAPE: declared create target escapes "
            "the verified repository root."
        ) from exc

    missing_parent_directories: list[str] = []
    current = verified_root

    for index, part in enumerate(target_parts[:-1]):
        current = current / part
        relative_parent = str(PurePosixPath(*target_parts[: index + 1]))

        if current.is_symlink():
            raise TargetFilePolicyError(
                "TARGET_SYMLINK_PARENT: create_text_file rejects "
                f"symlink parent components: {relative_parent}"
            )

        if current.exists():
            if not current.is_dir():
                raise TargetFilePolicyError(
                    "TARGET_PARENT_NOT_DIRECTORY: create_text_file "
                    f"parent path is not a directory: {relative_parent}"
                )

            try:
                resolved_parent = current.resolve(strict=True)
                resolved_parent.relative_to(verified_root)
            except (OSError, RuntimeError, ValueError) as exc:
                raise TargetFilePolicyError(
                    "TARGET_PATH_ESCAPE: create_text_file parent path "
                    "escapes the verified repository root or cannot "
                    f"be resolved safely: {relative_parent}"
                ) from exc
        else:
            missing_parent_directories.append(relative_parent)

    if declared_target.exists() or declared_target.is_symlink():
        if declared_target.is_dir() and not declared_target.is_symlink():
            raise TargetFilePolicyError(
                "TARGET_EXISTS: create_text_file target is an existing "
                f"directory: {target_value}"
            )

        if declared_target.is_symlink():
            raise TargetFilePolicyError(
                "TARGET_EXISTS: create_text_file target is an existing "
                f"symlink: {target_value}"
            )

        raise TargetFilePolicyError(
            "TARGET_EXISTS: create_text_file requires an absent target; "
            f"already present: {target_value}"
        )

    existing_parent = verified_root
    for part in target_parts[:-1]:
        candidate = existing_parent / part
        if not candidate.exists():
            break
        existing_parent = candidate

    return {
        "declared_relative_path": target_value,
        "declared_path": str(declared_target),
        "resolved_path": str(declared_target),
        "repository_root": str(verified_root),
        "sha256": None,
        "pre_target_exists": False,
        "target_absence_verified": True,
        "size_bytes": None,
        "declared_path_is_symlink": False,
        "missing_parent_directories": missing_parent_directories,
        "existing_parent_directory": str(existing_parent),
    }


def capture_create_text_file_target_state(
    task_spec: dict[str, Any],
    *,
    repository_baseline: dict[str, Any],
) -> dict[str, Any]:
    """
    Capture factual pre-create absence for one create_text_file target.

    Unlike capture_task_target_identity, this path requires the target to
    be absent and never fabricates a pre-edit content hash.
    """

    validate_task_spec_contract(task_spec)

    if task_spec["edit"]["type"] != "create_text_file":
        raise TaskSpecContractError(
            "capture_create_text_file_target_state requires "
            "edit.type 'create_text_file'."
        )

    baseline_root_value = repository_baseline.get("repository_root")

    if not isinstance(baseline_root_value, str) or not baseline_root_value:
        raise TargetFilePolicyError(
            "Repository baseline must contain a non-empty "
            "repository_root string."
        )

    verified_root = Path(baseline_root_value).expanduser().resolve()
    declared_root = (
        Path(task_spec["repository"]["root"]).expanduser().resolve()
    )

    if verified_root != declared_root:
        raise TargetFilePolicyError(
            "TARGET_REPOSITORY_MISMATCH: repository baseline root "
            "does not match TaskSpec repository.root."
        )

    return _inspect_create_text_file_target(
        verified_root=verified_root,
        target_value=task_spec["target_file"],
    )


def capture_task_edit_target_state(
    task_spec: dict[str, Any],
    *,
    repository_baseline: dict[str, Any],
) -> dict[str, Any]:
    """
    Capture pre-edit target identity or proven absence for the edit type.
    """

    validate_task_spec_contract(task_spec)

    if task_spec["edit"]["type"] == "create_text_file":
        return capture_create_text_file_target_state(
            task_spec,
            repository_baseline=repository_baseline,
        )

    return capture_task_target_identity(
        task_spec,
        repository_baseline=repository_baseline,
    )


def validate_bounded_create_text_file(
    task_spec: dict[str, Any],
    *,
    repository_baseline: dict[str, Any],
    target_identity: dict[str, Any],
) -> dict[str, Any]:
    """
    Validate one bounded create_text_file edit without applying it.

    Safety invariants:
    - create_text_file contract only;
    - verified repository baseline;
    - target was absent at capture and remains absent;
    - parent path components are non-symlink and inside the root;
    - projected content fits primitive-specific line and byte ceilings.
    """

    validate_task_spec_contract(task_spec)

    if task_spec["edit"]["type"] != "create_text_file":
        raise TaskSpecContractError(
            "validate_bounded_create_text_file requires "
            "edit.type 'create_text_file'."
        )

    baseline_root_value = repository_baseline.get("repository_root")
    target_root_value = target_identity.get("repository_root")

    if (
        not isinstance(baseline_root_value, str)
        or not baseline_root_value
        or not isinstance(target_root_value, str)
        or not target_root_value
    ):
        raise PatchValidationError(
            "CREATE_TEXT_FILE_PRECONDITION_FAILED: repository and "
            "target identity evidence must contain repository_root."
        )

    repository_root = Path(baseline_root_value).expanduser().resolve()
    target_repository_root = Path(target_root_value).expanduser().resolve()

    if repository_root != target_repository_root:
        raise PatchScopeError(
            "CREATE_TEXT_FILE_SCOPE_VIOLATION: target identity "
            "repository does not match verified repository baseline."
        )

    expected_target = task_spec["target_file"]

    if target_identity.get("declared_relative_path") != expected_target:
        raise PatchScopeError(
            "CREATE_TEXT_FILE_SCOPE_VIOLATION: target identity does not "
            "match TaskSpec target_file."
        )

    if (
        target_identity.get("pre_target_exists") is not False
        or target_identity.get("target_absence_verified") is not True
        or target_identity.get("sha256") is not None
    ):
        raise PatchValidationError(
            "CREATE_TEXT_FILE_PRECONDITION_FAILED: target identity must "
            "factually prove absence with pre_edit SHA-256 null."
        )

    # Re-inspect live path state so validation itself is race-aware.
    live_identity = _inspect_create_text_file_target(
        verified_root=repository_root,
        target_value=expected_target,
    )

    content = task_spec["edit"]["content"]

    try:
        content_bytes = content.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise PatchValidationError(
            "CREATE_TEXT_FILE_CONTENT_INVALID: content is not valid UTF-8."
        ) from exc

    if "\x00" in content:
        raise PatchValidationError(
            "CREATE_TEXT_FILE_CONTENT_INVALID: content must not contain "
            "NUL bytes."
        )

    content_byte_count = len(content_bytes)

    if content_byte_count > CREATE_TEXT_FILE_MAX_BYTES:
        raise PatchBudgetError(
            "CREATE_TEXT_FILE_BYTE_BUDGET_EXCEEDED: projected content "
            f"exceeds fixed byte ceiling: projected={content_byte_count}; "
            f"allowed={CREATE_TEXT_FILE_MAX_BYTES}"
        )

    added_lines = _count_created_logical_lines(content)
    removed_lines = 0
    changed_lines = added_lines

    effective_budgets = calculate_effective_budgets(task_spec)
    allowed_changed_lines = effective_budgets["max_lines_changed"]

    if changed_lines > allowed_changed_lines:
        raise PatchBudgetError(
            "CREATE_TEXT_FILE_LINE_BUDGET_EXCEEDED: projected created-line "
            "count exceeds effective Workbench budget: "
            f"projected={changed_lines}; allowed={allowed_changed_lines}"
        )

    if changed_lines > CREATE_TEXT_FILE_MAX_LINES:
        raise PatchBudgetError(
            "CREATE_TEXT_FILE_LINE_BUDGET_EXCEEDED: projected created-line "
            "count exceeds fixed create_text_file ceiling: "
            f"projected={changed_lines}; "
            f"allowed={CREATE_TEXT_FILE_MAX_LINES}"
        )

    projected_sha256 = hashlib.sha256(content_bytes).hexdigest()

    return {
        "edit_type": "create_text_file",
        "target_file": expected_target,
        "target_previously_absent": True,
        "pre_target_exists": False,
        "target_absence_verified": True,
        "missing_parent_directories": list(
            live_identity["missing_parent_directories"]
        ),
        "added_lines": added_lines,
        "removed_lines": removed_lines,
        "changed_lines": changed_lines,
        "content_bytes": content_byte_count,
        "effective_max_lines_changed": allowed_changed_lines,
        "effective_max_content_bytes": CREATE_TEXT_FILE_MAX_BYTES,
        "pre_edit_sha256": None,
        "projected_post_edit_sha256": projected_sha256,
        "repository_head": repository_baseline.get("head"),
    }


def apply_bounded_create_text_file(
    task_spec: dict[str, Any],
    *,
    repository_baseline: dict[str, Any],
    target_identity: dict[str, Any],
) -> dict[str, Any]:
    """
    Apply one previously validatable create_text_file creation.

    Revalidates immediately before mutation, creates missing safe parent
    directories only for the authorized target, uses exclusive create
    semantics, and independently verifies HEAD, changed-path scope,
    content hash, and line/byte facts. Never stages, commits, or pushes.
    """

    validation = validate_bounded_create_text_file(
        task_spec,
        repository_baseline=repository_baseline,
        target_identity=target_identity,
    )

    baseline_root_value = repository_baseline.get("repository_root")
    baseline_head = repository_baseline.get("head")

    if (
        not isinstance(baseline_root_value, str)
        or not baseline_root_value
        or not isinstance(baseline_head, str)
        or not FULL_GIT_SHA_PATTERN.fullmatch(baseline_head)
    ):
        raise PatchApplicationError(
            "CREATE_TEXT_FILE_APPLICATION_PRECONDITION_FAILED: repository "
            "baseline must contain exact repository_root and full "
            "40-character Git HEAD."
        )

    repository_root = Path(baseline_root_value).expanduser().resolve()

    live_baseline = capture_repository_baseline(repository_root)

    if live_baseline["head"] != baseline_head:
        raise RepoDriftDetectedError(
            "REPO_DRIFT_DETECTED: Git HEAD changed after repository "
            "baseline capture and before create_text_file application: "
            f"expected={baseline_head}; actual={live_baseline['head']}"
        )

    if (
        live_baseline["status_short"]
        != repository_baseline.get("expected_status_short", "")
    ):
        changed_paths = capture_worktree_changed_paths(repository_root)
        raise ExternalChangeDetectedError(
            "EXTERNAL_CHANGE_DETECTED: repository status changed after "
            "the authorized create_text_file baseline: "
            f"changed_paths={changed_paths!r}"
        )

    target_file = task_spec["target_file"]
    target_path = Path(target_identity["resolved_path"])
    content = task_spec["edit"]["content"]
    content_bytes = content.encode("utf-8")

    # Re-prove absence and parent safety immediately before mutation.
    live_identity = _inspect_create_text_file_target(
        verified_root=repository_root,
        target_value=target_file,
    )

    created_parent_directories: list[str] = []

    for relative_parent in live_identity["missing_parent_directories"]:
        parent_path = repository_root.joinpath(
            *PurePosixPath(relative_parent).parts
        )

        if parent_path.exists():
            if parent_path.is_symlink() or not parent_path.is_dir():
                raise ExternalChangeDetectedError(
                    "EXTERNAL_CHANGE_DETECTED: create_text_file parent "
                    f"path became unsafe before creation: {relative_parent}"
                )
            continue

        try:
            os.mkdir(parent_path, 0o755)
        except FileExistsError as exc:
            if parent_path.is_symlink() or not parent_path.is_dir():
                raise ExternalChangeDetectedError(
                    "EXTERNAL_CHANGE_DETECTED: create_text_file parent "
                    f"path race produced a non-directory: {relative_parent}"
                ) from exc
        except OSError as exc:
            raise PatchApplicationError(
                "CREATE_TEXT_FILE_PARENT_CREATE_FAILED: unable to create "
                f"required parent directory {relative_parent}: {exc}"
            ) from exc

        if parent_path.is_symlink() or not parent_path.is_dir():
            raise PatchApplicationError(
                "CREATE_TEXT_FILE_PARENT_CREATE_FAILED: parent path is "
                f"not a safe directory after creation: {relative_parent}"
            )

        try:
            parent_path.resolve(strict=True).relative_to(repository_root)
        except (OSError, RuntimeError, ValueError) as exc:
            raise PatchApplicationError(
                "CREATE_TEXT_FILE_PARENT_CREATE_FAILED: parent path "
                "escaped repository root after creation: "
                f"{relative_parent}"
            ) from exc

        created_parent_directories.append(relative_parent)

    if target_path.exists() or target_path.is_symlink():
        raise ExternalChangeDetectedError(
            "CREATE_TEXT_FILE_RACE: authorized target appeared before "
            f"exclusive creation: {target_file}. Repository state has "
            "been preserved; no overwrite was performed."
        )

    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        file_descriptor = os.open(str(target_path), flags, 0o644)
    except FileExistsError as exc:
        raise ExternalChangeDetectedError(
            "CREATE_TEXT_FILE_RACE: exclusive create failed because the "
            f"target already exists: {target_file}. Repository state has "
            "been preserved; no overwrite was performed."
        ) from exc
    except OSError as exc:
        raise PatchApplicationError(
            "CREATE_TEXT_FILE_WRITE_FAILED: unable to create authorized "
            f"target: {exc}"
        ) from exc

    try:
        os.write(file_descriptor, content_bytes)
    except OSError as exc:
        raise PatchApplicationError(
            "CREATE_TEXT_FILE_WRITE_FAILED: unable to write authorized "
            f"target content: {exc}"
        ) from exc
    finally:
        try:
            os.close(file_descriptor)
        except OSError:
            pass

    post_edit_sha256 = calculate_file_sha256(target_path)

    if post_edit_sha256 != validation["projected_post_edit_sha256"]:
        raise PatchValidationError(
            "CREATE_TEXT_FILE_POST_WRITE_MISMATCH: written target SHA-256 "
            "does not match the validated projection."
        )

    actual_size = target_path.stat().st_size
    if actual_size != validation["content_bytes"]:
        raise PostApplyVerificationError(
            "POST_APPLY_BYTE_MISMATCH: written target byte count does not "
            "match the validated projection: "
            f"projected={validation['content_bytes']}; actual={actual_size}. "
            "Repository state has been preserved."
        )

    head_after_result = run_text_command(
        ["git", "rev-parse", "HEAD"],
        repository_root,
    )

    if not head_after_result["ok"]:
        raise PostApplyVerificationError(
            "POST_APPLY_HEAD_CHECK_FAILED: unable to read Git HEAD after "
            "create_text_file application. Repository state has been "
            "preserved."
        )

    head_after = head_after_result["stdout"].strip()

    if head_after != baseline_head:
        raise PostApplyVerificationError(
            "POST_APPLY_HEAD_CHANGED: bounded create_text_file application "
            "must not create or move a Git commit: "
            f"before={baseline_head}; after={head_after}. "
            "Repository state has been preserved."
        )

    changed_paths = capture_worktree_changed_paths(repository_root)
    expected_changed_paths = sorted(
        set(
            repository_baseline.get("expected_changed_paths", [])
            + [target_file]
        )
    )

    if changed_paths != expected_changed_paths:
        raise ExternalChangeDetectedError(
            "EXTERNAL_CHANGE_DETECTED: post-apply changed-file scope does "
            "not exactly match the authorized target: "
            f"expected={expected_changed_paths!r}; actual={changed_paths!r}. "
            "Repository state has been preserved; no automatic rollback "
            "was performed."
        )

    # New untracked files do not appear in git diff --numstat; verify
    # line/byte facts from the authorized content and Git status path set.
    actual_added_lines = _count_created_logical_lines(content)
    actual_removed_lines = 0
    actual_changed_lines = actual_added_lines

    projected_tuple = (
        validation["added_lines"],
        validation["removed_lines"],
        validation["changed_lines"],
    )
    actual_tuple = (
        actual_added_lines,
        actual_removed_lines,
        actual_changed_lines,
    )

    if actual_tuple != projected_tuple:
        raise PostApplyVerificationError(
            "POST_APPLY_DIFF_MISMATCH: actual create_text_file statistics "
            "do not match validated projection: "
            f"projected={projected_tuple!r}; actual={actual_tuple!r}. "
            "Repository state has been preserved."
        )

    if actual_changed_lines > validation["effective_max_lines_changed"]:
        raise PostApplyVerificationError(
            "POST_APPLY_BUDGET_EXCEEDED: actual created-line count exceeds "
            "effective Workbench budget: "
            f"actual={actual_changed_lines}; "
            f"allowed={validation['effective_max_lines_changed']}. "
            "Repository state has been preserved."
        )

    status_result = run_text_command(
        [
            "git",
            "status",
            "--short",
            "--untracked-files=all",
            "--",
            target_file,
        ],
        repository_root,
    )

    if not status_result["ok"]:
        raise PostApplyVerificationError(
            "POST_APPLY_STATUS_CAPTURE_FAILED: unable to read Git status "
            "for the authorized new file."
        )

    status_lines = [
        line for line in status_result["stdout"].splitlines() if line.strip()
    ]
    expected_status_line = f"?? {target_file}"

    if status_lines != [expected_status_line]:
        raise PostApplyVerificationError(
            "POST_APPLY_STATUS_MISMATCH: create_text_file must leave exactly "
            "the authorized target untracked without index mutation: "
            f"expected={[expected_status_line]!r}; actual={status_lines!r}"
        )

    return {
        "edit_type": "create_text_file",
        "patch_applied": True,
        "target_created": True,
        "target_file": target_file,
        "changed_files": changed_paths,
        "created_parent_directories": created_parent_directories,
        "git_head_before": baseline_head,
        "git_head_after": head_after,
        "git_head_unchanged": True,
        "pre_apply_sha256": None,
        "post_apply_sha256": post_edit_sha256,
        "pre_edit_sha256": None,
        "post_edit_sha256": post_edit_sha256,
        "pre_target_exists": False,
        "target_absence_verified": True,
        "target_hash_changed": True,
        "added_lines": actual_added_lines,
        "removed_lines": actual_removed_lines,
        "changed_lines": actual_changed_lines,
        "content_bytes": validation["content_bytes"],
        "effective_max_lines_changed": validation[
            "effective_max_lines_changed"
        ],
        "effective_max_content_bytes": CREATE_TEXT_FILE_MAX_BYTES,
        "unexpected_files": [],
        "automatic_rollback_performed": False,
        "overwrite_performed": False,
    }


def validate_task_edit_structure(
    task_spec: dict[str, Any],
) -> None:
    """
    Run capsule-independent structural validation for the declared edit.

    unified_diff retains its existing Git-style patch preflight.
    exact_text_replace and create_text_file require no repository-
    independent structure beyond the already validated TaskSpec edit
    contract.
    """

    validate_task_spec_contract(
        task_spec
    )

    edit_type = task_spec["edit"]["type"]

    if edit_type == "unified_diff":
        validate_task_patch_structure(
            task_spec
        )
        return

    if edit_type == "exact_text_replace":
        return

    if edit_type == "create_text_file":
        return

    raise TaskSpecContractError(
        "Unsupported edit.type after TaskSpec validation."
    )


def validate_bounded_task_edit(
    task_spec: dict[str, Any],
    *,
    repository_baseline: dict[str, Any],
    target_identity: dict[str, Any],
) -> dict[str, Any]:
    """
    Validate the declared bounded edit through its exact primitive.
    """

    edit_type = task_spec["edit"]["type"]

    if edit_type == "unified_diff":
        return validate_bounded_unified_diff(
            task_spec,
            repository_baseline=repository_baseline,
            target_identity=target_identity,
        )

    if edit_type == "exact_text_replace":
        return validate_bounded_exact_text_replace(
            task_spec,
            repository_baseline=repository_baseline,
            target_identity=target_identity,
        )

    if edit_type == "create_text_file":
        return validate_bounded_create_text_file(
            task_spec,
            repository_baseline=repository_baseline,
            target_identity=target_identity,
        )

    raise TaskSpecContractError(
        "Unsupported edit.type after TaskSpec validation."
    )


def apply_bounded_task_edit(
    task_spec: dict[str, Any],
    *,
    repository_baseline: dict[str, Any],
    target_identity: dict[str, Any],
) -> dict[str, Any]:
    """
    Apply the declared bounded edit through its exact primitive.
    """

    edit_type = task_spec["edit"]["type"]

    if edit_type == "unified_diff":
        return apply_bounded_unified_diff(
            task_spec,
            repository_baseline=repository_baseline,
            target_identity=target_identity,
        )

    if edit_type == "exact_text_replace":
        return apply_bounded_exact_text_replace(
            task_spec,
            repository_baseline=repository_baseline,
            target_identity=target_identity,
        )

    if edit_type == "create_text_file":
        return apply_bounded_create_text_file(
            task_spec,
            repository_baseline=repository_baseline,
            target_identity=target_identity,
        )

    raise TaskSpecContractError(
        "Unsupported edit.type after TaskSpec validation."
    )


def validate_bounded_unified_diff(
    task_spec: dict[str, Any],
    *,
    repository_baseline: dict[str, Any],
    target_identity: dict[str, Any],
) -> dict[str, Any]:
    """
    Validate one bounded single-file unified diff without applying it.

    Validation requires:
    - a valid TaskSpec v1 contract;
    - matching verified repository and target identities;
    - exactly one textual patch target;
    - exact match with TaskSpec target_file;
    - changed-line count within the effective local budget;
    - unchanged target SHA-256 since identity capture;
    - successful read-only `git apply --check`.

    This function does not edit the repository.
    """

    validate_task_spec_contract(task_spec)

    effective_budgets = calculate_effective_budgets(
        task_spec
    )

    patch = validate_task_patch_structure(
        task_spec
    )

    baseline_root_value = repository_baseline.get(
        "repository_root"
    )

    target_root_value = target_identity.get(
        "repository_root"
    )

    if (
        not isinstance(baseline_root_value, str)
        or not baseline_root_value
        or not isinstance(target_root_value, str)
        or not target_root_value
    ):
        raise PatchValidationError(
            "PATCH_PRECONDITION_FAILED: repository and target "
            "identity evidence must contain repository_root."
        )

    repository_root = (
        Path(baseline_root_value)
        .expanduser()
        .resolve()
    )

    target_repository_root = (
        Path(target_root_value)
        .expanduser()
        .resolve()
    )

    if repository_root != target_repository_root:
        raise PatchScopeError(
            "PATCH_SCOPE_VIOLATION: target identity repository "
            "does not match verified repository baseline."
        )

    numstat_result = _run_git_with_text_input(
        argv=[
            "git",
            "apply",
            "--numstat",
            "--recount",
        ],
        cwd=repository_root,
        input_text=patch,
    )

    if not numstat_result["ok"]:
        detail = (
            numstat_result["stderr"].strip()
            or numstat_result["error"]
            or "unknown Git patch parse error"
        )

        raise PatchValidationError(
            "MALFORMED_PATCH: Git could not parse the supplied "
            f"unified diff: {detail}"
        )

    entries = _parse_git_numstat(
        numstat_result["stdout"]
    )

    if len(entries) != 1:
        raise PatchScopeError(
            "PATCH_SCOPE_VIOLATION: TaskSpec v1 requires exactly "
            f"one patched file; detected={len(entries)}."
        )

    entry = entries[0]
    expected_target = task_spec["target_file"]

    if entry["path"] != expected_target:
        raise PatchScopeError(
            "PATCH_SCOPE_VIOLATION: patch target does not match "
            "TaskSpec target_file: "
            f"expected={expected_target!r}; "
            f"actual={entry['path']!r}"
        )

    max_lines_changed = effective_budgets[
        "max_lines_changed"
    ]

    if entry["changed_lines"] > max_lines_changed:
        raise PatchBudgetError(
            "PATCH_BUDGET_EXCEEDED: projected changed-line count "
            "exceeds effective Workbench budget: "
            f"projected={entry['changed_lines']}; "
            f"allowed={max_lines_changed}"
        )

    resolved_target_value = target_identity.get(
        "resolved_path"
    )
    expected_sha256 = target_identity.get(
        "sha256"
    )

    if (
        not isinstance(resolved_target_value, str)
        or not resolved_target_value
        or not isinstance(expected_sha256, str)
        or len(expected_sha256) != 64
    ):
        raise PatchValidationError(
            "PATCH_PRECONDITION_FAILED: target identity must "
            "contain resolved_path and 64-character SHA-256."
        )

    resolved_target = (
        Path(resolved_target_value)
        .expanduser()
        .resolve(strict=True)
    )

    current_sha256 = calculate_file_sha256(
        resolved_target
    )

    if current_sha256 != expected_sha256:
        raise TargetFileDriftDetectedError(
            "TARGET_FILE_DRIFT_DETECTED: target SHA-256 changed "
            "after identity capture and before patch application: "
            f"expected={expected_sha256}; actual={current_sha256}"
        )

    check_result = _run_git_with_text_input(
        argv=[
            "git",
            "apply",
            "--check",
            "--recount",
            "--whitespace=nowarn",
        ],
        cwd=repository_root,
        input_text=patch,
    )

    if not check_result["ok"]:
        detail = (
            check_result["stderr"].strip()
            or check_result["error"]
            or "unknown Git applicability error"
        )

        raise PatchValidationError(
            "PATCH_CHECK_FAILED: supplied patch is not exactly "
            f"applicable to the verified repository state: {detail}"
        )

    return {
        "target_file": expected_target,
        "added_lines": entry["added_lines"],
        "removed_lines": entry["removed_lines"],
        "changed_lines": entry["changed_lines"],
        "effective_max_lines_changed": max_lines_changed,
        "pre_apply_sha256": current_sha256,
        "pre_apply_sha256_verified": True,
        "git_apply_check_passed": True,
    }




def _split_nul_paths(
    output: str,
) -> list[str]:
    """
    Split one Git NUL-delimited path stream.
    """

    return [
        path_value
        for path_value in output.split("\0")
        if path_value
    ]


def capture_worktree_changed_paths(
    repository_root: Path,
) -> list[str]:
    """
    Capture all tracked, staged, and untracked changed paths.

    The returned list is deterministic and repository-relative.
    """

    command_specs = [
        [
            "git",
            "diff",
            "--name-only",
            "-z",
            "--",
        ],
        [
            "git",
            "diff",
            "--cached",
            "--name-only",
            "-z",
            "--",
        ],
        [
            "git",
            "ls-files",
            "--others",
            "--exclude-standard",
            "-z",
        ],
    ]

    changed_paths: set[str] = set()

    for argv in command_specs:
        result = run_text_command(
            argv,
            repository_root,
        )

        if not result["ok"]:
            detail = (
                result["stderr"].strip()
                or result["error"]
                or "unknown Git changed-path error"
            )

            raise PatchApplicationError(
                "CHANGED_PATH_CAPTURE_FAILED: unable to inspect "
                f"repository changes: {detail}"
            )

        for path_value in _split_nul_paths(
            result["stdout"]
        ):
            if (
                path_value == WORKBENCH_INTERNAL_DIR
                or path_value.startswith(
                    WORKBENCH_INTERNAL_DIR + "/"
                )
            ):
                continue

            changed_paths.add(
                path_value
            )

    return sorted(changed_paths)


def apply_bounded_unified_diff(
    task_spec: dict[str, Any],
    *,
    repository_baseline: dict[str, Any],
    target_identity: dict[str, Any],
) -> dict[str, Any]:
    """
    Apply exactly one previously validatable bounded unified diff.

    The function:
    - requires the repository to still match its clean baseline;
    - reuses strict patch validation immediately before apply;
    - applies one explicit Git-style patch;
    - verifies Git HEAD did not change;
    - verifies exactly the authorized target file changed;
    - verifies actual changed-line evidence;
    - captures factual post-edit SHA-256 evidence.

    It never commits, pushes, stashes, resets, or performs rollback.

    If an unexpected change is detected after apply, repository state is
    intentionally preserved and the function raises a factual stop.
    """

    validate_task_spec_contract(
        task_spec
    )

    baseline_root_value = repository_baseline.get(
        "repository_root"
    )

    baseline_head = repository_baseline.get(
        "head"
    )

    if (
        not isinstance(baseline_root_value, str)
        or not baseline_root_value
        or not isinstance(baseline_head, str)
        or not FULL_GIT_SHA_PATTERN.fullmatch(baseline_head)
    ):
        raise PatchApplicationError(
            "PATCH_APPLICATION_PRECONDITION_FAILED: repository "
            "baseline must contain exact repository_root and "
            "full 40-character Git HEAD."
        )

    repository_root = (
        Path(baseline_root_value)
        .expanduser()
        .resolve()
    )

    live_baseline = capture_repository_baseline(
        repository_root
    )

    if live_baseline["head"] != baseline_head:
        raise RepoDriftDetectedError(
            "REPO_DRIFT_DETECTED: Git HEAD changed after "
            "repository baseline capture and before patch apply: "
            f"expected={baseline_head}; "
            f"actual={live_baseline['head']}"
        )

    if (
        live_baseline["status_short"]
        != repository_baseline.get("expected_status_short", "")
    ):
        changed_paths = capture_worktree_changed_paths(repository_root)
        raise ExternalChangeDetectedError(
            "EXTERNAL_CHANGE_DETECTED: repository status changed "
            "after the authorized patch baseline: "
            f"changed_paths={changed_paths!r}"
        )

    patch_validation = validate_bounded_unified_diff(
        task_spec,
        repository_baseline=repository_baseline,
        target_identity=target_identity,
    )

    patch = task_spec["edit"]["patch"]
    target_file = task_spec["target_file"]

    apply_result = _run_git_with_text_input(
        argv=[
            "git",
            "apply",
            "--recount",
            "--whitespace=nowarn",
        ],
        cwd=repository_root,
        input_text=patch,
    )

    if not apply_result["ok"]:
        detail = (
            apply_result["stderr"].strip()
            or apply_result["error"]
            or "unknown Git patch application error"
        )

        raise PatchApplicationError(
            "PATCH_APPLY_FAILED: validated patch could not be "
            f"applied: {detail}"
        )

    head_after_result = run_text_command(
        [
            "git",
            "rev-parse",
            "HEAD",
        ],
        repository_root,
    )

    if not head_after_result["ok"]:
        raise PostApplyVerificationError(
            "POST_APPLY_HEAD_CHECK_FAILED: unable to read "
            "Git HEAD after patch application. Repository state "
            "has been preserved."
        )

    head_after = head_after_result[
        "stdout"
    ].strip()

    if head_after != baseline_head:
        raise PostApplyVerificationError(
            "POST_APPLY_HEAD_CHANGED: bounded patch application "
            "must not create or move a Git commit: "
            f"before={baseline_head}; after={head_after}. "
            "Repository state has been preserved."
        )

    changed_paths = capture_worktree_changed_paths(
        repository_root
    )

    expected_changed_paths = sorted(set(
        repository_baseline.get("expected_changed_paths", [])
        + [target_file]
    ))

    if changed_paths != expected_changed_paths:
        raise ExternalChangeDetectedError(
            "EXTERNAL_CHANGE_DETECTED: post-apply changed-file "
            "scope does not exactly match the authorized target: "
            f"expected={expected_changed_paths!r}; "
            f"actual={changed_paths!r}. "
            "Repository state has been preserved; no automatic "
            "rollback was performed."
        )

    post_identity = capture_task_target_identity(
        task_spec,
        repository_baseline=repository_baseline,
    )

    pre_apply_sha256 = target_identity.get(
        "sha256"
    )

    post_apply_sha256 = post_identity[
        "sha256"
    ]

    if post_apply_sha256 == pre_apply_sha256:
        raise PostApplyVerificationError(
            "NO_OP_EDIT: patch application produced no target "
            "content hash change. Repository state has been preserved."
        )

    actual_numstat_result = run_text_command(
        [
            "git",
            "diff",
            "--numstat",
            "--",
            target_file,
        ],
        repository_root,
    )

    if not actual_numstat_result["ok"]:
        detail = (
            actual_numstat_result["stderr"].strip()
            or actual_numstat_result["error"]
            or "unknown Git diff evidence error"
        )

        raise PostApplyVerificationError(
            "POST_APPLY_DIFF_CAPTURE_FAILED: unable to capture "
            f"actual diff evidence: {detail}"
        )

    actual_entries = _parse_git_numstat(
        actual_numstat_result["stdout"]
    )

    if len(actual_entries) != 1:
        raise PostApplyVerificationError(
            "POST_APPLY_DIFF_SCOPE_MISMATCH: expected exactly "
            f"one actual diff entry; detected={len(actual_entries)}."
        )

    actual_entry = actual_entries[0]

    if actual_entry["path"] != target_file:
        raise ExternalChangeDetectedError(
            "EXTERNAL_CHANGE_DETECTED: actual Git diff target "
            "does not match authorized target_file: "
            f"expected={target_file!r}; "
            f"actual={actual_entry['path']!r}. "
            "Repository state has been preserved."
        )

    effective_budgets = calculate_effective_budgets(
        task_spec
    )

    effective_max_lines_changed = effective_budgets[
        "max_lines_changed"
    ]

    if (
        actual_entry["changed_lines"]
        > effective_max_lines_changed
    ):
        raise PostApplyVerificationError(
            "POST_APPLY_BUDGET_EXCEEDED: actual changed-line "
            "count exceeds effective Workbench budget: "
            f"actual={actual_entry['changed_lines']}; "
            f"allowed={effective_max_lines_changed}. "
            "Repository state has been preserved."
        )

    projected_tuple = (
        patch_validation["added_lines"],
        patch_validation["removed_lines"],
        patch_validation["changed_lines"],
    )

    actual_tuple = (
        actual_entry["added_lines"],
        actual_entry["removed_lines"],
        actual_entry["changed_lines"],
    )

    if actual_tuple != projected_tuple:
        raise PostApplyVerificationError(
            "POST_APPLY_DIFF_MISMATCH: actual Git diff statistics "
            "do not match validated projected statistics: "
            f"projected={projected_tuple!r}; "
            f"actual={actual_tuple!r}. "
            "Repository state has been preserved."
        )

    return {
        "patch_applied": True,
        "target_file": target_file,
        "changed_files": changed_paths,
        "git_head_before": baseline_head,
        "git_head_after": head_after,
        "git_head_unchanged": True,
        "pre_apply_sha256": pre_apply_sha256,
        "post_apply_sha256": post_apply_sha256,
        "target_hash_changed": True,
        "added_lines": actual_entry["added_lines"],
        "removed_lines": actual_entry["removed_lines"],
        "changed_lines": actual_entry["changed_lines"],
        "effective_max_lines_changed": (
            effective_max_lines_changed
        ),
        "unexpected_files": [],
        "automatic_rollback_performed": False,
    }




def _write_json_atomically(
    output_path: Path,
    payload: dict[str, Any],
) -> None:
    """
    Write one JSON object through a temporary sibling and os.replace.

    The temporary file is flushed and fsynced before replacement.
    """

    output_path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temporary_path = output_path.with_name(
        f".{output_path.name}.tmp"
    )

    serialized = (
        json.dumps(
            payload,
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )

    try:
        with temporary_path.open(
            "w",
            encoding="utf-8",
        ) as output_file:
            output_file.write(
                serialized
            )
            output_file.flush()
            os.fsync(
                output_file.fileno()
            )

        os.replace(
            temporary_path,
            output_path,
        )
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def write_task_state(
    *,
    capsule_dir: Path,
    state_record: dict[str, Any],
) -> Path:
    """
    Atomically replace the current task state.json.
    """

    state_path = capsule_dir / "state.json"

    _write_json_atomically(
        state_path,
        state_record,
    )

    return state_path


def append_task_journal_event(
    *,
    capsule_dir: Path,
    task_id: str,
    state: str,
    event_type: str,
    decision_reason: str,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Append one factual JSONL event to the task journal.

    The current v1 execution model is synchronous and single-process.
    Event IDs are therefore derived from the existing append-only
    journal line count.
    """

    _validate_task_id(
        task_id
    )

    for field_name, field_value in (
        ("state", state),
        ("event_type", event_type),
        ("decision_reason", decision_reason),
    ):
        _require_nonempty_string(
            field_value,
            field_name=field_name,
        )

    journal_path = (
        capsule_dir
        / "journal.jsonl"
    )

    existing_event_count = 0

    if journal_path.exists():
        with journal_path.open(
            "r",
            encoding="utf-8",
        ) as journal_file:
            existing_event_count = sum(
                1
                for line in journal_file
                if line.strip()
            )

    event_id = (
        f"evt-{existing_event_count + 1:06d}"
    )

    event = {
        "schema_version": TASK_JOURNAL_SCHEMA_VERSION,
        "event_id": event_id,
        "timestamp": utc_now_iso(),
        "task_id": task_id,
        "state": state,
        "event_type": event_type,
        "decision_reason": decision_reason,
    }

    if details is not None:
        if not isinstance(details, dict):
            raise TaskCapsuleError(
                "Journal event details must be a JSON object or null."
            )

        event["details"] = details

    journal_path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    journal_line = (
        json.dumps(
            event,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        + "\n"
    )

    with journal_path.open(
        "a",
        encoding="utf-8",
    ) as journal_file:
        journal_file.write(
            journal_line
        )
        journal_file.flush()
        os.fsync(
            journal_file.fileno()
        )

    return event


def prepare_task_capsule(
    task_spec: dict[str, Any],
    *,
    repository_baseline: dict[str, Any],
) -> dict[str, Any]:
    """
    Create one new self-contained task execution capsule.

    Location:
        <repository>/.workbench/tasks/<task_id>/

    Initial contents:
        task.json
        state.json
        journal.jsonl
        evidence/
        artifacts/
        candidates/

    Existing capsules are never silently overwritten.
    """

    validate_task_spec_contract(
        task_spec
    )

    task_id = task_spec["task_id"]

    baseline_root_value = repository_baseline.get(
        "repository_root"
    )
    baseline_head = repository_baseline.get(
        "head"
    )

    if (
        not isinstance(baseline_root_value, str)
        or not baseline_root_value
        or not isinstance(baseline_head, str)
        or not FULL_GIT_SHA_PATTERN.fullmatch(
            baseline_head
        )
    ):
        raise TaskCapsuleError(
            "TASK_CAPSULE_PRECONDITION_FAILED: repository "
            "baseline must contain exact repository_root and "
            "full 40-character Git HEAD."
        )

    repository_root = (
        Path(baseline_root_value)
        .expanduser()
        .resolve()
    )

    declared_root = (
        Path(
            task_spec["repository"]["root"]
        )
        .expanduser()
        .resolve()
    )

    if repository_root != declared_root:
        raise TaskCapsuleError(
            "TASK_CAPSULE_REPOSITORY_MISMATCH: repository "
            "baseline root does not match TaskSpec repository.root."
        )

    declared_head = task_spec[
        "repository"
    ]["created_from_head"]

    if baseline_head != declared_head:
        raise RepoDriftDetectedError(
            "REPO_DRIFT_DETECTED: repository baseline HEAD "
            "does not match TaskSpec created_from_head before "
            "task capsule creation."
        )

    capsule_dir = (
        repository_root
        / WORKBENCH_INTERNAL_DIR
        / "tasks"
        / task_id
    )

    if capsule_dir.exists():
        raise TaskCapsuleError(
            "TASK_CAPSULE_EXISTS: refusing to overwrite "
            f"existing task capsule: {capsule_dir}"
        )

    capsule_dir.mkdir(
        parents=True,
        exist_ok=False,
    )

    evidence_dir = (
        capsule_dir
        / "evidence"
    )
    artifacts_dir = (
        capsule_dir
        / "artifacts"
    )
    candidates_dir = (
        capsule_dir
        / "candidates"
    )

    for directory in (
        evidence_dir,
        artifacts_dir,
        candidates_dir,
    ):
        directory.mkdir()

    task_path = (
        capsule_dir
        / "task.json"
    )

    _write_json_atomically(
        task_path,
        task_spec,
    )

    initial_event = append_task_journal_event(
        capsule_dir=capsule_dir,
        task_id=task_id,
        state="RECEIVED",
        event_type="task_received",
        decision_reason=(
            "TaskSpec contract accepted and task capsule created."
        ),
    )

    state_record = {
        "schema_version": TASK_STATE_SCHEMA_VERSION,
        "task_id": task_id,
        "state": "RECEIVED",
        "updated_at": utc_now_iso(),
        "repository_root": str(
            repository_root
        ),
        "created_from_head": declared_head,
        "last_journal_event_id": initial_event[
            "event_id"
        ],
    }

    state_path = write_task_state(
        capsule_dir=capsule_dir,
        state_record=state_record,
    )

    return {
        "task_id": task_id,
        "capsule_dir": str(capsule_dir),
        "task_path": str(task_path),
        "state_path": str(state_path),
        "journal_path": str(
            capsule_dir
            / "journal.jsonl"
        ),
        "evidence_dir": str(evidence_dir),
        "artifacts_dir": str(artifacts_dir),
        "candidates_dir": str(candidates_dir),
        "initial_state": state_record,
        "initial_event": initial_event,
    }




def transition_task_state(
    *,
    capsule_dir: Path,
    state_record: dict[str, Any],
    new_state: str,
    event_type: str,
    decision_reason: str,
) -> dict[str, Any]:
    """
    Append one factual transition event and atomically update state.json.

    Journal append happens first. state.json then points to the exact
    journal event that established the new current state.
    """

    if not isinstance(state_record, dict):
        raise TaskStateTransitionError(
            "Task state record must be a JSON object."
        )

    task_id = state_record.get(
        "task_id"
    )
    current_state = state_record.get(
        "state"
    )

    _validate_task_id(
        task_id
    )

    current_state_value = _require_nonempty_string(
        current_state,
        field_name="state_record.state",
    )

    new_state_value = _require_nonempty_string(
        new_state,
        field_name="new_state",
    )

    allowed_next_states = TASK_STATE_TRANSITIONS.get(
        current_state_value
    )

    if allowed_next_states is None:
        raise TaskStateTransitionError(
            "UNKNOWN_TASK_STATE: unsupported current state: "
            f"{current_state_value!r}"
        )

    if new_state_value not in allowed_next_states:
        raise TaskStateTransitionError(
            "INVALID_TASK_STATE_TRANSITION: "
            f"{current_state_value} -> {new_state_value}"
        )

    event = append_task_journal_event(
        capsule_dir=capsule_dir,
        task_id=task_id,
        state=new_state_value,
        event_type=event_type,
        decision_reason=decision_reason,
        details={
            "previous_state": current_state_value,
            "new_state": new_state_value,
        },
    )

    updated_state = dict(
        state_record
    )

    updated_state["state"] = new_state_value
    updated_state["updated_at"] = utc_now_iso()
    updated_state["last_journal_event_id"] = event[
        "event_id"
    ]

    write_task_state(
        capsule_dir=capsule_dir,
        state_record=updated_state,
    )

    return {
        "state_record": updated_state,
        "journal_event": event,
    }




def _write_text_atomically(
    output_path: Path,
    text: str,
) -> None:
    """
    Write one text evidence file through a temporary sibling.
    """

    output_path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temporary_path = output_path.with_name(
        f".{output_path.name}.tmp"
    )

    try:
        with temporary_path.open(
            "w",
            encoding="utf-8",
        ) as output_file:
            output_file.write(
                text
            )
            output_file.flush()
            os.fsync(
                output_file.fileno()
            )

        os.replace(
            temporary_path,
            output_path,
        )
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def record_task_state_event(
    *,
    capsule_dir: Path,
    state_record: dict[str, Any],
    event_type: str,
    decision_reason: str,
    details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Record one factual event without changing the current task state.

    Journal append happens first. state.json is then atomically updated
    so last_journal_event_id points to the newly recorded event.
    """

    if not isinstance(state_record, dict):
        raise TaskStateTransitionError(
            "Task state record must be a JSON object."
        )

    task_id = state_record.get(
        "task_id"
    )
    current_state = state_record.get(
        "state"
    )

    _validate_task_id(
        task_id
    )

    current_state_value = _require_nonempty_string(
        current_state,
        field_name="state_record.state",
    )

    if current_state_value not in TASK_STATE_TRANSITIONS:
        raise TaskStateTransitionError(
            "UNKNOWN_TASK_STATE: unsupported current state: "
            f"{current_state_value!r}"
        )

    event = append_task_journal_event(
        capsule_dir=capsule_dir,
        task_id=task_id,
        state=current_state_value,
        event_type=event_type,
        decision_reason=decision_reason,
        details=details,
    )

    updated_state = dict(
        state_record
    )

    updated_state["updated_at"] = utc_now_iso()
    updated_state["last_journal_event_id"] = event[
        "event_id"
    ]

    write_task_state(
        capsule_dir=capsule_dir,
        state_record=updated_state,
    )

    return {
        "state_record": updated_state,
        "journal_event": event,
    }


def _normalize_subprocess_stream(
    value: str | bytes | None,
) -> str:
    """
    Normalize subprocess or timeout stdout/stderr into text.
    """

    if value is None:
        return ""

    if isinstance(value, bytes):
        return value.decode(
            "utf-8",
            errors="replace",
        )

    return str(value)


def execute_acceptance_criterion(
    task_spec: dict[str, Any],
    *,
    capsule_dir: Path,
    state_record: dict[str, Any],
    repository_baseline: dict[str, Any],
) -> dict[str, Any]:
    """
    Execute the exact TaskSpec v1 acceptance argv and preserve evidence.

    Current v1 supports exactly one command_exit criterion.

    This function:
    - executes explicit argv without shell=True;
    - applies the effective Workbench timeout ceiling;
    - captures stdout, stderr, exit code, timing, execution errors;
    - stores complete raw stdout/stderr evidence;
    - stores SHA-256 hashes for raw evidence;
    - records Git HEAD, changed paths, and target hash before/after;
    - records factual criterion passed/failed status;
    - appends CHECKING-state journal events.

    It does not decide final task success.
    """

    validate_task_spec_contract(
        task_spec
    )

    current_state = state_record.get(
        "state"
    )

    if current_state != "CHECKING":
        raise AcceptanceExecutionError(
            "ACCEPTANCE_STATE_PRECONDITION_FAILED: acceptance "
            "execution requires current task state CHECKING."
        )

    task_id = task_spec["task_id"]
    criterion = task_spec[
        "acceptance_criteria"
    ][0]

    criterion_id = criterion[
        "criterion_id"
    ]
    command_argv = list(
        criterion["argv"]
    )
    expected_exit_code = criterion[
        "expected_exit_code"
    ]

    effective_budgets = calculate_effective_budgets(
        task_spec
    )

    timeout_seconds = effective_budgets[
        "timeout_seconds"
    ]

    baseline_root_value = repository_baseline.get(
        "repository_root"
    )

    if (
        not isinstance(baseline_root_value, str)
        or not baseline_root_value
    ):
        raise AcceptanceExecutionError(
            "ACCEPTANCE_PRECONDITION_FAILED: repository baseline "
            "must contain repository_root."
        )

    repository_root = (
        Path(baseline_root_value)
        .expanduser()
        .resolve()
    )

    if not repository_root.is_dir():
        raise AcceptanceExecutionError(
            "ACCEPTANCE_PRECONDITION_FAILED: verified repository "
            f"root is unavailable: {repository_root}"
        )

    evidence_dir = (
        capsule_dir
        / "evidence"
    )

    evidence_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    stdout_path = (
        evidence_dir
        / f"acceptance-{criterion_id}.stdout.txt"
    )
    stderr_path = (
        evidence_dir
        / f"acceptance-{criterion_id}.stderr.txt"
    )
    evidence_path = (
        evidence_dir
        / f"acceptance-{criterion_id}.json"
    )

    start_event_result = record_task_state_event(
        capsule_dir=capsule_dir,
        state_record=state_record,
        event_type="acceptance_started",
        decision_reason=(
            "Exact TaskSpec acceptance command execution started."
        ),
        details={
            "criterion_id": criterion_id,
            "criterion_type": criterion["type"],
            "argv": command_argv,
            "expected_exit_code": expected_exit_code,
            "timeout_seconds": timeout_seconds,
        },
    )

    state_record = start_event_result[
        "state_record"
    ]

    changed_paths_before = capture_worktree_changed_paths(
        repository_root
    )

    head_before_result = run_text_command(
        [
            "git",
            "rev-parse",
            "HEAD",
        ],
        repository_root,
    )

    if not head_before_result["ok"]:
        raise AcceptanceExecutionError(
            "ACCEPTANCE_HEAD_CAPTURE_FAILED: unable to capture "
            "Git HEAD before acceptance execution."
        )

    git_head_before = head_before_result[
        "stdout"
    ].strip()

    target_path = (
        repository_root
        / task_spec["target_file"]
    ).resolve(
        strict=True
    )

    target_sha256_before = calculate_file_sha256(
        target_path
    )

    started_at = utc_now_iso()
    started_perf = time.perf_counter()

    try:
        completed = subprocess.run(
            command_argv,
            cwd=repository_root,
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            shell=False,
            timeout=timeout_seconds,
        )

        exit_code: int | None = completed.returncode
        stdout = completed.stdout
        stderr = completed.stderr
        execution_error = None
        execution_error_type = None

        execution_status = (
            "success"
            if completed.returncode == 0
            else "command_failed"
        )

    except subprocess.TimeoutExpired as exc:
        exit_code = None
        stdout = _normalize_subprocess_stream(
            exc.stdout
        )
        stderr = _normalize_subprocess_stream(
            exc.stderr
        )
        execution_error = (
            "TimeoutExpired: acceptance command exceeded "
            f"{timeout_seconds} seconds."
        )
        execution_error_type = "TimeoutExpired"
        execution_status = "timeout"

    except OSError as exc:
        exit_code = None
        stdout = ""
        stderr = ""
        execution_error = (
            f"{type(exc).__name__}: {exc}"
        )
        execution_error_type = type(exc).__name__
        execution_status = "execution_error"

    duration_ms = round(
        (time.perf_counter() - started_perf)
        * 1000,
        3,
    )

    finished_at = utc_now_iso()

    _write_text_atomically(
        stdout_path,
        stdout,
    )

    _write_text_atomically(
        stderr_path,
        stderr,
    )

    stdout_sha256 = calculate_file_sha256(
        stdout_path
    )
    stderr_sha256 = calculate_file_sha256(
        stderr_path
    )

    head_after_result = run_text_command(
        [
            "git",
            "rev-parse",
            "HEAD",
        ],
        repository_root,
    )

    if not head_after_result["ok"]:
        raise AcceptanceExecutionError(
            "ACCEPTANCE_HEAD_CAPTURE_FAILED: unable to capture "
            "Git HEAD after acceptance execution."
        )

    git_head_after = head_after_result[
        "stdout"
    ].strip()

    changed_paths_after = capture_worktree_changed_paths(
        repository_root
    )

    if target_path.is_file():
        target_sha256_after: str | None = (
            calculate_file_sha256(
                target_path
            )
        )
    else:
        target_sha256_after = None

    criterion_passed = (
        execution_status
        in {
            "success",
            "command_failed",
        }
        and exit_code == expected_exit_code
    )

    criterion_status = (
        "passed"
        if criterion_passed
        else "failed"
    )

    evidence_record = {
        "schema_version": (
            ACCEPTANCE_EVIDENCE_SCHEMA_VERSION
        ),
        "record_type": "acceptance_command_evidence",
        "task_id": task_id,
        "criterion": {
            "criterion_id": criterion_id,
            "type": criterion["type"],
            "source": "task",
            "expected_exit_code": expected_exit_code,
        },
        "command": {
            "argv": command_argv,
            "cwd": str(repository_root),
            "shell": False,
            "timeout_seconds": timeout_seconds,
        },
        "timing": {
            "started_at": started_at,
            "finished_at": finished_at,
            "duration_ms": duration_ms,
        },
        "outcome": {
            "execution_status": execution_status,
            "exit_code": exit_code,
            "execution_error": execution_error,
            "execution_error_type": execution_error_type,
            "criterion_status": criterion_status,
            "criterion_passed": criterion_passed,
        },
        "stdout": {
            "path": str(
                stdout_path.relative_to(
                    capsule_dir
                )
            ),
            "sha256": stdout_sha256,
            "char_count": len(stdout),
        },
        "stderr": {
            "path": str(
                stderr_path.relative_to(
                    capsule_dir
                )
            ),
            "sha256": stderr_sha256,
            "char_count": len(stderr),
        },
        "repository_evidence": {
            "git_head_before": git_head_before,
            "git_head_after": git_head_after,
            "git_head_unchanged": (
                git_head_before == git_head_after
            ),
            "changed_paths_before": changed_paths_before,
            "changed_paths_after": changed_paths_after,
            "target_sha256_before": target_sha256_before,
            "target_sha256_after": target_sha256_after,
            "target_sha256_unchanged": (
                target_sha256_before
                == target_sha256_after
            ),
        },
    }

    _write_json_atomically(
        evidence_path,
        evidence_record,
    )

    finish_event_result = record_task_state_event(
        capsule_dir=capsule_dir,
        state_record=state_record,
        event_type="acceptance_finished",
        decision_reason=(
            "Acceptance command execution finished with factual "
            f"criterion status: {criterion_status}."
        ),
        details={
            "criterion_id": criterion_id,
            "execution_status": execution_status,
            "exit_code": exit_code,
            "expected_exit_code": expected_exit_code,
            "criterion_status": criterion_status,
            "evidence_path": str(
                evidence_path.relative_to(
                    capsule_dir
                )
            ),
            "stdout_sha256": stdout_sha256,
            "stderr_sha256": stderr_sha256,
        },
    )

    state_record = finish_event_result[
        "state_record"
    ]

    return {
        "state_record": state_record,
        "criterion_id": criterion_id,
        "criterion_status": criterion_status,
        "criterion_passed": criterion_passed,
        "execution_status": execution_status,
        "exit_code": exit_code,
        "expected_exit_code": expected_exit_code,
        "duration_ms": duration_ms,
        "stdout_path": str(stdout_path),
        "stderr_path": str(stderr_path),
        "evidence_path": str(evidence_path),
        "stdout_sha256": stdout_sha256,
        "stderr_sha256": stderr_sha256,
        "evidence_record": evidence_record,
        "start_journal_event": start_event_result[
            "journal_event"
        ],
        "finish_journal_event": finish_event_result[
            "journal_event"
        ],
    }


def evaluate_task_and_system_criteria(
    task_spec: dict[str, Any],
    *,
    repository_baseline: dict[str, Any],
    application_result: dict[str, Any],
    acceptance_result: dict[str, Any],
) -> dict[str, Any]:
    """
    Evaluate task and system criteria from captured factual evidence.

    This function does not execute commands, edit files, commit,
    push, or generate final reports.
    """

    validate_task_spec_contract(
        task_spec
    )

    task_criterion = task_spec[
        "acceptance_criteria"
    ][0]

    task_criterion_passed = (
        acceptance_result.get(
            "criterion_passed"
        )
        is True
    )

    task_criterion_result = {
        "criterion_id": task_criterion[
            "criterion_id"
        ],
        "type": task_criterion[
            "type"
        ],
        "source": "task",
        "criterion_status": (
            "passed"
            if task_criterion_passed
            else "failed"
        ),
        "criterion_passed": task_criterion_passed,
        "expected_exit_code": task_criterion[
            "expected_exit_code"
        ],
        "actual_exit_code": acceptance_result.get(
            "exit_code"
        ),
        "execution_status": acceptance_result.get(
            "execution_status"
        ),
        "evidence_path": acceptance_result.get(
            "evidence_path"
        ),
    }

    acceptance_evidence = acceptance_result.get(
        "evidence_record",
        {},
    )

    repository_evidence = acceptance_evidence.get(
        "repository_evidence",
        {},
    )

    command_evidence = acceptance_evidence.get(
        "command",
        {},
    )

    target_file = task_spec[
        "target_file"
    ]

    effective_budgets = calculate_effective_budgets(
        task_spec
    )

    actual_changed_lines = application_result.get(
        "changed_lines"
    )

    changed_paths_after_acceptance = (
        repository_evidence.get(
            "changed_paths_after"
        )
    )

    command_timeout = command_evidence.get(
        "timeout_seconds"
    )

    def build_system_criterion(
        *,
        criterion_id: str,
        criterion_type: str,
        criterion_passed: bool,
        evidence: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "criterion_id": criterion_id,
            "type": criterion_type,
            "source": "system",
            "criterion_status": (
                "passed"
                if criterion_passed
                else "failed"
            ),
            "criterion_passed": criterion_passed,
            "evidence": evidence,
        }

    repository_head_unchanged = (
        application_result.get(
            "git_head_unchanged"
        )
        is True
        and repository_evidence.get(
            "git_head_unchanged"
        )
        is True
    )

    expected_changed_paths = sorted(set(
        repository_baseline.get("expected_changed_paths", [])
        + [target_file]
    ))

    no_unexpected_files_changed = (
        application_result.get(
            "unexpected_files"
        )
        == []
        and changed_paths_after_acceptance
        == expected_changed_paths
    )

    target_change_owned_and_preserved = (
        application_result.get(
            "changed_files"
        )
        == expected_changed_paths
        and application_result.get(
            "target_hash_changed"
        )
        is True
        and repository_evidence.get(
            "target_sha256_unchanged"
        )
        is True
    )

    change_budget_respected = (
        isinstance(
            actual_changed_lines,
            int,
        )
        and not isinstance(
            actual_changed_lines,
            bool,
        )
        and actual_changed_lines
        <= effective_budgets[
            "max_lines_changed"
        ]
    )

    capability_lease_respected = (
        command_evidence.get(
            "argv"
        )
        == task_criterion[
            "argv"
        ]
        and command_evidence.get(
            "cwd"
        )
        == repository_baseline.get(
            "repository_root"
        )
        and command_evidence.get(
            "shell"
        )
        is False
        and isinstance(
            command_timeout,
            int,
        )
        and not isinstance(
            command_timeout,
            bool,
        )
        and command_timeout
        <= effective_budgets[
            "timeout_seconds"
        ]
    )

    system_criteria = [
        build_system_criterion(
            criterion_id="SYSTEM-AC-001",
            criterion_type="repository_head_unchanged",
            criterion_passed=repository_head_unchanged,
            evidence={
                "patch_git_head_unchanged": (
                    application_result.get(
                        "git_head_unchanged"
                    )
                ),
                "acceptance_git_head_unchanged": (
                    repository_evidence.get(
                        "git_head_unchanged"
                    )
                ),
            },
        ),
        build_system_criterion(
            criterion_id="SYSTEM-AC-002",
            criterion_type="no_unexpected_files_changed",
            criterion_passed=no_unexpected_files_changed,
            evidence={
                "target_file": target_file,
                "application_unexpected_files": (
                    application_result.get(
                        "unexpected_files"
                    )
                ),
                "changed_paths_after_acceptance": (
                    changed_paths_after_acceptance
                ),
            },
        ),
        build_system_criterion(
            criterion_id="SYSTEM-AC-003",
            criterion_type="target_change_owned_and_preserved",
            criterion_passed=target_change_owned_and_preserved,
            evidence={
                "expected_target_file": target_file,
                "application_changed_files": (
                    application_result.get(
                        "changed_files"
                    )
                ),
                "target_hash_changed_by_patch": (
                    application_result.get(
                        "target_hash_changed"
                    )
                ),
                "target_hash_unchanged_during_acceptance": (
                    repository_evidence.get(
                        "target_sha256_unchanged"
                    )
                ),
            },
        ),
        build_system_criterion(
            criterion_id="SYSTEM-AC-004",
            criterion_type="change_budget_respected",
            criterion_passed=change_budget_respected,
            evidence={
                "actual_changed_lines": actual_changed_lines,
                "effective_max_lines_changed": (
                    effective_budgets[
                        "max_lines_changed"
                    ]
                ),
            },
        ),
        build_system_criterion(
            criterion_id="SYSTEM-AC-005",
            criterion_type="capability_lease_respected",
            criterion_passed=capability_lease_respected,
            evidence={
                "expected_argv": list(
                    task_criterion[
                        "argv"
                    ]
                ),
                "actual_argv": command_evidence.get(
                    "argv"
                ),
                "expected_cwd": (
                    repository_baseline.get(
                        "repository_root"
                    )
                ),
                "actual_cwd": command_evidence.get(
                    "cwd"
                ),
                "shell": command_evidence.get(
                    "shell"
                ),
                "actual_timeout_seconds": (
                    command_timeout
                ),
                "effective_timeout_seconds": (
                    effective_budgets[
                        "timeout_seconds"
                    ]
                ),
            },
        ),
    ]

    all_task_criteria_passed = (
        task_criterion_result[
            "criterion_passed"
        ]
        is True
    )

    all_system_criteria_passed = all(
        criterion[
            "criterion_passed"
        ]
        is True
        for criterion in system_criteria
    )

    task_success = (
        all_task_criteria_passed
        and all_system_criteria_passed
    )

    terminal_outcome = (
        "DONE_SUCCESS"
        if task_success
        else "ACCEPTANCE_FAILED"
    )

    return {
        "task_criteria": [
            task_criterion_result,
        ],
        "system_criteria": system_criteria,
        "all_task_criteria_passed": (
            all_task_criteria_passed
        ),
        "all_system_criteria_passed": (
            all_system_criteria_passed
        ),
        "task_success": task_success,
        "terminal_outcome": terminal_outcome,
    }


def _relative_capsule_file_reference(
    *,
    capsule_dir: Path,
    path_value: str,
    field_name: str,
) -> str:
    """
    Return a verified capsule-relative reference to an existing file.
    """

    if (
        not isinstance(path_value, str)
        or not path_value
    ):
        raise TaskCapsuleError(
            "REPORT_EVIDENCE_REFERENCE_INVALID: "
            f"{field_name} must be a nonempty file path."
        )

    capsule_root = capsule_dir.resolve()

    candidate_path = (
        Path(path_value)
        .expanduser()
        .resolve()
    )

    try:
        relative_path = (
            candidate_path.relative_to(
                capsule_root
            )
        )
    except ValueError as exc:
        raise TaskCapsuleError(
            "REPORT_EVIDENCE_REFERENCE_ESCAPE: "
            f"{field_name} points outside the task capsule."
        ) from exc

    if not candidate_path.is_file():
        raise TaskCapsuleError(
            "REPORT_EVIDENCE_REFERENCE_MISSING: "
            f"{field_name} does not reference an existing file."
        )

    return relative_path.as_posix()


def generate_task_report(
    task_spec: dict[str, Any],
    *,
    capsule_dir: Path,
    state_record: dict[str, Any],
    repository_baseline: dict[str, Any],
    application_result: dict[str, Any],
    acceptance_result: dict[str, Any],
    criteria_result: dict[str, Any],
) -> dict[str, Any]:
    """
    Generate one proof-carrying factual task report.

    Important claims are accompanied by factual values or capsule-local
    evidence references. The report does not execute commands, edit the
    repository, commit, push, or reinterpret the terminal decision.
    """

    validate_task_spec_contract(
        task_spec
    )

    task_id = task_spec[
        "task_id"
    ]

    terminal_outcome = criteria_result.get(
        "terminal_outcome"
    )

    task_success = criteria_result.get(
        "task_success"
    )

    current_state = state_record.get(
        "state"
    )

    if terminal_outcome not in {
        "DONE_SUCCESS",
        "ACCEPTANCE_FAILED",
    }:
        raise TaskCapsuleError(
            "REPORT_TERMINAL_OUTCOME_INVALID: criteria result "
            "must contain DONE_SUCCESS or ACCEPTANCE_FAILED."
        )

    if current_state != terminal_outcome:
        raise TaskCapsuleError(
            "REPORT_STATE_OUTCOME_MISMATCH: persisted task state "
            "must exactly match the deterministic terminal outcome."
        )

    if not isinstance(
        task_success,
        bool,
    ):
        raise TaskCapsuleError(
            "REPORT_TASK_SUCCESS_INVALID: criteria result must "
            "contain a boolean task_success decision."
        )

    acceptance_evidence_reference = (
        _relative_capsule_file_reference(
            capsule_dir=capsule_dir,
            path_value=acceptance_result[
                "evidence_path"
            ],
            field_name="acceptance evidence",
        )
    )

    stdout_reference = (
        _relative_capsule_file_reference(
            capsule_dir=capsule_dir,
            path_value=acceptance_result[
                "stdout_path"
            ],
            field_name="acceptance stdout evidence",
        )
    )

    stderr_reference = (
        _relative_capsule_file_reference(
            capsule_dir=capsule_dir,
            path_value=acceptance_result[
                "stderr_path"
            ],
            field_name="acceptance stderr evidence",
        )
    )

    task_criteria = []

    for criterion in criteria_result.get(
        "task_criteria",
        [],
    ):
        criterion_record = dict(
            criterion
        )

        criterion_record[
            "evidence_path"
        ] = acceptance_evidence_reference

        task_criteria.append(
            criterion_record
        )

    system_criteria = criteria_result.get(
        "system_criteria",
        [],
    )

    criteria_total = (
        len(task_criteria)
        + len(system_criteria)
    )

    criteria_with_factual_status = sum(
        1
        for criterion in (
            task_criteria
            + list(system_criteria)
        )
        if criterion.get(
            "criterion_status"
        )
        in {
            "passed",
            "failed",
        }
        and isinstance(
            criterion.get(
                "criterion_passed"
            ),
            bool,
        )
    )

    last_journal_event_id = state_record.get(
        "last_journal_event_id"
    )

    evidence_coverage_complete = (
        criteria_total > 0
        and criteria_with_factual_status
        == criteria_total
        and bool(
            acceptance_evidence_reference
        )
        and bool(
            stdout_reference
        )
        and bool(
            stderr_reference
        )
        and isinstance(
            last_journal_event_id,
            str,
        )
        and bool(
            last_journal_event_id
        )
    )

    acceptance_evidence = acceptance_result.get(
        "evidence_record",
        {},
    )

    acceptance_repository_evidence = (
        acceptance_evidence.get(
            "repository_evidence",
            {},
        )
    )

    report_record = {
        "schema_version": (
            TASK_REPORT_SCHEMA_VERSION
        ),
        "record_type": (
            TASK_REPORT_RECORD_TYPE
        ),
        "task_id": task_id,
        "goal": task_spec[
            "goal"
        ],
        "generated_at": utc_now_iso(),
        "terminal_outcome": terminal_outcome,
        "task_success": task_success,
        "state": {
            "current_state": current_state,
            "last_journal_event_id": (
                last_journal_event_id
            ),
        },
        "repository": {
            "root": repository_baseline.get(
                "repository_root"
            ),
            "created_from_head": (
                task_spec[
                    "repository"
                ][
                    "created_from_head"
                ]
            ),
            "baseline_head": repository_baseline.get(
                "head"
            ),
            "git_head_before_patch": (
                application_result.get(
                    "git_head_before"
                )
            ),
            "git_head_after_patch": (
                application_result.get(
                    "git_head_after"
                )
            ),
            "git_head_unchanged_by_patch": (
                application_result.get(
                    "git_head_unchanged"
                )
            ),
            "git_head_before_acceptance": (
                acceptance_repository_evidence.get(
                    "git_head_before"
                )
            ),
            "git_head_after_acceptance": (
                acceptance_repository_evidence.get(
                    "git_head_after"
                )
            ),
            "git_head_unchanged_by_acceptance": (
                acceptance_repository_evidence.get(
                    "git_head_unchanged"
                )
            ),
        },
        "target_file": {
            "path": task_spec[
                "target_file"
            ],
            "pre_apply_sha256": (
                application_result.get(
                    "pre_apply_sha256"
                )
            ),
            "post_apply_sha256": (
                application_result.get(
                    "post_apply_sha256"
                )
            ),
            "target_hash_changed_by_patch": (
                application_result.get(
                    "target_hash_changed"
                )
            ),
            "target_sha256_before_acceptance": (
                acceptance_repository_evidence.get(
                    "target_sha256_before"
                )
            ),
            "target_sha256_after_acceptance": (
                acceptance_repository_evidence.get(
                    "target_sha256_after"
                )
            ),
            "target_hash_unchanged_during_acceptance": (
                acceptance_repository_evidence.get(
                    "target_sha256_unchanged"
                )
            ),
        },
        "edit": {
            "patch_applied": (
                application_result.get(
                    "patch_applied"
                )
            ),
            "changed_files": (
                application_result.get(
                    "changed_files"
                )
            ),
            "unexpected_files": (
                application_result.get(
                    "unexpected_files"
                )
            ),
            "added_lines": (
                application_result.get(
                    "added_lines"
                )
            ),
            "removed_lines": (
                application_result.get(
                    "removed_lines"
                )
            ),
            "changed_lines": (
                application_result.get(
                    "changed_lines"
                )
            ),
            "effective_max_lines_changed": (
                application_result.get(
                    "effective_max_lines_changed"
                )
            ),
            "automatic_rollback_performed": (
                application_result.get(
                    "automatic_rollback_performed"
                )
            ),
        },
        "criteria": {
            "task_criteria": task_criteria,
            "system_criteria": system_criteria,
            "all_task_criteria_passed": (
                criteria_result.get(
                    "all_task_criteria_passed"
                )
            ),
            "all_system_criteria_passed": (
                criteria_result.get(
                    "all_system_criteria_passed"
                )
            ),
        },
        "acceptance_execution": {
            "criterion_id": (
                acceptance_result.get(
                    "criterion_id"
                )
            ),
            "execution_status": (
                acceptance_result.get(
                    "execution_status"
                )
            ),
            "exit_code": (
                acceptance_result.get(
                    "exit_code"
                )
            ),
            "expected_exit_code": (
                acceptance_result.get(
                    "expected_exit_code"
                )
            ),
            "duration_ms": (
                acceptance_result.get(
                    "duration_ms"
                )
            ),
            "stdout_sha256": (
                acceptance_result.get(
                    "stdout_sha256"
                )
            ),
            "stderr_sha256": (
                acceptance_result.get(
                    "stderr_sha256"
                )
            ),
        },
        "evidence_references": {
            "task_spec": "task.json",
            "state": "state.json",
            "journal": "journal.jsonl",
            "acceptance": (
                acceptance_evidence_reference
            ),
            "stdout": stdout_reference,
            "stderr": stderr_reference,
            "digest": "digest.md",
        },
        "evidence_coverage": {
            "criteria_total": (
                criteria_total
            ),
            "criteria_with_factual_status": (
                criteria_with_factual_status
            ),
            "acceptance_evidence_reference_present": (
                bool(
                    acceptance_evidence_reference
                )
            ),
            "stdout_evidence_reference_present": (
                bool(
                    stdout_reference
                )
            ),
            "stderr_evidence_reference_present": (
                bool(
                    stderr_reference
                )
            ),
            "journal_reference_present": (
                isinstance(
                    last_journal_event_id,
                    str,
                )
                and bool(
                    last_journal_event_id
                )
            ),
            "complete": (
                evidence_coverage_complete
            ),
        },
    }

    report_path = (
        capsule_dir
        / "report.json"
    )

    _write_json_atomically(
        report_path,
        report_record,
    )

    return {
        "report_path": str(
            report_path
        ),
        "report_record": report_record,
        "evidence_coverage_complete": (
            evidence_coverage_complete
        ),
    }


def generate_task_digest(
    task_spec: dict[str, Any],
    *,
    capsule_dir: Path,
    state_record: dict[str, Any],
    report_result: dict[str, Any],
) -> dict[str, Any]:
    """
    Generate one concise human-readable companion to report.json.
    """

    validate_task_spec_contract(
        task_spec
    )

    report = report_result.get(
        "report_record"
    )

    if not isinstance(
        report,
        dict,
    ):
        raise TaskCapsuleError(
            "DIGEST_REPORT_PRECONDITION_FAILED: report_result "
            "must contain a report_record object."
        )

    if (
        report.get(
            "task_id"
        )
        != task_spec[
            "task_id"
        ]
    ):
        raise TaskCapsuleError(
            "DIGEST_TASK_ID_MISMATCH: report task_id does not "
            "match the TaskSpec task_id."
        )

    if (
        state_record.get(
            "state"
        )
        != report.get(
            "terminal_outcome"
        )
    ):
        raise TaskCapsuleError(
            "DIGEST_STATE_OUTCOME_MISMATCH: current state must "
            "match the report terminal outcome."
        )

    goal = " ".join(
        str(
            report.get(
                "goal",
                "",
            )
        ).split()
    )

    terminal_outcome = str(
        report.get(
            "terminal_outcome"
        )
    )

    task_success_text = (
        "true"
        if report.get(
            "task_success"
        )
        is True
        else "false"
    )

    target = report.get(
        "target_file",
        {},
    )

    edit = report.get(
        "edit",
        {},
    )

    criteria = report.get(
        "criteria",
        {},
    )

    task_criteria = criteria.get(
        "task_criteria",
        [],
    )

    system_criteria = criteria.get(
        "system_criteria",
        [],
    )

    evidence = report.get(
        "evidence_references",
        {},
    )

    repository = report.get(
        "repository",
        {},
    )

    changed_files = edit.get(
        "changed_files",
        [],
    )

    changed_files_text = (
        ", ".join(
            f"`{path}`"
            for path in changed_files
        )
        if changed_files
        else "none"
    )

    task_criterion_lines = "\n".join(
        (
            f"- `{criterion.get('criterion_id')}`: "
            f"**{criterion.get('criterion_status')}** "
            f"(expected exit "
            f"{criterion.get('expected_exit_code')}, "
            f"actual "
            f"{criterion.get('actual_exit_code')})"
        )
        for criterion in task_criteria
    )

    system_criterion_lines = "\n".join(
        (
            f"- `{criterion.get('criterion_id')}` "
            f"`{criterion.get('type')}`: "
            f"**{criterion.get('criterion_status')}**"
        )
        for criterion in system_criteria
    )

    if not task_criterion_lines:
        task_criterion_lines = (
            "- No task criterion result available."
        )

    if not system_criterion_lines:
        system_criterion_lines = (
            "- No system criterion results available."
        )

    digest_text = f"""# Linux AI Workbench task digest

## Task

- Task ID: `{report.get('task_id')}`
- Goal: {goal}
- Outcome: `{terminal_outcome}`
- Task success: `{task_success_text}`
- Final state: `{state_record.get('state')}`

## What changed

- Target file: `{target.get('path')}`
- Changed files: {changed_files_text}
- Added lines: `{edit.get('added_lines')}`
- Removed lines: `{edit.get('removed_lines')}`
- Total changed lines: `{edit.get('changed_lines')}`
- Pre-edit SHA-256: `{target.get('pre_apply_sha256')}`
- Post-edit SHA-256: `{target.get('post_apply_sha256')}`

## Task acceptance

{task_criterion_lines}

## System criteria

{system_criterion_lines}

## Evidence coverage

- Criteria with factual status: `{report.get('evidence_coverage', {}).get('criteria_with_factual_status')}/{report.get('evidence_coverage', {}).get('criteria_total')}`
- Coverage complete: `{str(report.get('evidence_coverage', {}).get('complete')).lower()}`

## Evidence references

- Proof-carrying report: `report.json`
- Task specification: `{evidence.get('task_spec')}`
- Current state: `{evidence.get('state')}`
- Append-only journal: `{evidence.get('journal')}`
- Acceptance evidence: `{evidence.get('acceptance')}`
- Acceptance stdout: `{evidence.get('stdout')}`
- Acceptance stderr: `{evidence.get('stderr')}`

## Git state

- Created from HEAD: `{repository.get('created_from_head')}`
- HEAD after patch: `{repository.get('git_head_after_patch')}`
- HEAD unchanged by patch: `{str(repository.get('git_head_unchanged_by_patch')).lower()}`
- HEAD unchanged by acceptance: `{str(repository.get('git_head_unchanged_by_acceptance')).lower()}`

## Decision

The terminal outcome `{terminal_outcome}` was derived from the recorded task criterion and system-enforced criteria. See `report.json` and the referenced evidence files for the factual basis of this decision.
"""

    digest_path = (
        capsule_dir
        / "digest.md"
    )

    _write_text_atomically(
        digest_path,
        digest_text,
    )

    return {
        "digest_path": str(
            digest_path
        ),
        "digest_text": digest_text,
        "char_count": len(
            digest_text
        ),
    }


def run_bounded_task_execution_flow(
    task_spec: dict[str, Any],
    *,
    expected_status_short: str = "",
    expected_changed_paths: list[str] | None = None,
) -> dict[str, Any]:
    """
    Run the bounded execution slice through a terminal outcome state.

    Current implemented flow:
        TaskSpec validation
        repository baseline verification
        task capsule creation
        RECEIVED
        VALIDATING
        target identity capture
        bounded patch validation
        PREPARING
        EXECUTING
        bounded patch application
        CAPTURING
        CHECKING

    The current flow also executes the exact TaskSpec acceptance
    command and preserves complete acceptance evidence.

    This function:
    - evaluates the TaskSpec acceptance criterion;
    - evaluates system-enforced criteria from captured evidence;
    - deterministically decides final task success;
    - transitions through FINALIZING;
    - reaches DONE_SUCCESS or ACCEPTANCE_FAILED.

    It also generates:
    - proof-carrying report.json;
    - human-readable digest.md.

    It still does not commit or push.
    """

    validate_task_spec_contract(
        task_spec
    )

    repository_baseline = verify_task_repository_baseline(
        task_spec,
        expected_status_short=expected_status_short,
    )

    repository_baseline["expected_status_short"] = expected_status_short
    repository_baseline["expected_changed_paths"] = sorted(
        expected_changed_paths or []
    )

    validate_task_edit_structure(
        task_spec
    )

    capsule = prepare_task_capsule(
        task_spec,
        repository_baseline=repository_baseline,
    )

    capsule_dir = Path(
        capsule["capsule_dir"]
    )

    state_record = dict(
        capsule["initial_state"]
    )

    target_identity: dict[str, Any] | None = None
    patch_validation: dict[str, Any] | None = None
    application_result: dict[str, Any] | None = None
    acceptance_result: dict[str, Any] | None = None
    criteria_result: dict[str, Any] | None = None
    report_result: dict[str, Any] | None = None
    digest_result: dict[str, Any] | None = None

    try:
        transition = transition_task_state(
            capsule_dir=capsule_dir,
            state_record=state_record,
            new_state="VALIDATING",
            event_type="validation_started",
            decision_reason=(
                "Repository baseline is verified; target and patch "
                "validation started."
            ),
        )

        state_record = transition[
            "state_record"
        ]

        target_identity = capture_task_edit_target_state(
            task_spec,
            repository_baseline=repository_baseline,
        )

        patch_validation = validate_bounded_task_edit(
            task_spec,
            repository_baseline=repository_baseline,
            target_identity=target_identity,
        )

        transition = transition_task_state(
            capsule_dir=capsule_dir,
            state_record=state_record,
            new_state="PREPARING",
            event_type="validation_passed",
            decision_reason=(
                "Target identity and bounded unified diff "
                "validation passed."
            ),
        )

        state_record = transition[
            "state_record"
        ]

        transition = transition_task_state(
            capsule_dir=capsule_dir,
            state_record=state_record,
            new_state="EXECUTING",
            event_type="patch_execution_started",
            decision_reason=(
                "Validated bounded single-file patch application "
                "started."
            ),
        )

        state_record = transition[
            "state_record"
        ]

        application_result = apply_bounded_task_edit(
            task_spec,
            repository_baseline=repository_baseline,
            target_identity=target_identity,
        )

        transition = transition_task_state(
            capsule_dir=capsule_dir,
            state_record=state_record,
            new_state="CAPTURING",
            event_type="patch_applied",
            decision_reason=(
                "Bounded patch was applied; post-edit factual "
                "evidence capture completed."
            ),
        )

        state_record = transition[
            "state_record"
        ]

        transition = transition_task_state(
            capsule_dir=capsule_dir,
            state_record=state_record,
            new_state="CHECKING",
            event_type="execution_ready_for_acceptance",
            decision_reason=(
                "Post-edit scope and diff evidence passed current "
                "system checks; exact acceptance command execution "
                "is ready to start."
            ),
        )

        state_record = transition[
            "state_record"
        ]

        acceptance_result = execute_acceptance_criterion(
            task_spec,
            capsule_dir=capsule_dir,
            state_record=state_record,
            repository_baseline=repository_baseline,
        )

        state_record = acceptance_result[
            "state_record"
        ]

        criteria_result = evaluate_task_and_system_criteria(
            task_spec,
            repository_baseline=repository_baseline,
            application_result=application_result,
            acceptance_result=acceptance_result,
        )

        transition = transition_task_state(
            capsule_dir=capsule_dir,
            state_record=state_record,
            new_state="FINALIZING",
            event_type="criteria_evaluated",
            decision_reason=(
                "Task and system criteria were evaluated from "
                "captured factual evidence. "
                f"Terminal outcome selected: "
                f"{criteria_result['terminal_outcome']}."
            ),
        )

        state_record = transition[
            "state_record"
        ]

        terminal_outcome = criteria_result[
            "terminal_outcome"
        ]

        transition = transition_task_state(
            capsule_dir=capsule_dir,
            state_record=state_record,
            new_state=terminal_outcome,
            event_type=(
                "task_completed"
                if terminal_outcome == "DONE_SUCCESS"
                else "acceptance_failed"
            ),
            decision_reason=(
                "Terminal outcome was determined from task and "
                "system criteria evidence: "
                f"{terminal_outcome}."
            ),
        )

        state_record = transition[
            "state_record"
        ]

        report_result = generate_task_report(
            task_spec,
            capsule_dir=capsule_dir,
            state_record=state_record,
            repository_baseline=repository_baseline,
            application_result=application_result,
            acceptance_result=acceptance_result,
            criteria_result=criteria_result,
        )

        digest_result = generate_task_digest(
            task_spec,
            capsule_dir=capsule_dir,
            state_record=state_record,
            report_result=report_result,
        )

    except Exception as exc:
        policy_stop_types = (
            RepositoryBaselineError,
            TargetFilePolicyError,
            PatchValidationError,
            PatchApplicationError,
        )

        stop_state = (
            "POLICY_STOP"
            if isinstance(
                exc,
                policy_stop_types,
            )
            else "ABORTED"
        )

        current_state = state_record.get(
            "state"
        )

        allowed_next_states = TASK_STATE_TRANSITIONS.get(
            current_state,
            set(),
        )

        if stop_state in allowed_next_states:
            transition = transition_task_state(
                capsule_dir=capsule_dir,
                state_record=state_record,
                new_state=stop_state,
                event_type=(
                    "policy_stop"
                    if stop_state == "POLICY_STOP"
                    else "execution_aborted"
                ),
                decision_reason=(
                    f"{type(exc).__name__}: {exc}"
                ),
            )

            state_record = transition[
                "state_record"
            ]

        raise

    return {
        "task_id": task_spec["task_id"],
        "capsule": capsule,
        "repository_baseline": repository_baseline,
        "target_identity": target_identity,
        "patch_validation": patch_validation,
        "application_result": application_result,
        "acceptance_result": acceptance_result,
        "criteria_result": criteria_result,
        "current_state": state_record,
        "acceptance_executed": (
            acceptance_result is not None
        ),
        "task_success_decided": (
            criteria_result is not None
        ),
        "task_success": (
            criteria_result[
                "task_success"
            ]
            if criteria_result is not None
            else None
        ),
        "terminal_outcome": (
            criteria_result[
                "terminal_outcome"
            ]
            if criteria_result is not None
            else None
        ),
        "report_result": report_result,
        "digest_result": digest_result,
        "report_generated": (
            report_result is not None
            and digest_result is not None
        ),
    }


def calculate_effective_budgets(
    task_spec: dict[str, Any],
) -> dict[str, int]:
    """
    Return Tier A effective budgets.

    The directing AI may request limits, but it can never raise them
    above the local Workbench ceilings. create_text_file uses a
    primitive-specific max_lines_changed hard ceiling; other edit
    types remain capped by LOCAL_BUDGET_CEILINGS.
    """

    validate_task_spec_contract(task_spec)

    requested = task_spec["budgets"]
    ceilings = dict(LOCAL_BUDGET_CEILINGS)

    if task_spec["edit"]["type"] == "create_text_file":
        ceilings["max_lines_changed"] = CREATE_TEXT_FILE_MAX_LINES

    return {
        budget_name: min(
            requested[budget_name],
            local_ceiling,
        )
        for budget_name, local_ceiling
        in ceilings.items()
    }


def _emit_task_cli_record(
    payload: dict[str, Any],
    *,
    stream: Any,
) -> None:
    """
    Emit one compact structured CLI record.
    """

    print(
        json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
        ),
        file=stream,
    )


def load_task_spec_json(
    task_json_path: str,
) -> dict[str, Any]:
    """
    Load one TaskSpec JSON object from disk or stdin.

    A task_json_path value of "-" reads exactly one JSON value
    from standard input. json.loads() rejects trailing non-whitespace
    content, preserving the one-TaskSpec input boundary.
    """

    if task_json_path == "-":
        stdin_text = sys.stdin.read()

        if not stdin_text.strip():
            raise TaskSpecContractError(
                "TaskSpec stdin input must not be empty."
            )

        payload = json.loads(
            stdin_text
        )

    else:
        task_path = (
            Path(task_json_path)
            .expanduser()
            .resolve()
        )

        with task_path.open(
            "r",
            encoding="utf-8",
        ) as task_file:
            payload = json.load(
                task_file
            )

    if not isinstance(
        payload,
        dict,
    ):
        raise TaskSpecContractError(
            "TASK_INPUT_INVALID: task JSON top level "
            "must be an object."
        )

    return payload


def load_task_build_intent_json(
    intent_json_path: str,
) -> dict[str, Any]:
    """
    Load one explicit bounded task-build intent from disk or stdin.

    The intent contains only caller-owned task information.
    Canonical TaskSpec protocol fields remain supplied by
    build_bounded_task_spec().
    """

    if intent_json_path == "-":
        stdin_text = sys.stdin.read()

        if not stdin_text.strip():
            raise TaskSpecContractError(
                "Task build intent stdin input must not be empty."
            )

        payload = json.loads(
            stdin_text
        )

    else:
        intent_path = (
            Path(intent_json_path)
            .expanduser()
            .resolve()
        )

        with intent_path.open(
            "r",
            encoding="utf-8",
        ) as intent_file:
            payload = json.load(
                intent_file
            )

    if not isinstance(
        payload,
        dict,
    ):
        raise TaskSpecContractError(
            "TASK_BUILD_INTENT_INVALID: intent JSON top level "
            "must be an object."
        )

    _require_exact_keys(
        payload,
        expected={
            "task_id",
            "goal",
            "repository_root",
            "target_file",
            "edit",
            "acceptance_argv",
        },
        context="Task build intent",
    )

    _validate_task_id(
        payload["task_id"]
    )

    _require_nonempty_string(
        payload["goal"],
        field_name="goal",
    )

    _require_nonempty_string(
        payload["repository_root"],
        field_name="repository_root",
    )

    _validate_target_file(
        payload["target_file"]
    )

    if not isinstance(
        payload["edit"],
        dict,
    ):
        raise TaskSpecContractError(
            "edit must be a JSON object."
        )

    acceptance_argv = payload[
        "acceptance_argv"
    ]

    if (
        not isinstance(
            acceptance_argv,
            list,
        )
        or not acceptance_argv
        or any(
            not isinstance(
                argument,
                str,
            )
            or not argument
            for argument in acceptance_argv
        )
    ):
        raise TaskSpecContractError(
            "acceptance_argv must be a non-empty JSON array "
            "of non-empty strings."
        )

    return payload


def run_task_build_cli(
    intent_json_path: str,
) -> int:
    """
    Build one canonical bounded TaskSpec and emit it to stdout.

    This command constructs only. It does not execute the edit,
    create a task capsule, run acceptance, commit, or push.
    """

    try:
        intent = load_task_build_intent_json(
            intent_json_path
        )

        task_spec = build_bounded_task_spec(
            task_id=intent["task_id"],
            goal=intent["goal"],
            repository_root=intent[
                "repository_root"
            ],
            target_file=intent[
                "target_file"
            ],
            edit=intent["edit"],
            acceptance_argv=intent[
                "acceptance_argv"
            ],
        )

    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        TaskSpecContractError,
    ) as exc:
        _emit_task_cli_record(
            {
                "schema_version": 1,
                "record_type": "task_cli_error",
                "error_category": "invalid_input",
                "exception_type": type(
                    exc
                ).__name__,
                "message": str(
                    exc
                ),
            },
            stream=sys.stderr,
        )

        return TASK_CLI_EXIT_INVALID_INPUT

    except (
        RepositoryBaselineError,
        TargetFilePolicyError,
    ) as exc:
        _emit_task_cli_record(
            {
                "schema_version": 1,
                "record_type": "task_cli_error",
                "error_category": "policy_stop",
                "exception_type": type(
                    exc
                ).__name__,
                "message": str(
                    exc
                ),
            },
            stream=sys.stderr,
        )

        return TASK_CLI_EXIT_POLICY_STOP

    except Exception as exc:
        _emit_task_cli_record(
            {
                "schema_version": 1,
                "record_type": "task_cli_error",
                "error_category": "execution_error",
                "exception_type": type(
                    exc
                ).__name__,
                "message": str(
                    exc
                ),
            },
            stream=sys.stderr,
        )

        return TASK_CLI_EXIT_EXECUTION_ERROR

    print(
        json.dumps(
            task_spec,
            ensure_ascii=False,
            separators=(",", ":"),
        )
    )

    return TASK_CLI_EXIT_DONE_SUCCESS


def run_task_cli(
    task_json_path: str,
) -> int:
    """
    Run one TaskSpec JSON input source and return a meaningful CLI exit code.

    Exit codes:
        0 = DONE_SUCCESS
        1 = ACCEPTANCE_FAILED
        2 = invalid task input
        3 = policy or safety stop
        4 = execution/infrastructure failure
    """

    try:
        task_spec = load_task_spec_json(
            task_json_path
        )
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        TaskSpecContractError,
    ) as exc:
        _emit_task_cli_record(
            {
                "schema_version": 1,
                "record_type": "task_cli_error",
                "error_category": "invalid_input",
                "exception_type": type(
                    exc
                ).__name__,
                "message": str(
                    exc
                ),
            },
            stream=sys.stderr,
        )

        return TASK_CLI_EXIT_INVALID_INPUT

    try:
        result = (
            run_bounded_task_execution_flow(
                task_spec
            )
        )
    except TaskSpecContractError as exc:
        _emit_task_cli_record(
            {
                "schema_version": 1,
                "record_type": "task_cli_error",
                "error_category": "invalid_input",
                "exception_type": type(
                    exc
                ).__name__,
                "message": str(
                    exc
                ),
            },
            stream=sys.stderr,
        )

        return TASK_CLI_EXIT_INVALID_INPUT

    except (
        RepositoryBaselineError,
        TargetFilePolicyError,
        PatchValidationError,
        PatchApplicationError,
    ) as exc:
        _emit_task_cli_record(
            {
                "schema_version": 1,
                "record_type": "task_cli_error",
                "error_category": "policy_stop",
                "exception_type": type(
                    exc
                ).__name__,
                "message": str(
                    exc
                ),
            },
            stream=sys.stderr,
        )

        return TASK_CLI_EXIT_POLICY_STOP

    except Exception as exc:
        _emit_task_cli_record(
            {
                "schema_version": 1,
                "record_type": "task_cli_error",
                "error_category": (
                    "execution_error"
                ),
                "exception_type": type(
                    exc
                ).__name__,
                "message": str(
                    exc
                ),
            },
            stream=sys.stderr,
        )

        return TASK_CLI_EXIT_EXECUTION_ERROR

    report_result = result.get(
        "report_result"
    )

    digest_result = result.get(
        "digest_result"
    )

    if (
        not isinstance(
            report_result,
            dict,
        )
        or not isinstance(
            digest_result,
            dict,
        )
    ):
        _emit_task_cli_record(
            {
                "schema_version": 1,
                "record_type": "task_cli_error",
                "error_category": (
                    "execution_error"
                ),
                "exception_type": (
                    "MissingFinalArtifacts"
                ),
                "message": (
                    "Terminal task execution did not "
                    "produce both report.json and digest.md."
                ),
            },
            stream=sys.stderr,
        )

        return TASK_CLI_EXIT_EXECUTION_ERROR

    terminal_outcome = result.get(
        "terminal_outcome"
    )

    summary_record = {
        "schema_version": 1,
        "record_type": "task_cli_result",
        "task_id": result.get(
            "task_id"
        ),
        "terminal_outcome": (
            terminal_outcome
        ),
        "task_success": result.get(
            "task_success"
        ),
        "current_state": (
            result.get(
                "current_state",
                {},
            ).get(
                "state"
            )
        ),
        "report_generated": (
            result.get(
                "report_generated"
            )
        ),
        "report_path": (
            report_result.get(
                "report_path"
            )
        ),
        "digest_path": (
            digest_result.get(
                "digest_path"
            )
        ),
    }

    _emit_task_cli_record(
        summary_record,
        stream=sys.stdout,
    )

    if terminal_outcome == "DONE_SUCCESS":
        return TASK_CLI_EXIT_DONE_SUCCESS

    if (
        terminal_outcome
        == "ACCEPTANCE_FAILED"
    ):
        return (
            TASK_CLI_EXIT_ACCEPTANCE_FAILED
        )

    _emit_task_cli_record(
        {
            "schema_version": 1,
            "record_type": "task_cli_error",
            "error_category": (
                "execution_error"
            ),
            "exception_type": (
                "UnexpectedTerminalOutcome"
            ),
            "message": (
                "Task execution returned an unsupported "
                f"terminal outcome: {terminal_outcome!r}"
            ),
        },
        stream=sys.stderr,
    )

    return TASK_CLI_EXIT_EXECUTION_ERROR


def parse_task_runner_args(
    argv: list[str] | None = None,
) -> argparse.Namespace:
    """
    Parse the bounded task-runner CLI contract.
    """

    parser = argparse.ArgumentParser(
        prog="./ai task",
        description=(
            "Run one bounded Linux AI Workbench TaskSpec."
        ),
    )

    subparsers = parser.add_subparsers(
        dest="task_command",
        required=True,
    )

    build_parser = subparsers.add_parser(
        "build",
        help=(
            "Build one canonical bounded TaskSpec "
            "without executing it."
        ),
    )

    build_parser.add_argument(
        "intent_json",
        help=(
            "Path to one bounded intent JSON file, "
            "or '-' to read stdin."
        ),
    )

    run_parser = subparsers.add_parser(
        "run",
        help=(
            "Run one TaskSpec JSON file or stdin input."
        ),
    )

    run_parser.add_argument(
        "task_json",
        help=(
            "Path to one TaskSpec JSON file, or '-' to read stdin."
        ),
    )

    return parser.parse_args(
        argv
    )


def main(
    argv: list[str] | None = None,
) -> int:
    """
    CLI entrypoint for bounded task execution.
    """

    args = parse_task_runner_args(
        argv
    )

    if args.task_command == "build":
        return run_task_build_cli(
            args.intent_json
        )

    if args.task_command == "run":
        return run_task_cli(
            args.task_json
        )

    return TASK_CLI_EXIT_INVALID_INPUT


if __name__ == "__main__":
    raise SystemExit(
        main()
    )
