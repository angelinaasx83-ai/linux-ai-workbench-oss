#!/usr/bin/env python3
"""Bounded owned-process support shared by proposal-only CLI providers."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Mapping, Sequence

from ai_provider_gateway import ProviderInvocationError


TERMINATION_GRACE_SECONDS = 2


class ProviderProcessTimeoutError(ProviderInvocationError):
    """A provider process exceeded its wall-clock budget."""


class ProviderProcessExitError(ProviderInvocationError):
    """A provider process returned a nonzero exit status."""


class ProviderOutputError(ProviderInvocationError):
    """A provider process returned malformed or over-limit output."""


@dataclass(frozen=True)
class BoundedProcessResult:
    returncode: int
    stdout: bytes
    stderr: bytes
    stdout_truncated: bool
    stderr_truncated: bool


def _owned_process_group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _terminate_owned_process_group(
    process: subprocess.Popen[bytes],
    pgid: int,
) -> None:
    """Terminate every member of the session-owned process group, then reap its leader."""
    try:
        os.killpg(pgid, signal.SIGTERM)
    except ProcessLookupError:
        pass

    grace_deadline = time.monotonic() + TERMINATION_GRACE_SECONDS
    while True:
        process.poll()
        if not _owned_process_group_exists(pgid):
            break
        remaining = grace_deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.02, remaining))

    if _owned_process_group_exists(pgid):
        try:
            os.killpg(pgid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    try:
        process.wait(timeout=TERMINATION_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except ProcessLookupError:
            pass
        try:
            process.wait(timeout=TERMINATION_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            pass


def _write_input(stream: BinaryIO, value: bytes) -> None:
    try:
        stream.write(value)
        stream.flush()
    except (BrokenPipeError, OSError):
        return
    finally:
        try:
            stream.close()
        except OSError:
            pass


def _drain_bounded(
    stream: BinaryIO,
    limit: int,
    retained: bytearray,
    truncated: list[bool],
) -> None:
    try:
        while True:
            chunk = stream.read(8192)
            if not chunk:
                return
            remaining = limit - len(retained)
            if remaining > 0:
                retained.extend(chunk[:remaining])
            if len(chunk) > remaining:
                truncated[0] = True
    finally:
        stream.close()


def run_bounded_process(
    argv: Sequence[str],
    *,
    cwd: Path | None,
    input_text: str | None,
    timeout_seconds: float,
    max_stdout_bytes: int,
    max_stderr_bytes: int,
    env: Mapping[str, str] | None = None,
) -> BoundedProcessResult:
    """Run one argv-only child and retain at most the declared stream bounds."""
    if not argv or any(not isinstance(item, str) or not item for item in argv):
        raise ValueError("Provider argv must contain non-empty strings.")
    if timeout_seconds <= 0 or max_stdout_bytes < 0 or max_stderr_bytes < 0:
        raise ValueError("Provider process bounds must be positive.")
    input_bytes = None if input_text is None else input_text.encode("utf-8")
    process = subprocess.Popen(
        list(argv),
        cwd=None if cwd is None else str(cwd),
        stdin=subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=None if env is None else dict(env),
        start_new_session=True,
    )
    process_group = process.pid
    deadline = time.monotonic() + timeout_seconds
    assert process.stdout is not None
    assert process.stderr is not None
    stdout = bytearray()
    stderr = bytearray()
    stdout_truncated = [False]
    stderr_truncated = [False]
    readers = [
        threading.Thread(
            target=_drain_bounded,
            args=(process.stdout, max_stdout_bytes, stdout, stdout_truncated),
            daemon=True,
        ),
        threading.Thread(
            target=_drain_bounded,
            args=(process.stderr, max_stderr_bytes, stderr, stderr_truncated),
            daemon=True,
        ),
    ]
    for reader in readers:
        reader.start()
    writer = None
    if input_bytes is not None:
        assert process.stdin is not None
        writer = threading.Thread(
            target=_write_input,
            args=(process.stdin, input_bytes),
            daemon=True,
        )
        writer.start()
    try:
        process.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        _terminate_owned_process_group(process, process_group)
        raise
    except BaseException:
        _terminate_owned_process_group(process, process_group)
        raise
    finally:
        resources = [*readers]
        if writer is not None:
            resources.append(writer)
        join_deadline = time.monotonic() + TERMINATION_GRACE_SECONDS
        for resource in resources:
            resource.join(timeout=max(0, join_deadline - time.monotonic()))
        for stream, resource in (
            (process.stdin, writer),
            (process.stdout, readers[0]),
            (process.stderr, readers[1]),
        ):
            if stream is not None and resource is not None and resource.is_alive():
                try:
                    stream.close()
                except OSError:
                    pass
        for reader in readers:
            reader.join(timeout=TERMINATION_GRACE_SECONDS)
        if writer is not None:
            writer.join(timeout=TERMINATION_GRACE_SECONDS)
    return BoundedProcessResult(
        returncode=0 if process.returncode is None else process.returncode,
        stdout=bytes(stdout),
        stderr=bytes(stderr),
        stdout_truncated=stdout_truncated[0],
        stderr_truncated=stderr_truncated[0],
    )


def first_bounded_line(value: bytes, *, limit: int = 256) -> str | None:
    """Decode one short display-only line without exposing arbitrary diagnostics."""
    try:
        text = value.decode("utf-8")
    except UnicodeError:
        return None
    for line in text.splitlines():
        normalized = line.strip()
        if normalized:
            return normalized[:limit]
    return None
