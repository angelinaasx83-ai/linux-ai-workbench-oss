#!/usr/bin/env python3
"""Claude Code CLI adapter for the provider-neutral Workbench gateway."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Mapping

from ai_provider_gateway import (
    CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
    CAPABILITY_REPOSITORY_ANSWER,
    CAPABILITY_REPOSITORY_PLAN,
    ProviderInvocationError,
)
from ai_provider_process import (
    ProviderOutputError,
    ProviderProcessExitError,
    ProviderProcessTimeoutError,
    first_bounded_line,
    run_bounded_process,
)
from ai_provider_runtime import resolve_provider_runtime


PROBE_TIMEOUT_SECONDS = 10
INVOCATION_TIMEOUT_SECONDS = 120
MAX_AGENTIC_TURNS = 3
MAX_OUTPUT_BYTES = 1_000_000
MAX_STDERR_BYTES = 16_384


def claude_print_argv(
    executable: str,
    output_schema: dict[str, Any],
) -> list[str]:
    """Build one bounded, non-interactive, proposal-only Claude invocation."""
    return [
        executable,
        "--print",
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(output_schema, sort_keys=True, separators=(",", ":")),
        "--max-turns",
        str(MAX_AGENTIC_TURNS),
        "--permission-mode",
        "plan",
        "--no-session-persistence",
        "--tools",
        "Read,Glob,Grep",
        "--strict-mcp-config",
    ]


class ClaudeProviderAdapter:
    """Expose Claude Code as one proposal-only provider implementation."""

    def __init__(
        self,
        *,
        environ: Mapping[str, str] | None = None,
        repository_root: Path | None = None,
    ) -> None:
        self._environ = os.environ if environ is None else environ
        self._repository_root = repository_root

    def runtime_configuration(self) -> dict[str, Any]:
        return resolve_provider_runtime(
            "claude",
            repository_root=self._repository_root,
            environ=self._environ,
            path_lookup=shutil.which,
        )

    def capability_contract(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "record_type": "provider_capability_contract",
            "provider_id": "claude",
            "display_name": "Claude Code CLI",
            "capabilities": [
                CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
                CAPABILITY_REPOSITORY_ANSWER,
                CAPABILITY_REPOSITORY_PLAN,
            ],
            "invocation_mode": "ephemeral_read_only",
        }

    def probe(self) -> dict[str, Any]:
        resolution = self.runtime_configuration()
        executable = resolution["executable"]
        if executable is None:
            return {
                "availability": "unavailable",
                "authentication": "not_checked",
                "readiness": "not_ready",
                "executable": None,
                "version": None,
                "selected_model": None,
                "reason": (
                    "invalid_configuration"
                    if resolution["reason"] == "invalid_configuration"
                    else "provider_unavailable"
                ),
            }

        try:
            version_result = run_bounded_process(
                [executable, "--version"],
                cwd=None,
                input_text=None,
                timeout_seconds=PROBE_TIMEOUT_SECONDS,
                max_stdout_bytes=4096,
                max_stderr_bytes=4096,
            )
        except subprocess.TimeoutExpired:
            return {
                "availability": "available",
                "authentication": "not_checked",
                "readiness": "not_ready",
                "executable": executable,
                "version": None,
                "selected_model": None,
                "reason": "version_probe_timeout",
            }
        except OSError:
            version_result = None
        version = (
            None
            if version_result is None or version_result.stdout_truncated
            else first_bounded_line(version_result.stdout)
        )
        if (
            version_result is None
            or version_result.returncode != 0
            or version is None
        ):
            return {
                "availability": "available",
                "authentication": "not_checked",
                "readiness": "not_ready",
                "executable": executable,
                "version": None,
                "selected_model": None,
                "reason": "version_check_failed",
            }

        try:
            authentication_result = run_bounded_process(
                [executable, "auth", "status"],
                cwd=None,
                input_text=None,
                timeout_seconds=PROBE_TIMEOUT_SECONDS,
                max_stdout_bytes=0,
                max_stderr_bytes=0,
            )
        except subprocess.TimeoutExpired:
            return {
                "availability": "available",
                "authentication": "not_checked",
                "readiness": "not_ready",
                "executable": executable,
                "version": version,
                "selected_model": None,
                "reason": "readiness_probe_timeout",
            }
        except OSError:
            authentication_result = None
        if authentication_result is None:
            return {
                "availability": "available",
                "authentication": "not_checked",
                "readiness": "not_ready",
                "executable": executable,
                "version": version,
                "selected_model": None,
                "reason": "authentication_status_unknown",
            }
        if authentication_result.returncode == 1:
            return {
                "availability": "available",
                "authentication": "not_authenticated",
                "readiness": "not_ready",
                "executable": executable,
                "version": version,
                "selected_model": None,
                "reason": "authentication_check_failed",
            }
        if authentication_result.returncode != 0:
            return {
                "availability": "available",
                "authentication": "not_checked",
                "readiness": "not_ready",
                "executable": executable,
                "version": version,
                "selected_model": None,
                "reason": "authentication_status_unknown",
            }

        return {
            "availability": "available",
            "authentication": "authenticated",
            "readiness": "ready",
            "executable": executable,
            "version": version,
            "selected_model": None,
            "reason": "ready",
        }

    def invoke(self, invocation: dict[str, Any]) -> Any:
        executable = self.runtime_configuration()["executable"]
        if executable is None:
            raise ProviderInvocationError(
                "Claude Code became unavailable after provider readiness validation."
            )
        repository = Path(invocation["repository_root"])
        try:
            completed = run_bounded_process(
                claude_print_argv(executable, invocation["output_schema"]),
                cwd=repository,
                input_text=invocation["prompt"],
                timeout_seconds=INVOCATION_TIMEOUT_SECONDS,
                max_stdout_bytes=MAX_OUTPUT_BYTES,
                max_stderr_bytes=MAX_STDERR_BYTES,
            )
        except subprocess.TimeoutExpired as exc:
            raise ProviderProcessTimeoutError(
                "Claude Code proposal invocation timed out."
            ) from exc
        except OSError as exc:
            raise ProviderInvocationError(
                "Unable to invoke Claude Code CLI."
            ) from exc
        if completed.returncode != 0:
            raise ProviderProcessExitError(
                "Claude Code proposal invocation failed with exit code "
                f"{completed.returncode}."
            )
        if completed.stdout_truncated:
            raise ProviderOutputError(
                "Claude Code proposal output exceeded the adapter limit."
            )
        try:
            payload = json.loads(completed.stdout.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ProviderOutputError(
                "Claude Code did not produce valid JSON response data."
            ) from exc
        if not isinstance(payload, dict):
            raise ProviderOutputError(
                "Claude Code did not produce a JSON response object."
            )
        if (
            payload.get("type") != "result"
            or payload.get("subtype") != "success"
            or payload.get("is_error") is not False
        ):
            raise ProviderOutputError(
                "Claude Code reported proposal generation failure."
            )
        if "structured_output" not in payload:
            raise ProviderOutputError(
                "Claude Code response did not contain structured proposal data."
            )
        return payload["structured_output"]
