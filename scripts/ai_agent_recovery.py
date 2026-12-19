#!/usr/bin/env python3
"""One explicit, evidence-bound continuation of a failed agent run."""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, TextIO

from ai_agent_loop import (
    AgentProposalError,
    RUN_EVIDENCE_TYPE,
    _context_package,
    _command_referenced_paths,
    _confirmation_reader,
    _render_error,
    _render_guided_preview,
    _render_result,
    _result,
    _workflow_targets,
    persist_run_evidence,
)
from ai_agent_runner import plan_agent_request
from ai_proposal_approval import build_approval, build_preview
from ai_provider_gateway import ProviderGateway, ProviderGatewayError
from ai_task_runner import (
    RepositoryBaselineError,
    TaskSpecContractError,
    capture_repository_baseline,
    capture_worktree_changed_paths,
)
from ai_workflow_runner import (
    EXIT_EXECUTION_ERROR,
    EXIT_INVALID_INPUT,
    EXIT_POLICY_STOP,
    WorkflowContractError,
    run_workflow,
    validate_workflow,
)


class RecoveryEvidenceError(ValueError):
    """Prior run evidence cannot authorize one bounded continuation."""


def load_recovery_evidence(reference: str, repository: Path) -> dict[str, Any]:
    path = Path(reference).expanduser().resolve()
    if not path.is_file():
        raise RecoveryEvidenceError(f"RUN_REFERENCE_NOT_FOUND: {path}")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RecoveryEvidenceError(f"MALFORMED_RUN_EVIDENCE: {exc}") from exc
    expected = {
        "schema_version", "record_type", "repository_root", "repository_head",
        "provider_used", "workflow", "execution", "agent_result", "exit_code", "lineage",
        "artifact_digest",
    }
    if not isinstance(value, dict) or set(value) != expected:
        raise RecoveryEvidenceError("MALFORMED_RUN_EVIDENCE: fields do not match the contract.")
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise RecoveryEvidenceError("MALFORMED_RUN_EVIDENCE: unsupported schema version.")
    if value["record_type"] != RUN_EVIDENCE_TYPE:
        raise RecoveryEvidenceError("MALFORMED_RUN_EVIDENCE: unsupported record type.")
    supplied_digest = value["artifact_digest"]
    digest_payload = dict(value)
    digest_payload.pop("artifact_digest")
    expected_digest = hashlib.sha256(
        json.dumps(
            digest_payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
    ).hexdigest()
    if supplied_digest != expected_digest:
        raise RecoveryEvidenceError("MALFORMED_RUN_EVIDENCE: artifact digest mismatch.")
    if Path(value["repository_root"]).resolve() != repository:
        raise RecoveryEvidenceError("REPOSITORY_MISMATCH: run evidence belongs to another repository.")
    validate_workflow(value["workflow"])
    baseline = capture_repository_baseline(repository)
    if baseline["head"] != value["repository_head"]:
        raise RecoveryEvidenceError("REPOSITORY_MISMATCH: live HEAD differs from the original run.")
    execution = value["execution"]
    result = value["agent_result"]
    if not isinstance(execution, dict) or not isinstance(result, dict):
        raise RecoveryEvidenceError("MALFORMED_RUN_EVIDENCE: result records must be objects.")
    if execution.get("workflow_success") or result.get("success"):
        raise RecoveryEvidenceError("NOTHING_TO_RECOVER: the referenced run completed successfully.")
    steps = result.get("steps")
    if not isinstance(steps, list) or not steps:
        raise RecoveryEvidenceError("MALFORMED_RUN_EVIDENCE: ordered step results are required.")
    recovery_steps = [step for step in steps if step.get("acceptance") != "PASS"]
    if not recovery_steps:
        raise RecoveryEvidenceError("NOTHING_TO_RECOVER: no failed or not-run scope exists.")
    changed = sorted(execution.get("changed_files", []))
    if capture_worktree_changed_paths(repository) != changed:
        raise RecoveryEvidenceError(
            "UNRELATED_WORKTREE_CHANGES: live changes differ from the exact prior run evidence."
        )
    tracked = set(
        subprocess.run(
            ["git", "ls-files", "-z"], cwd=repository, text=True,
            capture_output=True, check=True,
        ).stdout.split("\0")
    )
    if any(step.get("target_file") not in tracked for step in recovery_steps):
        raise RecoveryEvidenceError("RECOVERY_TARGET_UNTRACKED: a referenced target is no longer tracked.")
    value["reference"] = str(path)
    value["recovery_steps"] = recovery_steps
    value["completed_steps"] = [step for step in steps if step.get("acceptance") == "PASS"]
    value["expected_status_short"] = baseline["status_short"]
    value["expected_changed_paths"] = changed
    return value


def _render_original(evidence: dict[str, Any]) -> str:
    lines = [
        "== Original failed run ==",
        f"run_reference={evidence['reference']}",
        f"workflow_id={evidence['workflow']['workflow_id']}",
    ]
    for step in evidence["agent_result"]["steps"]:
        lines.append(
            f"step[{step['step']}]={step['acceptance']} task={step['task_id']} "
            f"target={step['target_file']} proof={step['capsule_dir'] or 'none'}"
        )
        if step.get("stop_reason"):
            lines.append(f"step[{step['step']}].reason={step['stop_reason']}")
    return "\n".join(lines)


def continue_run(
    reference: str, correction: str, *, repository: Path,
    confirmation_reader: Callable[[], str], output: TextIO,
    gateway: ProviderGateway | None = None,
    workflow_runner: Callable[..., tuple[dict[str, Any], int]] = run_workflow,
) -> tuple[dict[str, Any], int]:
    correction = correction.strip()
    if not correction:
        raise RecoveryEvidenceError("EMPTY_CORRECTION: correction text must not be empty.")
    repository = repository.expanduser().resolve()
    evidence = load_recovery_evidence(reference, repository)
    targets = [step["target_file"] for step in evidence["recovery_steps"]]
    support_paths = _command_referenced_paths(repository, correction)
    package = _context_package(
        repository, targets + [path for path in support_paths if path not in targets]
    )
    prior = {
        "original_goal": evidence["workflow"]["goal"],
        "original_workflow_id": evidence["workflow"]["workflow_id"],
        "completed": evidence["completed_steps"],
        "failed_or_not_run": evidence["recovery_steps"],
        "correction": correction,
    }
    request = {
        "objective": correction,
        "repository": str(repository),
        "provider": evidence["provider_used"],
        "constraints": [
            f"Return exactly {len(targets)} ordered correction steps for: " + ", ".join(targets) + ".",
            "Do not repeat these completed targets: "
            + ", ".join(step["target_file"] for step in evidence["completed_steps"]),
            json.dumps(prior, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
            json.dumps(package, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        ],
    }
    workflow_id = f"{evidence['workflow']['workflow_id']}-FOLLOWUP"
    try:
        workflow = plan_agent_request(
            request, gateway=gateway,
            expected_status_short=evidence["expected_status_short"],
            expected_changed_paths=evidence["expected_changed_paths"],
            workflow_id=workflow_id,
        )
    except WorkflowContractError as exc:
        raise AgentProposalError(str(exc)) from exc
    if _workflow_targets(workflow) != targets:
        raise AgentProposalError(
            f"PROPOSAL_TARGET_MISMATCH: expected recovery targets {targets}, "
            f"received {_workflow_targets(workflow)}."
        )
    preview = build_preview(workflow, expected_status_short=evidence["expected_status_short"])
    print(_render_original(evidence), file=output)
    print(f"correction={correction}", file=output)
    print(_render_guided_preview(request["provider"], correction, workflow, preview), file=output)
    print("Execute this exact follow-up? Type yes to continue: ", end="", file=output)
    output.flush()
    if confirmation_reader().strip().casefold() != "yes":
        result = _result(
            goal=correction, provider=request["provider"], workflow=workflow,
            outcome="USER_REJECTED", success=False,
            failure_reason="Explicit follow-up confirmation was not granted.",
        )
        return result, 1
    build_approval(
        preview, preview["artifact_digest"],
        expected_status_short=evidence["expected_status_short"],
    )
    execution, exit_code = workflow_runner(
        workflow, expected_status_short=evidence["expected_status_short"],
        expected_changed_paths=evidence["expected_changed_paths"],
    )
    result = _result(
        goal=correction, provider=request["provider"], workflow=workflow,
        outcome=execution["terminal_outcome"], success=execution["workflow_success"],
        failure_reason=None if execution["workflow_success"] else execution["terminal_outcome"],
        execution=execution,
    )
    result["preserved_prior_files"] = [
        step["target_file"] for step in evidence["completed_steps"]
    ]
    result["files_changed"] = [
        target for target in targets if target in execution.get("changed_files", [])
    ]
    lineage = {
        "original_run_reference": evidence["reference"],
        "original_workflow_id": evidence["workflow"]["workflow_id"],
        "failed_task_ids": [step["task_id"] for step in evidence["recovery_steps"] if step["acceptance"] == "FAIL"],
        "completed_task_ids": [step["task_id"] for step in evidence["completed_steps"]],
        "not_run_task_ids": [step["task_id"] for step in evidence["recovery_steps"] if step["acceptance"] == "NOT_RUN"],
        "correction": correction,
    }
    persist_run_evidence(
        repository, request["provider"], workflow, execution, result, exit_code,
        lineage=lineage,
    )
    return result, exit_code


def _read_correction(value: str) -> str:
    if value != "-":
        return value
    line = sys.stdin.readline()
    if not line:
        raise RecoveryEvidenceError("EMPTY_CORRECTION: stdin input must not be empty.")
    return line.rstrip("\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("run_reference")
    parser.add_argument("correction")
    args = parser.parse_args(argv)
    try:
        result, exit_code = continue_run(
            args.run_reference, _read_correction(args.correction), repository=Path.cwd(),
            confirmation_reader=_confirmation_reader(args.correction == "-"), output=sys.stdout,
        )
        print("== Follow-up result ==")
        print(f"original_run_reference={args.run_reference}")
        print(_render_result(result))
        return exit_code
    except (RecoveryEvidenceError, AgentProposalError, WorkflowContractError, TaskSpecContractError, ValueError) as exc:
        category = "proposal_error" if isinstance(exc, AgentProposalError) else "recovery_error"
        print(_render_error(category, str(exc), "from-run-evidence"), file=sys.stderr)
        return EXIT_INVALID_INPUT
    except RepositoryBaselineError as exc:
        print(_render_error("policy_stop", str(exc), "from-run-evidence"), file=sys.stderr)
        return EXIT_POLICY_STOP
    except ProviderGatewayError as exc:
        print(_render_error("provider_error", str(exc), "from-run-evidence"), file=sys.stderr)
        return EXIT_EXECUTION_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
