#!/usr/bin/env python3
"""Focused behavioral tests for bounded multi-step workflow v1."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPOSITORY_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

from ai_workflow_runner import (  # noqa: E402
    WorkflowContractError,
    _aggregate_proof_summary,
    build_bounded_workflow,
    run_workflow,
    validate_workflow,
)


def command(argv: list[str], cwd: Path) -> str:
    result = subprocess.run(argv, cwd=cwd, text=True, capture_output=True, check=True)
    return result.stdout.strip()


def create_repository(root: Path) -> tuple[Path, str]:
    repository = root / "repository"
    repository.mkdir()
    command(["git", "init", "-q"], repository)
    command(["git", "config", "user.name", "Workflow Test"], repository)
    command(["git", "config", "user.email", "workflow@example.invalid"], repository)
    (repository / "one.txt").write_text("one\n", encoding="utf-8")
    (repository / "two.txt").write_text("two\n", encoding="utf-8")
    command(["git", "add", "one.txt", "two.txt"], repository)
    command(["git", "commit", "-qm", "baseline"], repository)
    return repository, command(["git", "rev-parse", "HEAD"], repository)


def task(repository: Path, head: str, task_id: str, target: str,
         old: str, new: str, acceptance: list[str]) -> dict:
    return {
        "schema_version": 1,
        "record_type": "workbench_task",
        "task_id": task_id,
        "goal": f"Update {target}.",
        "repository": {"root": str(repository), "created_from_head": head},
        "target_file": target,
        "edit": {"type": "exact_text_replace", "old_text": old, "new_text": new},
        "acceptance_criteria": [{
            "criterion_id": "AC-001", "type": "command_exit",
            "argv": acceptance, "expected_exit_code": 0,
        }],
        "budgets": {
            "max_files_changed": 1, "max_lines_changed": 20,
            "max_commands": 1, "max_retries": 0, "timeout_seconds": 30,
        },
    }


def workflow(repository: Path, head: str, *, fail_first: bool = False) -> dict:
    first_acceptance = (
        ["python3", "-c", "raise SystemExit(1)"]
        if fail_first else
        ["python3", "-c", "from pathlib import Path; assert Path('one.txt').read_text() == 'ONE\\n'"]
    )
    return {
        "schema_version": 1,
        "record_type": "bounded_workflow",
        "workflow_id": "WF-001",
        "goal": "Apply two ordered verified changes.",
        "steps": [
            {"verify_proof": True, "task_spec": task(
                repository, head, "WF-STEP-1", "one.txt", "one\n", "ONE\n",
                first_acceptance,
            )},
            {"verify_proof": True, "task_spec": task(
                repository, head, "WF-STEP-2", "two.txt", "two\n", "TWO\n",
                ["python3", "-c",
                 "from pathlib import Path; assert Path('one.txt').read_text() == 'ONE\\n'; assert Path('two.txt').read_text() == 'TWO\\n'"],
            )},
        ],
    }


def test_two_ordered_steps_succeed_and_preserve_verified_proofs() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository, head = create_repository(Path(temporary))
        result, exit_code = run_workflow(workflow(repository, head))
        assert exit_code == 0
        assert result["terminal_outcome"] == "DONE_SUCCESS"
        assert result["steps_completed"] == 2
        assert result["changed_files"] == ["one.txt", "two.txt"]
        assert result["changed_files_count"] == 2
        assert result["proof_summary"] == {
            "verdict": "PASS",
            "required_steps": 2,
            "verified_steps": 2,
            "passed_steps": 2,
            "failed_steps": 0,
        }
        assert [step["proof_verification"]["verdict"] for step in result["steps"]] == [
            "PASS", "PASS"
        ]
        assert (repository / "one.txt").read_text(encoding="utf-8") == "ONE\n"
        assert (repository / "two.txt").read_text(encoding="utf-8") == "TWO\n"
        for step in result["steps"]:
            assert Path(step["report_path"]).is_file()


def test_failed_step_stops_before_next_step() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository, head = create_repository(Path(temporary))
        result, exit_code = run_workflow(workflow(repository, head, fail_first=True))
        assert exit_code == 1
        assert result["terminal_outcome"] == "STEP_FAILED"
        assert result["stopped_at_step"] == 1
        assert result["steps_completed"] == 1
        assert not (repository / ".workbench/tasks/WF-STEP-2").exists()
        assert (repository / "two.txt").read_text(encoding="utf-8") == "two\n"


def test_more_than_three_steps_is_rejected() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository, head = create_repository(Path(temporary))
        value = workflow(repository, head)
        value["steps"] = value["steps"] * 2
        try:
            validate_workflow(value)
        except WorkflowContractError as exc:
            assert "between 1 and 3" in str(exc)
        else:
            raise AssertionError("Expected four workflow steps to be rejected.")


def test_duplicate_target_files_are_rejected() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository, head = create_repository(Path(temporary))
        value = workflow(repository, head)
        value["steps"][1]["task_spec"]["target_file"] = "one.txt"
        try:
            validate_workflow(value)
        except WorkflowContractError as exc:
            assert "target_file values must be unique" in str(exc)
        else:
            raise AssertionError("Expected duplicate workflow targets to be rejected.")


def test_aggregate_proof_summary_requires_every_requested_verification() -> None:
    value = {
        "steps": [
            {"verify_proof": True, "task_spec": {"task_id": "STEP-1"}},
            {"verify_proof": True, "task_spec": {"task_id": "STEP-2"}},
        ],
    }
    summary = _aggregate_proof_summary(
        value,
        [
            {
                "task_id": "STEP-1",
                "proof_verification": {"verdict": "PASS"},
            },
            {
                "task_id": "STEP-2",
                "proof_verification": None,
            },
        ],
    )
    assert summary == {
        "verdict": "INCOMPLETE",
        "required_steps": 2,
        "verified_steps": 1,
        "passed_steps": 1,
        "failed_steps": 0,
    }


def test_capabilities_project_bounded_multi_file_support() -> None:
    result = subprocess.run(
        [str(REPOSITORY_ROOT / "ai"), "capabilities"],
        cwd=REPOSITORY_ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert (
        "Bounded multi-file workflow adapter: up to 3 distinct files "
        "with aggregate changed-file and proof evidence"
        in result.stdout
    )


def test_cli_dispatch_returns_structured_invalid_input() -> None:
    result = subprocess.run(
        [str(REPOSITORY_ROOT / "ai"), "workflow", "run", "-"],
        cwd=REPOSITORY_ROOT, input="{}\n", text=True, capture_output=True, check=False,
    )
    assert result.returncode == 2
    error = json.loads(result.stderr)
    assert error["record_type"] == "workflow_cli_error"
    assert error["error_category"] == "invalid_input"



def goal_intent(repository: Path) -> dict:
    return {"schema_version": 1, "record_type": "bounded_workflow_goal", "workflow_id": "WF-GOAL-001", "goal": "Apply two explicit ordered changes.", "repository_root": str(repository), "steps": [
        {"task_id": "WF-GOAL-STEP-1", "target_file": "one.txt", "edit": {"type": "exact_text_replace", "old_text": "one\n", "new_text": "ONE\n"}, "acceptance_argv": ["python3", "-c", "from pathlib import Path; assert Path('one.txt').read_text() == 'ONE\\n'"], "verify_proof": True},
        {"task_id": "WF-GOAL-STEP-2", "target_file": "two.txt", "edit": {"type": "exact_text_replace", "old_text": "two\n", "new_text": "TWO\n"}, "acceptance_argv": ["python3", "-c", "from pathlib import Path; assert Path('two.txt').read_text() == 'TWO\\n'"], "verify_proof": False},
    ]}


def test_goal_build_constructs_canonical_shared_head_workflow() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository, head = create_repository(Path(temporary))
        built = build_bounded_workflow(goal_intent(repository))
        validate_workflow(built)
        assert len(built["steps"]) == 2
        assert {step["task_spec"]["repository"]["created_from_head"] for step in built["steps"]} == {head}


def test_goal_execute_cli_builds_then_runs() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository, _ = create_repository(Path(temporary))
        result = subprocess.run([str(REPOSITORY_ROOT / "ai"), "workflow", "execute", "-"], cwd=REPOSITORY_ROOT, input=json.dumps(goal_intent(repository)), text=True, capture_output=True, check=False)
        assert result.returncode == 0, result.stderr
        record = json.loads(result.stdout)
        assert record["workflow_success"] is True and record["steps_completed"] == 2


def test_goal_build_rejects_extra_fields() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository, _ = create_repository(Path(temporary))
        intent = goal_intent(repository); intent["discover_files"] = True
        try:
            build_bounded_workflow(intent)
        except WorkflowContractError as exc:
            assert "must contain exactly" in str(exc)
        else:
            raise AssertionError("Expected extra field rejection.")

def main() -> None:
    tests = [
        test_goal_build_constructs_canonical_shared_head_workflow,
        test_goal_execute_cli_builds_then_runs,
        test_goal_build_rejects_extra_fields,
        test_two_ordered_steps_succeed_and_preserve_verified_proofs,
        test_failed_step_stops_before_next_step,
        test_more_than_three_steps_is_rejected,
        test_duplicate_target_files_are_rejected,
        test_aggregate_proof_summary_requires_every_requested_verification,
        test_capabilities_project_bounded_multi_file_support,
        test_cli_dispatch_returns_structured_invalid_input,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} bounded workflow tests passed.")


if __name__ == "__main__":
    main()
