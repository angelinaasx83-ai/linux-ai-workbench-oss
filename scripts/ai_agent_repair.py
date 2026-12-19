#!/usr/bin/env python3
"""One evidence-driven, explicitly confirmed repair for a failed acceptance run."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Callable, TextIO

from ai_agent_loop import (
    AgentProposalError,
    _confirmation_reader,
    _render_error,
    _render_result,
)
from ai_agent_recovery import (
    RecoveryEvidenceError,
    continue_run,
    load_recovery_evidence,
)

MAX_FAILURE_STREAM_CHARS = 4_000


class RepairEvidenceError(RecoveryEvidenceError):
    """The prior run lacks usable acceptance failure evidence."""


def _bounded_text(value: str, limit: int = MAX_FAILURE_STREAM_CHARS) -> str:
    text = value.strip()
    if len(text) <= limit:
        return text
    head = min(1_000, limit // 3)
    tail = limit - head
    return (
        text[:head]
        + "\n...[truncated by Linux AI Workbench]...\n"
        + text[-tail:]
    )


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise RepairEvidenceError(
            f"ACCEPTANCE_EVIDENCE_READ_FAILED: {path}: {exc}"
        ) from exc


def _acceptance_failure_record(step: dict[str, Any]) -> dict[str, Any]:
    capsule_value = step.get("capsule_dir")
    if not isinstance(capsule_value, str) or not capsule_value:
        raise RepairEvidenceError(
            f"NO_ACCEPTANCE_FAILURE_EVIDENCE: failed task "
            f"{step.get('task_id')} has no capsule."
        )

    capsule = Path(capsule_value).expanduser().resolve()
    evidence_dir = capsule / "evidence"
    json_paths = sorted(evidence_dir.glob("acceptance-*.json"))
    stdout_paths = sorted(evidence_dir.glob("acceptance-*.stdout.txt"))
    stderr_paths = sorted(evidence_dir.glob("acceptance-*.stderr.txt"))

    if len(json_paths) != 1 or len(stdout_paths) != 1 or len(stderr_paths) != 1:
        raise RepairEvidenceError(
            "NO_ACCEPTANCE_FAILURE_EVIDENCE: expected exactly one acceptance "
            f"record, stdout and stderr under {evidence_dir}."
        )

    try:
        acceptance = json.loads(_read_text(json_paths[0]))
    except json.JSONDecodeError as exc:
        raise RepairEvidenceError(
            f"MALFORMED_ACCEPTANCE_EVIDENCE: {json_paths[0]}: {exc}"
        ) from exc

    if not isinstance(acceptance, dict):
        raise RepairEvidenceError(
            f"MALFORMED_ACCEPTANCE_EVIDENCE: {json_paths[0]} is not an object."
        )

    return {
        "task_id": step["task_id"],
        "target_file": step["target_file"],
        "stop_reason": step.get("stop_reason"),
        "capsule_dir": str(capsule),
        "acceptance_record": acceptance,
        "stdout": _bounded_text(_read_text(stdout_paths[0])),
        "stderr": _bounded_text(_read_text(stderr_paths[0])),
    }


def build_repair_correction(reference: str, repository: Path) -> str:
    repository = repository.expanduser().resolve()
    evidence = load_recovery_evidence(reference, repository)
    failed_steps = [
        step for step in evidence["recovery_steps"]
        if step.get("acceptance") == "FAIL"
    ]
    if not failed_steps:
        raise RepairEvidenceError(
            "NO_ACCEPTANCE_FAILURE_EVIDENCE: the referenced run has no failed "
            "acceptance step to repair automatically."
        )

    failures = [_acceptance_failure_record(step) for step in failed_steps]
    recovery_targets = [
        step["target_file"] for step in evidence["recovery_steps"]
    ]
    completed_targets = [
        step["target_file"] for step in evidence["completed_steps"]
    ]

    factual_evidence = json.dumps(
        failures,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return "\n".join([
        "Repair the failed or incomplete scope from this exact agent run.",
        f"Original goal: {evidence['workflow']['goal']}",
        "Required target order: " + ", ".join(recovery_targets),
        "Preserve completed targets: "
        + (", ".join(completed_targets) if completed_targets else "none"),
        "Use the factual acceptance stdout, stderr and record below to make "
        "the smallest bounded correction.",
        "Do not repeat already successful targets.",
        "Do not expand beyond the failed and NOT_RUN targets.",
        "Return one canonical bounded correction workflow.",
        f"Factual acceptance evidence: {factual_evidence}",
    ])


def repair_run(
    reference: str,
    *,
    repository: Path,
    confirmation_reader: Callable[[], str],
    output: TextIO,
    gateway: Any = None,
    continuation_runner: Callable[..., tuple[dict[str, Any], int]] = continue_run,
) -> tuple[dict[str, Any], int]:
    correction = build_repair_correction(reference, repository)
    evidence = load_recovery_evidence(reference, repository)
    failed_count = sum(
        1 for step in evidence["recovery_steps"]
        if step.get("acceptance") == "FAIL"
    )
    not_run_count = sum(
        1 for step in evidence["recovery_steps"]
        if step.get("acceptance") == "NOT_RUN"
    )
    print("== Automatic test-fix repair ==", file=output)
    print(f"source_run_reference={reference}", file=output)
    print(f"failed_steps={failed_count}", file=output)
    print(f"not_run_steps={not_run_count}", file=output)
    print("repair_limit=1", file=output)
    return continuation_runner(
        reference,
        correction,
        repository=repository,
        confirmation_reader=confirmation_reader,
        output=output,
        gateway=gateway,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("run_reference")
    args = parser.parse_args(argv)

    try:
        result, exit_code = repair_run(
            args.run_reference,
            repository=Path.cwd(),
            confirmation_reader=_confirmation_reader(False),
            output=sys.stdout,
        )
        print(f"original_run_reference={args.run_reference}")
        print("repair_mode=automatic_test_fix")
        print(_render_result(result))
        return exit_code
    except (RepairEvidenceError, RecoveryEvidenceError) as exc:
        print(
            _render_error("recovery_error", str(exc), "from-run-evidence"),
            file=sys.stderr,
        )
        return 2
    except AgentProposalError as exc:
        print(
            _render_error("proposal_error", str(exc), "from-run-evidence"),
            file=sys.stderr,
        )
        return 2
    except Exception as exc:
        if type(exc).__module__ == "ai_task_runner":
            category, exit_code = "policy_stop", 3
        else:
            category, exit_code = "provider_error", 4
        print(
            _render_error(category, str(exc), "from-run-evidence"),
            file=sys.stderr,
        )
        return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
