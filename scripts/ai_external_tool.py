#!/usr/bin/env python3
"""Minimal deterministic external-tool invocation boundary.

This module is intentionally narrow: explicit executable + argv, bounded
timeout and output size, fail-closed classification, and no shell. It is not
a plugin system, MCP framework, or general automation runtime.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence


DEFAULT_TIMEOUT_SECONDS = 30.0
DEFAULT_MAX_STDOUT_BYTES = 256 * 1024
DEFAULT_MAX_STDERR_BYTES = 64 * 1024

CLASS_SUCCESS = "success"
CLASS_MISSING_EXECUTABLE = "missing_executable"
CLASS_TIMEOUT = "timeout"
CLASS_NONZERO_EXIT = "nonzero_exit"
CLASS_OUTPUT_OVERFLOW = "output_overflow"
CLASS_OS_ERROR = "os_error"


class ExternalToolError(RuntimeError):
    """Base class for fail-closed external tool failures."""

    def __init__(self, message: str, *, classification: str, result: "ToolResult | None" = None):
        super().__init__(message)
        self.classification = classification
        self.result = result


class ToolMissingError(ExternalToolError):
    """Raised when the executable cannot be resolved."""


class ToolTimeoutError(ExternalToolError):
    """Raised when the process exceeds its timeout."""


class ToolNonzeroExitError(ExternalToolError):
    """Raised when the process exits with a nonzero status."""


class ToolOutputError(ExternalToolError):
    """Raised when captured output exceeds configured bounds."""


@dataclass(frozen=True)
class ToolResult:
    """Factual bounded result of one external tool invocation."""

    executable: str
    argv: list[str]
    exit_code: int | None
    stdout: str
    stderr: str
    timed_out: bool
    classification: str
    stdout_truncated: bool
    stderr_truncated: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            "executable": self.executable,
            "argv": list(self.argv),
            "exit_code": self.exit_code,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "timed_out": self.timed_out,
            "classification": self.classification,
            "stdout_truncated": self.stdout_truncated,
            "stderr_truncated": self.stderr_truncated,
        }


def resolve_executable(executable: str, *, path_env: str | None = None) -> str:
    """Resolve an executable path without shell lookup side effects."""
    if not isinstance(executable, str) or not executable.strip():
        raise ToolMissingError(
            "Executable must be a non-empty string.",
            classification=CLASS_MISSING_EXECUTABLE,
        )
    if executable != executable.strip() or "\0" in executable:
        raise ToolMissingError(
            "Executable path is malformed.",
            classification=CLASS_MISSING_EXECUTABLE,
        )
    candidate = Path(executable)
    if candidate.is_absolute() or "/" in executable:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        raise ToolMissingError(
            f"Executable not found or not executable: {executable}",
            classification=CLASS_MISSING_EXECUTABLE,
        )
    search_path = path_env if path_env is not None else os.environ.get("PATH")
    resolved = shutil.which(executable, path=search_path)
    if resolved is None:
        raise ToolMissingError(
            f"Executable not found on PATH: {executable}",
            classification=CLASS_MISSING_EXECUTABLE,
        )
    return resolved


def _bound_text(value: str | bytes | None, limit: int) -> tuple[str, bool]:
    if value is None:
        return "", False
    if isinstance(value, bytes):
        raw = value
    else:
        raw = value.encode("utf-8", errors="replace")
    if len(raw) <= limit:
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="replace"), False
        return value, False
    clipped = raw[:limit]
    text = clipped.decode("utf-8", errors="replace")
    return text + "\n...[truncated]", True


def run_external_tool(
    executable: str,
    argv: Sequence[str],
    *,
    cwd: Path | str | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_stdout_bytes: int = DEFAULT_MAX_STDOUT_BYTES,
    max_stderr_bytes: int = DEFAULT_MAX_STDERR_BYTES,
    env: Mapping[str, str] | None = None,
    check: bool = True,
) -> ToolResult:
    """Run one fixed-argv external command with bounded capture.

    ``argv`` is the complete argument vector excluding the executable. The
    process is always launched with ``shell=False``.
    """
    if not isinstance(argv, (list, tuple)) or any(not isinstance(item, str) for item in argv):
        raise ExternalToolError(
            "Tool argv must be a sequence of strings.",
            classification=CLASS_OS_ERROR,
        )
    if timeout_seconds <= 0:
        raise ExternalToolError(
            "timeout_seconds must be positive.",
            classification=CLASS_OS_ERROR,
        )
    if max_stdout_bytes <= 0 or max_stderr_bytes <= 0:
        raise ExternalToolError(
            "Output byte limits must be positive.",
            classification=CLASS_OS_ERROR,
        )

    resolved = resolve_executable(executable)
    command = [resolved, *list(argv)]
    working = None if cwd is None else str(Path(cwd).expanduser().resolve())
    process_env = None if env is None else {str(key): str(value) for key, value in env.items()}

    try:
        completed = subprocess.run(
            command,
            cwd=working,
            env=process_env,
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
            shell=False,
            timeout=timeout_seconds,
        )
    except FileNotFoundError as exc:
        result = ToolResult(
            executable=resolved,
            argv=list(argv),
            exit_code=None,
            stdout="",
            stderr="",
            timed_out=False,
            classification=CLASS_MISSING_EXECUTABLE,
            stdout_truncated=False,
            stderr_truncated=False,
        )
        raise ToolMissingError(
            f"Executable disappeared before launch: {resolved}",
            classification=CLASS_MISSING_EXECUTABLE,
            result=result,
        ) from exc
    except subprocess.TimeoutExpired as exc:
        stdout, stdout_truncated = _bound_text(exc.stdout, max_stdout_bytes)
        stderr, stderr_truncated = _bound_text(exc.stderr, max_stderr_bytes)
        result = ToolResult(
            executable=resolved,
            argv=list(argv),
            exit_code=None,
            stdout=stdout,
            stderr=stderr,
            timed_out=True,
            classification=CLASS_TIMEOUT,
            stdout_truncated=stdout_truncated,
            stderr_truncated=stderr_truncated,
        )
        raise ToolTimeoutError(
            f"External tool timed out after {timeout_seconds:g}s: {resolved}",
            classification=CLASS_TIMEOUT,
            result=result,
        ) from exc
    except OSError as exc:
        result = ToolResult(
            executable=resolved,
            argv=list(argv),
            exit_code=None,
            stdout="",
            stderr=str(exc),
            timed_out=False,
            classification=CLASS_OS_ERROR,
            stdout_truncated=False,
            stderr_truncated=False,
        )
        raise ExternalToolError(
            f"Unable to execute {resolved}: {exc}",
            classification=CLASS_OS_ERROR,
            result=result,
        ) from exc

    stdout, stdout_truncated = _bound_text(completed.stdout, max_stdout_bytes)
    stderr, stderr_truncated = _bound_text(completed.stderr, max_stderr_bytes)
    if stdout_truncated or stderr_truncated:
        result = ToolResult(
            executable=resolved,
            argv=list(argv),
            exit_code=completed.returncode,
            stdout=stdout,
            stderr=stderr,
            timed_out=False,
            classification=CLASS_OUTPUT_OVERFLOW,
            stdout_truncated=stdout_truncated,
            stderr_truncated=stderr_truncated,
        )
        raise ToolOutputError(
            "External tool output exceeded configured bounds.",
            classification=CLASS_OUTPUT_OVERFLOW,
            result=result,
        )

    if completed.returncode != 0:
        result = ToolResult(
            executable=resolved,
            argv=list(argv),
            exit_code=completed.returncode,
            stdout=stdout,
            stderr=stderr,
            timed_out=False,
            classification=CLASS_NONZERO_EXIT,
            stdout_truncated=False,
            stderr_truncated=False,
        )
        if check:
            detail = stderr.strip() or stdout.strip() or f"exit {completed.returncode}"
            raise ToolNonzeroExitError(
                f"External tool exited nonzero ({completed.returncode}): {detail}",
                classification=CLASS_NONZERO_EXIT,
                result=result,
            )
        return result

    return ToolResult(
        executable=resolved,
        argv=list(argv),
        exit_code=completed.returncode,
        stdout=stdout,
        stderr=stderr,
        timed_out=False,
        classification=CLASS_SUCCESS,
        stdout_truncated=False,
        stderr_truncated=False,
    )
