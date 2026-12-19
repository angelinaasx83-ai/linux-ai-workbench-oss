#!/usr/bin/env python3
"""Gemini CLI proposal adapter for the coding-agent runtime gateway."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping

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
# Readiness is itself one authenticated Gemini generation. Give it the same
# bounded retry/backoff window as an ordinary CLI proposal so a valid runtime
# does not become authentication_status_unknown only because a 30-second
# readiness-only deadline expires after an earlier turn.
READINESS_TIMEOUT_SECONDS = INVOCATION_TIMEOUT_SECONDS
MISSION_INVOCATION_TIMEOUT_SECONDS = 1800
MAX_STDOUT_BYTES = 1_000_000
MAX_STDERR_BYTES = 16_384
MAX_INPUT_BYTES = 128 * 1024
MAX_ERROR_EXCERPT_CHARS = 200
# Credentials are read from the allowlisted environment only; the adapter
# reports which variable carries the key and never its value.
CREDENTIAL_ENV_VARS = ("WORKBENCH_GEMINI_API_KEY", "GEMINI_API_KEY")
NOT_MEASURED = "not_measured"
UNAVAILABLE = "unavailable"
SYSTEM_POLICY_DIRECTORY = Path("/etc/gemini-cli/policies")
READINESS_PROMPT = "Reply with exactly: READY"
PROPOSAL_ONLY_POLICY = """[[rule]]
toolName = "*"
decision = "deny"
priority = 999
denyMessage = "Linux AI Workbench proposal-only authority denies all tool execution."
"""


class GeminiProposalPolicyError(ProviderInvocationError):
    """The adapter could not establish its mandatory proposal-only policy."""


def gemini_headless_argv(
    executable: str,
    policy_path: Path,
    *,
    prompt: str | None = None,
) -> list[str]:
    """Build the documented headless JSON path with an adapter-owned admin policy."""
    argv = [
        executable,
        "--output-format",
        "json",
        "--approval-mode",
        "plan",
        "--admin-policy",
        str(policy_path),
    ]
    if prompt is not None:
        argv.extend(("--prompt", prompt))
    return argv


def _supplemental_admin_policy_is_authoritative() -> bool:
    """Fail closed when Gemini documents that --admin-policy would be ignored."""
    try:
        return not any(SYSTEM_POLICY_DIRECTORY.glob("*.toml"))
    except OSError:
        return False


@contextmanager
def _proposal_only_runtime() -> Iterator[tuple[Path, Mapping[str, str]]]:
    if not _supplemental_admin_policy_is_authoritative():
        raise GeminiProposalPolicyError(
            "Gemini CLI proposal policy is not authoritative because standard "
            "system policy files disable supplemental --admin-policy loading."
        )
    with tempfile.TemporaryDirectory(prefix="ai-gemini-proposal-") as temporary:
        isolated_home = Path(temporary)
        policy_path = isolated_home / "workbench-proposal-only.toml"
        policy_path.write_text(PROPOSAL_ONLY_POLICY, encoding="utf-8")
        policy_path.chmod(0o600)
        environment = os.environ.copy()
        environment["GEMINI_CLI_HOME"] = str(isolated_home)
        yield policy_path, environment


def resolve_gemini_executable(
    environ: Mapping[str, str] | None = None,
    *,
    repository_root: Path | None = None,
) -> str | None:
    """Resolve Gemini through the provider-neutral secret-free runtime resolver."""
    return resolve_provider_runtime(
        "gemini",
        repository_root=repository_root,
        environ=environ,
        path_lookup=shutil.which,
    )["executable"]


def gemini_native_mission_argv(executable: str, *, policy_path: Path | str) -> list[str]:
    """Build the headless mission argv; the prompt never enters argv.

    ``--prompt`` would place the whole Model Session Pack projection in argv,
    where any local process can read it via /proc and where a large pack risks
    E2BIG. Mission transport is therefore stdin only.
    """
    return gemini_headless_argv(executable, Path(policy_path))


def gemini_credential_env_var(environ: Mapping[str, str] | None = None) -> str | None:
    """Return the allowlisted credential variable name, never its value."""
    env = os.environ if environ is None else environ
    for name in CREDENTIAL_ENV_VARS:
        value = env.get(name)
        if not isinstance(value, str) or not value.strip():
            continue
        if any(character in value for character in ("\n", "\r", "\0")):
            continue
        return name
    return None


@contextmanager
def gemini_mission_runtime(
    environ: Mapping[str, str] | None = None,
) -> Iterator[tuple[Path, dict[str, str], str | None]]:
    """Yield the proposal-only policy, child environment and credential name.

    The credential stays in the child process environment only; callers record
    the variable name so a failed run remains diagnosable without the secret.
    """
    with _proposal_only_runtime() as (policy_path, environment):
        child = dict(environment if environ is None else environ)
        yield policy_path, child, gemini_credential_env_var(child)


def _bounded_error(error: Any) -> str:
    try:
        text = json.dumps(error, ensure_ascii=False, sort_keys=True, default=str)
    except (TypeError, ValueError):
        text = "unserializable error payload"
    return text[:MAX_ERROR_EXCERPT_CHARS]


def parse_gemini_outer_response(raw: str | bytes) -> dict[str, Any]:
    """Parse the Gemini CLI headless envelope: one object with string response."""
    if isinstance(raw, bytes):
        try:
            text = raw.decode("utf-8")
        except UnicodeError as exc:
            raise ProviderOutputError("Gemini CLI outer response is not valid UTF-8.") from exc
    else:
        text = raw
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProviderOutputError("Gemini CLI outer response is not valid JSON.") from exc
    if not isinstance(value, dict):
        raise ProviderOutputError("Gemini CLI outer response must be one JSON object.")
    error = value.get("error")
    if error not in (None, {}):
        raise ProviderOutputError(
            "Gemini CLI reported a provider error before emitting Workbench JSON: "
            + _bounded_error(error)
        )
    if "response" not in value:
        raise ProviderOutputError("Gemini CLI outer response is missing the response field.")
    if not isinstance(value["response"], str):
        raise ProviderOutputError("Gemini CLI outer response field must be a string.")
    return value


def parse_gemini_inner_response(outer: Mapping[str, Any]) -> dict[str, Any]:
    """Parse the Workbench model-response object from the outer ``response``."""
    response = outer.get("response")
    if not isinstance(response, str):
        raise ProviderOutputError("Gemini CLI outer response field must be a string.")
    stripped = response.strip()
    if not stripped:
        raise ProviderOutputError(
            "Gemini CLI returned empty response text before emitting Workbench JSON."
        )
    if stripped.startswith("```"):
        raise ProviderOutputError(
            "Gemini CLI response text is a code fence, not raw Workbench JSON."
        )
    if not stripped.startswith("{"):
        raise ProviderOutputError(
            "Gemini CLI response text is prose or non-JSON, not Workbench JSON."
        )
    try:
        value = json.loads(stripped)
    except json.JSONDecodeError as exc:
        raise ProviderOutputError(
            "Gemini CLI response text is not valid Workbench response JSON."
        ) from exc
    if not isinstance(value, dict):
        raise ProviderOutputError(
            "Gemini CLI inner response must be one JSON object, not an array or scalar."
        )
    return value


def extract_gemini_metrics(
    outer: Mapping[str, Any],
    *,
    runtime_version: str | None = None,
    provider_invocation_count: int = 1,
) -> dict[str, Any]:
    """Extract only what the CLI factually reports; never invent usage or cost.

    The headless envelope consumed here carries ``response`` and ``error``
    only: no token, cost, turn, model or finish-reason field is documented or
    parsed, so every such metric stays not_measured / unavailable.
    """
    version = runtime_version.strip() if isinstance(runtime_version, str) and runtime_version.strip() else UNAVAILABLE
    return {
        "runtime_version": version,
        "model_id": UNAVAILABLE,
        "session_id": UNAVAILABLE,
        "request_id": UNAVAILABLE,
        "stop_reason": UNAVAILABLE,
        "input_tokens": NOT_MEASURED,
        "cache_read_input_tokens": NOT_MEASURED,
        "output_tokens": NOT_MEASURED,
        "reasoning_tokens": NOT_MEASURED,
        "total_tokens": NOT_MEASURED,
        "model_calls": NOT_MEASURED,
        "total_cost_usd": NOT_MEASURED,
        "turns": NOT_MEASURED,
        "provider_invocation_count": (
            provider_invocation_count
            if isinstance(provider_invocation_count, int) and provider_invocation_count >= 0
            else NOT_MEASURED
        ),
    }


def _compiled_prompt(invocation: dict[str, Any]) -> str:
    schema = json.dumps(
        invocation["output_schema"], sort_keys=True, separators=(",", ":")
    )
    prompt = (
        "Operate in proposal-only read-only mode. Do not modify files or execute "
        "commands. Return only one JSON object matching this JSON schema, with no "
        f"Markdown fences or surrounding prose: {schema}\n\n"
        f"Grounded request:\n{invocation['prompt']}"
    )
    if len(prompt.encode("utf-8")) > MAX_INPUT_BYTES:
        raise ProviderInvocationError("Gemini CLI proposal input exceeded the adapter limit.")
    return prompt


class GeminiCliProviderAdapter:
    """Expose Gemini CLI as one ephemeral proposal-only provider."""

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
            "gemini",
            repository_root=self._repository_root,
            environ=self._environ,
            path_lookup=shutil.which,
        )

    def capability_contract(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "record_type": "provider_capability_contract",
            "provider_id": "gemini",
            "display_name": "Gemini CLI",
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
        try:
            with _proposal_only_runtime() as (policy_path, environment):
                readiness_result = run_bounded_process(
                    gemini_headless_argv(
                        executable,
                        policy_path,
                        prompt=READINESS_PROMPT,
                    ),
                    cwd=None,
                    input_text=None,
                    timeout_seconds=READINESS_TIMEOUT_SECONDS,
                    max_stdout_bytes=4096,
                    max_stderr_bytes=4096,
                    env=environment,
                )
        except GeminiProposalPolicyError:
            return {
                "availability": "available",
                "authentication": "not_checked",
                "readiness": "not_ready",
                "executable": executable,
                "version": version,
                "selected_model": None,
                "reason": "proposal_policy_not_authoritative",
            }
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
            return {
                "availability": "available",
                "authentication": "not_checked",
                "readiness": "not_ready",
                "executable": executable,
                "version": version,
                "selected_model": None,
                "reason": "authentication_status_unknown",
            }
        try:
            readiness_payload = json.loads(readiness_result.stdout.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            readiness_payload = None
        if (
            readiness_result.returncode != 0
            or readiness_result.stdout_truncated
            or not isinstance(readiness_payload, dict)
            or not isinstance(readiness_payload.get("response"), str)
            or readiness_payload.get("error") not in (None, {})
        ):
            return {
                "availability": "available",
                "authentication": "not_checked",
                "readiness": "not_ready",
                "executable": executable,
                "version": version,
                "selected_model": None,
                "reason": "headless_readiness_check_failed",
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
                "Gemini CLI became unavailable after provider readiness validation."
            )
        try:
            with _proposal_only_runtime() as (policy_path, environment):
                completed = run_bounded_process(
                    gemini_headless_argv(executable, policy_path),
                    cwd=Path(invocation["repository_root"]),
                    input_text=_compiled_prompt(invocation),
                    timeout_seconds=INVOCATION_TIMEOUT_SECONDS,
                    max_stdout_bytes=MAX_STDOUT_BYTES,
                    max_stderr_bytes=MAX_STDERR_BYTES,
                    env=environment,
                )
        except subprocess.TimeoutExpired as exc:
            raise ProviderProcessTimeoutError(
                "Gemini CLI proposal invocation timed out."
            ) from exc
        except OSError as exc:
            raise ProviderInvocationError("Unable to invoke Gemini CLI.") from exc
        if completed.returncode != 0:
            raise ProviderProcessExitError(
                "Gemini CLI proposal invocation failed with exit code "
                f"{completed.returncode}."
            )
        if completed.stdout_truncated:
            raise ProviderOutputError(
                "Gemini CLI proposal output exceeded the adapter limit."
            )
        try:
            payload = json.loads(completed.stdout.decode("utf-8"))
            response = payload["response"]
            proposal = json.loads(response)
        except (UnicodeError, json.JSONDecodeError, KeyError, TypeError) as exc:
            raise ProviderOutputError(
                "Gemini CLI did not produce valid structured proposal data."
            ) from exc
        if not isinstance(payload, dict) or payload.get("error") not in (None, {}):
            raise ProviderOutputError("Gemini CLI reported proposal generation failure.")
        if not isinstance(proposal, dict):
            raise ProviderOutputError("Gemini CLI proposal must be a JSON object.")
        return proposal
