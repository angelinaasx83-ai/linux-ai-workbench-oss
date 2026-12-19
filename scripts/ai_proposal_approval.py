#!/usr/bin/env python3
"""Deterministic read-only preview and approval evidence for bounded workflows."""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

from ai_policy_registry import registered_risk_class
from ai_task_runner import RepositoryBaselineError, capture_repository_baseline
from ai_workflow_runner import WorkflowContractError, validate_workflow


SCHEMA_VERSION = 1
PREVIEW_RECORD_TYPE = "bounded_proposal_preview"
APPROVAL_RECORD_TYPE = "bounded_proposal_approval"
MAX_HUMAN_PREVIEW_BYTES = 16 * 1024
MAX_ARTIFACT_BYTES = 64 * 1024
CLIP_LIMIT = 160
HEX_DIGEST_LENGTH = 64
DIGEST_PLACEHOLDER = "<canonical-preview-digest>"

PREVIEW_KEYS = {
    "schema_version", "record_type", "workflow_id", "workflow_digest",
    "workflow", "repository_baseline", "ordered_scope", "operations",
    "risk", "human_preview", "execution_policy", "artifact_digest",
}
BASELINE_KEYS = {"repository_root", "created_from_head", "branch", "clean", "status_short"}
SCOPE_KEYS = {
    "step", "task_id", "target_path", "operation_type", "verify_proof",
    "edit_summary",
}
SUMMARY_KEYS = {
    "old_text_length", "old_text_sha256", "old_text_preview",
    "new_text_length", "new_text_sha256", "new_text_preview",
}
RISK_KEYS = {"level", "factors", "deterministic_classification_performed"}
PREVIEW_POLICY = {
    "preview_only": True,
    "approval_required": True,
    "approval_granted": False,
    "auto_execute": False,
    "execution_performed": False,
}
APPROVAL_POLICY = {
    "approval_evidence_only": True,
    "exact_scope_only": True,
    "auto_execute": False,
    "execution_performed": False,
    "currently_consumed_by_executor": False,
}


class ProposalApprovalError(ValueError):
    """Raised when preview or approval evidence fails closed."""


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _exact_keys(value: Any, expected: set[str], name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProposalApprovalError(f"{name} must be an object.")
    if set(value) != expected:
        missing = sorted(expected - set(value))
        extra = sorted(set(value) - expected)
        raise ProposalApprovalError(
            f"{name} fields do not match contract; missing={missing}; extra={extra}."
        )
    return value


def _validate_version(value: Any) -> None:
    if type(value) is not int or value != SCHEMA_VERSION:
        raise ProposalApprovalError("Unsupported schema_version.")


def _validate_digest(value: Any, name: str) -> None:
    if (
        not isinstance(value, str)
        or len(value) != HEX_DIGEST_LENGTH
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise ProposalApprovalError(f"{name} must be a lowercase SHA-256 digest.")


def _validate_canonical_workflow(workflow: Any) -> dict[str, Any]:
    """Enforce exact JSON integers, then delegate all canonical validation."""
    if not isinstance(workflow, dict):
        raise WorkflowContractError("Workflow JSON top level must be an object.")
    if type(workflow.get("schema_version")) is not int:
        raise WorkflowContractError("Workflow schema_version must be an integer.")
    steps = workflow.get("steps")
    if isinstance(steps, list):
        for index, step in enumerate(steps, start=1):
            if isinstance(step, dict) and isinstance(step.get("task_spec"), dict):
                if type(step["task_spec"].get("schema_version")) is not int:
                    raise WorkflowContractError(
                        f"Workflow step {index} TaskSpec schema_version must be an integer."
                    )
    validate_workflow(workflow)
    return workflow


def _branch(repository_root: Path) -> str:
    import subprocess

    result = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
        cwd=repository_root, text=True, capture_output=True, check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        raise RepositoryBaselineError("Unable to read current Git branch.")
    return result.stdout.strip()


def _validated_live_baseline(
    workflow: dict[str, Any], *, expected_status_short: str = ""
) -> dict[str, Any]:
    repository = workflow["steps"][0]["task_spec"]["repository"]
    root = Path(repository["root"]).expanduser().resolve()
    baseline = capture_repository_baseline(root)
    if baseline["head"] != repository["created_from_head"]:
        raise RepositoryBaselineError(
            "REPO_DRIFT_DETECTED: workflow created_from_head does not match live HEAD."
        )
    if baseline["status_short"] != expected_status_short:
        raise RepositoryBaselineError(
            "DIRTY_REPOSITORY_BASELINE: proposal review status does not match the exact authorized baseline."
        )
    return {
        "repository_root": str(root),
        "created_from_head": baseline["head"],
        "branch": _branch(root),
        "clean": not bool(expected_status_short),
        "status_short": expected_status_short,
    }


def _clip(text: str) -> str:
    escaped = text.replace("\\", "\\\\").replace("\n", "\\n").replace("\r", "\\r")
    if len(escaped) <= CLIP_LIMIT:
        return escaped
    return escaped[:CLIP_LIMIT] + "...[clipped]"


def _edit_summary(edit: dict[str, Any]) -> dict[str, Any]:
    if edit["type"] == "exact_text_replace":
        old_text = edit["old_text"]
        new_text = edit["new_text"]
    elif edit["type"] == "create_text_file":
        # Preview summary only: content is the created file body.
        old_text = ""
        new_text = edit["content"]
    else:
        old_text = ""
        new_text = edit["patch"]
    return {
        "old_text_length": len(old_text),
        "old_text_sha256": hashlib.sha256(old_text.encode("utf-8")).hexdigest(),
        "old_text_preview": _clip(old_text),
        "new_text_length": len(new_text),
        "new_text_sha256": hashlib.sha256(new_text.encode("utf-8")).hexdigest(),
        "new_text_preview": _clip(new_text),
    }


def _ordered_scope(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "step": index,
            "task_id": step["task_spec"]["task_id"],
            "target_path": step["task_spec"]["target_file"],
            "operation_type": step["task_spec"]["edit"]["type"],
            "verify_proof": step["verify_proof"],
            "edit_summary": _edit_summary(step["task_spec"]["edit"]),
        }
        for index, step in enumerate(workflow["steps"], start=1)
    ]


def classify_risk(workflow: dict[str, Any]) -> dict[str, Any]:
    """Apply the explicit HIGH > MEDIUM > LOW deterministic risk table."""
    high: list[str] = []
    medium: list[str] = []
    targets = [step["task_spec"]["target_file"] for step in workflow["steps"]]
    for index, step in enumerate(workflow["steps"], start=1):
        task = step["task_spec"]
        target = task["target_file"]
        edit_type = task["edit"]["type"]
        if target == "ai":
            high.append(f"step {index}: targets top-level ai executable")
        if target.startswith("scripts/"):
            high.append(f"step {index}: targets scripts control surface")
        if target in {"AGENTS.md", "ROADMAP.md", "STATE.md"}:
            high.append(f"step {index}: targets canonical project Memory")
        if edit_type != "exact_text_replace":
            high.append(f"step {index}: mutation is broader than exact_text_replace")
        control_tokens = ("executor", "execution", "policy", "identity", "provider", "proof", "approval")
        identity_text = " ".join((target, task["goal"], task["task_id"])).lower()
        if any(token in identity_text for token in control_tokens):
            high.append(f"step {index}: TaskSpec identifies a protected control surface")
        if not step["verify_proof"]:
            medium.append(f"step {index}: proof verification disabled")
    if len(workflow["steps"]) > 1:
        medium.append("workflow contains more than one step")
    if len(set(targets)) > 1:
        medium.append("workflow affects more than one target")
    if high:
        level, factors = registered_risk_class("protected_or_broad_mutation"), high
    elif medium:
        level, factors = registered_risk_class("bounded_multi_scope_or_unverified"), medium
    else:
        level, factors = registered_risk_class("bounded_exact_text_replace_verified"), [
            "one exact_text_replace on one non-control target with proof verification enabled"
        ]
    return {
        "level": level,
        "factors": factors,
        "deterministic_classification_performed": True,
    }


def _render_preview(
    workflow: dict[str, Any], baseline: dict[str, Any], scope: list[dict[str, Any]],
    risk: dict[str, Any], preview_digest: str,
) -> str:
    lines = [
        "== Bounded proposal preview ==",
        f"workflow_id={workflow['workflow_id']}",
        f"workflow_digest={_digest(workflow)}",
        f"repository_root={baseline['repository_root']}",
        f"created_from_head={baseline['created_from_head']}",
        f"branch={baseline['branch']}",
        f"worktree_clean={str(baseline['clean']).lower()}",
        f"authorized_status={baseline['status_short']!r}",
    ]
    for item in scope:
        summary = item["edit_summary"]
        lines.extend([
            f"step[{item['step']}].task_id={item['task_id']}",
            f"step[{item['step']}].target={item['target_path']}",
            f"step[{item['step']}].operation={item['operation_type']}",
            f"step[{item['step']}].verify_proof={str(item['verify_proof']).lower()}",
            f"step[{item['step']}].old={summary['old_text_preview']!r} length={summary['old_text_length']} sha256={summary['old_text_sha256']}",
            f"step[{item['step']}].new={summary['new_text_preview']!r} length={summary['new_text_length']} sha256={summary['new_text_sha256']}",
        ])
    lines.append(f"risk_level={risk['level']}")
    lines.extend(f"risk_factor[{index}]={factor}" for index, factor in enumerate(risk["factors"], 1))
    lines.extend([
        f"preview_digest={preview_digest}",
        "proposal does not equal approval",
        "approval does not equal execution",
        "no execution has occurred",
    ])
    return "\n".join(lines)


def _preview_digest_payload(record: dict[str, Any]) -> dict[str, Any]:
    payload = {key: value for key, value in record.items() if key != "artifact_digest"}
    digest_line = f"preview_digest={record['artifact_digest']}"
    placeholder_line = f"preview_digest={DIGEST_PLACEHOLDER}"
    payload["human_preview"] = record["human_preview"].replace(
        digest_line, placeholder_line, 1
    )
    return payload


def build_preview(
    workflow: dict[str, Any], *, expected_status_short: str = ""
) -> dict[str, Any]:
    _validate_canonical_workflow(workflow)
    baseline = _validated_live_baseline(workflow, expected_status_short=expected_status_short)
    scope = _ordered_scope(workflow)
    risk = classify_risk(workflow)
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_type": PREVIEW_RECORD_TYPE,
        "workflow_id": workflow["workflow_id"],
        "workflow_digest": _digest(workflow),
        "workflow": workflow,
        "repository_baseline": baseline,
        "ordered_scope": scope,
        "operations": scope,
        "risk": risk,
        "human_preview": "",
        "execution_policy": dict(PREVIEW_POLICY),
        "artifact_digest": DIGEST_PLACEHOLDER,
    }
    record["human_preview"] = _render_preview(
        workflow, baseline, scope, risk, DIGEST_PLACEHOLDER
    )
    record["artifact_digest"] = _digest(_preview_digest_payload(record))
    record["human_preview"] = _render_preview(
        workflow, baseline, scope, risk, record["artifact_digest"]
    )
    validate_preview(record, check_live=False)
    return record


def validate_preview(record: Any, *, check_live: bool = True) -> dict[str, Any]:
    preview = _exact_keys(record, PREVIEW_KEYS, "preview")
    _validate_version(preview["schema_version"])
    if preview["record_type"] != PREVIEW_RECORD_TYPE:
        raise ProposalApprovalError("Unsupported preview record_type.")
    _validate_canonical_workflow(preview["workflow"])
    if preview["workflow_id"] != preview["workflow"]["workflow_id"]:
        raise ProposalApprovalError("Preview workflow_id mismatch.")
    if preview["workflow_digest"] != _digest(preview["workflow"]):
        raise ProposalApprovalError("Preview workflow digest mismatch.")
    _validate_digest(preview["workflow_digest"], "workflow_digest")
    baseline = _exact_keys(preview["repository_baseline"], BASELINE_KEYS, "repository_baseline")
    if type(baseline["clean"]) is not bool or not isinstance(baseline["status_short"], str):
        raise ProposalApprovalError("Preview baseline cleanliness fields are malformed.")
    if baseline["clean"] != (not bool(baseline["status_short"])):
        raise ProposalApprovalError("Preview baseline cleanliness does not match status.")
    expected_scope = _ordered_scope(preview["workflow"])
    if preview["ordered_scope"] != expected_scope or preview["operations"] != expected_scope:
        raise ProposalApprovalError("Preview ordered operation scope was tampered.")
    for item in expected_scope:
        _exact_keys(item, SCOPE_KEYS, "scope item")
        _exact_keys(item["edit_summary"], SUMMARY_KEYS, "edit_summary")
    risk = _exact_keys(preview["risk"], RISK_KEYS, "risk")
    if risk != classify_risk(preview["workflow"]):
        raise ProposalApprovalError("Preview risk classification was tampered.")
    if preview["execution_policy"] != PREVIEW_POLICY:
        raise ProposalApprovalError("Preview execution policy mismatch.")
    _validate_digest(preview["artifact_digest"], "artifact_digest")
    if preview["artifact_digest"] != _digest(_preview_digest_payload(preview)):
        raise ProposalApprovalError("Preview artifact digest mismatch.")
    expected_text = _render_preview(
        preview["workflow"], baseline, expected_scope, risk, preview["artifact_digest"]
    )
    if preview["human_preview"] != expected_text:
        raise ProposalApprovalError("Preview human-readable projection was tampered.")
    if len(preview["human_preview"].encode("utf-8")) > MAX_HUMAN_PREVIEW_BYTES:
        raise ProposalApprovalError("Human-readable preview exceeds budget.")
    if len(_canonical_bytes(preview)) > MAX_ARTIFACT_BYTES:
        raise ProposalApprovalError("Preview artifact exceeds budget.")
    if check_live and baseline != _validated_live_baseline(
        preview["workflow"], expected_status_short=baseline["status_short"]
    ):
        raise RepositoryBaselineError("REPO_DRIFT_DETECTED: preview repository baseline changed.")
    return preview


def _build_operation_approval(
    preview: dict[str, Any],
    confirmation_digest: str,
    *,
    expected_status_short: str | None = None,
) -> dict[str, Any]:
    """Approve a bounded operation preview using the existing approval record.

    Lazy-imports the operation binding helper so workflow-only approval stays
    independent of the operations coordinator. Produces the same
    ``bounded_proposal_approval`` record type, digest algorithm, and exit
    behavior as classic workflow approval.
    """
    from ai_bounded_operations import (  # local import avoids hard cycles at module load
        prepare_operation_approval_binding,
        BoundedOperationError,
        BoundedOperationPolicyError,
    )
    from ai_task_runner import RepositoryBaselineError as _RepoBaselineError

    try:
        binding = prepare_operation_approval_binding(preview)
    except BoundedOperationPolicyError as exc:
        raise ProposalApprovalError(str(exc)) from exc
    except BoundedOperationError as exc:
        raise ProposalApprovalError(str(exc)) from exc
    except _RepoBaselineError as exc:
        # Preserve repository-drift semantics for callers of build_approval.
        raise
    if (
        expected_status_short is not None
        and binding["repository_baseline"].get("status_short") != expected_status_short
    ):
        raise ProposalApprovalError(
            "Approval expected status does not match preview baseline."
        )
    if confirmation_digest != binding["artifact_digest"]:
        raise ProposalApprovalError(
            "Approval confirmation digest does not match preview."
        )
    record = {
        "schema_version": SCHEMA_VERSION,
        "record_type": APPROVAL_RECORD_TYPE,
        "decision": "approved",
        "actor_type": "human",
        "preview_digest": binding["artifact_digest"],
        "workflow_digest": binding["operation_plan_digest"],
        "workflow_id": binding["operation_id"],
        "repository_baseline": binding["repository_baseline"],
        "approved_ordered_scope": binding["ordered_scope"],
        "approved_risk": binding["risk"],
        "execution_policy": dict(APPROVAL_POLICY),
    }
    record["artifact_digest"] = _digest(record)
    if len(_canonical_bytes(record)) > MAX_ARTIFACT_BYTES:
        raise ProposalApprovalError("Approval artifact exceeds budget.")
    return record


def build_approval(
    preview: dict[str, Any], confirmation_digest: str, *,
    expected_status_short: str | None = None,
) -> dict[str, Any]:
    if (
        isinstance(preview, dict)
        and preview.get("record_type") == "workbench_bounded_operation_preview"
    ):
        return _build_operation_approval(
            preview,
            confirmation_digest,
            expected_status_short=expected_status_short,
        )
    if expected_status_short is not None and preview.get("repository_baseline", {}).get("status_short") != expected_status_short:
        raise ProposalApprovalError("Approval expected status does not match preview baseline.")
    validated = validate_preview(preview, check_live=True)
    if confirmation_digest != validated["artifact_digest"]:
        raise ProposalApprovalError("Approval confirmation digest does not match preview.")
    record = {
        "schema_version": SCHEMA_VERSION,
        "record_type": APPROVAL_RECORD_TYPE,
        "decision": "approved",
        "actor_type": "human",
        "preview_digest": validated["artifact_digest"],
        "workflow_digest": validated["workflow_digest"],
        "workflow_id": validated["workflow_id"],
        "repository_baseline": validated["repository_baseline"],
        "approved_ordered_scope": validated["ordered_scope"],
        "approved_risk": validated["risk"],
        "execution_policy": dict(APPROVAL_POLICY),
    }
    record["artifact_digest"] = _digest(record)
    if len(_canonical_bytes(record)) > MAX_ARTIFACT_BYTES:
        raise ProposalApprovalError("Approval artifact exceeds budget.")
    return record


def _load_json(path_value: str) -> Any:
    if path_value == "-":
        text = sys.stdin.read()
        if not text.strip():
            raise ProposalApprovalError("stdin input must not be empty.")
        return json.loads(text)
    with Path(path_value).expanduser().resolve().open("r", encoding="utf-8") as source:
        return json.load(source)


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if (len(args) == 2 and args[0] == "preview"):
        command, input_value = args
        confirmation = None
    elif len(args) == 3 and args[0] == "approve":
        command, input_value, confirmation = args
    else:
        print("ERROR: usage: ai_proposal_approval.py {preview <workflow.json|->|approve <preview.json|-> <digest>}", file=sys.stderr)
        return 2
    try:
        source = _load_json(input_value)
        if command == "preview":
            if not isinstance(source, dict):
                raise WorkflowContractError("Workflow JSON top level must be an object.")
            output = build_preview(source)
        else:
            output = build_approval(source, confirmation or "")
    except (OSError, UnicodeError, json.JSONDecodeError, WorkflowContractError,
            ProposalApprovalError, RepositoryBaselineError, ValueError) as exc:
        print(json.dumps({
            "schema_version": 1, "record_type": "proposal_approval_cli_error",
            "error_category": "policy_stop" if isinstance(exc, RepositoryBaselineError) else "invalid_input",
            "exception_type": type(exc).__name__, "message": str(exc),
        }, sort_keys=True, separators=(",", ":")), file=sys.stderr)
        return 3 if isinstance(exc, RepositoryBaselineError) else 2
    print(_canonical_bytes(output).decode("utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
