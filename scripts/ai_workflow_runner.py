#!/usr/bin/env python3
"""Execute one bounded ordered workflow of existing TaskSpec v1 steps."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from ai_task_runner import (
    PatchApplicationError,
    PatchValidationError,
    RepositoryBaselineError,
    TargetFilePolicyError,
    TaskSpecContractError,
    build_bounded_task_spec,
    capture_repository_baseline,
    capture_worktree_changed_paths,
    run_bounded_task_execution_flow,
    validate_task_spec_contract,
)
from ai_task_verify import VERDICT_PASS, verify_task_capsule


MAX_WORKFLOW_STEPS = 3
EXIT_SUCCESS = 0
EXIT_STEP_FAILED = 1
EXIT_INVALID_INPUT = 2
EXIT_POLICY_STOP = 3
EXIT_EXECUTION_ERROR = 4


class WorkflowContractError(ValueError):
    """Raised when a workflow does not satisfy the v1 contract."""


def load_workflow_goal(path_value: str) -> dict[str, Any]:
    if path_value == "-":
        text = sys.stdin.read()
        if not text.strip():
            raise WorkflowContractError("Workflow goal stdin input must not be empty.")
        value = json.loads(text)
    else:
        with Path(path_value).expanduser().resolve().open("r", encoding="utf-8") as goal_file:
            value = json.load(goal_file)
    if not isinstance(value, dict):
        raise WorkflowContractError("Workflow goal JSON top level must be an object.")
    return value


def _exact_keys(value: dict[str, Any], expected: set[str], context: str) -> None:
    if set(value) != expected:
        raise WorkflowContractError(
            f"{context} must contain exactly: {', '.join(sorted(expected))}."
        )


def load_workflow(path_value: str) -> dict[str, Any]:
    if path_value == "-":
        text = sys.stdin.read()
        if not text.strip():
            raise WorkflowContractError("Workflow stdin input must not be empty.")
        value = json.loads(text)
    else:
        with Path(path_value).expanduser().resolve().open(
            "r", encoding="utf-8"
        ) as workflow_file:
            value = json.load(workflow_file)
    if not isinstance(value, dict):
        raise WorkflowContractError("Workflow JSON top level must be an object.")
    return value


def validate_workflow(workflow: dict[str, Any]) -> None:
    _exact_keys(
        workflow,
        {"schema_version", "record_type", "workflow_id", "goal", "steps"},
        "Workflow",
    )
    if workflow["schema_version"] != 1:
        raise WorkflowContractError("Unsupported workflow schema version.")
    if workflow["record_type"] != "bounded_workflow":
        raise WorkflowContractError("Unsupported workflow record type.")
    for field in ("workflow_id", "goal"):
        if not isinstance(workflow[field], str) or not workflow[field]:
            raise WorkflowContractError(f"{field} must be a non-empty string.")
    steps = workflow["steps"]
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_WORKFLOW_STEPS:
        raise WorkflowContractError("Workflow must contain between 1 and 3 steps.")

    roots: set[str] = set()
    heads: set[str] = set()
    task_ids: set[str] = set()
    target_files: set[str] = set()
    for index, step in enumerate(steps, start=1):
        if not isinstance(step, dict):
            raise WorkflowContractError(f"Workflow step {index} must be an object.")
        _exact_keys(step, {"task_spec", "verify_proof"}, f"Workflow step {index}")
        if not isinstance(step["verify_proof"], bool):
            raise WorkflowContractError(
                f"Workflow step {index} verify_proof must be boolean."
            )
        validate_task_spec_contract(step["task_spec"])
        task_spec = step["task_spec"]
        roots.add(str(Path(task_spec["repository"]["root"]).expanduser().resolve()))
        heads.add(task_spec["repository"]["created_from_head"])
        task_id = task_spec["task_id"]
        if task_id in task_ids:
            raise WorkflowContractError("Workflow TaskSpec task_id values must be unique.")
        task_ids.add(task_id)
        target_file = task_spec["target_file"]
        if target_file in target_files:
            raise WorkflowContractError(
                "Workflow TaskSpec target_file values must be unique."
            )
        target_files.add(target_file)
    if len(roots) != 1 or len(heads) != 1:
        raise WorkflowContractError(
            "All workflow steps must declare one repository root and one created_from_head."
        )


def build_bounded_workflow(
    goal_intent: dict[str, Any], *, expected_status_short: str = ""
) -> dict[str, Any]:
    _exact_keys(goal_intent, {"schema_version", "record_type", "workflow_id", "goal", "repository_root", "steps"}, "Workflow goal")
    if goal_intent["schema_version"] != 1:
        raise WorkflowContractError("Unsupported workflow goal schema version.")
    if goal_intent["record_type"] != "bounded_workflow_goal":
        raise WorkflowContractError("Unsupported workflow goal record type.")
    for field in ("workflow_id", "goal", "repository_root"):
        if not isinstance(goal_intent[field], str) or not goal_intent[field]:
            raise WorkflowContractError(f"{field} must be a non-empty string.")
    steps = goal_intent["steps"]
    if not isinstance(steps, list) or not 1 <= len(steps) <= MAX_WORKFLOW_STEPS:
        raise WorkflowContractError("Workflow goal must contain between 1 and 3 steps.")
    repository_root = Path(goal_intent["repository_root"]).expanduser().resolve()
    if capture_repository_baseline(repository_root)["status_short"] != expected_status_short:
        raise RepositoryBaselineError("DIRTY_REPOSITORY_BASELINE: workflow construction status does not match the exact authorized baseline.")
    workflow_steps = []
    for index, step in enumerate(steps, start=1):
        if not isinstance(step, dict):
            raise WorkflowContractError(f"Workflow goal step {index} must be an object.")
        _exact_keys(step, {"task_id", "target_file", "edit", "acceptance_argv", "verify_proof"}, f"Workflow goal step {index}")
        if not isinstance(step["verify_proof"], bool):
            raise WorkflowContractError(f"Workflow goal step {index} verify_proof must be boolean.")
        task_spec = build_bounded_task_spec(task_id=step["task_id"], goal=goal_intent["goal"], repository_root=repository_root, target_file=step["target_file"], edit=step["edit"], acceptance_argv=step["acceptance_argv"])
        workflow_steps.append({"task_spec": task_spec, "verify_proof": step["verify_proof"]})
    workflow = {"schema_version": 1, "record_type": "bounded_workflow", "workflow_id": goal_intent["workflow_id"], "goal": goal_intent["goal"], "steps": workflow_steps}
    validate_workflow(workflow)
    return workflow


def _aggregate_proof_summary(
    workflow: dict[str, Any],
    steps: list[dict[str, Any]],
) -> dict[str, Any]:
    required_task_ids = [
        step["task_spec"]["task_id"]
        for step in workflow["steps"]
        if step["verify_proof"]
    ]
    verification_by_task_id = {
        step["task_id"]: step.get("proof_verification")
        for step in steps
        if isinstance(step, dict) and isinstance(step.get("task_id"), str)
    }
    required_verifications = [
        verification_by_task_id.get(task_id)
        for task_id in required_task_ids
    ]
    verified_steps = sum(
        isinstance(verification, dict)
        for verification in required_verifications
    )
    passed_steps = sum(
        isinstance(verification, dict)
        and verification.get("verdict") == VERDICT_PASS
        for verification in required_verifications
    )
    failed_steps = sum(
        isinstance(verification, dict)
        and verification.get("verdict") != VERDICT_PASS
        for verification in required_verifications
    )

    if not required_task_ids:
        verdict = "NOT_REQUESTED"
    elif failed_steps:
        verdict = "FAIL"
    elif passed_steps == len(required_task_ids):
        verdict = VERDICT_PASS
    else:
        verdict = "INCOMPLETE"

    return {
        "verdict": verdict,
        "required_steps": len(required_task_ids),
        "verified_steps": verified_steps,
        "passed_steps": passed_steps,
        "failed_steps": failed_steps,
    }


def _result(
    workflow: dict[str, Any],
    *,
    outcome: str,
    success: bool,
    steps: list[dict[str, Any]],
    stopped_at_step: int | None,
    changed_files: list[str],
) -> dict[str, Any]:
    aggregate_changed_files = sorted(set(changed_files))
    return {
        "schema_version": 1,
        "record_type": "bounded_workflow_result",
        "workflow_id": workflow["workflow_id"],
        "goal": workflow["goal"],
        "terminal_outcome": outcome,
        "workflow_success": success,
        "steps_total": len(workflow["steps"]),
        "steps_completed": len(steps),
        "stopped_at_step": stopped_at_step,
        "changed_files": aggregate_changed_files,
        "changed_files_count": len(aggregate_changed_files),
        "proof_summary": _aggregate_proof_summary(workflow, steps),
        "steps": steps,
    }


def run_workflow(
    workflow: dict[str, Any], *, expected_status_short: str = "",
    expected_changed_paths: list[str] | None = None,
) -> tuple[dict[str, Any], int]:
    validate_workflow(workflow)
    first_task = workflow["steps"][0]["task_spec"]
    repository_root = Path(first_task["repository"]["root"]).expanduser().resolve()
    initial = capture_repository_baseline(repository_root)
    if initial["head"] != first_task["repository"]["created_from_head"]:
        raise RepositoryBaselineError(
            "REPO_DRIFT_DETECTED: workflow created_from_head does not match live HEAD."
        )
    if initial["status_short"] != expected_status_short:
        raise RepositoryBaselineError(
            "DIRTY_REPOSITORY_BASELINE: workflow execution status does not match the exact authorized baseline."
        )

    completed_steps: list[dict[str, Any]] = []
    expected_changed_paths = sorted(expected_changed_paths or [])

    for index, step in enumerate(workflow["steps"], start=1):
        task_spec = step["task_spec"]
        try:
            execution = run_bounded_task_execution_flow(
                task_spec,
                expected_status_short=expected_status_short,
                expected_changed_paths=expected_changed_paths,
            )
        except (
            RepositoryBaselineError,
            TargetFilePolicyError,
            PatchValidationError,
            PatchApplicationError,
        ) as exc:
            capsule_path = repository_root / ".workbench" / "tasks" / task_spec["task_id"]
            completed_steps.append({
                "step": index,
                "task_id": task_spec["task_id"],
                "terminal_outcome": "POLICY_STOP",
                "task_success": False,
                "capsule_dir": str(capsule_path) if capsule_path.is_dir() else None,
                "proof_verification": None,
                "error_type": type(exc).__name__,
                "message": str(exc),
            })
            return _result(
                workflow, outcome="POLICY_STOP", success=False,
                steps=completed_steps, stopped_at_step=index,
                changed_files=expected_changed_paths,
            ), EXIT_POLICY_STOP
        except Exception as exc:
            completed_steps.append({
                "step": index,
                "task_id": task_spec["task_id"],
                "terminal_outcome": "EXECUTION_ERROR",
                "task_success": False,
                "capsule_dir": None,
                "proof_verification": None,
                "error_type": type(exc).__name__,
                "message": str(exc),
            })
            return _result(
                workflow, outcome="EXECUTION_ERROR", success=False,
                steps=completed_steps, stopped_at_step=index,
                changed_files=expected_changed_paths,
            ), EXIT_EXECUTION_ERROR

        capsule_dir = execution["capsule"]["capsule_dir"]
        verification = None
        if step["verify_proof"]:
            try:
                verification_result = verify_task_capsule(Path(capsule_dir))
            except Exception as exc:
                completed_steps.append({
                    "step": index,
                    "task_id": task_spec["task_id"],
                    "terminal_outcome": "EXECUTION_ERROR",
                    "task_success": False,
                    "capsule_dir": capsule_dir,
                    "proof_verification": None,
                    "error_type": type(exc).__name__,
                    "message": str(exc),
                })
                return _result(
                    workflow, outcome="EXECUTION_ERROR", success=False,
                    steps=completed_steps, stopped_at_step=index,
                    changed_files=expected_changed_paths,
                ), EXIT_EXECUTION_ERROR
            verification = {
                "verdict": verification_result["verdict"],
                "checks_total": verification_result["checks_total"],
                "checks_passed": verification_result["checks_passed"],
            }

        step_record = {
            "step": index,
            "task_id": task_spec["task_id"],
            "terminal_outcome": execution["terminal_outcome"],
            "task_success": execution["task_success"],
            "capsule_dir": capsule_dir,
            "report_path": execution["report_result"]["report_path"],
            "digest_path": execution["digest_result"]["digest_path"],
            "proof_verification": verification,
        }
        completed_steps.append(step_record)

        current = capture_repository_baseline(repository_root)
        expected_status_short = current["status_short"]
        expected_changed_paths = capture_worktree_changed_paths(repository_root)

        if verification is not None and verification["verdict"] != VERDICT_PASS:
            return _result(
                workflow, outcome="PROOF_VERIFICATION_FAILED", success=False,
                steps=completed_steps, stopped_at_step=index,
                changed_files=expected_changed_paths,
            ), EXIT_STEP_FAILED
        if execution["terminal_outcome"] != "DONE_SUCCESS":
            return _result(
                workflow, outcome="STEP_FAILED", success=False,
                steps=completed_steps, stopped_at_step=index,
                changed_files=expected_changed_paths,
            ), EXIT_STEP_FAILED

    return _result(
        workflow, outcome="DONE_SUCCESS", success=True,
        steps=completed_steps, stopped_at_step=None,
        changed_files=expected_changed_paths,
    ), EXIT_SUCCESS


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("run", "build", "execute"))
    parser.add_argument("json_input")
    args = parser.parse_args(argv)
    try:
        if args.command == "run":
            workflow = load_workflow(args.json_input)
        else:
            workflow = build_bounded_workflow(load_workflow_goal(args.json_input))
        if args.command == "build":
            print(json.dumps(workflow, sort_keys=True, separators=(",", ":")))
            return EXIT_SUCCESS
        result, exit_code = run_workflow(workflow)
    except (OSError, UnicodeError, json.JSONDecodeError, WorkflowContractError,
            TaskSpecContractError) as exc:
        print(json.dumps({
            "schema_version": 1, "record_type": "workflow_cli_error",
            "error_category": "invalid_input",
            "exception_type": type(exc).__name__, "message": str(exc),
        }, sort_keys=True, separators=(",", ":")), file=sys.stderr)
        return EXIT_INVALID_INPUT
    except RepositoryBaselineError as exc:
        print(json.dumps({
            "schema_version": 1, "record_type": "workflow_cli_error",
            "error_category": "policy_stop",
            "exception_type": type(exc).__name__, "message": str(exc),
        }, sort_keys=True, separators=(",", ":")), file=sys.stderr)
        return EXIT_POLICY_STOP
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
