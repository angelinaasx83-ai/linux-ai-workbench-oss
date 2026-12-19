#!/usr/bin/env python3
"""Bounded provider-independent tool calling for Workbench.

Architecture:
  structured AI/provider result
  → canonical typed tool request
  → strict tool allowlist and schema validation
  → deterministic policy/preview record
  → existing bounded GitHub issue read bridge
  → factual canonical result and evidence

This is not a plugin platform, MCP host, HTTP proxy, second executor, or
arbitrary shell runner. The only allowlisted tool in this milestone is
``github.issue.read`` (read-only, low risk).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from ai_external_tool import ToolResult
from ai_github_bridge import (
    GitHubBridgeError,
    GitHubInfrastructureError,
    GitHubPolicyError,
    REPO_NAME,
    read_github_issue,
)


SCHEMA_VERSION = 1
REQUEST_RECORD_TYPE = "workbench_tool_call"
PREVIEW_RECORD_TYPE = "workbench_tool_preview"
RESULT_RECORD_TYPE = "workbench_tool_result"
ERROR_RECORD_TYPE = "workbench_tool_error"

EXIT_SUCCESS = 0
EXIT_TASK_FAILED = 1
EXIT_INVALID_INPUT = 2
EXIT_POLICY_STOP = 3
EXIT_INFRASTRUCTURE = 4

MAX_ARTIFACT_BYTES = 128 * 1024
MAX_CALL_ID_CHARS = 64
MAX_REPOSITORY_CHARS = 200
SAFE_CALL_ID = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")

EVIDENCE_RELATIVE_ROOT = Path(".workbench") / "tool-calls"

# Fields that must never appear in a tool-call request (top-level or nested
# under arguments). Broadening authority via these keys is always fail-closed.
FORBIDDEN_AUTHORITY_KEYS = frozenset(
    {
        "url",
        "urls",
        "host",
        "hosts",
        "endpoint",
        "token",
        "tokens",
        "header",
        "headers",
        "authorization",
        "auth",
        "credential",
        "credentials",
        "api_key",
        "apikey",
        "apiKey",
        "secret",
        "password",
        "command",
        "commands",
        "cmd",
        "argv",
        "args",
        "executable",
        "executables",
        "shell",
        "cwd",
        "env",
        "environment",
        "subprocess",
        "network",
        "proxy",
        "http",
        "https",
        "gh_token",
        "github_token",
        "GH_TOKEN",
        "GITHUB_TOKEN",
    }
)

REQUEST_REQUIRED_KEYS = frozenset(
    {
        "schema_version",
        "record_type",
        "call_id",
        "tool_name",
        "arguments",
    }
)
REQUEST_ALLOWED_KEYS = REQUEST_REQUIRED_KEYS

GITHUB_ISSUE_READ = "github.issue.read"
HANDLER_GITHUB_ISSUE_READ = "github_issue_read"

IssueReader = Callable[..., dict[str, Any]]


@dataclass(frozen=True)
class ToolRegistryEntry:
    """Explicit constant registry entry for one allowlisted tool."""

    tool_name: str
    risk_class: str
    mutation: bool
    approval_required: bool
    maximum_calls: int
    argument_keys: frozenset[str]
    handler_id: str
    description: str

    def as_policy_projection(self) -> dict[str, Any]:
        return {
            "tool_name": self.tool_name,
            "risk_class": self.risk_class,
            "mutation": self.mutation,
            "approval_required": self.approval_required,
            "maximum_calls": self.maximum_calls,
            "handler_id": self.handler_id,
            "argument_keys": sorted(self.argument_keys),
            "description": self.description,
        }


# Explicit constant allowlist. No import-time discovery, entry points, MCP,
# reflection, or arbitrary module/function names.
TOOL_REGISTRY: Mapping[str, ToolRegistryEntry] = {
    GITHUB_ISSUE_READ: ToolRegistryEntry(
        tool_name=GITHUB_ISSUE_READ,
        risk_class="low",
        mutation=False,
        approval_required=False,
        maximum_calls=1,
        argument_keys=frozenset({"repository", "issue_number"}),
        handler_id=HANDLER_GITHUB_ISSUE_READ,
        description="Read-only GitHub issue intake via the existing bounded gh bridge.",
    ),
}


class ToolCallError(ValueError):
    """Local validation or contract failure for a tool call request."""


class ToolCallPolicyError(RuntimeError):
    """Policy stop: tool not authorized under current bounds."""


class ToolCallInfrastructureError(RuntimeError):
    """External tool or local infrastructure failure during tool execution."""

    def __init__(
        self,
        message: str,
        *,
        failure_class: str = "infrastructure",
        exit_code: int = EXIT_INFRASTRUCTURE,
    ) -> None:
        super().__init__(message)
        self.failure_class = failure_class
        self.exit_code = exit_code


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, item in pairs:
        if key in result:
            raise ToolCallError(f"Duplicate JSON field is not allowed: {key}.")
        result[key] = item
    return result


def load_json_strict(path_value: str) -> Any:
    """Load one JSON value from a path or stdin ('-'). Rejects duplicate keys."""
    if path_value == "-":
        text = sys.stdin.read()
        if not text.strip():
            raise ToolCallError("stdin input must not be empty.")
        return json.loads(text, object_pairs_hook=_reject_duplicates)
    path = Path(path_value).expanduser()
    if not path.is_file():
        raise ToolCallError(f"Request file does not exist: {path_value}")
    with path.open(encoding="utf-8") as source:
        return json.load(source, object_pairs_hook=_reject_duplicates)


def _assert_no_forbidden_keys(mapping: Mapping[str, Any], *, context: str) -> None:
    forbidden = sorted(set(mapping) & FORBIDDEN_AUTHORITY_KEYS)
    if forbidden:
        raise ToolCallError(
            f"{context} contains forbidden authority keys: {forbidden}."
        )


def _exact_keys(
    value: Mapping[str, Any],
    *,
    required: set[str],
    allowed: set[str],
    context: str,
) -> None:
    keys = set(value)
    missing = sorted(required - keys)
    unknown = sorted(keys - allowed)
    if missing or unknown:
        parts: list[str] = []
        if missing:
            parts.append(f"missing required keys {missing}")
        if unknown:
            parts.append(f"unknown keys {unknown}")
        raise ToolCallError(f"{context} is invalid: {'; '.join(parts)}.")


def validate_tool_call_request(value: Any) -> dict[str, Any]:
    """Strict validation of one canonical workbench_tool_call request."""
    if isinstance(value, list):
        raise ToolCallError(
            "Tool call request must be a single JSON object, not an array of calls."
        )
    if not isinstance(value, dict):
        raise ToolCallError("Tool call request must be a JSON object.")

    _assert_no_forbidden_keys(value, context="request")
    _exact_keys(
        value,
        required=set(REQUEST_REQUIRED_KEYS),
        allowed=set(REQUEST_ALLOWED_KEYS),
        context="request",
    )

    schema_version = value["schema_version"]
    if type(schema_version) is not int or schema_version != SCHEMA_VERSION:
        raise ToolCallError(
            f"schema_version must be the integer {SCHEMA_VERSION}."
        )

    record_type = value["record_type"]
    if not isinstance(record_type, str) or record_type != REQUEST_RECORD_TYPE:
        raise ToolCallError(
            f'record_type must be "{REQUEST_RECORD_TYPE}".'
        )

    call_id = value["call_id"]
    if not isinstance(call_id, str) or not call_id:
        raise ToolCallError("call_id must be a non-empty string.")
    if len(call_id) > MAX_CALL_ID_CHARS or SAFE_CALL_ID.fullmatch(call_id) is None:
        raise ToolCallError(
            "call_id must match the safe identifier pattern "
            r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}."
        )

    tool_name = value["tool_name"]
    if not isinstance(tool_name, str) or not tool_name:
        raise ToolCallError("tool_name must be a non-empty string.")
    if tool_name not in TOOL_REGISTRY:
        raise ToolCallError(
            f"Unknown tool_name {tool_name!r}. "
            f"Allowlisted tools: {sorted(TOOL_REGISTRY)}."
        )

    arguments = value["arguments"]
    if not isinstance(arguments, dict):
        raise ToolCallError("arguments must be a JSON object.")
    if isinstance(arguments, list):
        raise ToolCallError("arguments must be an object, not an array.")
    _assert_no_forbidden_keys(arguments, context="arguments")

    entry = TOOL_REGISTRY[tool_name]
    _exact_keys(
        arguments,
        required=set(entry.argument_keys),
        allowed=set(entry.argument_keys),
        context=f"arguments for {tool_name}",
    )

    validated_arguments = _validate_tool_arguments(entry, arguments)

    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": REQUEST_RECORD_TYPE,
        "call_id": call_id,
        "tool_name": tool_name,
        "arguments": validated_arguments,
    }


def _validate_tool_arguments(
    entry: ToolRegistryEntry,
    arguments: Mapping[str, Any],
) -> dict[str, Any]:
    if entry.tool_name == GITHUB_ISSUE_READ:
        repository = arguments["repository"]
        if not isinstance(repository, str) or not repository:
            raise ToolCallError("repository must be a non-empty string.")
        if len(repository) > MAX_REPOSITORY_CHARS:
            raise ToolCallError(
                f"repository exceeds the {MAX_REPOSITORY_CHARS}-character bound."
            )
        if REPO_NAME.fullmatch(repository) is None:
            raise ToolCallError(
                "repository must be a bounded owner/name value "
                "(e.g. owner/repository)."
            )
        issue_number = arguments["issue_number"]
        # Reject bool explicitly: bool is a subclass of int in Python.
        if type(issue_number) is not int or issue_number < 1:
            raise ToolCallError(
                "issue_number must be a real positive integer (not bool, "
                "string, zero, or negative)."
            )
        return {
            "repository": repository,
            "issue_number": issue_number,
        }
    raise ToolCallError(f"No argument validator for tool {entry.tool_name!r}.")


def authorize_tool_call(request: Mapping[str, Any]) -> ToolRegistryEntry:
    """Authorize one validated request against the constant registry.

    Mutating tools fail closed unless an explicit approval path exists.
    This milestone ships only a non-mutating tool; the gate remains
    structural so future mutating tools cannot execute by default.
    """
    entry = TOOL_REGISTRY[request["tool_name"]]
    if entry.maximum_calls != 1:
        raise ToolCallPolicyError(
            f"Tool {entry.tool_name} maximum_calls must be 1 for this invocation."
        )
    if entry.mutation:
        # No mutating tools are registered yet. Fail closed without a
        # dedicated approval contract (not implemented in this milestone).
        if entry.approval_required:
            raise ToolCallPolicyError(
                f"Tool {entry.tool_name} requires an explicit approval path "
                "before mutation; no approval contract is attached to this "
                "invocation."
            )
        raise ToolCallPolicyError(
            f"Tool {entry.tool_name} is mutating and has no authorized "
            "approval path; refusing execution."
        )
    if entry.approval_required:
        raise ToolCallPolicyError(
            f"Tool {entry.tool_name} requires approval; no approval path is "
            "attached to this invocation."
        )
    return entry


def build_preview(
    request: Mapping[str, Any],
    entry: ToolRegistryEntry,
    *,
    request_digest: str,
) -> dict[str, Any]:
    """Deterministic policy/preview projection for one authorized tool call."""
    preview = {
        "schema_version": SCHEMA_VERSION,
        "record_type": PREVIEW_RECORD_TYPE,
        "call_id": request["call_id"],
        "tool_name": entry.tool_name,
        "risk_class": entry.risk_class,
        "mutation": entry.mutation,
        "approval_required": entry.approval_required,
        "maximum_calls": entry.maximum_calls,
        "handler_id": entry.handler_id,
        "arguments": dict(request["arguments"]),
        "request_digest": request_digest,
        "policy": entry.as_policy_projection(),
        "execution_authorized": True,
        "human_confirmation_required": entry.approval_required,
        "preview_digest": "",
    }
    digest_payload = {
        key: value for key, value in preview.items() if key != "preview_digest"
    }
    preview["preview_digest"] = _digest(digest_payload)
    return preview


def evidence_directory(workbench_root: Path, call_id: str) -> Path:
    return workbench_root.resolve() / EVIDENCE_RELATIVE_ROOT / call_id


def _create_evidence_dir(path: Path) -> None:
    """Create the evidence directory; fail closed on duplicate call_id."""
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    try:
        path.mkdir(mode=0o755, parents=False, exist_ok=False)
    except FileExistsError as exc:
        raise ToolCallError(
            f"Duplicate call_id: evidence directory already exists at {path}."
        ) from exc


def _atomic_json_exclusive(path: Path, value: Any) -> None:
    """Write JSON atomically without overwriting an existing file."""
    if path.exists() or path.is_symlink():
        raise ToolCallError(f"Evidence artifact already exists: {path.name}.")
    payload = _canonical_bytes(value) + b"\n"
    if len(payload) > MAX_ARTIFACT_BYTES:
        raise ToolCallError("Evidence artifact exceeds configured size budget.")
    temporary = path.with_suffix(path.suffix + ".tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    fd = os.open(temporary, flags, 0o644)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            temporary.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.replace(temporary, path)


def _classify_bridge_failure(exc: BaseException) -> dict[str, Any]:
    if isinstance(exc, GitHubInfrastructureError):
        message = str(exc)
        failure_class = "external_tool"
        if "not installed" in message.casefold():
            failure_class = "gh_missing"
        elif "unauthenticated" in message.casefold():
            failure_class = "gh_unauthenticated"
        elif "timed out" in message.casefold():
            failure_class = "gh_timeout"
        elif "exceeded bounds" in message.casefold():
            failure_class = "gh_output_overflow"
        return {
            "error_category": "infrastructure",
            "failure_class": failure_class,
            "message": message,
            "exception_type": type(exc).__name__,
        }
    if isinstance(exc, GitHubPolicyError):
        return {
            "error_category": "policy_stop",
            "failure_class": "local_validation",
            "message": str(exc),
            "exception_type": type(exc).__name__,
        }
    if isinstance(exc, GitHubBridgeError):
        return {
            "error_category": "invalid_input",
            "failure_class": "local_validation",
            "message": str(exc),
            "exception_type": type(exc).__name__,
        }
    return {
        "error_category": "infrastructure",
        "failure_class": "infrastructure",
        "message": str(exc),
        "exception_type": type(exc).__name__,
    }


def _default_issue_reader(
    *,
    repository_name: str,
    issue_number: int,
    cwd: Path | None,
    runner: Callable[..., ToolResult] | None,
) -> dict[str, Any]:
    return read_github_issue(
        repository_name=repository_name,
        issue_number=issue_number,
        cwd=cwd,
        runner=runner,
    )


def execute_github_issue_read(
    request: Mapping[str, Any],
    *,
    workbench_root: Path,
    issue_reader: IssueReader | None = None,
    runner: Callable[..., ToolResult] | None = None,
) -> dict[str, Any]:
    """Execute the single allowlisted github.issue.read tool once."""
    reader = issue_reader or _default_issue_reader
    arguments = request["arguments"]
    return reader(
        repository_name=arguments["repository"],
        issue_number=arguments["issue_number"],
        cwd=workbench_root,
        runner=runner,
    )


def execute_tool_call(
    raw_request: Any,
    *,
    workbench_root: Path | None = None,
    issue_reader: IssueReader | None = None,
    runner: Callable[..., ToolResult] | None = None,
) -> tuple[dict[str, Any], int]:
    """Validate, authorize, execute one tool call, and write evidence.

    Returns ``(result, exit_code)``. On bridge/infrastructure failure after
    validation, still returns a factual result record with a non-zero code.
    """
    root = (workbench_root or Path.cwd()).resolve()
    request = validate_tool_call_request(raw_request)
    request_digest = _digest(request)
    entry = authorize_tool_call(request)

    run_dir = evidence_directory(root, request["call_id"])
    _create_evidence_dir(run_dir)
    _atomic_json_exclusive(run_dir / "request.json", request)

    preview = build_preview(request, entry, request_digest=request_digest)
    _atomic_json_exclusive(run_dir / "preview.json", preview)

    bridge_result: dict[str, Any] | None = None
    failure: dict[str, Any] | None = None
    status = "success"
    exit_code = EXIT_SUCCESS

    if entry.handler_id != HANDLER_GITHUB_ISSUE_READ:
        # Fail closed: only the fixed handler for the allowlisted tool may run.
        failure = {
            "error_category": "policy_stop",
            "failure_class": "unknown_handler",
            "message": f"No fixed handler bound for handler_id {entry.handler_id!r}.",
            "exception_type": "ToolCallPolicyError",
        }
        status = "failed"
        exit_code = EXIT_POLICY_STOP
    else:
        try:
            bridge_result = execute_github_issue_read(
                request,
                workbench_root=root,
                issue_reader=issue_reader,
                runner=runner,
            )
        except (
            GitHubBridgeError,
            GitHubPolicyError,
            GitHubInfrastructureError,
            ToolCallError,
            ToolCallPolicyError,
            ToolCallInfrastructureError,
            OSError,
            json.JSONDecodeError,
        ) as exc:
            failure = _classify_bridge_failure(exc)
            status = "failed"
            if failure["error_category"] == "invalid_input":
                exit_code = EXIT_INVALID_INPUT
            elif failure["error_category"] == "policy_stop":
                exit_code = EXIT_POLICY_STOP
            else:
                exit_code = EXIT_INFRASTRUCTURE
        except Exception as exc:  # noqa: BLE001 — factual classification only
            failure = {
                "error_category": "infrastructure",
                "failure_class": "unexpected",
                "message": str(exc),
                "exception_type": type(exc).__name__,
            }
            status = "failed"
            exit_code = EXIT_INFRASTRUCTURE

    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "record_type": RESULT_RECORD_TYPE,
        "call_id": request["call_id"],
        "tool_name": entry.tool_name,
        "status": status,
        "exit_code": exit_code,
        "risk_class": entry.risk_class,
        "mutation": entry.mutation,
        "approval_required": entry.approval_required,
        "request_digest": request_digest,
        "preview": preview,
        "bridge_result": bridge_result,
        "failure": failure,
        "evidence_directory": str(run_dir),
        "evidence_references": {
            "request": str(run_dir / "request.json"),
            "preview": str(run_dir / "preview.json"),
            "result": str(run_dir / "result.json"),
        },
        "result_digest": "",
    }
    digest_payload = {
        key: value for key, value in result.items() if key != "result_digest"
    }
    result["result_digest"] = _digest(digest_payload)
    _atomic_json_exclusive(run_dir / "result.json", result)
    return result, exit_code


def _error_payload(
    *,
    message: str,
    error_category: str,
    failure_class: str,
    exception_type: str,
) -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": ERROR_RECORD_TYPE,
        "error_category": error_category,
        "failure_class": failure_class,
        "exception_type": exception_type,
        "message": message,
    }


def run_tool_call_cli(
    path_value: str,
    *,
    workbench_root: Path | None = None,
    issue_reader: IssueReader | None = None,
    runner: Callable[..., ToolResult] | None = None,
) -> tuple[dict[str, Any], int]:
    """Load request JSON, execute one tool call, return result and exit code."""
    raw = load_json_strict(path_value)
    return execute_tool_call(
        raw,
        workbench_root=workbench_root,
        issue_reader=issue_reader,
        runner=runner,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ai_tool_call.py",
        description="Execute one bounded Workbench tool call.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    call_parser = sub.add_parser(
        "call",
        help="Validate, authorize, and execute one tool call request",
    )
    call_parser.add_argument(
        "json_input",
        help="Tool call request JSON path, or '-' for stdin.",
    )
    args = parser.parse_args(argv)

    if args.command != "call":
        print(
            json.dumps(
                _error_payload(
                    message=f"Unsupported command: {args.command}",
                    error_category="invalid_input",
                    failure_class="local_validation",
                    exception_type="ToolCallError",
                ),
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ),
            file=sys.stderr,
        )
        return EXIT_INVALID_INPUT

    try:
        result, exit_code = run_tool_call_cli(args.json_input)
        print(
            json.dumps(
                result,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
        )
        return exit_code
    except ToolCallPolicyError as exc:
        print(
            json.dumps(
                _error_payload(
                    message=str(exc),
                    error_category="policy_stop",
                    failure_class="policy",
                    exception_type=type(exc).__name__,
                ),
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ),
            file=sys.stderr,
        )
        return EXIT_POLICY_STOP
    except ToolCallInfrastructureError as exc:
        print(
            json.dumps(
                _error_payload(
                    message=str(exc),
                    error_category="infrastructure",
                    failure_class=exc.failure_class,
                    exception_type=type(exc).__name__,
                ),
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ),
            file=sys.stderr,
        )
        return exc.exit_code
    except (ToolCallError, json.JSONDecodeError, OSError, UnicodeError) as exc:
        print(
            json.dumps(
                _error_payload(
                    message=str(exc),
                    error_category="invalid_input",
                    failure_class="local_validation",
                    exception_type=type(exc).__name__,
                ),
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ),
            file=sys.stderr,
        )
        return EXIT_INVALID_INPUT


if __name__ == "__main__":
    raise SystemExit(main())
