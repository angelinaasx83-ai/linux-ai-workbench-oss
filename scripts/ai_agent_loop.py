#!/usr/bin/env python3
"""Interactive natural-language goal to canonical Workbench result orchestration."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, TextIO

from ai_agent_runner import plan_agent_request
from ai_proposal_approval import build_approval, build_preview
from ai_provider_gateway import DEFAULT_PROVIDER_ID, ProviderGateway, ProviderGatewayError
from ai_relevant_context import (
    ContextInputError,
    ContextPolicyStop,
    build_package,
    serialize_package,
)
from ai_task_runner import RepositoryBaselineError, TaskSpecContractError
from ai_workflow_runner import (
    EXIT_EXECUTION_ERROR,
    EXIT_INVALID_INPUT,
    EXIT_POLICY_STOP,
    WorkflowContractError,
    run_workflow,
)


RESULT_TYPE = "unified_agent_run_result"
RUN_EVIDENCE_TYPE = "agent_run_evidence"


class AgentProposalError(ValueError):
    """Provider output did not satisfy the canonical proposal contract."""


def _tracked_files(repository: Path) -> list[str]:
    completed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=repository, capture_output=True,
        text=True, check=False,
    )
    if completed.returncode != 0:
        raise RepositoryBaselineError("TRACKED_FILE_DISCOVERY_FAILED")
    return [path for path in completed.stdout.split("\0") if path]


def _command_referenced_paths(repository: Path, goal: str) -> list[str]:
    tracked = set(_tracked_files(repository))
    tokens = shlex.split(goal)
    references = []
    for index, token in enumerate(tokens[1:], 1):
        candidate = token.rstrip(",.;:")
        if tokens[index - 1] in {"python", "python3"} and candidate in tracked:
            references.append(candidate)
    return references


def _tracked_seed_paths(repository: Path, goal: str) -> list[str]:
    tracked = _tracked_files(repository)
    command_references = set(_command_referenced_paths(repository, goal))
    by_name: dict[str, list[str]] = {}
    for path in tracked:
        by_name.setdefault(Path(path).name, []).append(path)
    mentioned: dict[str, int] = {}
    for name, paths in by_name.items():
        exact_paths = [path for path in paths if "/" in path and path in goal]
        if exact_paths:
            for path in exact_paths:
                mentioned[path] = goal.index(path)
            continue
        if name not in goal:
            continue
        if len(paths) > 1:
            raise WorkflowContractError(
                f"AMBIGUOUS_TARGET: {name!r} matches multiple tracked files; name the exact path."
            )
        mentioned[paths[0]] = goal.index(name)
    if not mentioned:
        raise WorkflowContractError(
            "GOAL_TARGET_REQUIRED: name at least one existing tracked file in the goal."
        )
    ordered = [
        path for path, _ in sorted(mentioned.items(), key=lambda item: item[1])
        if path not in command_references
    ]
    if not ordered:
        raise WorkflowContractError(
            "GOAL_TARGET_REQUIRED: name at least one existing tracked file to edit."
        )
    if len(ordered) > 3:
        raise WorkflowContractError(
            f"TOO_MANY_TARGETS: goals support at most 3 tracked files; found {len(ordered)}."
        )
    return ordered


def _context_package(repository: Path, targets: list[str]) -> dict[str, Any]:
    return build_package({
        "schema_version": 1,
        "record_type": "relevant_context_request",
        "repository_root": str(repository),
        "seed_paths": targets,
    })


def _workflow_targets(workflow: dict[str, Any]) -> list[str]:
    return [step["task_spec"]["target_file"] for step in workflow["steps"]]


def _render_guided_preview(
    provider: str, goal: str, workflow: dict[str, Any], preview: dict[str, Any]
) -> str:
    lines = [
        "== Guided workflow preview ==",
        f"provider={provider}",
        f"goal={goal}",
        f"workflow_id={workflow['workflow_id']}",
        f"ordered_steps={len(workflow['steps'])}",
    ]
    for index, step in enumerate(workflow["steps"], 1):
        task = step["task_spec"]
        lines.extend([
            f"step[{index}].task_id={task['task_id']}",
            f"step[{index}].target={task['target_file']}",
            f"step[{index}].edit={task['edit']['type']}",
            f"step[{index}].acceptance={shlex.join(task['acceptance_criteria'][0]['argv'])}",
            f"step[{index}].verify_proof={str(step['verify_proof']).lower()}",
        ])
    lines.append(f"overall_risk={preview['risk']['level']}")
    lines.append(preview["human_preview"])
    return "\n".join(lines)


def _result(
    *, goal: str, provider: str, workflow: dict[str, Any] | None,
    outcome: str, success: bool, failure_reason: str | None,
    execution: dict[str, Any] | None = None,
) -> dict[str, Any]:
    steps = execution.get("steps", []) if execution else []
    changed_files = execution.get("changed_files", []) if execution else []
    step_results = []
    for index, workflow_step in enumerate(workflow.get("steps", []) if workflow else [], 1):
        task = workflow_step["task_spec"]
        executed = steps[index - 1] if index <= len(steps) else None
        if executed is None:
            acceptance = "NOT_RUN"
            capsule = None
            stop_reason = (
                f"Stopped after step {execution['stopped_at_step']}."
                if execution and execution.get("stopped_at_step") else None
            )
        else:
            acceptance = "PASS" if executed.get("task_success") else "FAIL"
            capsule = executed.get("capsule_dir")
            stop_reason = None
            if acceptance == "FAIL":
                stop_reason = executed.get("message") or (
                    f"Workflow stopped because step {index} returned "
                    f"{executed.get('terminal_outcome', execution.get('terminal_outcome', 'FAIL'))}."
                )
        step_results.append({
            "step": index,
            "task_id": task["task_id"],
            "target_file": task["target_file"],
            "changed": task["target_file"] in changed_files,
            "acceptance": acceptance,
            "capsule_dir": capsule,
            "stop_reason": stop_reason,
        })
    proof_locations = [
        step["capsule_dir"] for step in steps
        if isinstance(step, dict) and isinstance(step.get("capsule_dir"), str)
    ]
    return {
        "schema_version": 1,
        "record_type": RESULT_TYPE,
        "provider_used": provider,
        "interpreted_goal": goal,
        "workflow_id": workflow.get("workflow_id") if workflow else None,
        "task_ids": [
            step["task_spec"]["task_id"] for step in workflow.get("steps", [])
        ] if workflow else [],
        "files_changed": changed_files,
        "acceptance_result": (
            execution.get("terminal_outcome") if execution else "NOT_RUN"
        ),
        "confirmation_granted": outcome != "USER_REJECTED",
        "proof_locations": proof_locations,
        "steps": step_results,
        "final_outcome": outcome,
        "success": success,
        "failure_reason": failure_reason,
        "run_reference": None,
        "preserved_prior_files": [],
    }


def persist_run_evidence(
    repository: Path, provider: str, workflow: dict[str, Any],
    execution: dict[str, Any], result: dict[str, Any], exit_code: int,
    *, lineage: dict[str, Any] | None = None,
) -> str:
    directory = repository / ".workbench" / "agent-runs"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{workflow['workflow_id']}.json"
    result["run_reference"] = str(path)
    evidence = {
        "schema_version": 1,
        "record_type": RUN_EVIDENCE_TYPE,
        "repository_root": str(repository),
        "repository_head": workflow["steps"][0]["task_spec"]["repository"]["created_from_head"],
        "provider_used": provider,
        "workflow": workflow,
        "execution": execution,
        "agent_result": result,
        "exit_code": exit_code,
        "lineage": lineage,
        "artifact_digest": "",
    }
    digest_payload = dict(evidence)
    digest_payload.pop("artifact_digest")
    evidence["artifact_digest"] = hashlib.sha256(
        json.dumps(
            digest_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(evidence, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, path)
    return str(path)


def run_goal(
    goal: str,
    *,
    repository: Path,
    provider: str = DEFAULT_PROVIDER_ID,
    confirmation_reader: Callable[[], str],
    output: TextIO,
    gateway: ProviderGateway | None = None,
    workflow_runner: Callable[[dict[str, Any]], tuple[dict[str, Any], int]] = run_workflow,
) -> tuple[dict[str, Any], int]:
    goal = goal.strip()
    if not goal:
        raise WorkflowContractError("Natural-language goal must not be empty.")
    repository = repository.expanduser().resolve()
    targets = _tracked_seed_paths(repository, goal)
    support_paths = _command_referenced_paths(repository, goal)
    context_paths = targets + [path for path in support_paths if path not in targets]
    package = _context_package(repository, context_paths)
    request = {
        "objective": goal,
        "repository": str(repository),
        "provider": provider,
        "constraints": [
            "Use only the bounded repository context package below.",
            f"Return exactly {len(targets)} ordered steps for these targets: "
            + ", ".join(targets) + ".",
            serialize_package(package).strip(),
        ],
    }
    try:
        workflow = plan_agent_request(request, gateway=gateway)
    except WorkflowContractError as exc:
        raise AgentProposalError(str(exc)) from exc
    provider_used = request["provider"]
    proposed_targets = _workflow_targets(workflow)
    if proposed_targets != targets:
        raise AgentProposalError(
            "PROPOSAL_TARGET_MISMATCH: expected ordered targets "
            f"{targets}, received {proposed_targets}."
        )
    preview = build_preview(workflow)
    print(_render_guided_preview(provider_used, goal, workflow, preview), file=output)
    print("Execute this exact proposal? Type yes to continue: ", end="", file=output)
    output.flush()
    if confirmation_reader().strip().casefold() != "yes":
        return _result(
            goal=goal, provider=provider_used, workflow=workflow,
            outcome="USER_REJECTED", success=False,
            failure_reason="Explicit confirmation was not granted.",
        ), 1
    build_approval(preview, preview["artifact_digest"])
    execution, exit_code = workflow_runner(workflow)
    result = _result(
        goal=goal, provider=provider_used, workflow=workflow,
        outcome=execution["terminal_outcome"],
        success=execution["workflow_success"],
        failure_reason=None if execution["workflow_success"] else execution["terminal_outcome"],
        execution=execution,
    )
    persist_run_evidence(repository, provider_used, workflow, execution, result, exit_code)
    return result, exit_code


def _read_goal(value: str) -> str:
    if value != "-":
        return value
    line = sys.stdin.readline()
    if not line:
        raise WorkflowContractError("Natural-language goal stdin input must not be empty.")
    return line.rstrip("\n")


def _confirmation_reader(goal_from_stdin: bool) -> Callable[[], str]:
    if goal_from_stdin and not sys.stdin.isatty():
        try:
            terminal = open("/dev/tty", "r", encoding="utf-8")
        except OSError:
            return sys.stdin.readline
        return terminal.readline
    return sys.stdin.readline


def _render_result(result: dict[str, Any]) -> str:
    success = result["success"]
    acceptance = result["acceptance_result"]
    if acceptance == "NOT_RUN":
        acceptance_display = "NOT_RUN"
    else:
        acceptance_display = f"{'PASS' if success else 'FAIL'} ({acceptance})"
    changed_files = ", ".join(result["files_changed"]) or "none"
    lines = [
        "== Agent result ==",
        f"provider={result['provider_used']}",
        f"goal={result['interpreted_goal']}",
        f"confirmation={'accepted' if result['confirmation_granted'] else 'rejected'}",
        f"workflow_id={result['workflow_id'] or 'none'}",
        f"run_reference={result['run_reference'] or 'none'}",
        f"files_changed={changed_files}",
        f"preserved_prior_files={', '.join(result.get('preserved_prior_files', [])) or 'none'}",
        f"acceptance={acceptance_display}",
        f"outcome={result['final_outcome']}",
    ]
    for step in result["steps"]:
        lines.extend([
            f"step[{step['step']}].task_id={step['task_id']}",
            f"step[{step['step']}].target={step['target_file']}",
            f"step[{step['step']}].changed={str(step['changed']).lower()}",
            f"step[{step['step']}].acceptance={step['acceptance']}",
            f"step[{step['step']}].proof={step['capsule_dir'] or 'none'}",
        ])
        if step["stop_reason"]:
            lines.append(f"step[{step['step']}].stop_reason={step['stop_reason']}")
    if result["failure_reason"]:
        lines.append(f"failure_reason={result['failure_reason']}")
        if result["final_outcome"] == "USER_REJECTED":
            lines.append("next_action=Run the command again when you are ready to approve a proposal.")
        else:
            lines.append("next_action=Review the failed step evidence, correct the goal, and try again.")
            if result["run_reference"]:
                lines.append(
                    "recovery_command=./ai agent continue "
                    + shlex.quote(result["run_reference"])
                    + " \"<natural-language correction>\""
                )
    return "\n".join(lines)


def _render_error(category: str, message: str, provider: str) -> str:
    if category == "provider_error":
        next_action = f"Check './ai provider status {provider} --json' and try again."
    elif category == "proposal_error":
        next_action = "Clarify the exact tracked file and replacement, then try again."
    elif category == "recovery_error":
        if message.startswith("RUN_REFERENCE_NOT_FOUND"):
            next_action = "Copy the exact recovery command from the failed agent result."
        elif message.startswith("NOTHING_TO_RECOVER"):
            next_action = "No continuation is needed; the referenced run is already complete."
        else:
            next_action = "Check the run reference and repository, then try the continuation again."
    else:
        next_action = "Name an existing tracked target file and a bounded edit."
    return "\n".join([
        "== Agent error ==",
        f"category={category}",
        f"provider={provider}",
        f"message={message}",
        f"next_action={next_action}",
        "outcome=FAILED",
    ])


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", default=DEFAULT_PROVIDER_ID)
    parser.add_argument("goal")
    args = parser.parse_args(argv)
    try:
        goal = _read_goal(args.goal)
        result, exit_code = run_goal(
            goal, repository=Path.cwd(), provider=args.provider,
            confirmation_reader=_confirmation_reader(args.goal == "-"), output=sys.stdout,
        )
        print(_render_result(result))
        return exit_code
    except (
        OSError,
        UnicodeError,
        WorkflowContractError,
        TaskSpecContractError,
        ContextInputError,
        ContextPolicyStop,
        RepositoryBaselineError,
        ValueError,
    ) as exc:
        category, exit_code = "invalid_input", EXIT_INVALID_INPUT
        if isinstance(exc, RepositoryBaselineError):
            category, exit_code = "policy_stop", EXIT_POLICY_STOP
        elif isinstance(exc, AgentProposalError):
            category = "proposal_error"
        print(_render_error(category, str(exc), args.provider), file=sys.stderr)
        return exit_code
    except ProviderGatewayError as exc:
        print(_render_error("provider_error", str(exc), args.provider), file=sys.stderr)
        return EXIT_EXECUTION_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
