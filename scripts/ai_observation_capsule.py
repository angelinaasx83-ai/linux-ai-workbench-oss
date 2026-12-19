#!/usr/bin/env python3
"""Build one deterministic, read-only, provider-ready observation capsule."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any

from ai_analysis_result import (
    AnalysisResultContractError,
    validate_ai_analysis_result_contract,
    validate_analysis_source_linkage,
    validate_task_package_source_contract,
)
from ai_provider_gateway import default_provider_gateway
from ai_relevant_context import BUDGETS as CONTEXT_BUDGETS
from ai_task_package import validate_execution_record_contract
from ai_task_runner import (
    RepositoryBaselineError,
    RepositoryIdentityError,
    capture_repository_baseline,
)


SCHEMA_VERSION = 1
REQUEST_TYPE = "observation_capsule_request"
CAPSULE_TYPE = "provider_ready_observation_capsule"
HEX40 = re.compile(r"^[0-9a-f]{40}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")
IDENTIFIER = re.compile(r"^[a-z][a-z0-9_.-]*$")
SUPPORTED_RECORDS = {
    ("command_execution", 1),
    ("ai_command_execution_task", 3),
    ("ai_analysis_result", 2),
}
BUDGETS = {
    "max_request_bytes": 65536,
    "max_request_lines": 500,
    "max_request_characters": 32000,
    "max_objective_bytes": 8000,
    "max_objective_lines": 40,
    "max_objective_characters": 2000,
    "max_capability_characters": 128,
    "max_source_path_bytes": 240,
    "max_relevant_context_records": 1,
    "max_relevant_context_bytes": 262144,
    "max_relevant_context_lines": 2500,
    "max_relevant_context_characters": 64000,
    "max_requested_observations": 8,
    "max_observation_record_bytes": 65536,
    "max_observation_record_lines": 1000,
    "max_observation_record_characters": 32000,
    "max_included_observations": 8,
    "max_observation_bytes": 131072,
    "max_observation_lines": 2000,
    "max_observation_characters": 64000,
    "max_capsule_bytes": 393216,
    "max_capsule_lines": 5000,
    "max_capsule_characters": 128000,
}
POLICY = {
    "read_only": True,
    "provider_call_performed": False,
    "execution_allowed": False,
    "network_allowed": False,
    "git_write_allowed": False,
    "credentials_allowed": False,
    "fallback_allowed": False,
}


class ObservationInputError(ValueError):
    """Malformed or corrupt caller/source data (exit 2)."""


class ObservationPolicyStop(RuntimeError):
    """Repository, filesystem, drift, or hard-budget STOP (exit 3)."""


def _object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ObservationInputError(f"duplicate JSON field: {key}")
        result[key] = value
    return result


def _reject_constant(value: str) -> None:
    raise ObservationInputError(f"non-finite JSON value: {value}")


def _parse(data: bytes, label: str) -> Any:
    try:
        text = data.decode("utf-8")
        return json.loads(text, object_pairs_hook=_object, parse_constant=_reject_constant)
    except ObservationInputError:
        raise
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise ObservationInputError(f"malformed UTF-8 JSON in {label}: {exc}") from exc


def _canonical_bytes(value: Any) -> bytes:
    try:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeError) as exc:
        raise ObservationInputError("value is not finite canonical JSON") from exc


def _metrics(value: Any) -> dict[str, int]:
    strings: list[str] = []

    def visit(item: Any) -> None:
        if isinstance(item, str):
            strings.append(item)
        elif isinstance(item, list):
            for child in item:
                visit(child)
        elif isinstance(item, dict):
            for child in item.values():
                visit(child)

    visit(value)
    return {
        "bytes": len(_canonical_bytes(value)),
        "lines": 1 + sum(len(item.splitlines()) for item in strings),
        "characters": sum(len(item) for item in strings),
    }


def _require_exact(value: Any, fields: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        raise ObservationInputError(f"{label} fields must be exactly: {', '.join(sorted(fields))}")
    return value


def _path(value: Any, label: str = "source path") -> str:
    if not isinstance(value, str) or not value or "\0" in value or "\\" in value or value.startswith("/"):
        raise ObservationInputError(f"unsafe {label}")
    if PurePosixPath(value).as_posix() != value or any(part in {"", ".", ".."} for part in value.split("/")):
        raise ObservationInputError(f"non-canonical {label}")
    if len(value.encode("utf-8")) > BUDGETS["max_source_path_bytes"]:
        raise ObservationInputError(f"{label} exceeds path budget")
    return value


def _digest(value: Any, label: str) -> str:
    if not isinstance(value, str) or HEX64.fullmatch(value) is None:
        raise ObservationInputError(f"{label} must be 64 lowercase hexadecimal characters")
    return value


def _nonnegative_integer(value: Any, label: str) -> int:
    if type(value) is not int or value < 0:
        raise ObservationInputError(f"{label} must be a non-negative integer")
    return value


def _repository(value: Any) -> dict[str, Any]:
    value = _require_exact(value, {"root", "head", "branch", "status_short"}, "repository")
    root = value["root"]
    if not isinstance(root, str) or not root or not Path(root).is_absolute():
        raise ObservationInputError("repository.root must be absolute")
    if not isinstance(value["head"], str) or HEX40.fullmatch(value["head"]) is None:
        raise ObservationInputError("repository.head must be a full lowercase Git SHA")
    if not isinstance(value["branch"], str) or not value["branch"]:
        raise ObservationInputError("repository.branch must be non-empty")
    if not isinstance(value["status_short"], str):
        raise ObservationInputError("repository.status_short must be a string")
    return dict(value)


def validate_request(value: Any) -> dict[str, Any]:
    value = _require_exact(value, {
        "schema_version", "record_type", "objective", "repository",
        "relevant_context_package", "observations", "requested_provider_capability",
    }, "request")
    if type(value["schema_version"]) is not int or value["schema_version"] != 1:
        raise ObservationInputError("schema_version must equal 1")
    if value["record_type"] != REQUEST_TYPE:
        raise ObservationInputError(f"record_type must equal {REQUEST_TYPE}")
    objective = value["objective"]
    if not isinstance(objective, str) or not objective or "\0" in objective:
        raise ObservationInputError("objective must be a non-empty UTF-8 string")
    objective_metrics = {"bytes": len(objective.encode("utf-8")), "lines": len(objective.splitlines()), "characters": len(objective)}
    for name, limit in (("bytes", 8000), ("lines", 40), ("characters", 2000)):
        if objective_metrics[name] > limit:
            raise ObservationInputError(f"objective exceeds {name} budget")
    context = _require_exact(value["relevant_context_package"], {"path", "sha256"}, "relevant_context_package")
    context = {"path": _path(context["path"]), "sha256": _digest(context["sha256"], "context sha256")}
    observations = value["observations"]
    if not isinstance(observations, list):
        raise ObservationInputError("observations must be an array")
    if len(observations) > BUDGETS["max_requested_observations"]:
        raise ObservationPolicyStop("requested observation hard budget exceeded")
    normalized = []
    paths: set[str] = set()
    folded: set[str] = set()
    digests: set[str] = set()
    identities: set[tuple[str, int, str]] = set()
    for index, item in enumerate(observations):
        item = _require_exact(item, {"path", "sha256", "schema_version", "record_type"}, f"observations[{index}]")
        path = _path(item["path"])
        digest = _digest(item["sha256"], "observation sha256")
        if type(item["schema_version"]) is not int:
            raise ObservationInputError("observation schema_version must be an integer")
        identity = (item["record_type"], item["schema_version"], digest)
        if (item["record_type"], item["schema_version"]) not in SUPPORTED_RECORDS:
            raise ObservationInputError("unsupported observation identity")
        if path in paths or path.casefold() in folded or digest in digests or identity in identities:
            raise ObservationInputError("duplicate or conflicting observation source")
        paths.add(path); folded.add(path.casefold()); digests.add(digest); identities.add(identity)
        normalized.append({"path": path, "sha256": digest, "schema_version": item["schema_version"], "record_type": item["record_type"]})
    if context["path"] in paths or context["path"].casefold() in folded or context["sha256"] in digests:
        raise ObservationInputError("duplicate context/observation source linkage")
    capability = value["requested_provider_capability"]
    if not isinstance(capability, str) or len(capability) > 128 or not capability.isascii() or IDENTIFIER.fullmatch(capability) is None:
        raise ObservationInputError("invalid requested provider capability")
    request = {
        "schema_version": 1, "record_type": REQUEST_TYPE, "objective": objective,
        "repository": _repository(value["repository"]),
        "relevant_context_package": context, "observations": normalized,
        "requested_provider_capability": capability,
    }
    metrics = _metrics(request)
    if metrics["bytes"] > 65536 or metrics["lines"] > 500 or metrics["characters"] > 32000:
        raise ObservationPolicyStop("request hard budget exceeded")
    return request


def load_request(source_name: str) -> dict[str, Any]:
    try:
        if source_name == "-":
            data = sys.stdin.buffer.read(BUDGETS["max_request_bytes"] + 1)
        else:
            request_path = Path(source_name)
            if stat.S_ISLNK(request_path.lstat().st_mode):
                raise ObservationPolicyStop("symlink request input is forbidden")
            data = request_path.read_bytes()
    except ObservationPolicyStop:
        raise
    except OSError as exc:
        raise ObservationInputError(f"unable to read request: {exc}") from exc
    if len(data) > BUDGETS["max_request_bytes"]:
        raise ObservationPolicyStop("request file hard byte budget exceeded")
    return validate_request(_parse(data, "request"))


def _git_branch(root: Path) -> str:
    completed = subprocess.run(["git", "-C", str(root), "branch", "--show-current"], capture_output=True, check=False)
    if completed.returncode != 0:
        raise ObservationPolicyStop("unable to capture live Git branch")
    try:
        branch = completed.stdout.decode("utf-8").strip()
    except UnicodeError as exc:
        raise ObservationPolicyStop("Git branch is not UTF-8") from exc
    if not branch:
        raise ObservationPolicyStop("detached or empty Git branch")
    return branch


def _live_repository(declared: dict[str, Any]) -> tuple[Path, dict[str, Any]]:
    try:
        baseline = capture_repository_baseline(Path(declared["root"]))
    except (RepositoryIdentityError, RepositoryBaselineError) as exc:
        raise ObservationPolicyStop(str(exc)) from exc
    root = Path(baseline["repository_root"])
    live = {"root": str(root), "head": baseline["head"], "branch": _git_branch(root), "status_short": baseline["status_short"]}
    if live != declared:
        raise ObservationPolicyStop("declared repository does not match live canonical baseline")
    return root, live


def _read_source(root: Path, relative: str, maximum: int) -> bytes:
    current = root
    for component in relative.split("/"):
        current = current / component
        try:
            mode = current.lstat().st_mode
        except OSError as exc:
            raise ObservationPolicyStop(f"source is unreadable: {relative}") from exc
        if stat.S_ISLNK(mode):
            raise ObservationPolicyStop(f"symlink source/component is forbidden: {relative}")
    try:
        if not current.is_file() or current.resolve().relative_to(root) != PurePosixPath(relative):
            raise ObservationPolicyStop(f"source escapes repository: {relative}")
        with current.open("rb") as handle:
            before = os.fstat(handle.fileno())
            if before.st_size > maximum:
                raise ObservationPolicyStop(f"source hard byte budget exceeded: {relative}")
            data = handle.read(maximum + 1)
            after = os.fstat(handle.fileno())
        if len(data) > maximum or len(data) != before.st_size or (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns):
            raise ObservationPolicyStop(f"source changed during read: {relative}")
        return data
    except ObservationPolicyStop:
        raise
    except OSError as exc:
        raise ObservationPolicyStop(f"source is unreadable: {relative}") from exc


def _validate_context(package: Any, repository: dict[str, Any]) -> dict[str, Any]:
    package = _require_exact(package, {"schema_version", "record_type", "repository", "request", "budgets", "included", "excluded", "truncated", "totals"}, "P1.5 package")
    if package["schema_version"] != 1 or package["record_type"] != "relevant_context_package":
        raise ObservationInputError("unsupported P1.5 package identity")
    if package["repository"] != repository:
        raise ObservationInputError("P1.5 repository linkage mismatch")
    if package["budgets"] != CONTEXT_BUDGETS:
        raise ObservationInputError("P1.5 budget contract mismatch")
    request = package["request"]
    _require_exact(request, {"schema_version", "record_type", "repository_root", "seed_paths"}, "P1.5 request")
    if request["schema_version"] != 1 or request["record_type"] != "relevant_context_request" or request["repository_root"] != repository["root"]:
        raise ObservationInputError("P1.5 request linkage mismatch")
    if not isinstance(request["seed_paths"], list) or not 1 <= len(request["seed_paths"]) <= CONTEXT_BUDGETS["max_seed_paths"]:
        raise ObservationInputError("P1.5 seed path contract mismatch")
    seed_paths = [_path(item, "P1.5 seed path") for item in request["seed_paths"]]
    if len(set(seed_paths)) != len(seed_paths) or len({item.casefold() for item in seed_paths}) != len(seed_paths):
        raise ObservationInputError("P1.5 seed path collision")
    for name in ("included", "excluded", "truncated"):
        if not isinstance(package[name], list):
            raise ObservationInputError(f"P1.5 {name} must be an array")
        paths = [item.get("path") for item in package[name] if isinstance(item, dict)]
        if (len(paths) != len(package[name]) or
                any(not isinstance(path, str) for path in paths) or
                paths != sorted(paths, key=lambda item: item.encode("utf-8"))):
            raise ObservationInputError(f"P1.5 {name} ordering is invalid")
    for item in package["excluded"]:
        _require_exact(item, {"path", "source", "reason"}, "P1.5 exclusion")
        _path(item["path"], "P1.5 excluded path")
        if item["source"] not in {"seed", "companion_test"} or item["reason"] not in {"denied_path", "symlink", "binary", "non_utf8", "file_count_budget", "budget_exhausted"}:
            raise ObservationInputError("P1.5 exclusion evidence mismatch")
    for item in package["truncated"]:
        _require_exact(item, {"path", "source", "omitted_bytes", "omitted_lines", "omitted_characters", "reason"}, "P1.5 truncation")
        _path(item["path"], "P1.5 truncated path")
        for key in ("omitted_bytes", "omitted_lines", "omitted_characters"):
            _nonnegative_integer(item[key], f"P1.5 truncated {key}")
        if item["source"] not in {"seed", "companion_test"} or item["reason"] != "soft_budget":
            raise ObservationInputError("P1.5 truncation evidence mismatch")
    included = package["included"]
    if len(included) > CONTEXT_BUDGETS["max_included_files"]:
        raise ObservationInputError("P1.5 included file budget mismatch")
    bytes_used = lines = characters = 0
    for item in included:
        required = {"path", "source", "git_state", "content", "original_bytes", "included_bytes", "original_lines", "included_lines", "original_characters", "included_characters", "estimated_tokens", "truncated"}
        _require_exact(item, required, "P1.5 included item")
        _path(item["path"], "P1.5 included path")
        for key in ("original_bytes", "included_bytes", "original_lines", "included_lines",
                    "original_characters", "included_characters", "estimated_tokens"):
            _nonnegative_integer(item[key], f"P1.5 included {key}")
        if (item["original_bytes"] > CONTEXT_BUDGETS["max_read_bytes_per_candidate"] or
                item["original_lines"] > CONTEXT_BUDGETS["max_source_lines_inspected"] or
                item["original_characters"] > item["original_bytes"]):
            raise ObservationInputError("P1.5 original content metrics exceed canonical bounds")
        content = item["content"]
        if not isinstance(content, str) or item["included_bytes"] != len(content.encode("utf-8")) or item["included_lines"] != len(content.splitlines()) or item["included_characters"] != len(content):
            raise ObservationInputError("P1.5 included content metrics mismatch")
        if item["estimated_tokens"] != math.ceil(len(content) / 4) or type(item["truncated"]) is not bool:
            raise ObservationInputError("P1.5 included evidence mismatch")
        if item["original_bytes"] < item["included_bytes"] or item["original_lines"] < item["included_lines"] or item["original_characters"] < item["included_characters"]:
            raise ObservationInputError("P1.5 truncation metrics mismatch")
        bytes_used += item["included_bytes"]; lines += item["included_lines"]; characters += item["included_characters"]
    if bytes_used > 131072 or lines > 2000 or characters > 32000:
        raise ObservationInputError("P1.5 embedded content budget exceeded")
    total_fields = {
        "original_bytes", "original_lines", "original_characters", "included_bytes",
        "included_lines", "included_characters", "estimated_tokens", "candidate_count",
        "included_count", "excluded_count", "truncated_count",
    }
    totals = _require_exact(package["totals"], total_fields, "P1.5 totals")
    for key in total_fields:
        _nonnegative_integer(totals[key], f"P1.5 totals {key}")
    original_bytes = sum(item["original_bytes"] for item in included)
    original_lines = sum(item["original_lines"] for item in included)
    original_characters = sum(item["original_characters"] for item in included)
    if (totals["candidate_count"] != len(included) + len(package["excluded"]) or
            totals["included_count"] != len(included) or
            totals["excluded_count"] != len(package["excluded"]) or
            totals["truncated_count"] != len(package["truncated"]) or
            totals["original_bytes"] < original_bytes or
            totals["original_lines"] < original_lines or
            totals["original_characters"] < original_characters or
            totals["original_bytes"] > CONTEXT_BUDGETS["max_read_bytes_total"] or
            totals["original_lines"] > CONTEXT_BUDGETS["max_source_lines_inspected"] or
            totals["original_characters"] > totals["original_bytes"] or
            totals["candidate_count"] > CONTEXT_BUDGETS["max_discovered_candidates"] or
            totals["included_bytes"] != bytes_used or totals["included_lines"] != lines or
            totals["included_characters"] != characters or
            totals["estimated_tokens"] != math.ceil(characters / 4)):
        raise ObservationInputError("P1.5 totals mismatch")
    metrics = _metrics(package)
    if metrics["bytes"] > 262144 or metrics["lines"] > 2500 or metrics["characters"] > 64000:
        raise ObservationPolicyStop("relevant context hard budget exceeded")
    return package


def _validate_observation(record: Any, source: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(record, dict):
        raise ObservationInputError("observation record must be an object")
    actual_type = record.get("record_type", record.get("package_type"))
    if record.get("schema_version") != source["schema_version"] or actual_type != source["record_type"]:
        raise ObservationInputError("observation source identity mismatch")
    try:
        if actual_type == "command_execution":
            _require_exact(record, {"schema_version", "record_type", "command", "cwd", "started_at", "finished_at", "duration_ms", "exit_code", "stdout", "stderr", "execution_error", "execution_error_type", "git", "outcome", "execution_policy", "share_warning"}, "command execution record")
            validate_execution_record_contract(record)
        elif actual_type == "ai_command_execution_task":
            validate_task_package_source_contract(record)
        else:
            _require_exact(record, {"schema_version", "record_type", "created_at", "source", "analysis", "review", "execution_policy"}, "analysis result")
            validate_ai_analysis_result_contract(record)
    except (ValueError, AnalysisResultContractError) as exc:
        raise ObservationInputError(f"invalid canonical observation: {exc}") from exc
    metrics = _metrics(record)
    if metrics["bytes"] > 65536 or metrics["lines"] > 1000 or metrics["characters"] > 32000:
        raise ObservationPolicyStop("observation record hard budget exceeded")
    return record


def _sort_key(source: dict[str, Any]) -> tuple[bytes, int, bytes, bytes]:
    return (source["record_type"].encode(), source["schema_version"], source["sha256"].encode(), source["path"].encode())


def _base_capsule(request: dict[str, Any], context_source: dict[str, Any], package: dict[str, Any], observations: list[dict[str, Any]], exclusions: list[dict[str, Any]]) -> dict[str, Any]:
    context_metrics = _metrics(package)
    included_metrics = [_metrics(item["record"]) for item in observations]
    requested = len(observations) + len(exclusions)
    clean_exclusions = [{key: item[key] for key in ("path", "schema_version", "record_type", "sha256", "reason")} for item in exclusions]
    excluded_metrics = [_metrics(item) for item in clean_exclusions]
    totals = {
        "requested_records": requested,
        "included_records": len(observations),
        "excluded_records": len(exclusions),
        "relevant_context": context_metrics,
        "included_observations": {name: sum(item[name] for item in included_metrics) for name in ("bytes", "lines", "characters")},
        "excluded_observations": {name: sum(item[name] for item in excluded_metrics) for name in ("bytes", "lines", "characters")},
        "overall": {"bytes": 0, "lines": 0, "characters": 0},
    }
    return {
        "schema_version": 1, "record_type": CAPSULE_TYPE, "objective": request["objective"],
        "repository": request["repository"], "requested_provider_capability": request["requested_provider_capability"],
        "relevant_context": {"source": {**context_source, "schema_version": 1, "record_type": "relevant_context_package"}, "package": package},
        "observations": observations, "budgets": dict(BUDGETS), "exclusions": clean_exclusions,
        "totals": totals, "policy": dict(POLICY),
    }


def _with_digest(capsule: dict[str, Any]) -> dict[str, Any]:
    result = dict(capsule)
    result["capsule_digest"] = {"algorithm": "sha256", "digest": hashlib.sha256(_canonical_bytes(capsule)).hexdigest()}
    return result


def _finalize_totals(capsule: dict[str, Any]) -> dict[str, Any]:
    # Overall counts describe the actual final canonical record, including digest and LF for bytes.
    for _ in range(4):
        candidate = _with_digest(capsule)
        metrics = _metrics(candidate)
        total = {"bytes": metrics["bytes"] + 1, "lines": metrics["lines"], "characters": metrics["characters"]}
        if capsule["totals"]["overall"] == total:
            break
        capsule["totals"]["overall"] = total
    return _with_digest(capsule)


def build_observation_capsule(request: dict[str, Any]) -> dict[str, Any]:
    request = validate_request(request)
    root, live = _live_repository(request["repository"])
    gateway = default_provider_gateway()
    capabilities = {
        capability
        for provider_id in gateway.provider_ids()
        for capability in gateway.capability_contract(provider_id)["capabilities"]
    }
    if request["requested_provider_capability"] not in capabilities:
        raise ObservationInputError("unsupported requested provider capability")
    context_source = request["relevant_context_package"]
    context_data = _read_source(root, context_source["path"], BUDGETS["max_relevant_context_bytes"])
    package = _parse(context_data, context_source["path"])
    if hashlib.sha256(_canonical_bytes(package)).hexdigest() != context_source["sha256"]:
        raise ObservationInputError("relevant context digest mismatch")
    package = _validate_context(package, live)
    loaded: list[dict[str, Any]] = []
    for source in request["observations"]:
        data = _read_source(root, source["path"], BUDGETS["max_observation_record_bytes"])
        record = _parse(data, source["path"])
        if hashlib.sha256(_canonical_bytes(record)).hexdigest() != source["sha256"]:
            raise ObservationInputError("observation digest mismatch")
        loaded.append({"source": source, "record": _validate_observation(record, source)})
    loaded.sort(key=lambda item: _sort_key(item["source"]))
    by_type = {item["source"]["record_type"]: item["record"] for item in loaded}
    if "ai_analysis_result" in by_type and "ai_command_execution_task" in by_type:
        try:
            validate_analysis_source_linkage(analysis_result=by_type["ai_analysis_result"], task_package=by_type["ai_command_execution_task"])
        except AnalysisResultContractError as exc:
            raise ObservationInputError(f"analysis source linkage mismatch: {exc}") from exc
    included: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    used = {"bytes": 0, "lines": 0, "characters": 0}
    for item in loaded:
        metrics = _metrics(item["record"])
        reason = None
        if len(included) >= BUDGETS["max_included_observations"]:
            reason = "record_count_budget"
        elif used["bytes"] + metrics["bytes"] > BUDGETS["max_observation_bytes"]:
            reason = "observation_bytes_budget"
        elif used["lines"] + metrics["lines"] > BUDGETS["max_observation_lines"]:
            reason = "observation_lines_budget"
        elif used["characters"] + metrics["characters"] > BUDGETS["max_observation_characters"]:
            reason = "observation_characters_budget"
        else:
            trial = _finalize_totals(_base_capsule(request, context_source, package, included + [item], excluded))
            trial_metrics = _metrics(trial)
            if trial_metrics["bytes"] + 1 > BUDGETS["max_capsule_bytes"] or trial_metrics["lines"] > BUDGETS["max_capsule_lines"] or trial_metrics["characters"] > BUDGETS["max_capsule_characters"]:
                reason = "capsule_budget"
        if reason:
            excluded.append({**item["source"], "reason": reason, "record": item["record"]})
        else:
            included.append(item)
            for name in used:
                used[name] += metrics[name]
    capsule = _finalize_totals(_base_capsule(request, context_source, package, included, excluded))
    validate_observation_capsule(capsule)
    try:
        reread_context = _parse(_read_source(root, context_source["path"], BUDGETS["max_relevant_context_bytes"]), context_source["path"])
        if hashlib.sha256(_canonical_bytes(reread_context)).hexdigest() != context_source["sha256"]:
            raise ObservationPolicyStop("relevant context source changed after read")
        for source in request["observations"]:
            reread = _parse(_read_source(root, source["path"], BUDGETS["max_observation_record_bytes"]), source["path"])
            if hashlib.sha256(_canonical_bytes(reread)).hexdigest() != source["sha256"]:
                raise ObservationPolicyStop(f"observation source changed after read: {source['path']}")
    except ObservationInputError as exc:
        raise ObservationPolicyStop("source changed after initial validation") from exc
    _, after = _live_repository(request["repository"])
    if after != live:
        raise ObservationPolicyStop("repository drift detected during capsule creation")
    return capsule


def validate_observation_capsule(value: Any) -> dict[str, Any]:
    value = _require_exact(value, {"schema_version", "record_type", "objective", "repository", "requested_provider_capability", "relevant_context", "observations", "budgets", "exclusions", "totals", "policy", "capsule_digest"}, "capsule")
    if value["schema_version"] != 1 or value["record_type"] != CAPSULE_TYPE or value["budgets"] != BUDGETS or value["policy"] != POLICY:
        raise ObservationInputError("capsule fixed contract mismatch")
    _repository(value["repository"])
    if not isinstance(value["objective"], str) or not value["objective"]:
        raise ObservationInputError("capsule objective is invalid")
    context_wrapper = _require_exact(value["relevant_context"], {"source", "package"}, "relevant_context")
    context_source = _require_exact(context_wrapper["source"], {"path", "sha256", "schema_version", "record_type"}, "relevant_context source")
    _path(context_source["path"]); _digest(context_source["sha256"], "context sha256")
    if context_source["schema_version"] != 1 or context_source["record_type"] != "relevant_context_package":
        raise ObservationInputError("context source identity mismatch")
    if hashlib.sha256(_canonical_bytes(context_wrapper["package"])).hexdigest() != context_source["sha256"]:
        raise ObservationInputError("embedded context digest mismatch")
    _validate_context(context_wrapper["package"], value["repository"])
    if not isinstance(value["observations"], list) or not isinstance(value["exclusions"], list):
        raise ObservationInputError("capsule observation sections must be arrays")
    prior_keys: list[tuple[bytes, int, bytes, bytes]] = []
    included_metrics = []
    for item in value["observations"]:
        item = _require_exact(item, {"source", "record"}, "included observation")
        source = _require_exact(item["source"], {"path", "sha256", "schema_version", "record_type"}, "observation source")
        _path(source["path"]); _digest(source["sha256"], "observation sha256")
        record = _validate_observation(item["record"], source)
        if hashlib.sha256(_canonical_bytes(record)).hexdigest() != source["sha256"]:
            raise ObservationInputError("embedded observation digest mismatch")
        prior_keys.append(_sort_key(source)); included_metrics.append(_metrics(record))
    if prior_keys != sorted(prior_keys) or len(set(prior_keys)) != len(prior_keys):
        raise ObservationInputError("included observation ordering/linkage mismatch")
    exclusion_metrics = []
    exclusion_keys = []
    reasons = {"record_count_budget", "observation_bytes_budget", "observation_lines_budget", "observation_characters_budget", "capsule_budget"}
    for item in value["exclusions"]:
        item = _require_exact(item, {"path", "schema_version", "record_type", "sha256", "reason"}, "exclusion")
        _path(item["path"]); _digest(item["sha256"], "exclusion sha256")
        if (item["record_type"], item["schema_version"]) not in SUPPORTED_RECORDS or item["reason"] not in reasons:
            raise ObservationInputError("invalid exclusion identity or reason")
        exclusion_keys.append(_sort_key(item)); exclusion_metrics.append(_metrics(item))
    if exclusion_keys != sorted(exclusion_keys) or len(set(exclusion_keys)) != len(exclusion_keys):
        raise ObservationInputError("exclusion ordering/linkage mismatch")
    if set(prior_keys) & set(exclusion_keys):
        raise ObservationInputError("duplicate included/excluded source linkage")
    digest = _require_exact(value["capsule_digest"], {"algorithm", "digest"}, "capsule_digest")
    if digest["algorithm"] != "sha256" or _digest(digest["digest"], "capsule digest") != hashlib.sha256(_canonical_bytes({key: item for key, item in value.items() if key != "capsule_digest"})).hexdigest():
        raise ObservationInputError("capsule digest mismatch")
    metrics = _metrics(value)
    if metrics["bytes"] + 1 > 393216 or metrics["lines"] > 5000 or metrics["characters"] > 128000:
        raise ObservationPolicyStop("capsule hard budget exceeded")
    if value["totals"].get("overall") != {"bytes": metrics["bytes"] + 1, "lines": metrics["lines"], "characters": metrics["characters"]}:
        raise ObservationInputError("capsule overall totals mismatch")
    expected_sections = {
        "requested_records": len(value["observations"]) + len(value["exclusions"]),
        "included_records": len(value["observations"]),
        "excluded_records": len(value["exclusions"]),
        "relevant_context": _metrics(context_wrapper["package"]),
        "included_observations": {name: sum(item[name] for item in included_metrics) for name in ("bytes", "lines", "characters")},
        "excluded_observations": {name: sum(item[name] for item in exclusion_metrics) for name in ("bytes", "lines", "characters")},
        "overall": value["totals"]["overall"],
    }
    if value["totals"] != expected_sections:
        raise ObservationInputError("capsule section totals mismatch")
    return value


def serialize_observation_capsule(value: Any) -> str:
    capsule = validate_observation_capsule(value)
    return _canonical_bytes(capsule).decode("utf-8") + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("source")
    try:
        args = parser.parse_args(argv)
        sys.stdout.write(serialize_observation_capsule(build_observation_capsule(load_request(args.source))))
        return 0
    except ObservationInputError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except ObservationPolicyStop as exc:
        print(f"STOP: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
