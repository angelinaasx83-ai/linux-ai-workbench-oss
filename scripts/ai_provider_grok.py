#!/usr/bin/env python3
"""Configurable Grok command bridge for proposal-only coding contributions."""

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


EXECUTABLE_ENV = "WORKBENCH_GROK_RUNTIME_EXECUTABLE"
PROBE_TIMEOUT_SECONDS = 10
INVOCATION_TIMEOUT_SECONDS = 120
MISSION_INVOCATION_TIMEOUT_SECONDS = 1800
MAX_STDOUT_BYTES = 1_000_000
MAX_STDERR_BYTES = 16_384
MAX_INPUT_BYTES = 128 * 1024
# Proposal-only native mission allowlist: no write, shell, web or subagents.
# Empty tools force a pure JSON proposal turn; pack already carries context.
MISSION_READ_ONLY_TOOLS = "read_file,list_dir,grep"
NOT_MEASURED = "not_measured"
UNAVAILABLE = "unavailable"


def resolve_grok_executable(
    environ: Mapping[str, str] | None = None,
    *,
    repository_root: Path | None = None,
) -> str | None:
    """Resolve Grok through the provider-neutral secret-free runtime resolver."""
    return resolve_provider_runtime(
        "grok",
        repository_root=repository_root,
        environ=environ,
        path_lookup=shutil.which,
    )["executable"]


def grok_proposal_argv(executable: str, output_schema: dict[str, Any]) -> list[str]:
    """Build the explicit Workbench Grok bridge protocol without a shell."""
    return [
        executable,
        "--proposal-only",
        "--read-only",
        "--output-schema",
        json.dumps(output_schema, sort_keys=True, separators=(",", ":")),
    ]


def grok_native_mission_argv(
    executable: str,
    *,
    prompt_file: str | Path,
    repository_root: str | Path,
) -> list[str]:
    """Build the factual Grok Build headless argv for one native mission turn.

    Uses documented headless flags: prompt file, JSON outer output, update
    suppression, disabled web/subagents/plan, and a deny-list that removes
    mutation/coordination tools while leaving read tools available if the
    model needs them. No max-turns cap: a short cap was observed live to
    cancel mid-reasoning before JSON emission on full Model Session Packs.
    The rules text must never deny the read tools the deny-list deliberately
    permits: a live mission self-cancelled inside exactly that contradiction.
    """
    return [
        executable,
        "--prompt-file",
        str(prompt_file),
        "--output-format",
        "json",
        "--cwd",
        str(repository_root),
        "--permission-mode",
        "dontAsk",
        # Empty --tools '' is valid for Grok CLI but rejected by the shared
        # non-empty argv guard; disallow the full built-in set instead.
        "--disallowed-tools",
        (
            "run_terminal_command,search_replace,write,"
            "spawn_subagent,todo_write,kill_command_or_subagent,"
            "get_command_or_subagent_output,scheduler_create,scheduler_delete,"
            "scheduler_list,monitor,search_tool,use_tool,update_goal,"
            "enter_plan_mode,exit_plan_mode,ask_user_question,"
            "image_gen,image_edit,image_to_video,reference_to_video,"
            "web_search,web_fetch,x_user_search,x_semantic_search,"
            "x_keyword_search,x_thread_fetch"
        ),
        "--disable-web-search",
        "--no-subagents",
        "--no-plan",
        "--rules",
        (
            "Answer with exactly one raw Workbench model-response JSON object "
            "and nothing else. No prose. No markdown fences. Read-only tools "
            "may be used to read repository files if the prompt marks content "
            "as truncated. result_digest may be 64 lowercase hex zeros."
        ),
        "--no-auto-update",
    ]


def parse_grok_outer_response(raw: str | bytes) -> dict[str, Any]:
    """Parse Grok Build outer JSON and require a string ``text`` field."""
    if isinstance(raw, bytes):
        try:
            text = raw.decode("utf-8")
        except UnicodeError as exc:
            raise ProviderOutputError("Grok outer response is not valid UTF-8.") from exc
    else:
        text = raw
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProviderOutputError("Grok outer response is not valid JSON.") from exc
    if not isinstance(value, dict):
        raise ProviderOutputError("Grok outer response must be one JSON object.")
    if "text" not in value:
        raise ProviderOutputError("Grok outer response is missing the text field.")
    if not isinstance(value["text"], str):
        raise ProviderOutputError("Grok outer response text must be a string.")
    return value


def extract_grok_inner_response_text(outer: Mapping[str, Any]) -> str:
    """Return the inner Workbench response payload from outer ``text``.

    Prose, markdown fences and empty text are rejected; the contract requires
    exactly one Workbench model-response JSON object in ``text``.
    """
    text = outer.get("text")
    if not isinstance(text, str):
        raise ProviderOutputError("Grok outer response text must be a string.")
    stripped = text.strip()
    if not stripped:
        raise ProviderOutputError("Grok outer response text is empty.")
    if stripped.startswith("```"):
        raise ProviderOutputError(
            "Grok outer response text is a code fence, not raw Workbench JSON."
        )
    if not stripped.startswith("{"):
        raise ProviderOutputError(
            "Grok outer response text is prose or non-JSON, not Workbench JSON."
        )
    return stripped


def parse_grok_inner_response(outer: Mapping[str, Any]) -> dict[str, Any]:
    """Parse the Workbench model-response object from outer ``text``."""
    stop_reason = outer.get("stopReason")
    raw_text = outer.get("text")
    if stop_reason == "Cancelled":
        raise ProviderOutputError(
            "Grok provider was cancelled before emitting Workbench JSON."
        )
    if isinstance(raw_text, str) and not raw_text.strip():
        raise ProviderOutputError(
            "Grok provider returned empty text before emitting Workbench JSON."
        )
    stripped = extract_grok_inner_response_text(outer)
    try:
        value = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise ProviderOutputError(
            "Grok outer response text is not valid Workbench response JSON."
        ) from exc
    if not isinstance(value, dict):
        raise ProviderOutputError(
            "Grok inner response must be one JSON object, not an array or scalar."
        )
    return value


def _metric_int(value: Any) -> int | str:
    if isinstance(value, bool) or not isinstance(value, int):
        return NOT_MEASURED
    if value < 0:
        return NOT_MEASURED
    return value


def _metric_float(value: Any) -> float | str:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return NOT_MEASURED
    if value < 0:
        return NOT_MEASURED
    return float(value)


def _metric_string(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        return UNAVAILABLE
    return value.strip()


def extract_grok_metrics(
    outer: Mapping[str, Any],
    *,
    runtime_version: str | None = None,
    provider_invocation_count: int = 1,
) -> dict[str, Any]:
    """Extract factual metrics only; never invent missing values or include thought."""
    usage = outer.get("usage") if isinstance(outer.get("usage"), Mapping) else {}
    model_usage = outer.get("modelUsage") if isinstance(outer.get("modelUsage"), Mapping) else {}
    model_id = UNAVAILABLE
    model_calls: int | str = NOT_MEASURED
    if model_usage:
        first_key = next(iter(model_usage), None)
        if isinstance(first_key, str) and first_key.strip():
            model_id = first_key.strip()
            entry = model_usage.get(first_key)
            if isinstance(entry, Mapping):
                model_calls = _metric_int(entry.get("modelCalls"))
    return {
        "runtime_version": _metric_string(runtime_version),
        "model_id": model_id,
        "session_id": _metric_string(outer.get("sessionId")),
        "request_id": _metric_string(outer.get("requestId")),
        "stop_reason": _metric_string(outer.get("stopReason")),
        "input_tokens": _metric_int(usage.get("input_tokens")),
        "cache_read_input_tokens": _metric_int(usage.get("cache_read_input_tokens")),
        "output_tokens": _metric_int(usage.get("output_tokens")),
        "reasoning_tokens": _metric_int(usage.get("reasoning_tokens")),
        "total_tokens": _metric_int(usage.get("total_tokens")),
        "model_calls": model_calls,
        "total_cost_usd": _metric_float(outer.get("total_cost_usd")),
        "turns": _metric_int(outer.get("num_turns")),
        "provider_invocation_count": (
            provider_invocation_count
            if isinstance(provider_invocation_count, int) and provider_invocation_count >= 0
            else NOT_MEASURED
        ),
    }


def human_report_metrics(metrics: Mapping[str, Any]) -> dict[str, Any]:
    """Projection for human reports: never includes thought or secret paths."""
    allowed = (
        "runtime_version",
        "model_id",
        "session_id",
        "request_id",
        "stop_reason",
        "input_tokens",
        "cache_read_input_tokens",
        "output_tokens",
        "reasoning_tokens",
        "total_tokens",
        "model_calls",
        "total_cost_usd",
        "turns",
        "provider_invocation_count",
    )
    return {key: metrics.get(key, NOT_MEASURED) for key in allowed}


class GrokCommandProviderAdapter:
    """Expose an explicitly configured Grok-compatible local command bridge."""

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
            "grok",
            repository_root=self._repository_root,
            environ=self._environ,
            path_lookup=shutil.which,
        )

    def _executable(self) -> str | None:
        return self.runtime_configuration()["executable"]

    def capability_contract(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "record_type": "provider_capability_contract",
            "provider_id": "grok",
            "display_name": "Grok command runtime",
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
            completed = run_bounded_process(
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
            completed = None
        version = (
            None
            if completed is None or completed.stdout_truncated
            else first_bounded_line(completed.stdout)
        )
        if completed is None or completed.returncode != 0 or version is None:
            return {
                "availability": "available",
                "authentication": "not_checked",
                "readiness": "not_ready",
                "executable": executable,
                "version": None,
                "selected_model": None,
                "reason": "version_check_failed",
            }
        return {
            "availability": "available",
            "authentication": "not_required",
            "readiness": "ready",
            "executable": executable,
            "version": version,
            "selected_model": None,
            "reason": "ready",
        }

    def invoke(self, invocation: dict[str, Any]) -> Any:
        executable = self._executable()
        if executable is None:
            raise ProviderInvocationError(
                "Grok command became unavailable after provider readiness validation."
            )
        prompt = invocation["prompt"]
        if len(prompt.encode("utf-8")) > MAX_INPUT_BYTES:
            raise ProviderInvocationError("Grok proposal input exceeded the adapter limit.")
        try:
            completed = run_bounded_process(
                grok_proposal_argv(executable, invocation["output_schema"]),
                cwd=Path(invocation["repository_root"]),
                input_text=prompt,
                timeout_seconds=INVOCATION_TIMEOUT_SECONDS,
                max_stdout_bytes=MAX_STDOUT_BYTES,
                max_stderr_bytes=MAX_STDERR_BYTES,
            )
        except subprocess.TimeoutExpired as exc:
            raise ProviderProcessTimeoutError(
                "Grok proposal invocation timed out."
            ) from exc
        except OSError as exc:
            raise ProviderInvocationError("Unable to invoke Grok command.") from exc
        if completed.returncode != 0:
            raise ProviderProcessExitError(
                "Grok proposal invocation failed with exit code "
                f"{completed.returncode}."
            )
        if completed.stdout_truncated:
            raise ProviderOutputError("Grok proposal output exceeded the adapter limit.")
        try:
            proposal = json.loads(completed.stdout.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ProviderOutputError(
                "Grok command did not produce valid JSON proposal data."
            ) from exc
        if not isinstance(proposal, dict):
            raise ProviderOutputError("Grok proposal must be a JSON object.")
        return proposal
