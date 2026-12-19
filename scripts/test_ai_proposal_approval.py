#!/usr/bin/env python3
"""Focused behavioral tests for bounded proposal preview and approval evidence."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from ai_proposal_approval import (
    ProposalApprovalError,
    build_approval,
    build_preview,
    classify_risk,
    validate_preview,
)


SCRIPT_DIR = Path(__file__).resolve().parent
REPOSITORY_ROOT = SCRIPT_DIR.parent


def command(argv: list[str], cwd: Path) -> str:
    result = subprocess.run(argv, cwd=cwd, text=True, capture_output=True, check=True)
    return result.stdout.strip()


def create_repository(root: Path) -> tuple[Path, str]:
    repository = root / "repository"
    repository.mkdir()
    command(["git", "init", "-q"], repository)
    command(["git", "config", "user.name", "Proposal Test"], repository)
    command(["git", "config", "user.email", "proposal@example.invalid"], repository)
    (repository / "one.txt").write_text("one\n", encoding="utf-8")
    (repository / "two.txt").write_text("two\n", encoding="utf-8")
    command(["git", "add", "one.txt", "two.txt"], repository)
    command(["git", "commit", "-qm", "baseline"], repository)
    return repository, command(["git", "rev-parse", "HEAD"], repository)


def task(repository: Path, head: str, task_id: str = "P-1", target: str = "one.txt",
         *, operation: str = "exact_text_replace") -> dict:
    edit = (
        {"type": operation, "old_text": "one\n", "new_text": "ONE\n"}
        if operation == "exact_text_replace"
        else {"type": "unified_diff", "patch": "--- a/one.txt\n+++ b/one.txt\n@@ -1 +1 @@\n-one\n+ONE\n"}
    )
    return {
        "schema_version": 1, "record_type": "workbench_task", "task_id": task_id,
        "goal": "Update one bounded fixture.",
        "repository": {"root": str(repository), "created_from_head": head},
        "target_file": target, "edit": edit,
        "acceptance_criteria": [{
            "criterion_id": "AC-001", "type": "command_exit",
            "argv": ["python3", "-c", "raise SystemExit(0)"], "expected_exit_code": 0,
        }],
        "budgets": {"max_files_changed": 1, "max_lines_changed": 20,
                    "max_commands": 1, "max_retries": 0, "timeout_seconds": 30},
    }


def workflow(repository: Path, head: str, *, target: str = "one.txt",
             operation: str = "exact_text_replace", verify: bool = True) -> dict:
    return {
        "schema_version": 1, "record_type": "bounded_workflow",
        "workflow_id": "WF-PREVIEW", "goal": "Preview one bounded change.",
        "steps": [{"task_spec": task(repository, head, target=target, operation=operation),
                   "verify_proof": verify}],
    }


def assert_rejected(callable_value, message: str) -> None:
    try:
        callable_value()
    except (ProposalApprovalError, ValueError) as exc:
        assert message in str(exc), str(exc)
    else:
        raise AssertionError("expected fail-closed rejection")


def test_valid_deterministic_preview_and_exact_scope() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository, head = create_repository(Path(temporary))
        source = workflow(repository, head)
        first = build_preview(source)
        second = build_preview(source)
        assert first == second
        assert json.dumps(first, sort_keys=True, separators=(",", ":")) == json.dumps(second, sort_keys=True, separators=(",", ":"))
        assert first["ordered_scope"][0]["target_path"] == "one.txt"
        assert first["ordered_scope"][0]["operation_type"] == "exact_text_replace"
        assert first["ordered_scope"][0]["verify_proof"] is True
        assert first["operations"] == first["ordered_scope"]
        assert first["risk"]["level"] == "low"
        assert first["artifact_digest"] in first["human_preview"]
        assert "proposal does not equal approval" in first["human_preview"]
        assert "approval does not equal execution" in first["human_preview"]
        assert "no execution has occurred" in first["human_preview"]


def test_medium_and_high_risk_table() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository, head = create_repository(Path(temporary))
        medium = workflow(repository, head, verify=False)
        assert classify_risk(medium)["level"] == "medium"
        high = workflow(repository, head, operation="unified_diff")
        assert classify_risk(high)["level"] == "high"
        script_high = workflow(repository, head, target="scripts/example.py")
        assert classify_risk(script_high)["level"] == "high"


def test_provider_risk_data_cannot_enter_workflow_or_classification() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository, head = create_repository(Path(temporary))
        source = workflow(repository, head)
        source["risk"] = {"level": "low"}
        assert_rejected(lambda: build_preview(source), "must contain exactly")


def test_valid_approval_and_wrong_digest_rejection() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository, head = create_repository(Path(temporary))
        preview = build_preview(workflow(repository, head))
        approval = build_approval(preview, preview["artifact_digest"])
        assert approval["decision"] == "approved"
        assert approval["actor_type"] == "human"
        assert approval["preview_digest"] == preview["artifact_digest"]
        assert approval["approved_ordered_scope"] == preview["ordered_scope"]
        assert approval["execution_policy"]["execution_performed"] is False
        assert_rejected(lambda: build_approval(preview, "0" * 64), "does not match")


def test_tampered_preview_risk_scope_and_projection_rejected() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository, head = create_repository(Path(temporary))
        preview = build_preview(workflow(repository, head))
        tampered = deepcopy(preview); tampered["workflow_id"] = "OTHER"
        assert_rejected(lambda: validate_preview(tampered, check_live=False), "workflow_id mismatch")
        tampered = deepcopy(preview); tampered["risk"]["level"] = "high"
        assert_rejected(lambda: validate_preview(tampered, check_live=False), "risk classification")
        tampered = deepcopy(preview); tampered["ordered_scope"][0]["target_path"] = "two.txt"
        assert_rejected(lambda: validate_preview(tampered, check_live=False), "operation scope")
        tampered = deepcopy(preview); tampered["human_preview"] += "\ntampered"
        assert_rejected(lambda: validate_preview(tampered, check_live=False), "artifact digest mismatch")


def test_schema_extra_field_and_boolean_version_rejected() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository, head = create_repository(Path(temporary))
        preview = build_preview(workflow(repository, head))
        unsupported = deepcopy(preview); unsupported["schema_version"] = 2
        assert_rejected(lambda: validate_preview(unsupported, check_live=False), "Unsupported")
        boolean = deepcopy(preview); boolean["schema_version"] = True
        assert_rejected(lambda: validate_preview(boolean, check_live=False), "Unsupported")
        extra = deepcopy(preview); extra["authority"] = "expanded"
        assert_rejected(lambda: validate_preview(extra, check_live=False), "extra=['authority']")


def test_head_and_dirty_drift_rejected() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository, head = create_repository(Path(temporary))
        source = workflow(repository, head)
        preview = build_preview(source)
        (repository / "one.txt").write_text("dirty\n", encoding="utf-8")
        try:
            build_approval(preview, preview["artifact_digest"])
        except Exception as exc:
            assert "DIRTY_REPOSITORY_BASELINE" in str(exc)
        else:
            raise AssertionError("expected dirty-worktree rejection")


def test_no_executor_or_provider_invocation_and_no_mutation() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository, head = create_repository(Path(temporary))
        before = command(["git", "status", "--porcelain=v1"], repository)
        with patch("ai_workflow_runner.run_workflow", side_effect=AssertionError("executor called")):
            preview = build_preview(workflow(repository, head))
            build_approval(preview, preview["artifact_digest"])
        after = command(["git", "status", "--porcelain=v1"], repository)
        assert before == after == ""
        assert not (repository / ".workbench").exists()


def test_file_stdin_parity_and_top_level_dispatch() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository, head = create_repository(root)
        source = workflow(repository, head)
        workflow_path = root / "workflow.json"
        workflow_path.write_text(json.dumps(source), encoding="utf-8")
        file_result = subprocess.run(
            [str(REPOSITORY_ROOT / "ai"), "proposal", "preview", str(workflow_path)],
            cwd=REPOSITORY_ROOT, text=True, capture_output=True, check=False,
        )
        stdin_result = subprocess.run(
            [str(REPOSITORY_ROOT / "ai"), "proposal", "preview", "-"],
            cwd=REPOSITORY_ROOT, input=json.dumps(source), text=True,
            capture_output=True, check=False,
        )
        assert file_result.returncode == stdin_result.returncode == 0
        assert file_result.stdout == stdin_result.stdout
        preview = json.loads(file_result.stdout)
        preview_path = root / "preview.json"
        preview_path.write_text(file_result.stdout, encoding="utf-8")
        approval = subprocess.run(
            [str(REPOSITORY_ROOT / "ai"), "proposal", "approve", str(preview_path), preview["artifact_digest"]],
            cwd=REPOSITORY_ROOT, text=True, capture_output=True, check=False,
        )
        assert approval.returncode == 0, approval.stderr
        wrong = subprocess.run(
            [str(REPOSITORY_ROOT / "ai"), "proposal", "approve", str(preview_path), "0" * 64],
            cwd=REPOSITORY_ROOT, text=True, capture_output=True, check=False,
        )
        assert wrong.returncode == 2 and wrong.stdout == ""
        usage = subprocess.run(
            [str(REPOSITORY_ROOT / "ai"), "proposal", "approve"],
            cwd=REPOSITORY_ROOT, text=True, capture_output=True, check=False,
        )
        assert usage.returncode == 2 and "Usage:" in usage.stderr


def main() -> None:
    tests = [
        test_valid_deterministic_preview_and_exact_scope,
        test_medium_and_high_risk_table,
        test_provider_risk_data_cannot_enter_workflow_or_classification,
        test_valid_approval_and_wrong_digest_rejection,
        test_tampered_preview_risk_scope_and_projection_rejected,
        test_schema_extra_field_and_boolean_version_rejected,
        test_head_and_dirty_drift_rejected,
        test_no_executor_or_provider_invocation_and_no_mutation,
        test_file_stdin_parity_and_top_level_dispatch,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} bounded proposal approval tests passed.")


if __name__ == "__main__":
    main()
