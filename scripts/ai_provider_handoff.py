#!/usr/bin/env python3
"""P16.2C: deterministic grounded cross-model handoff packet foundation.

Builds and validates a machine-readable handoff packet that transfers accepted
task context and evidence from one model/provider to the provider selected by
P16.2B capability routing.

This module never invokes a provider, never executes TaskSpec/Workflow/Fusion,
and never mutates repository files. Provider authority remains proposal-only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any

from ai_coding_agent_runtime import RUNTIME_CONFIGURATION
from ai_provider_routing import (
    CAPABILITY_ROUTE_DECISION_TYPE,
    ProviderRoutingError,
    validate_capability_route_decision,
)


SCHEMA_VERSION = 1
HANDOFF_REQUEST_TYPE = "cross_model_handoff_request"
HANDOFF_PACKET_TYPE = "cross_model_handoff_packet"
PACKET_STATUS_READY = "READY"

IDENTITY_FIELDS = {
    "provider_id",
    "display_name",
    "runtime_kind",
    "runtime_version",
    "model_id",
}
CRITERION_FIELDS = {"criterion_id", "description"}
CONTEXT_REFERENCE_FIELDS = {
    "kind",
    "compilation_id",
    "canonical_digest",
    "artifact_digest",
    "baseline_sha",
}
FEEDBACK_REFERENCE_FIELDS = {
    "record_type",
    "packet_digest",
    "artifact_digest",
}
REQUEST_REQUIRED_FIELDS = {
    "schema_version",
    "record_type",
    "source_provider",
    "routing_decision",
    "repository_root",
    "repository_head",
    "goal",
    "required_acceptance_criteria",
}
REQUEST_OPTIONAL_FIELDS = {
    "target_provider",
    "task_context",
    "context_manifest",
    "context_manifest_digest",
    "context_manifest_reference",
    "feedback_packet",
    "feedback_references",
    "allowed_scope",
}
PACKET_FIELDS = {
    "schema_version",
    "record_type",
    "packet_status",
    "source_provider",
    "target_provider",
    "routing_decision",
    "routing_decision_digest",
    "routing_evidence_digest",
    "repository_root",
    "repository_head",
    "goal",
    "required_acceptance_criteria",
    "task_context",
    "context_manifest_reference",
    "context_digest",
    "feedback_references",
    "allowed_scope",
    "authority",
    "creation",
    "source_digest",
    "context_input_digest",
    "routing_digest",
    "request_digest",
    "packet_digest",
}
HANDOFF_AUTHORITY = {
    "mode": "context_evidence_transfer_only",
    "mutation_authorized": False,
    "execution_authorized": False,
    "provider_invocation_authorized": False,
    "workflow_execution_authorized": False,
    "taskspec_execution_authorized": False,
    "fusion_execution_authorized": False,
    "approval_expansion_authorized": False,
    "provider_output_authority": "proposal_only",
}
CREATION_METADATA = {
    "mode": "deterministic_offline",
    "schema_version": 1,
    "wall_clock_used": False,
}
FORBIDDEN_KEYS = frozenset(
    {
        "confidence",
        "cost",
        "token_use",
        "tokens",
        "usage",
        "quality_score",
        "security_rating",
        "security_assessment",
        "risk_score",
        "latency_estimate",
        "price",
    }
)

MAX_GOAL_CHARS = 1024
MAX_CRITERIA = 8
MAX_CRITERION_ID_CHARS = 64
MAX_CRITERION_DESCRIPTION_CHARS = 256
MAX_ALLOWED_SCOPE = 8
MAX_TASK_CONTEXT_CHARS = 8192
MAX_TASK_CONTEXT_FACTS = 32
MAX_FACT_CHARS = 512
MAX_FEEDBACK_REFERENCES = 8
MAX_PACKET_BYTES = 64 * 1024

_IDENTIFIER = re.compile(r"\A[a-z][a-z0-9_.-]*\Z")
_HEX_DIGEST = re.compile(r"\A[0-9a-f]{64}\Z")
_GIT_HEAD = re.compile(r"\A[0-9a-f]{40,64}\Z")
_CRITERION_ID = re.compile(r"\A[A-Z][A-Z0-9_-]{0,62}\Z")


class ProviderHandoffError(ValueError):
    """Malformed, ungrounded, or authority-violating handoff input."""


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise ProviderHandoffError("Handoff data must contain canonical JSON values.") from exc


def _canonical_digest(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise ProviderHandoffError(f"Duplicate JSON field is not allowed: {key}.")
        value[key] = item
    return value


def _reject_forbidden(value: Any, path: str = "value") -> None:
    if isinstance(value, dict):
        for key, item in value.items():
            if key in FORBIDDEN_KEYS:
                raise ProviderHandoffError(f"Forbidden invented field at {path}.{key}.")
            _reject_forbidden(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _reject_forbidden(item, f"{path}[{index}]")


def _hex_digest(value: Any, label: str) -> str:
    if not isinstance(value, str) or _HEX_DIGEST.fullmatch(value) is None:
        raise ProviderHandoffError(f"{label} must be a lowercase SHA-256 digest.")
    return value


def _bounded_text(value: Any, *, label: str, maximum: int) -> str:
    if not isinstance(value, str) or not value or len(value) > maximum:
        raise ProviderHandoffError(
            f"{label} must be a non-empty string of at most {maximum} characters."
        )
    if "\0" in value:
        raise ProviderHandoffError(f"{label} must not contain NUL.")
    return value


def _allowed_path(value: Any) -> str:
    if not isinstance(value, str) or not value or "\0" in value or "\\" in value:
        raise ProviderHandoffError("allowed_scope entries must be safe relative paths.")
    path = PurePosixPath(value)
    if path.is_absolute() or path.as_posix() != value or any(
        part in {"", ".", ".."} for part in value.split("/")
    ):
        raise ProviderHandoffError("allowed_scope entries must be canonical relative paths.")
    return value


def _repository_head(repository: Path) -> str:
    completed = subprocess.run(
        ["git", "-C", str(repository), "rev-parse", "HEAD"],
        check=False,
        capture_output=True,
        text=True,
    )
    if completed.returncode != 0:
        raise ProviderHandoffError("repository_baseline_unavailable")
    head = completed.stdout.strip()
    if _GIT_HEAD.fullmatch(head) is None:
        raise ProviderHandoffError("repository_baseline_unavailable")
    return head


def validate_provider_identity(value: Any, *, label: str = "provider identity") -> dict[str, Any]:
    """Validate one provider/runtime/model identity object."""
    if not isinstance(value, dict) or set(value) != IDENTITY_FIELDS:
        raise ProviderHandoffError(f"{label} fields are invalid.")
    provider_id = value["provider_id"]
    if not isinstance(provider_id, str) or _IDENTIFIER.fullmatch(provider_id) is None:
        raise ProviderHandoffError(f"{label} provider_id must be a canonical identifier.")
    configuration = RUNTIME_CONFIGURATION.get(provider_id)
    if configuration is None:
        raise ProviderHandoffError(f"unknown_provider:{provider_id}")
    if value["runtime_kind"] != configuration["runtime_kind"]:
        raise ProviderHandoffError("provider_identity_mismatch")
    if not isinstance(value["display_name"], str) or not value["display_name"]:
        raise ProviderHandoffError(f"{label} display_name must be non-empty.")
    for field in ("runtime_version", "model_id"):
        field_value = value[field]
        if field_value is not None and (
            not isinstance(field_value, str) or not field_value
        ):
            raise ProviderHandoffError(f"{label} {field} must be null or non-empty.")
    return {
        "provider_id": provider_id,
        "display_name": value["display_name"],
        "runtime_kind": value["runtime_kind"],
        "runtime_version": value["runtime_version"],
        "model_id": value["model_id"],
    }


def _identity_from_routing(
    decision: dict[str, Any],
    provider_id: str,
    *,
    label: str,
) -> dict[str, Any]:
    for item in decision["provider_runtime_identities"]:
        if item["provider_id"] == provider_id:
            return validate_provider_identity(item, label=label)
    raise ProviderHandoffError(
        f"{label} is missing from routing provider_runtime_identities; no fallback is permitted."
    )


def _validate_acceptance_criteria(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list) or not value or len(value) > MAX_CRITERIA:
        raise ProviderHandoffError(
            f"required_acceptance_criteria must contain 1-{MAX_CRITERIA} items."
        )
    seen: set[str] = set()
    result: list[dict[str, str]] = []
    for index, item in enumerate(value):
        if not isinstance(item, dict) or set(item) != CRITERION_FIELDS:
            raise ProviderHandoffError(
                f"required_acceptance_criteria[{index}] fields are invalid."
            )
        criterion_id = item["criterion_id"]
        if (
            not isinstance(criterion_id, str)
            or _CRITERION_ID.fullmatch(criterion_id) is None
            or len(criterion_id) > MAX_CRITERION_ID_CHARS
        ):
            raise ProviderHandoffError(
                f"required_acceptance_criteria[{index}].criterion_id is invalid."
            )
        if criterion_id in seen:
            raise ProviderHandoffError("required_acceptance_criteria IDs must be unique.")
        seen.add(criterion_id)
        description = _bounded_text(
            item["description"],
            label=f"required_acceptance_criteria[{index}].description",
            maximum=MAX_CRITERION_DESCRIPTION_CHARS,
        )
        result.append({"criterion_id": criterion_id, "description": description})
    return result


def _validate_task_context(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProviderHandoffError("task_context must be an object.")
    allowed = {"text", "facts"}
    keys = set(value)
    if not keys or not keys <= allowed:
        raise ProviderHandoffError("task_context fields are invalid.")
    result: dict[str, Any] = {}
    if "text" in value:
        text = _bounded_text(
            value["text"],
            label="task_context.text",
            maximum=MAX_TASK_CONTEXT_CHARS,
        )
        result["text"] = text
    if "facts" in value:
        facts = value["facts"]
        if (
            not isinstance(facts, list)
            or not facts
            or len(facts) > MAX_TASK_CONTEXT_FACTS
            or any(
                not isinstance(item, str)
                or not item
                or len(item) > MAX_FACT_CHARS
                or "\0" in item
                for item in facts
            )
        ):
            raise ProviderHandoffError("task_context.facts must be a bounded non-empty string list.")
        result["facts"] = list(facts)
    encoded = _canonical_json(result)
    if len(encoded.encode("utf-8")) > MAX_TASK_CONTEXT_CHARS:
        raise ProviderHandoffError("task_context exceeds the bounded character budget.")
    return result


def _validate_context_manifest_reference(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != CONTEXT_REFERENCE_FIELDS:
        raise ProviderHandoffError("context_manifest_reference fields are invalid.")
    if value["kind"] != "fusion_context_manifest":
        raise ProviderHandoffError("context_manifest_reference.kind is unsupported.")
    compilation_id = _bounded_text(
        value["compilation_id"],
        label="context_manifest_reference.compilation_id",
        maximum=128,
    )
    canonical_digest = _hex_digest(
        value["canonical_digest"], "context_manifest_reference.canonical_digest"
    )
    artifact_digest = _hex_digest(
        value["artifact_digest"], "context_manifest_reference.artifact_digest"
    )
    baseline_sha = value["baseline_sha"]
    if not isinstance(baseline_sha, str) or _GIT_HEAD.fullmatch(baseline_sha) is None:
        raise ProviderHandoffError(
            "context_manifest_reference.baseline_sha must be a lowercase Git object ID."
        )
    return {
        "kind": "fusion_context_manifest",
        "compilation_id": compilation_id,
        "canonical_digest": canonical_digest,
        "artifact_digest": artifact_digest,
        "baseline_sha": baseline_sha,
    }


def _validate_feedback_reference(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or set(value) != FEEDBACK_REFERENCE_FIELDS:
        raise ProviderHandoffError("feedback_references item fields are invalid.")
    if value["record_type"] != "fusion_feedback_packet":
        raise ProviderHandoffError("feedback_references record_type is unsupported.")
    return {
        "record_type": "fusion_feedback_packet",
        "packet_digest": _hex_digest(value["packet_digest"], "feedback packet_digest"),
        "artifact_digest": _hex_digest(
            value["artifact_digest"], "feedback artifact_digest"
        ),
    }


def _validate_context_manifest(
    value: Any,
    *,
    repository_head: str,
    claimed_digest: str | None = None,
) -> dict[str, Any]:
    from ai_context_compiler import FusionContextError, validate_context_manifest

    try:
        manifest = validate_context_manifest(value)
    except FusionContextError as exc:
        raise ProviderHandoffError(f"invalid_context_manifest:{exc}") from exc
    if manifest["baseline_sha"] != repository_head:
        raise ProviderHandoffError("context_manifest_baseline_mismatch")
    if claimed_digest is not None:
        actual = _canonical_digest(manifest)
        if actual != claimed_digest:
            raise ProviderHandoffError("context_manifest_digest_mismatch")
    return manifest


def _validate_feedback_packet(value: Any) -> dict[str, Any]:
    from ai_fusion_feedback import FusionFeedbackError, validate_feedback_packet

    try:
        return validate_feedback_packet(value)
    except FusionFeedbackError as exc:
        raise ProviderHandoffError(f"invalid_feedback_evidence:{exc}") from exc


def validate_handoff_request(value: Any) -> dict[str, Any]:
    """Validate the versioned grounded cross-model handoff request envelope."""
    if not isinstance(value, dict):
        raise ProviderHandoffError("Handoff request must be an object.")
    _reject_forbidden(value, "request")
    keys = set(value)
    allowed = REQUEST_REQUIRED_FIELDS | REQUEST_OPTIONAL_FIELDS
    if not REQUEST_REQUIRED_FIELDS <= keys or not keys <= allowed:
        raise ProviderHandoffError("Handoff request fields are invalid or incomplete.")
    if value["schema_version"] != SCHEMA_VERSION or value["record_type"] != HANDOFF_REQUEST_TYPE:
        raise ProviderHandoffError("Unsupported handoff request contract.")

    source = validate_provider_identity(value["source_provider"], label="source_provider")
    try:
        routing_decision = validate_capability_route_decision(value["routing_decision"])
    except ProviderRoutingError as exc:
        raise ProviderHandoffError(f"malformed_routing_result:{exc}") from exc
    if routing_decision["record_type"] != CAPABILITY_ROUTE_DECISION_TYPE:
        raise ProviderHandoffError("malformed_routing_result:unsupported record type")
    if routing_decision["decision_outcome"] != "SELECTED":
        raise ProviderHandoffError("no_selected_provider")
    selected = routing_decision["selected_provider"]
    if not isinstance(selected, str) or not selected:
        raise ProviderHandoffError("no_selected_provider")
    target = _identity_from_routing(
        routing_decision,
        selected,
        label="target_provider",
    )
    if "target_provider" in value:
        claimed_target = validate_provider_identity(
            value["target_provider"], label="target_provider"
        )
        if claimed_target != target:
            raise ProviderHandoffError("target_mismatch")
    if source["provider_id"] == target["provider_id"]:
        raise ProviderHandoffError("source_equals_target")
    for item in routing_decision["provider_runtime_identities"]:
        if item["provider_id"] == source["provider_id"] and item != source:
            raise ProviderHandoffError("provider_identity_mismatch")

    root = value["repository_root"]
    if not isinstance(root, str) or not root or not Path(root).is_absolute():
        raise ProviderHandoffError("repository_root must be an absolute path.")
    repository = Path(root).resolve()
    if not repository.is_dir():
        raise ProviderHandoffError("repository_root_unavailable")
    head = value["repository_head"]
    if not isinstance(head, str) or _GIT_HEAD.fullmatch(head) is None:
        raise ProviderHandoffError("repository_head must be a lowercase Git object ID.")
    live_head = _repository_head(repository)
    if live_head != head:
        raise ProviderHandoffError("stale_repository_baseline")

    goal = _bounded_text(value["goal"], label="goal", maximum=MAX_GOAL_CHARS)
    criteria = _validate_acceptance_criteria(value["required_acceptance_criteria"])

    has_task_context = "task_context" in value
    has_manifest = "context_manifest" in value
    has_reference = "context_manifest_reference" in value
    if sum(bool(flag) for flag in (has_task_context, has_manifest, has_reference)) != 1:
        raise ProviderHandoffError(
            "Exactly one of task_context, context_manifest, or "
            "context_manifest_reference is required."
        )

    if "context_manifest_digest" in value and not has_manifest:
        raise ProviderHandoffError(
            "context_manifest_digest requires an embedded context_manifest."
        )

    task_context: dict[str, Any] | None = None
    context_reference: dict[str, Any] | None = None
    context_digest: str
    if has_task_context:
        task_context = _validate_task_context(value["task_context"])
        context_digest = _canonical_digest(task_context)
    elif has_manifest:
        claimed = None
        if "context_manifest_digest" in value:
            claimed = _hex_digest(
                value["context_manifest_digest"], "context_manifest_digest"
            )
        manifest = _validate_context_manifest(
            value["context_manifest"],
            repository_head=head,
            claimed_digest=claimed,
        )
        context_reference = {
            "kind": "fusion_context_manifest",
            "compilation_id": manifest["compilation_id"],
            "canonical_digest": manifest["canonical_digest"],
            "artifact_digest": manifest["artifact_digest"],
            "baseline_sha": manifest["baseline_sha"],
        }
        context_digest = manifest["canonical_digest"]
    else:
        context_reference = _validate_context_manifest_reference(
            value["context_manifest_reference"]
        )
        if context_reference["baseline_sha"] != head:
            raise ProviderHandoffError("context_manifest_baseline_mismatch")
        context_digest = context_reference["canonical_digest"]

    feedback_references: list[dict[str, str]] = []
    if "feedback_packet" in value:
        packet = _validate_feedback_packet(value["feedback_packet"])
        feedback_references.append(
            {
                "record_type": "fusion_feedback_packet",
                "packet_digest": packet["packet_digest"],
                "artifact_digest": packet["artifact_digest"],
            }
        )
    if "feedback_references" in value:
        refs = value["feedback_references"]
        if not isinstance(refs, list) or len(refs) > MAX_FEEDBACK_REFERENCES:
            raise ProviderHandoffError(
                f"feedback_references must contain at most {MAX_FEEDBACK_REFERENCES} items."
            )
        for item in refs:
            feedback_references.append(_validate_feedback_reference(item))
    # Stable unique order by packet_digest.
    unique_refs: dict[str, dict[str, str]] = {}
    for item in feedback_references:
        prior = unique_refs.get(item["packet_digest"])
        if prior is not None and prior != item:
            raise ProviderHandoffError("feedback_references contain conflicting digests.")
        unique_refs[item["packet_digest"]] = item
    feedback_references = [
        unique_refs[key] for key in sorted(unique_refs)
    ]

    allowed_scope: list[str] = []
    if "allowed_scope" in value:
        scope = value["allowed_scope"]
        if not isinstance(scope, list) or len(scope) > MAX_ALLOWED_SCOPE:
            raise ProviderHandoffError(
                f"allowed_scope must contain at most {MAX_ALLOWED_SCOPE} paths."
            )
        allowed_scope = sorted({_allowed_path(item) for item in scope})
        if len(allowed_scope) != len(scope):
            raise ProviderHandoffError("allowed_scope must be unique.")

    normalized: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_type": HANDOFF_REQUEST_TYPE,
        "source_provider": source,
        "target_provider": target,
        "routing_decision": routing_decision,
        "repository_root": str(repository),
        "repository_head": head,
        "goal": goal,
        "required_acceptance_criteria": criteria,
        "task_context": task_context,
        "context_manifest_reference": context_reference,
        "context_digest": context_digest,
        "feedback_references": feedback_references,
        "allowed_scope": allowed_scope,
    }
    return normalized


def compute_handoff_request_digest(value: Any) -> str:
    """Digest the normalized request surface used to bind one packet."""
    if (
        isinstance(value, dict)
        and value.get("record_type") == HANDOFF_REQUEST_TYPE
        and "context_digest" in value
        and "target_provider" in value
        and set(value) >= {
            "schema_version",
            "record_type",
            "source_provider",
            "target_provider",
            "routing_decision",
            "repository_root",
            "repository_head",
            "goal",
            "required_acceptance_criteria",
            "task_context",
            "context_manifest_reference",
            "context_digest",
            "feedback_references",
            "allowed_scope",
        }
    ):
        request = value
    else:
        request = validate_handoff_request(value)
    facts = {
        key: request[key]
        for key in (
            "schema_version",
            "record_type",
            "source_provider",
            "target_provider",
            "routing_decision",
            "repository_root",
            "repository_head",
            "goal",
            "required_acceptance_criteria",
            "task_context",
            "context_manifest_reference",
            "context_digest",
            "feedback_references",
            "allowed_scope",
        )
    }
    return _canonical_digest(facts)


def _packet_fact_digest(packet: dict[str, Any]) -> str:
    facts = {
        key: value
        for key, value in packet.items()
        if key != "packet_digest"
    }
    return _canonical_digest(facts)


def validate_handoff_packet(value: Any) -> dict[str, Any]:
    """Validate one grounded cross-model handoff packet."""
    if not isinstance(value, dict) or set(value) != PACKET_FIELDS:
        raise ProviderHandoffError("Handoff packet fields are invalid or incomplete.")
    _reject_forbidden(value, "packet")
    if value["schema_version"] != SCHEMA_VERSION or value["record_type"] != HANDOFF_PACKET_TYPE:
        raise ProviderHandoffError("Unsupported handoff packet contract.")
    if value["packet_status"] != PACKET_STATUS_READY:
        raise ProviderHandoffError("Unsupported handoff packet status.")
    source = validate_provider_identity(value["source_provider"], label="source_provider")
    target = validate_provider_identity(value["target_provider"], label="target_provider")
    if source["provider_id"] == target["provider_id"]:
        raise ProviderHandoffError("source_equals_target")
    try:
        decision = validate_capability_route_decision(value["routing_decision"])
    except ProviderRoutingError as exc:
        raise ProviderHandoffError(f"malformed_routing_result:{exc}") from exc
    if decision["decision_outcome"] != "SELECTED":
        raise ProviderHandoffError("no_selected_provider")
    if decision["selected_provider"] != target["provider_id"]:
        raise ProviderHandoffError("target_mismatch")
    expected_target = _identity_from_routing(decision, target["provider_id"], label="target_provider")
    if expected_target != target:
        raise ProviderHandoffError("provider_identity_mismatch")
    if value["routing_decision_digest"] != decision["result_digest"]:
        raise ProviderHandoffError("routing_digest_mismatch")
    if value["routing_evidence_digest"] != decision["evidence_digest"]:
        raise ProviderHandoffError("routing_evidence_digest_mismatch")
    if value["routing_digest"] != decision["result_digest"]:
        raise ProviderHandoffError("routing_digest_mismatch")
    if value["authority"] != HANDOFF_AUTHORITY:
        raise ProviderHandoffError("Handoff authority must remain transfer-only and proposal-only.")
    if (
        value["authority"]["mutation_authorized"] is not False
        or value["authority"]["execution_authorized"] is not False
    ):
        raise ProviderHandoffError("Handoff authority flags must remain false.")
    if value["creation"] != CREATION_METADATA:
        raise ProviderHandoffError("Handoff creation metadata must remain deterministic.")
    for field in (
        "source_digest",
        "context_input_digest",
        "routing_digest",
        "request_digest",
        "packet_digest",
        "context_digest",
        "routing_decision_digest",
        "routing_evidence_digest",
    ):
        _hex_digest(value[field], field)
    if value["source_digest"] != _canonical_digest(source):
        raise ProviderHandoffError("source_digest mismatch.")
    if value["packet_digest"] != _packet_fact_digest(value):
        raise ProviderHandoffError("packet_digest mismatch.")
    encoded = _canonical_json(value)
    if len(encoded.encode("utf-8")) > MAX_PACKET_BYTES:
        raise ProviderHandoffError("Handoff packet exceeds the runtime-safe bound.")
    return json.loads(encoded)


def build_handoff_packet(value: Any) -> dict[str, Any]:
    """Build one grounded handoff packet from a validated request.

    Performs no provider probe/invocation, no TaskSpec/Workflow/Fusion
    execution, and no repository mutation.
    """
    request = validate_handoff_request(value)
    decision = request["routing_decision"]
    request_digest = _canonical_digest(
        {
            "schema_version": request["schema_version"],
            "record_type": request["record_type"],
            "source_provider": request["source_provider"],
            "target_provider": request["target_provider"],
            "routing_decision": decision,
            "repository_root": request["repository_root"],
            "repository_head": request["repository_head"],
            "goal": request["goal"],
            "required_acceptance_criteria": request["required_acceptance_criteria"],
            "task_context": request["task_context"],
            "context_manifest_reference": request["context_manifest_reference"],
            "context_digest": request["context_digest"],
            "feedback_references": request["feedback_references"],
            "allowed_scope": request["allowed_scope"],
        }
    )
    packet: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_type": HANDOFF_PACKET_TYPE,
        "packet_status": PACKET_STATUS_READY,
        "source_provider": request["source_provider"],
        "target_provider": request["target_provider"],
        "routing_decision": decision,
        "routing_decision_digest": decision["result_digest"],
        "routing_evidence_digest": decision["evidence_digest"],
        "repository_root": request["repository_root"],
        "repository_head": request["repository_head"],
        "goal": request["goal"],
        "required_acceptance_criteria": request["required_acceptance_criteria"],
        "task_context": request["task_context"],
        "context_manifest_reference": request["context_manifest_reference"],
        "context_digest": request["context_digest"],
        "feedback_references": request["feedback_references"],
        "allowed_scope": request["allowed_scope"],
        "authority": dict(HANDOFF_AUTHORITY),
        "creation": dict(CREATION_METADATA),
        "source_digest": _canonical_digest(request["source_provider"]),
        "context_input_digest": request["context_digest"],
        "routing_digest": decision["result_digest"],
        "request_digest": request_digest,
        "packet_digest": "0" * 64,
    }
    packet["packet_digest"] = _packet_fact_digest(packet)
    return validate_handoff_packet(packet)


def serialize_handoff_packet(value: Any) -> str:
    return _canonical_json(validate_handoff_packet(value))


def load_handoff_request(path_value: str) -> dict[str, Any]:
    """Load one handoff request from a path or stdin ('-')."""
    if path_value == "-":
        text = sys.stdin.read()
        if not text.strip():
            raise ProviderHandoffError("Handoff request stdin input must not be empty.")
        try:
            value = json.loads(text, object_pairs_hook=_reject_duplicates)
        except json.JSONDecodeError as exc:
            raise ProviderHandoffError(f"Handoff request JSON is invalid: {exc}") from exc
        return value

    path = Path(path_value).expanduser()
    if path.is_symlink():
        raise ProviderHandoffError(f"Handoff request path must not be a symlink: {path}.")
    resolved = path.resolve()
    if not resolved.is_file():
        raise ProviderHandoffError(f"Handoff request file not found: {resolved}.")
    try:
        with resolved.open("r", encoding="utf-8") as source:
            value = json.load(source, object_pairs_hook=_reject_duplicates)
    except json.JSONDecodeError as exc:
        raise ProviderHandoffError(f"Handoff request JSON is invalid: {exc}") from exc
    except OSError as exc:
        raise ProviderHandoffError(f"Cannot read handoff request: {exc}") from exc
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Build one grounded cross-model handoff packet from a routing decision "
            "and accepted task context. Does not invoke providers."
        )
    )
    parser.add_argument(
        "json_input",
        help="Handoff request JSON path, or '-' for stdin.",
    )
    args = parser.parse_args(argv)
    try:
        request = load_handoff_request(args.json_input)
        packet = build_handoff_packet(request)
        print(serialize_handoff_packet(packet))
        return 0
    except ProviderHandoffError as exc:
        print(
            json.dumps(
                {
                    "schema_version": 1,
                    "record_type": "cross_model_handoff_error",
                    "error_category": "invalid_input",
                    "exception_type": type(exc).__name__,
                    "message": str(exc),
                },
                sort_keys=True,
                separators=(",", ":"),
            ),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
