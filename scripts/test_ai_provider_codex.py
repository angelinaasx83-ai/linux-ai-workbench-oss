#!/usr/bin/env python3
"""Focused deterministic tests for the Codex CLI provider adapter."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch


SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from ai_provider_codex import (  # noqa: E402
    INVOCATION_TIMEOUT_SECONDS,
    CodexProviderAdapter,
    _run_codex_exec,
    _terminate_owned_process_group,
    codex_exec_argv,
)
from ai_provider_gateway import (  # noqa: E402
    DEFAULT_PROVIDER_ID,
    ProviderGateway,
    ProviderInvocationError,
    UnsupportedCapabilityError,
    default_provider_gateway,
    make_provider_invocation,
)


def invocation(
    capability: str = "bounded_workflow_proposal",
    *,
    prompt: str = "Return one bounded proposal.",
    repository_root: Path | None = None,
) -> dict[str, Any]:
    return make_provider_invocation(
        provider_id="codex",
        requested_capability=capability,
        repository_root=repository_root or Path("/tmp/test-codex-provider"),
        prompt=prompt,
        output_schema={"type": "object"},
    )


def ready_probe() -> dict[str, Any]:
    return {
        "availability": "available",
        "authentication": "authenticated",
        "readiness": "ready",
        "executable": "/test/codex",
        "version": "codex-cli test-version",
        "selected_model": None,
        "reason": "ready",
    }


def expect_invocation_error(action: Any) -> ProviderInvocationError:
    try:
        action()
    except ProviderInvocationError as exc:
        return exc
    raise AssertionError("Expected ProviderInvocationError.")


def write_fake_codex(
    directory: Path,
    *,
    body: str,
) -> Path:
    executable = directory / "codex"
    executable.write_text(
        "#!/usr/bin/env python3\n" + body,
        encoding="utf-8",
    )
    executable.chmod(0o755)
    return executable


def test_contract_and_argv_are_bounded_read_only_and_noninteractive() -> None:
    adapter = CodexProviderAdapter()
    contract = adapter.capability_contract()
    argv = codex_exec_argv(
        "codex",
        Path("/tmp/repository"),
        Path("/tmp/schema.json"),
        Path("/tmp/output.json"),
    )

    assert contract["provider_id"] == "codex"
    assert contract["capabilities"] == [
        "bounded_workflow_proposal",
        "repository_answer",
        "repository_plan",
    ]
    assert contract["invocation_mode"] == "ephemeral_read_only"
    assert argv[:2] == ["codex", "exec"]
    assert "--ephemeral" in argv
    assert argv[argv.index("--sandbox") + 1] == "read-only"
    assert "--ask-for-approval" not in argv
    assert argv[-1] == "-"
    assert "shell=True" not in " ".join(argv)
    assert not any(part in {"bash", "sh", "/bin/sh", "/bin/bash"} for part in argv)
    assert INVOCATION_TIMEOUT_SECONDS == 300


def test_fixed_argv_has_no_caller_controlled_executable_authority() -> None:
    argv = codex_exec_argv(
        "/usr/bin/codex",
        Path("/repo"),
        Path("/schema.json"),
        Path("/out.json"),
    )
    # Executable is the resolved provider binary only; remaining args are fixed flags.
    assert argv[0] == "/usr/bin/codex"
    assert argv[1] == "exec"
    assert "--cd" in argv
    assert "--output-schema" in argv
    assert "--output-last-message" in argv
    # No shell wrapper and no caller-supplied command channel beyond stdin prompt.
    assert "-c" not in argv
    assert "bash" not in argv
    assert "sh" not in argv
    assert "shell=True" not in " ".join(argv)


def test_unavailable_executable_is_explicitly_not_ready() -> None:
    with patch("ai_provider_codex.shutil.which", return_value=None):
        status = CodexProviderAdapter().probe()

    assert status == {
        "availability": "unavailable",
        "authentication": "not_checked",
        "readiness": "not_ready",
        "executable": None,
        "version": None,
        "selected_model": None,
        "reason": "provider_unavailable",
    }


def test_successful_invocation_remains_successful() -> None:
    proposal = {"steps": [{"provider_data": "still untrusted"}]}
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        executable = write_fake_codex(
            root,
            body=(
                "import json, pathlib, sys\n"
                "args = sys.argv[1:]\n"
                "sys.stdin.read()\n"
                "path = pathlib.Path(args[args.index('--output-last-message') + 1])\n"
                f"path.write_text(json.dumps({proposal!r}))\n"
                "raise SystemExit(0)\n"
            ),
        )
        adapter = CodexProviderAdapter()
        with patch("ai_provider_codex.shutil.which", return_value=str(executable)):
            result = adapter.invoke(invocation(repository_root=root))

    assert result == proposal


def test_fixed_bounded_timeout_is_applied() -> None:
    captured: dict[str, Any] = {}

    class FakeProcess:
        pid = 4242
        returncode = 7

        def communicate(self, input=None, timeout=None):  # noqa: A002
            captured["timeout"] = timeout
            captured["input"] = input
            return ("", "")

    with (
        patch("ai_provider_codex.shutil.which", return_value="/test/codex"),
        patch(
            "ai_provider_codex.subprocess.Popen",
            return_value=FakeProcess(),
        ) as popen,
    ):
        error = expect_invocation_error(
            lambda: CodexProviderAdapter().invoke(invocation())
        )

    assert captured["timeout"] == INVOCATION_TIMEOUT_SECONDS
    assert captured["timeout"] == 300
    assert "exit code 7" in str(error)
    kwargs = popen.call_args.kwargs
    assert kwargs["start_new_session"] is True
    assert kwargs["stdout"] is subprocess.DEVNULL
    assert kwargs["stderr"] is subprocess.DEVNULL
    assert kwargs.get("shell", False) is False


def test_timeout_raises_provider_invocation_error_secret_safe() -> None:
    secret_prompt = "SECRET_TOKEN=super-secret-value\n/path/to/credentials.json"

    class TimingOutProcess:
        pid = 5555
        returncode = None

        def communicate(self, input=None, timeout=None):  # noqa: A002
            raise subprocess.TimeoutExpired(cmd=["/test/codex"], timeout=timeout)

        def poll(self):
            return None

        def wait(self, timeout=None):  # noqa: A002
            self.returncode = -signal.SIGTERM
            return self.returncode

        def kill(self):
            self.returncode = -signal.SIGKILL

    process = TimingOutProcess()
    with (
        patch("ai_provider_codex.shutil.which", return_value="/test/codex"),
        patch("ai_provider_codex.subprocess.Popen", return_value=process),
        patch("ai_provider_codex.os.getpgid", return_value=5555),
        patch("ai_provider_codex.os.killpg") as killpg,
    ):
        error = expect_invocation_error(
            lambda: CodexProviderAdapter().invoke(
                invocation(prompt=secret_prompt)
            )
        )

    message = str(error)
    assert "timed out" in message.lower()
    assert "Codex" in message
    assert str(INVOCATION_TIMEOUT_SECONDS) in message
    assert "300" in message
    assert "SECRET_TOKEN" not in message
    assert "super-secret-value" not in message
    assert "credentials.json" not in message
    assert "/tmp" not in message
    assert "workbench-provider-" not in message
    killpg.assert_called()


def test_timed_out_process_is_terminated_and_not_alive() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        pid_path = root / "child.pid"
        alive_path = root / "still-alive"
        executable = write_fake_codex(
            root,
            body=(
                "import os, pathlib, signal, sys, time\n"
                f"pid_path = pathlib.Path({str(pid_path)!r})\n"
                f"alive_path = pathlib.Path({str(alive_path)!r})\n"
                "pid_path.write_text(str(os.getpid()))\n"
                "sys.stdin.read()\n"
                "try:\n"
                "    while True:\n"
                "        alive_path.write_text('alive')\n"
                "        time.sleep(0.05)\n"
                "except Exception:\n"
                "    raise SystemExit(1)\n"
            ),
        )
        import ai_provider_codex as codex_module

        original = codex_module.INVOCATION_TIMEOUT_SECONDS
        codex_module.INVOCATION_TIMEOUT_SECONDS = 0.15
        try:
            with patch(
                "ai_provider_codex.shutil.which",
                return_value=str(executable),
            ):
                error = expect_invocation_error(
                    lambda: CodexProviderAdapter().invoke(
                        invocation(repository_root=root)
                    )
                )
        finally:
            codex_module.INVOCATION_TIMEOUT_SECONDS = original

        assert "timed out" in str(error).lower()
        assert pid_path.exists()
        child_pid = int(pid_path.read_text(encoding="utf-8"))
        # Allow a brief moment for reaping after group termination.
        deadline = time.time() + 2.0
        while time.time() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.05)
        else:
            raise AssertionError(f"Timed-out Codex process {child_pid} remained alive.")


def test_nonzero_exit_remains_classified() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        executable = write_fake_codex(
            root,
            body=(
                "import sys\n"
                "sys.stdin.read()\n"
                "raise SystemExit(17)\n"
            ),
        )
        with patch("ai_provider_codex.shutil.which", return_value=str(executable)):
            error = expect_invocation_error(
                lambda: CodexProviderAdapter().invoke(invocation(repository_root=root))
            )
    assert "exit code 17" in str(error)


def test_missing_and_malformed_proposal_output_fail_closed() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        missing = write_fake_codex(
            root,
            body=(
                "import sys\n"
                "sys.stdin.read()\n"
                "raise SystemExit(0)\n"
            ),
        )
        with patch("ai_provider_codex.shutil.which", return_value=str(missing)):
            missing_error = expect_invocation_error(
                lambda: CodexProviderAdapter().invoke(invocation(repository_root=root))
            )
        assert "valid JSON proposal data" in str(missing_error)

        malformed = write_fake_codex(
            root,
            body=(
                "import pathlib, sys\n"
                "args = sys.argv[1:]\n"
                "sys.stdin.read()\n"
                "path = pathlib.Path(args[args.index('--output-last-message') + 1])\n"
                "path.write_text('not-json')\n"
                "raise SystemExit(0)\n"
            ),
        )
        with patch("ai_provider_codex.shutil.which", return_value=str(malformed)):
            malformed_error = expect_invocation_error(
                lambda: CodexProviderAdapter().invoke(invocation(repository_root=root))
            )
        assert "valid JSON proposal data" in str(malformed_error)


def test_process_group_termination_targets_only_owned_group() -> None:
    process = MagicMock()
    process.pid = 9001
    process.wait.side_effect = [subprocess.TimeoutExpired(cmd=["x"], timeout=1), 0]

    with (
        patch("ai_provider_codex.os.getpgid", return_value=9001),
        patch("ai_provider_codex.os.killpg") as killpg,
    ):
        _terminate_owned_process_group(process)

    assert killpg.call_args_list[0].args == (9001, signal.SIGTERM)
    assert killpg.call_args_list[1].args == (9001, signal.SIGKILL)


def test_run_codex_exec_uses_start_new_session_and_fixed_timeout() -> None:
    class SuccessProcess:
        pid = 11
        returncode = 0

        def communicate(self, input=None, timeout=None):  # noqa: A002
            self.seen_timeout = timeout
            self.seen_input = input
            return ("", "")

    process = SuccessProcess()
    with patch("ai_provider_codex.subprocess.Popen", return_value=process) as popen:
        completed = _run_codex_exec(
            ["/test/codex", "exec", "--ephemeral"],
            prompt="bounded-prompt",
        )

    assert completed.returncode == 0
    assert process.seen_timeout == INVOCATION_TIMEOUT_SECONDS
    assert process.seen_input == "bounded-prompt"
    assert popen.call_args.kwargs["start_new_session"] is True
    assert popen.call_args.args[0][0] == "/test/codex"
    assert popen.call_args.args[0][1] == "exec"


def test_gateway_success_path_preserves_canonical_response() -> None:
    proposal = {"steps": [{"ok": True}]}
    adapter = CodexProviderAdapter()
    gateway = ProviderGateway([adapter])
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        executable = write_fake_codex(
            root,
            body=(
                "import json, pathlib, sys\n"
                "args = sys.argv[1:]\n"
                "sys.stdin.read()\n"
                "path = pathlib.Path(args[args.index('--output-last-message') + 1])\n"
                f"path.write_text(json.dumps({proposal!r}))\n"
                "raise SystemExit(0)\n"
            ),
        )
        with (
            patch.object(adapter, "probe", return_value=ready_probe()),
            patch("ai_provider_codex.shutil.which", return_value=str(executable)),
        ):
            response = gateway.invoke(invocation(repository_root=root))

    assert response == {
        "schema_version": 1,
        "record_type": "provider_response",
        "provider_id": "codex",
        "requested_capability": "bounded_workflow_proposal",
        "proposal": proposal,
    }


def test_unsupported_capability_is_rejected_before_probe_or_invoke() -> None:
    adapter = CodexProviderAdapter()
    gateway = ProviderGateway([adapter])
    with (
        patch.object(adapter, "probe") as probe,
        patch.object(adapter, "invoke") as invoke,
    ):
        try:
            gateway.invoke(invocation("repository_mutation"))
        except UnsupportedCapabilityError:
            pass
        else:
            raise AssertionError("Expected UnsupportedCapabilityError.")

    probe.assert_not_called()
    invoke.assert_not_called()


def test_default_registry_preserves_codex_default() -> None:
    assert default_provider_gateway().provider_ids() == (
        "claude",
        "codex",
        "gemini",
        "ollama",
    )
    assert DEFAULT_PROVIDER_ID == "codex"


def main() -> None:
    tests = [
        test_contract_and_argv_are_bounded_read_only_and_noninteractive,
        test_fixed_argv_has_no_caller_controlled_executable_authority,
        test_unavailable_executable_is_explicitly_not_ready,
        test_successful_invocation_remains_successful,
        test_fixed_bounded_timeout_is_applied,
        test_timeout_raises_provider_invocation_error_secret_safe,
        test_timed_out_process_is_terminated_and_not_alive,
        test_nonzero_exit_remains_classified,
        test_missing_and_malformed_proposal_output_fail_closed,
        test_process_group_termination_targets_only_owned_group,
        test_run_codex_exec_uses_start_new_session_and_fixed_timeout,
        test_gateway_success_path_preserves_canonical_response,
        test_unsupported_capability_is_rejected_before_probe_or_invoke,
        test_default_registry_preserves_codex_default,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} Codex provider adapter tests passed.")


if __name__ == "__main__":
    main()
