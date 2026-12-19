#!/usr/bin/env python3
"""Plan and execute bounded workflows through the neutral provider gateway."""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

from ai_provider_gateway import (
    CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
    DEFAULT_PROVIDER_ID,
    ProviderContractError,
    ProviderGateway,
    ProviderGatewayError,
    default_provider_gateway,
    make_provider_invocation,
)
from ai_provider_routing import (
    AUTO_PROVIDER_ID,
    ProviderRoutingError,
    validate_routing_policy,
)
from ai_task_runner import (
    RepositoryBaselineError,
    TaskSpecContractError,
    capture_repository_baseline,
    capture_task_edit_target_state,
    validate_bounded_task_edit,
    verify_task_repository_baseline,
)
from ai_workflow_runner import (
    EXIT_EXECUTION_ERROR,
    EXIT_INVALID_INPUT,
    EXIT_POLICY_STOP,
    WorkflowContractError,
    build_bounded_workflow,
    run_workflow,
)


CONTROLLED_RETRY_LIMIT = 1
OLLAMA_PROVIDER_ID = "ollama"


def _exact_keys(value: dict[str, Any], allowed: set[str], required: set[str], context: str) -> None:
    if not required <= set(value) or not set(value) <= allowed:
        raise WorkflowContractError(
            f"{context} must contain required fields {', '.join(sorted(required))} "
            f"and only optional fields {', '.join(sorted(allowed - required)) or 'none'}."
        )


def validate_agent_request(value: Any) -> dict[str, Any]:
    """Validate one already-decoded canonical agent request."""
    if not isinstance(value, dict):
        raise WorkflowContractError("Agent request JSON top level must be an object.")
    value = dict(value)
    _exact_keys(
        value,
        {"objective", "repository", "constraints", "provider", "routing_policy"},
        {"objective", "repository"},
        "Agent request",
    )
    for field in ("objective", "repository"):
        if not isinstance(value[field], str) or not value[field].strip():
            raise WorkflowContractError(f"{field} must be a non-empty string.")
    constraints = value.get("constraints", [])
    if not isinstance(constraints, list) or any(not isinstance(item, str) or not item.strip() for item in constraints):
        raise WorkflowContractError("constraints must be an array of non-empty strings.")
    value["constraints"] = constraints
    provider = value.get("provider", DEFAULT_PROVIDER_ID)
    if not isinstance(provider, str) or not provider:
        raise WorkflowContractError("provider must be a non-empty provider identifier.")
    value["provider"] = provider
    has_policy = "routing_policy" in value
    if provider == AUTO_PROVIDER_ID:
        if not has_policy:
            raise WorkflowContractError("provider auto requires routing_policy.")
        try:
            value["routing_policy"] = validate_routing_policy(value["routing_policy"])
        except ProviderRoutingError as exc:
            raise WorkflowContractError(str(exc)) from exc
    elif has_policy:
        raise WorkflowContractError(
            "routing_policy is allowed only when provider is auto."
        )
    return value


def load_agent_request(path_value: str) -> dict[str, Any]:
    def reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        value: dict[str, Any] = {}
        for key, item in pairs:
            if key in value:
                raise WorkflowContractError(f"Duplicate JSON field is not allowed: {key}.")
            value[key] = item
        return value

    if path_value == "-":
        text = sys.stdin.read()
        if not text.strip():
            raise WorkflowContractError("Agent request stdin input must not be empty.")
        value = json.loads(text, object_pairs_hook=reject_duplicate_keys)
    else:
        with Path(path_value).expanduser().resolve().open("r", encoding="utf-8") as source:
            value = json.load(source, object_pairs_hook=reject_duplicate_keys)
    return validate_agent_request(value)


PROVIDER_EDIT_KEYS = ("type", "old_text", "new_text", "content")
PROVIDER_EDIT_TYPES = ("exact_text_replace", "create_text_file")


def _provider_edit_schema() -> dict[str, Any]:
    """Flat Codex-compatible edit schema. Local validation canonicalizes."""
    return {
        "type": "object",
        "additionalProperties": False,
        "required": list(PROVIDER_EDIT_KEYS),
        "properties": {
            "type": {
                "type": "string",
                "enum": list(PROVIDER_EDIT_TYPES),
            },
            "old_text": {"type": "string"},
            "new_text": {"type": "string"},
            "content": {"type": "string"},
        },
    }


def _proposal_schema() -> dict[str, Any]:
    step = {
        "type": "object", "additionalProperties": False,
        "required": ["task_id", "target_file", "edit", "acceptance_argv", "verify_proof"],
        "properties": {
            "task_id": {"type": "string", "minLength": 1},
            "target_file": {"type": "string", "minLength": 1},
            "edit": _provider_edit_schema(),
            "acceptance_argv": {
                "type": "array", "minItems": 1, "maxItems": 16,
                "items": {"type": "string", "minLength": 1},
            },
            "verify_proof": {"type": "boolean"},
        },
    }
    return {
        "type": "object", "additionalProperties": False, "required": ["steps"],
        "properties": {"steps": {"type": "array", "minItems": 1, "maxItems": 3, "items": step}},
    }


def _normalize_provider_edit(edit: Any, *, step_index: int) -> dict[str, Any]:
    """Validate flat provider edit form and return canonical TaskSpec edit."""
    context = f"Provider proposal step {step_index}"
    if not isinstance(edit, dict):
        raise WorkflowContractError(f"{context} edit must be an object.")
    if set(edit) != set(PROVIDER_EDIT_KEYS):
        raise WorkflowContractError(
            f"{context} edit must contain exactly type, old_text, new_text, "
            "and content (no missing, unknown, or mixed fields)."
        )
    edit_type = edit["type"]
    old_text = edit["old_text"]
    new_text = edit["new_text"]
    content = edit["content"]
    if not isinstance(edit_type, str):
        raise WorkflowContractError(f"{context} edit.type must be a string.")
    if (
        not isinstance(old_text, str)
        or not isinstance(new_text, str)
        or not isinstance(content, str)
    ):
        raise WorkflowContractError(
            f"{context} edit old_text, new_text, and content must be strings."
        )
    if edit_type == "exact_text_replace":
        if not old_text:
            raise WorkflowContractError(
                f"{context} exact_text_replace requires non-empty old_text."
            )
        if content != "":
            raise WorkflowContractError(
                f"{context} exact_text_replace requires content to be the empty string."
            )
        if old_text == new_text:
            raise WorkflowContractError(
                f"{context} exact replacement must change content."
            )
        return {
            "type": "exact_text_replace",
            "old_text": old_text,
            "new_text": new_text,
        }
    if edit_type == "create_text_file":
        if old_text != "":
            raise WorkflowContractError(
                f"{context} create_text_file requires old_text to be the empty string."
            )
        if new_text != "":
            raise WorkflowContractError(
                f"{context} create_text_file requires new_text to be the empty string."
            )
        if content == "":
            raise WorkflowContractError(
                f"{context} create_text_file requires non-empty content."
            )
        if "\x00" in content:
            raise WorkflowContractError(
                f"{context} create_text_file content must not contain NUL bytes."
            )
        return {
            "type": "create_text_file",
            "content": content,
        }
    raise WorkflowContractError(
        f"{context} edit.type must be exact_text_replace or create_text_file."
    )


def _validate_proposal(proposal: Any) -> list[dict[str, Any]]:
    if not isinstance(proposal, dict) or set(proposal) != {"steps"}:
        raise WorkflowContractError("Provider proposal must contain exactly the steps field.")
    steps = proposal["steps"]
    if not isinstance(steps, list) or not 1 <= len(steps) <= 3:
        raise WorkflowContractError("Provider proposal must contain between 1 and 3 steps.")

    expected = {"task_id", "target_file", "edit", "acceptance_argv", "verify_proof"}
    target_files: set[str] = set()
    normalized_steps: list[dict[str, Any]] = []
    for index, step in enumerate(steps, 1):
        if not isinstance(step, dict) or set(step) != expected:
            raise WorkflowContractError(f"Provider proposal step {index} has malformed or extra fields.")

        task_id = step["task_id"]
        target_file = step["target_file"]
        acceptance_argv = step["acceptance_argv"]
        verify_proof = step["verify_proof"]
        if not isinstance(task_id, str) or not task_id:
            raise WorkflowContractError(
                f"Provider proposal step {index} task_id must be a non-empty string."
            )
        if not isinstance(target_file, str) or not target_file:
            raise WorkflowContractError(
                f"Provider proposal step {index} target_file must be a non-empty string."
            )
        if target_file in target_files:
            raise WorkflowContractError("Provider proposal target_file values must be unique.")
        canonical_edit = _normalize_provider_edit(step["edit"], step_index=index)
        if (
            not isinstance(acceptance_argv, list)
            or not 1 <= len(acceptance_argv) <= 16
            or any(not isinstance(argument, str) or not argument for argument in acceptance_argv)
        ):
            raise WorkflowContractError(
                f"Provider proposal step {index} acceptance_argv must contain 1-16 non-empty strings."
            )
        if not isinstance(verify_proof, bool):
            raise WorkflowContractError(
                f"Provider proposal step {index} verify_proof must be boolean."
            )
        target_files.add(target_file)
        normalized_steps.append(
            {
                "task_id": task_id,
                "target_file": target_file,
                "edit": canonical_edit,
                "acceptance_argv": list(acceptance_argv),
                "verify_proof": verify_proof,
            }
        )
    return normalized_steps


def _assert_repository_unchanged(
    repository: Path,
    expected_baseline: dict[str, Any],
) -> None:
    current = capture_repository_baseline(repository)
    if (
        current["head"] != expected_baseline["head"]
        or current["status_short"] != expected_baseline["status_short"]
    ):
        raise RepositoryBaselineError(
            "REPOSITORY_DRIFT_DURING_PLANNING: repository changed while "
            "the provider proposal was being produced."
        )


def _preflight_workflow(
    workflow: dict[str, Any], *, expected_status_short: str = "",
    expected_changed_paths: list[str] | None = None,
) -> None:
    for index, workflow_step in enumerate(workflow["steps"], 1):
        task_spec = workflow_step["task_spec"]
        repository_baseline = verify_task_repository_baseline(
            task_spec, expected_status_short=expected_status_short
        )
        repository_baseline["expected_status_short"] = expected_status_short
        repository_baseline["expected_changed_paths"] = sorted(expected_changed_paths or [])
        target_identity = capture_task_edit_target_state(
            task_spec,
            repository_baseline=repository_baseline,
        )
        validation = validate_bounded_task_edit(
            task_spec,
            repository_baseline=repository_baseline,
            target_identity=target_identity,
        )
        if validation.get("pre_edit_sha256") == validation.get(
            "projected_post_edit_sha256"
        ):
            raise WorkflowContractError(
                f"Provider proposal step {index} produces no repository change."
            )


def _proposal_prompt(
    request: dict[str, Any],
    failure_evidence: dict[str, Any] | None,
) -> str:
    if failure_evidence is None:
        instruction = (
            "Plan one bounded Linux AI Workbench workflow for the JSON request below."
        )
    else:
        instruction = (
            "Plan the single allowed corrected Linux AI Workbench workflow for the original request "
            "using the structured failure evidence below. Correct only the failed exact replacement. "
            "Use new unique task_id values distinct from the failed attempt."
        )
    prompt = (
        instruction + " Inspect only necessary repository files. Return only schema-compliant JSON. "
        "Propose 1-3 ordered steps. Each step must target a distinct file; never propose two steps "
        "for the same target_file. Use exact_text_replace only for an existing regular text file. "
        "Use create_text_file only for a target proven absent. Every edit object must include exactly "
        "type, old_text, new_text, and content. For create_text_file emit type=create_text_file, "
        "old_text=\"\", new_text=\"\", and content=<complete non-empty file>. For exact_text_replace "
        "emit type=exact_text_replace, old_text=<non-empty exact source>, new_text=<replacement>, "
        "and content=\"\". Workbench locally validates and canonicalizes the edit before any preview "
        "or execution. Never emit fake placeholder old_text, never emit BLOCKED task IDs as executable "
        "workflow steps, and fail closed when the requested work cannot be represented. Every step "
        "requires a unique task_id, one target_file, one edit, non-empty acceptance_argv, and "
        "verify_proof. Use a unique exact text replacement or create_text_file content, a unique "
        "explicit task_id, and one acceptance_argv command that passes immediately after that step. "
        "Prefer target-specific tracked tests or bounded Python checks when a shared final test would "
        "fail after an intermediate step. Choose whether to verify proof. Do not edit files, run "
        "mutation commands, commit, or push.\n\nREQUEST:\n"
        + json.dumps(request, sort_keys=True)
    )
    if failure_evidence is not None:
        prompt += "\n\nSTRUCTURED_FAILURE_EVIDENCE:\n" + json.dumps(failure_evidence, sort_keys=True)
    return prompt


def _ollama_proposal_prompt(
    request: dict[str, Any],
    failure_evidence: dict[str, Any] | None,
) -> str:
    prompt = (
        "Create 1-3 ordered proposal steps using only the explicit invocation JSON below. "
        "Do not inspect or request repository files or any other context. Every step must target one "
        "distinct repository-relative file and contain a unique task_id, one edit "
        "(exact_text_replace for an existing file or create_text_file for an absent file), "
        "acceptance_argv, and verify_proof. Every edit must include type, old_text, new_text, and "
        "content. For create_text_file set old_text=\"\", new_text=\"\", content=<non-empty file>. "
        "For exact_text_replace set old_text=<non-empty source>, new_text=<replacement>, content=\"\". "
        "Workbench validates and canonicalizes edits locally before preview or execution. Never emit "
        "fake placeholder old_text or BLOCKED task IDs. Each acceptance command must pass immediately "
        "after its step.\n\nINVOCATION_JSON:\n"
        + json.dumps(request, sort_keys=True, separators=(",", ":"))
    )
    if failure_evidence is not None:
        prompt += "\n\nFAILURE_EVIDENCE_JSON:\n" + json.dumps(
            failure_evidence, sort_keys=True, separators=(",", ":")
        )
    return prompt


def plan_agent_request(
    request: dict[str, Any],
    *,
    failure_evidence: dict[str, Any] | None = None,
    gateway: ProviderGateway | None = None,
    expected_status_short: str = "",
    expected_changed_paths: list[str] | None = None,
    workflow_id: str | None = None,
) -> dict[str, Any]:
    repository = Path(request["repository"]).expanduser().resolve()
    baseline = capture_repository_baseline(repository)
    if baseline["status_short"] != expected_status_short:
        raise RepositoryBaselineError("DIRTY_REPOSITORY_BASELINE: agent planning status does not match the exact authorized baseline.")

    selected_gateway = gateway or default_provider_gateway()
    provider_id = request.get("provider", DEFAULT_PROVIDER_ID)
    prompt = (
        _ollama_proposal_prompt(request, failure_evidence)
        if provider_id == OLLAMA_PROVIDER_ID
        else _proposal_prompt(request, failure_evidence)
    )
    invocation = make_provider_invocation(
            provider_id=provider_id,
            requested_capability=CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
            repository_root=repository,
            prompt=prompt,
            output_schema=_proposal_schema(),
        )
    response = (
        selected_gateway.route_and_invoke(invocation, request["routing_policy"])
        if provider_id == AUTO_PROVIDER_ID
        else selected_gateway.invoke(invocation)
    )
    if provider_id == AUTO_PROVIDER_ID:
        # An explicit correction attempt remains pinned to the originally
        # selected provider; readiness or invocation failure never reroutes.
        request["provider"] = response["provider_id"]
        request.pop("routing_policy")
    proposal = response["proposal"]

    _assert_repository_unchanged(repository, baseline)
    steps = _validate_proposal(proposal)
    planned_steps = steps
    goal = {
        "schema_version": 1,
        "record_type": "bounded_workflow_goal",
        "workflow_id": workflow_id or f"AGENT-{baseline['head'][:12]}",
        "goal": request["objective"],
        "repository_root": str(repository),
        "steps": planned_steps,
    }
    workflow = build_bounded_workflow(goal, expected_status_short=expected_status_short)
    try:
        _preflight_workflow(
            workflow, expected_status_short=expected_status_short,
            expected_changed_paths=expected_changed_paths,
        )
    except RepositoryBaselineError:
        raise
    except Exception as exc:
        if type(exc).__module__ != "ai_task_runner":
            raise
        raise WorkflowContractError(f"AGENT_PREFLIGHT_FAILED: {exc}") from exc
    return workflow


def _controlled_retry_evidence(
    request: dict[str, Any],
    workflow: dict[str, Any],
    result: dict[str, Any],
    exit_code: int,
) -> dict[str, Any] | None:
    if exit_code != EXIT_POLICY_STOP:
        return None
    if result.get("terminal_outcome") != "POLICY_STOP":
        return None

    stopped_at_step = result.get("stopped_at_step")
    steps = result.get("steps")
    if (
        isinstance(stopped_at_step, bool)
        or not isinstance(stopped_at_step, int)
        or not isinstance(steps, list)
        or not 1 <= stopped_at_step <= len(steps)
    ):
        return None

    workflow_steps = workflow.get("steps")
    if not isinstance(workflow_steps, list) or stopped_at_step > len(workflow_steps):
        return None

    failed_step = steps[stopped_at_step - 1]
    failed_workflow_step = workflow_steps[stopped_at_step - 1]
    if not isinstance(failed_step, dict) or not isinstance(failed_workflow_step, dict):
        return None
    if failed_step.get("step") != stopped_at_step:
        return None
    if failed_step.get("terminal_outcome") != "POLICY_STOP":
        return None
    if failed_step.get("error_type") != "PatchApplicationError":
        return None

    repository = Path(request["repository"]).expanduser().resolve()
    current = capture_repository_baseline(repository)
    created_from_head = workflow["steps"][0]["task_spec"]["repository"]["created_from_head"]
    if current["head"] != created_from_head or current["dirty"]:
        return None

    return {
        "schema_version": 1,
        "record_type": "agent_retry_failure_evidence",
        "retry_limit": CONTROLLED_RETRY_LIMIT,
        "exit_code": exit_code,
        "terminal_outcome": result["terminal_outcome"],
        "stopped_at_step": stopped_at_step,
        "failed_step": {
            "step": failed_step["step"],
            "task_id": failed_step.get("task_id"),
            "terminal_outcome": failed_step["terminal_outcome"],
            "error_type": failed_step["error_type"],
            "message": failed_step.get("message"),
            "capsule_dir": failed_step.get("capsule_dir"),
            "task_spec": failed_workflow_step.get("task_spec"),
        },
        "repository": {
            "root": str(repository),
            "head": current["head"],
            "worktree_clean": True,
        },
    }


def _attempt_record(
    attempt: int,
    workflow: dict[str, Any],
    result: dict[str, Any],
    exit_code: int,
) -> dict[str, Any]:
    return {
        "attempt": attempt,
        "workflow_id": workflow["workflow_id"],
        "workflow": workflow,
        "exit_code": exit_code,
        "result": result,
    }


def _agent_retry_result(
    attempts: list[dict[str, Any]],
    *,
    retry_performed: bool,
) -> dict[str, Any]:
    final_result = attempts[-1]["result"]
    return {
        "schema_version": 1,
        "record_type": "agent_controlled_retry_result",
        "retry_limit": CONTROLLED_RETRY_LIMIT,
        "retry_performed": retry_performed,
        "attempts_total": len(attempts),
        "workflow_success": final_result["workflow_success"],
        "terminal_outcome": final_result["terminal_outcome"],
        "attempts": attempts,
    }


def execute_agent_request_with_retry(
    request: dict[str, Any],
) -> tuple[dict[str, Any], int]:
    first_workflow = plan_agent_request(request)
    first_result, first_exit_code = run_workflow(first_workflow)
    attempts = [_attempt_record(1, first_workflow, first_result, first_exit_code)]

    failure_evidence = _controlled_retry_evidence(
        request,
        first_workflow,
        first_result,
        first_exit_code,
    )
    if failure_evidence is None:
        return _agent_retry_result(attempts, retry_performed=False), first_exit_code

    corrected_workflow = plan_agent_request(
        request,
        failure_evidence=failure_evidence,
    )
    corrected_result, corrected_exit_code = run_workflow(corrected_workflow)
    attempts.append(
        _attempt_record(
            2,
            corrected_workflow,
            corrected_result,
            corrected_exit_code,
        )
    )
    return _agent_retry_result(attempts, retry_performed=True), corrected_exit_code


def _error(category: str, exc: Exception) -> None:
    print(json.dumps({"schema_version": 1, "record_type": "agent_cli_error",
                      "error_category": category, "exception_type": type(exc).__name__,
                      "message": str(exc)}, sort_keys=True, separators=(",", ":")), file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("plan", "execute", "execute-retry"))
    parser.add_argument("json_input")
    args = parser.parse_args(argv)
    try:
        request = load_agent_request(args.json_input)
        if args.command == "execute-retry":
            result, exit_code = execute_agent_request_with_retry(request)
            print(json.dumps(result, sort_keys=True, separators=(",", ":")))
            return exit_code

        workflow = plan_agent_request(request)
        if args.command == "plan":
            print(json.dumps(workflow, sort_keys=True, separators=(",", ":")))
            return 0
        result, exit_code = run_workflow(workflow)
        print(json.dumps(result, sort_keys=True, separators=(",", ":")))
        return exit_code
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        WorkflowContractError,
        TaskSpecContractError,
        ProviderContractError,
    ) as exc:
        _error("invalid_input", exc)
        return EXIT_INVALID_INPUT
    except RepositoryBaselineError as exc:
        _error("policy_stop", exc)
        return EXIT_POLICY_STOP
    except ProviderGatewayError as exc:
        _error("provider_error", exc)
        return EXIT_EXECUTION_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
