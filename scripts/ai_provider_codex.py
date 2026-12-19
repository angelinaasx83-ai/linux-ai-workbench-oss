#!/usr/bin/env python3
"""Codex CLI adapter for the provider-neutral Workbench gateway."""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Mapping

from ai_provider_gateway import (
    CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
    CAPABILITY_REPOSITORY_ANSWER,
    CAPABILITY_REPOSITORY_PLAN,
    ProviderInvocationError,
)
from ai_provider_process import ProviderProcessTimeoutError
from ai_provider_runtime import resolve_provider_runtime


PROBE_TIMEOUT_SECONDS = 10
INVOCATION_TIMEOUT_SECONDS = 300
TERMINATION_GRACE_SECONDS = 2


def codex_exec_argv(
    executable: str,
    repository: Path,
    schema_path: Path,
    output_path: Path,
) -> list[str]:
    """Build the non-interactive, ephemeral, read-only Codex invocation."""
    return [
        executable,
        "exec",
        "--ephemeral",
        "--sandbox",
        "read-only",
        "--cd",
        str(repository),
        "--output-schema",
        str(schema_path),
        "--output-last-message",
        str(output_path),
        "-",
    ]


def _first_bounded_line(value: str) -> str | None:
    for line in value.splitlines():
        normalized = line.strip()
        if normalized:
            return normalized[:256]
    return None


def _terminate_owned_process_group(process: subprocess.Popen[Any]) -> None:
    """Terminate only the process group owned by a start_new_session child."""
    if process.pid is None:
        return
    try:
        pgid = os.getpgid(process.pid)
    except ProcessLookupError:
        process.poll()
        return
    # Own only the session we created: session leader pid equals process group.
    if pgid != process.pid:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=TERMINATION_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            pass
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=TERMINATION_GRACE_SECONDS)
        return
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    try:
        process.wait(timeout=TERMINATION_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        pass


def _run_codex_exec(
    argv: list[str],
    *,
    prompt: str,
) -> subprocess.CompletedProcess[str]:
    """Run one Codex exec with a hard wall-clock ceiling and group cleanup."""
    process = subprocess.Popen(
        argv,
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
        start_new_session=True,
    )
    try:
        process.communicate(
            input=prompt,
            timeout=INVOCATION_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        _terminate_owned_process_group(process)
        try:
            process.communicate(timeout=TERMINATION_GRACE_SECONDS)
        except (subprocess.TimeoutExpired, ValueError, OSError):
            pass
        raise
    except Exception:
        _terminate_owned_process_group(process)
        raise
    returncode = 0 if process.returncode is None else process.returncode
    return subprocess.CompletedProcess(argv, returncode)


class CodexProviderAdapter:
    """Expose Codex as one proposal-only provider implementation."""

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
            "codex",
            repository_root=self._repository_root,
            environ=self._environ,
            path_lookup=shutil.which,
        )

    def capability_contract(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "record_type": "provider_capability_contract",
            "provider_id": "codex",
            "display_name": "Codex CLI",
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
            version_result = subprocess.run(
                [executable, "--version"],
                text=True,
                capture_output=True,
                check=False,
                timeout=PROBE_TIMEOUT_SECONDS,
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
            if version_result is None
            else _first_bounded_line(version_result.stdout)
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
            authentication_result = subprocess.run(
                [executable, "login", "status"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=PROBE_TIMEOUT_SECONDS,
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
        if (
            authentication_result is None
            or authentication_result.returncode != 0
        ):
            return {
                "availability": "available",
                "authentication": "not_authenticated",
                "readiness": "not_ready",
                "executable": executable,
                "version": version,
                "selected_model": None,
                "reason": "authentication_check_failed",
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
                "Codex became unavailable after provider readiness validation."
            )
        repository = Path(invocation["repository_root"])
        with tempfile.TemporaryDirectory(prefix="workbench-provider-") as temporary:
            schema_path = Path(temporary) / "proposal-schema.json"
            output_path = Path(temporary) / "proposal.json"
            schema_path.write_text(
                json.dumps(
                    invocation["output_schema"],
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                encoding="utf-8",
            )
            argv = codex_exec_argv(
                executable,
                repository,
                schema_path,
                output_path,
            )
            try:
                completed = _run_codex_exec(
                    argv,
                    prompt=invocation["prompt"],
                )
            except subprocess.TimeoutExpired as exc:
                raise ProviderProcessTimeoutError(
                    "Codex proposal invocation timed out after "
                    f"{INVOCATION_TIMEOUT_SECONDS} seconds."
                ) from exc
            except OSError as exc:
                raise ProviderInvocationError(
                    f"Unable to invoke Codex CLI: {exc}"
                ) from exc
            if completed.returncode != 0:
                raise ProviderInvocationError(
                    "Codex proposal invocation failed with exit code "
                    f"{completed.returncode}."
                )
            try:
                return json.loads(output_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                raise ProviderInvocationError(
                    "Codex did not produce valid JSON proposal data."
                ) from exc
