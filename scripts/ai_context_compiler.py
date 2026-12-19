#!/usr/bin/env python3
"""Compile deterministic full-rehydrate context for one Fusion projection."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

from ai_coding_agent_runtime import MAX_PROMPT_BYTES, _digest as runtime_digest
from ai_relevant_context import ContextInputError, ContextPolicyStop, build_package
from ai_role_workflow import _builder_output_schema, _seed_paths_for_goal
from ai_sessions import _digest as session_digest
from ai_task_runner import capture_repository_baseline
from project_memory import ACTIVE_FILES, build_context, git_facts


SCHEMA_VERSION = 1
RECORD_TYPE = "fusion_context_manifest"
RELATIONS = {"initial", "continuation", "correction", "rehydrate"}
LAYER_ORDER = {"project": 0, "session": 1, "workflow": 2, "provider": 3}
MANIFEST_FIELDS = {
    "schema_version",
    "record_type",
    "compilation_id",
    "session_id",
    "baseline_sha",
    "included_sources",
    "excluded_sources",
    "truncated_sources",
    "source_digests",
    "canonical_layers",
    "provider_projection",
    "canonical_digest",
    "projection_digest",
    "parent",
    "artifact_digest",
}
INCLUDED_FIELDS = {"layer", "identifier", "reason", "bytes", "lines"}
EXCLUDED_FIELDS = {"layer", "identifier", "reason"}
TRUNCATED_FIELDS = {
    "layer",
    "identifier",
    "omitted_bytes",
    "omitted_lines",
    "omitted_characters",
    "reason",
}
PARENT_FIELDS = {"compilation_id", "canonical_digest", "relation"}


class FusionContextError(ValueError):
    """Malformed context input, manifest, or unavailable canonical source."""


class FusionContextPolicyStop(RuntimeError):
    """Baseline drift or stale-source stop while compiling Fusion context."""


def _canonical(value: Any) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise FusionContextError("Context must contain canonical JSON data.") from exc


def _sha_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _sha_text(value: str) -> str:
    return _sha_bytes(value.encode("utf-8"))


def _line_count(value: str) -> int:
    return len(value.splitlines())


def _branch(root: Path) -> str:
    completed = subprocess.run(
        ["git", "-C", str(root), "branch", "--show-current"],
        text=True,
        capture_output=True,
        check=False,
    )
    branch = completed.stdout.strip()
    if completed.returncode != 0 or not branch:
        raise FusionContextPolicyStop("BASELINE_DRIFT: Git branch is unavailable.")
    return branch


def derive_seed_paths(root: Path, goal: str, allowed_scope: list[str]) -> tuple[list[str], list[str]]:
    """Prefer existing approved paths, then reuse the existing goal seed logic."""
    seeds: list[str] = []
    absent: list[str] = []
    for path in allowed_scope:
        candidate = root / path
        if candidate.exists() and not candidate.is_symlink():
            seeds.append(path)
        else:
            absent.append(path)
    try:
        goal_seeds = _seed_paths_for_goal(root, goal)
    except Exception as exc:
        raise FusionContextError(f"Unable to derive existing goal seeds: {exc}") from exc
    for path in goal_seeds:
        if path not in seeds:
            seeds.append(path)
        if len(seeds) == 8:
            break
    if not seeds:
        raise FusionContextError("No usable relevant-context seed paths are available.")
    return seeds[:8], absent


def _session_facts(
    contract: dict[str, Any], progress: dict[str, Any], feedback_packet: dict[str, Any] | None
) -> list[str]:
    satisfied = list(progress.get("satisfied_criteria", []))
    unsatisfied = list(progress.get("unsatisfied_criteria", []))
    counters = progress.get("counters", {})
    facts = [
        f"Goal: {contract['goal']}",
        "Approved scope: " + ", ".join(contract["allowed_scope"]),
        "Satisfied criteria: " + (", ".join(satisfied) if satisfied else "none"),
        "Unsatisfied criteria: " + (", ".join(unsatisfied) if unsatisfied else "none"),
        "Counters: " + ", ".join(f"{key}={counters.get(key, 0)}" for key in sorted(counters)),
        f"Prior stop: {progress.get('stop_reason') or 'none'}",
        f"Prior outcome: {progress.get('last_outcome') or 'none'}",
        "Feedback digest: "
        + (feedback_packet["packet_digest"] if feedback_packet is not None else "none"),
    ]
    return [fact[:240] for fact in facts[:8]]


def _source_item(layer: str, identifier: str, reason: str, content: str) -> dict[str, Any]:
    return {
        "layer": layer,
        "identifier": identifier,
        "reason": reason,
        "bytes": len(content.encode("utf-8")),
        "lines": _line_count(content),
    }


def _source_sort(item: dict[str, Any]) -> tuple[int, bytes]:
    return (LAYER_ORDER[item["layer"]], item["identifier"].encode("utf-8"))


def _parent_value(
    relation: str,
    parent_manifest: dict[str, Any] | None,
) -> dict[str, Any]:
    if relation not in RELATIONS:
        raise FusionContextError("Invalid context parent relation.")
    if relation == "initial":
        if parent_manifest is not None:
            raise FusionContextError("Initial context cannot declare a parent manifest.")
        return {"compilation_id": None, "canonical_digest": None, "relation": relation}
    if parent_manifest is None:
        raise FusionContextError("Non-initial context requires a parent manifest.")
    validate_context_manifest(parent_manifest)
    return {
        "compilation_id": parent_manifest["compilation_id"],
        "canonical_digest": parent_manifest["canonical_digest"],
        "relation": relation,
    }


def compile_task_context(
    *,
    repository_root: Path,
    session_id: str,
    compilation_id: str,
    contract: dict[str, Any],
    progress: dict[str, Any],
    expected_status_short: str,
    relation: str,
    parent_manifest: dict[str, Any] | None = None,
    feedback_projection: str | None = None,
    feedback_packet: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compose project, Fusion-session, relevant-context, and provider layers."""
    root = repository_root.expanduser().resolve()
    baseline = capture_repository_baseline(root)
    branch = _branch(root)
    if (
        baseline["head"] != contract["baseline"]["head"]
        or branch != contract["baseline"]["branch"]
        or baseline["status_short"] != expected_status_short
    ):
        raise FusionContextPolicyStop("BASELINE_DRIFT: live repository facts changed.")

    facts = git_facts(root)
    if any(value == "UNAVAILABLE" for value in facts.values()):
        raise FusionContextPolicyStop("BASELINE_DRIFT: required Git facts are unavailable.")
    try:
        memory_context = build_context(root)
    except Exception as exc:
        raise FusionContextError(f"Project Memory context is unavailable: {exc}") from exc

    seeds, absent_scope = derive_seed_paths(root, contract["goal"], contract["allowed_scope"])
    try:
        package = build_package(
            {
                "schema_version": 1,
                "record_type": "relevant_context_request",
                "repository_root": str(root),
                "seed_paths": seeds,
            }
        )
    except ContextInputError as exc:
        raise FusionContextError(f"Relevant context input failed: {exc}") from exc
    except ContextPolicyStop as exc:
        raise FusionContextPolicyStop(f"STALE_CONTEXT: {exc}") from exc
    if package["repository"]["head"] != contract["baseline"]["head"]:
        raise FusionContextPolicyStop("BASELINE_DRIFT: relevant context has a stale HEAD.")

    session_facts = _session_facts(contract, progress, feedback_packet)
    canonical_layers = {
        "project": {
            "memory_context": memory_context,
            "baseline": {
                "root": str(root),
                "head": baseline["head"],
                "branch": branch,
                "status_short": baseline["status_short"],
                "git_facts": facts,
            },
        },
        "session": {"facts": session_facts},
        "workflow": {"seed_paths": seeds, "package": package},
    }
    canonical_digest = runtime_digest(canonical_layers)
    prompt_parts = [
        "You are the proposal-only coding contributor for a Linux AI Workbench Fusion session.",
        "Return only schema-compliant JSON with 1-3 bounded workflow steps.",
        "Do not mutate, execute, approve, commit, push, or expand the approved scope.",
        "Each edit must use the existing flat provider edit schema.",
        "CANONICAL_CONTEXT_DIGEST: " + canonical_digest,
        "CANONICAL_CONTEXT:",
        _canonical(canonical_layers),
    ]
    if feedback_projection is not None:
        prompt_parts.extend(["FACTUAL_FEEDBACK:", feedback_projection])
    provider_projection = "\n".join(prompt_parts)
    if len(provider_projection.encode("utf-8")) > MAX_PROMPT_BYTES:
        raise FusionContextError("Provider projection exceeds MAX_PROMPT_BYTES.")

    included_sources: list[dict[str, Any]] = []
    excluded_sources: list[dict[str, Any]] = []
    truncated_sources: list[dict[str, Any]] = []
    source_digests: dict[str, str] = {}

    for name in ACTIVE_FILES:
        content = (root / name).read_text(encoding="utf-8")
        identifier = f"project:{name}"
        included_sources.append(_source_item("project", identifier, "memory_required", content))
        source_digests[identifier] = _sha_text(content)
    git_identifier = "project:git_facts"
    git_content = _canonical(facts)
    included_sources.append(_source_item("project", git_identifier, "memory_required", git_content))
    source_digests[git_identifier] = _sha_text(git_content)
    for index, fact in enumerate(session_facts, 1):
        identifier = f"session:fact:{index:02d}"
        reason = "prior_failure" if index >= 6 else "unsatisfied_criterion"
        included_sources.append(_source_item("session", identifier, reason, fact))
        source_digests[identifier] = _sha_text(fact)
    for path in absent_scope:
        excluded_sources.append(
            {"layer": "workflow", "identifier": f"workflow:{path}", "reason": "not_present"}
        )
    for item in package["included"]:
        identifier = f"workflow:{item['path']}"
        reason = "companion_test" if item["source"] == "companion_test" else "allowed_scope"
        included_sources.append(_source_item("workflow", identifier, reason, item["content"]))
        source_digests[identifier] = _sha_bytes((root / item["path"]).read_bytes())
    for item in package["excluded"]:
        excluded_sources.append(
            {
                "layer": "workflow",
                "identifier": f"workflow:{item['path']}",
                "reason": item["reason"],
            }
        )
    for item in package["truncated"]:
        truncated_sources.append(
            {
                "layer": "workflow",
                "identifier": f"workflow:{item['path']}",
                "omitted_bytes": item["omitted_bytes"],
                "omitted_lines": item["omitted_lines"],
                "omitted_characters": item["omitted_characters"],
                "reason": item["reason"],
            }
        )
    provider_identifier = "provider:projection"
    included_sources.append(
        _source_item("provider", provider_identifier, "full_rehydrate", provider_projection)
    )
    source_digests[provider_identifier] = _sha_text(provider_projection)
    included_sources.sort(key=_source_sort)
    excluded_sources.sort(key=_source_sort)
    truncated_sources.sort(key=_source_sort)

    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_type": RECORD_TYPE,
        "compilation_id": compilation_id,
        "session_id": session_id,
        "baseline_sha": baseline["head"],
        "included_sources": included_sources,
        "excluded_sources": excluded_sources,
        "truncated_sources": truncated_sources,
        "source_digests": dict(sorted(source_digests.items())),
        "canonical_layers": canonical_layers,
        "provider_projection": provider_projection,
        "canonical_digest": canonical_digest,
        "projection_digest": runtime_digest(provider_projection),
        "parent": _parent_value(relation, parent_manifest),
        "artifact_digest": "",
    }
    manifest["artifact_digest"] = session_digest(manifest)
    return validate_context_manifest(manifest)


def validate_context_manifest(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != MANIFEST_FIELDS:
        raise FusionContextError(
            "Context manifest fields must be exactly: "
            + ", ".join(sorted(MANIFEST_FIELDS))
            + "."
        )
    if value["schema_version"] != SCHEMA_VERSION or value["record_type"] != RECORD_TYPE:
        raise FusionContextError("Unsupported context manifest contract.")
    for field in ("compilation_id", "session_id"):
        if not isinstance(value[field], str) or not value[field]:
            raise FusionContextError(f"{field} must be non-empty.")
    if not isinstance(value["baseline_sha"], str) or len(value["baseline_sha"]) != 40:
        raise FusionContextError("baseline_sha must be a full Git SHA.")
    for items, expected, label in (
        (value["included_sources"], INCLUDED_FIELDS, "included source"),
        (value["excluded_sources"], EXCLUDED_FIELDS, "excluded source"),
        (value["truncated_sources"], TRUNCATED_FIELDS, "truncated source"),
    ):
        if not isinstance(items, list) or any(
            not isinstance(item, dict) or set(item) != expected for item in items
        ):
            raise FusionContextError(f"Malformed {label} accounting.")
        if items != sorted(items, key=_source_sort):
            raise FusionContextError(f"{label} accounting must be deterministic.")
    identifiers = [item["identifier"] for item in value["included_sources"]]
    if len(identifiers) != len(set(identifiers)):
        raise FusionContextError("Included source identifiers must be unique.")
    if set(value["source_digests"]) != set(identifiers):
        raise FusionContextError("Every included source requires exactly one source digest.")
    parent = value["parent"]
    if not isinstance(parent, dict) or set(parent) != PARENT_FIELDS:
        raise FusionContextError("Malformed context parent lineage.")
    if parent["relation"] not in RELATIONS:
        raise FusionContextError("Invalid context parent relation.")
    if value["canonical_digest"] != runtime_digest(value["canonical_layers"]):
        raise FusionContextError("Canonical context digest mismatch.")
    if value["projection_digest"] != runtime_digest(value["provider_projection"]):
        raise FusionContextError("Provider projection digest mismatch.")
    if value["artifact_digest"] != session_digest(value):
        raise FusionContextError("Context manifest artifact digest mismatch.")
    return json.loads(_canonical(value))


def validate_live_sources(
    repository_root: Path,
    manifest: dict[str, Any],
    *,
    expected_changed_paths: set[str] | None = None,
) -> None:
    """Detect source changes after compilation and before provider/execution activity."""
    validated = validate_context_manifest(manifest)
    root = repository_root.resolve()
    current_facts = git_facts(root)
    expected_changes = expected_changed_paths or set()
    for identifier, expected in validated["source_digests"].items():
        if identifier.startswith("project:") and identifier != "project:git_facts":
            name = identifier.split(":", 1)[1]
            path = root / name
            actual = _sha_bytes(path.read_bytes()) if path.is_file() else None
        elif identifier == "project:git_facts":
            if expected_changes:
                continue
            actual = _sha_text(_canonical(current_facts))
        elif identifier.startswith("workflow:"):
            relative = identifier.split(":", 1)[1]
            if relative in expected_changes:
                continue
            path = root / relative
            actual = _sha_bytes(path.read_bytes()) if path.is_file() else None
        elif identifier == "provider:projection":
            actual = _sha_text(validated["provider_projection"])
        else:
            continue
        if actual != expected:
            raise FusionContextPolicyStop(f"STALE_CONTEXT: source changed: {identifier}")


def builder_output_schema() -> dict[str, Any]:
    """Return the existing Codex-compatible bounded workflow proposal schema."""
    return _builder_output_schema()
