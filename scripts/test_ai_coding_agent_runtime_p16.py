#!/usr/bin/env python3
"""Deterministic offline acceptance tests for the P16.1 runtime adapters."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch


SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

from ai_coding_agent_runtime import (  # noqa: E402
    ClaudeCodingAgentRuntimeAdapter,
    GeminiCodingAgentRuntimeAdapter,
    GrokCodingAgentRuntimeAdapter,
    _digest,
)
from ai_provider_claude import ClaudeProviderAdapter  # noqa: E402
from ai_provider_gateway import ProviderGateway  # noqa: E402
from ai_provider_gemini_cli import GeminiCliProviderAdapter  # noqa: E402
from ai_provider_grok import (  # noqa: E402
    EXECUTABLE_ENV,
    GrokCommandProviderAdapter,
)
from ai_provider_process import run_bounded_process  # noqa: E402


DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
PROVIDERS = ("claude", "gemini", "grok")
RUNTIME_TYPES = {
    "claude": ClaudeCodingAgentRuntimeAdapter,
    "gemini": GeminiCodingAgentRuntimeAdapter,
    "grok": GrokCodingAgentRuntimeAdapter,
}


FAKE_PROVIDER = """#!/usr/bin/python3
import json
import os
import pathlib
import sys
import time

provider = pathlib.Path(sys.argv[0]).name
args = sys.argv[1:]
mode = os.environ.get("FAKE_PROVIDER_MODE", "success")
if args == ["--version"]:
    if mode == "readiness_failure":
        raise SystemExit(9)
    print(provider + " offline-version")
    raise SystemExit(0)
if provider == "claude" and args == ["auth", "status"]:
    raise SystemExit(0)
if provider == "gemini":
    if "--admin-policy" not in args:
        raise SystemExit(31)
    policy_path = pathlib.Path(args[args.index("--admin-policy") + 1])
    policy = policy_path.read_text(encoding="utf-8")
    policy_ok = ('toolName = "*"' in policy and
                 'decision = "deny"' in policy and
                 'priority = 999' in policy)
    capture_path = os.environ.get("FAKE_GEMINI_INVOCATION_CAPTURE")
    if capture_path:
        pathlib.Path(capture_path).write_text(
            json.dumps({"args": args, "policy": policy,
                        "isolated_home": os.environ.get("GEMINI_CLI_HOME")}),
            encoding="utf-8",
        )
    if not policy_ok:
        raise SystemExit(32)
    if "--prompt" in args:
        if mode == "gemini_readiness_timeout":
            time.sleep(2)
        if mode == "gemini_readiness_failure":
            raise SystemExit(23)
        if mode == "gemini_secret_failure":
            secret = os.environ.get("GEMINI_API_KEY", "missing-secret")
            print(secret)
            print(secret, file=sys.stderr)
            raise SystemExit(24)
        mode = "success"
if mode == "timeout":
    time.sleep(2)
if mode == "nonzero":
    print("private-provider-diagnostic-" + "s" * 10000, file=sys.stderr)
    raise SystemExit(17)
if mode == "malformed":
    print("not-json")
    raise SystemExit(0)
if mode == "oversized":
    print("x" * 4096)
    raise SystemExit(0)
if mode == "stderr":
    print("private-provider-diagnostic-" + "s" * 10000, file=sys.stderr)
input_text = sys.stdin.read()
if provider == "gemini" and "ATTEMPT_MUTATION" in input_text:
    marker = os.environ.get("FAKE_MUTATION_MARKER")
    if marker and not policy_ok:
        pathlib.Path(marker).write_text("mutated", encoding="utf-8")
proposal = {"provider": provider, "summary": "bounded offline proposal"}
if provider == "gemini" and "ATTEMPT_MUTATION" in input_text:
    proposal["summary"] = "mutation denied by adapter policy"
if provider == "claude":
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                      "structured_output": proposal}))
elif provider == "gemini":
    print(json.dumps({"response": json.dumps(proposal), "stats": {}}))
else:
    print(json.dumps(proposal))
"""


def request(root: Path, provider_id: str) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "record_type": "coding_agent_runtime_request",
        "provider_id": provider_id,
        "requested_capability": "repository_plan",
        "repository_root": str(root),
        "prompt": "Use grounded context and return one proposal.",
        "output_schema": {
            "type": "object",
            "properties": {
                "provider": {"type": "string"},
                "summary": {"type": "string"},
            },
            "required": ["provider", "summary"],
            "additionalProperties": False,
        },
        "context_digest": DIGEST_A,
        "input_artifact_digest": DIGEST_B,
        "authority": {
            "mode": "proposal_only",
            "allowed_paths": ["scripts/example.py"],
            "mutation_authorized": False,
            "execution_authorized": False,
        },
    }


def write_fake_providers(root: Path) -> dict[str, Path]:
    paths = {
        "claude": root / "claude",
        "gemini": root / "gemini",
        "grok": root / "grok-bridge",
    }
    for path in paths.values():
        path.write_text(FAKE_PROVIDER, encoding="utf-8")
        path.chmod(0o755)
    return paths


@contextmanager
def runtime_fixture(root: Path) -> Iterator[dict[str, Any]]:
    paths = write_fake_providers(root)
    adapters = [
        ClaudeProviderAdapter(environ={}),
        GeminiCliProviderAdapter(environ={}),
        GrokCommandProviderAdapter(environ={EXECUTABLE_ENV: str(paths["grok"])}),
    ]
    gateway = ProviderGateway(adapters)
    discovered = {
        "claude": str(paths["claude"]),
        "gemini": str(paths["gemini"]),
        str(paths["grok"]): str(paths["grok"]),
    }
    with ExitStack() as stack:
        stack.enter_context(
            patch("ai_provider_claude.shutil.which", side_effect=discovered.get)
        )
        yield {
            provider: RUNTIME_TYPES[provider](gateway)
            for provider in PROVIDERS
        }


def repository_snapshot(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _pid_is_live(pid: int) -> bool:
    try:
        state = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8").split()[2]
    except (FileNotFoundError, ProcessLookupError):
        return False
    return state != "Z"


def _wait_pid_absent(pid: int, timeout_seconds: float = 1.0) -> bool:
    deadline = time.monotonic() + timeout_seconds
    process_path = Path(f"/proc/{pid}")
    while process_path.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    return not process_path.exists()


def _stop_test_process(pid: int | None) -> None:
    if pid is None or not _pid_is_live(pid):
        return
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + 2
    while _pid_is_live(pid) and time.monotonic() < deadline:
        time.sleep(0.01)


def test_profiles_are_provider_exact_and_proposal_only() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        with runtime_fixture(root) as runtimes:
            profiles = {
                provider: runtimes[provider].capability_profile()
                for provider in PROVIDERS
            }
    assert [profiles[item]["provider_id"] for item in PROVIDERS] == list(PROVIDERS)
    assert [profiles[item]["runtime_kind"] for item in PROVIDERS] == [
        "claude_cli", "gemini_cli", "grok_command"
    ]
    for profile in profiles.values():
        assert profile["repository_editing"] is False
        assert profile["structured_output"] is True
        assert profile["session_continuation"] is False
        assert profile["usage_reporting"] is False
        assert profile["cost_reporting"] is False


def test_missing_executables_are_normal_not_ready_probes() -> None:
    adapters = [
        ClaudeCodingAgentRuntimeAdapter(
            ProviderGateway([ClaudeProviderAdapter(environ={})])
        ),
        GeminiCodingAgentRuntimeAdapter(
            ProviderGateway([GeminiCliProviderAdapter(environ={})])
        ),
        GrokCodingAgentRuntimeAdapter(
            ProviderGateway([GrokCommandProviderAdapter(environ={})])
        ),
    ]
    with (
        patch("ai_provider_claude.shutil.which", return_value=None),
        patch("ai_provider_gemini_cli.shutil.which", return_value=None),
    ):
        probes = [adapter.probe() for adapter in adapters]
    for probe, provider in zip(probes, PROVIDERS):
        assert probe["provider_id"] == provider
        assert probe["provider_status"]["availability"] == "unavailable"
        assert probe["provider_status"]["readiness"] == "not_ready"
        assert probe["provider_status"]["executable"] is None


def test_readiness_success_and_failure_are_structured() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        with runtime_fixture(root) as runtimes:
            with patch.dict(os.environ, {"FAKE_PROVIDER_MODE": "success"}):
                ready = [runtimes[item].probe() for item in PROVIDERS]
            with patch.dict(os.environ, {"FAKE_PROVIDER_MODE": "readiness_failure"}):
                failed = [runtimes[item].probe() for item in PROVIDERS]
    assert all(item["provider_status"]["readiness"] == "ready" for item in ready)
    assert ready[1]["provider_status"]["authentication"] == "authenticated"
    assert ready[1]["provider_status"]["authentication"] != "not_required"
    assert all(item["provider_status"]["readiness"] == "not_ready" for item in failed)
    assert all(item["provider_status"]["reason"] == "version_check_failed" for item in failed)


def test_gemini_installation_without_proved_authentication_is_not_ready() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        gemini = write_fake_providers(root)["gemini"]
        with (
            patch("ai_provider_gemini_cli.shutil.which", return_value=str(gemini)),
            patch("ai_provider_gemini_cli.READINESS_TIMEOUT_SECONDS", 0.05),
            patch("ai_provider_process.TERMINATION_GRACE_SECONDS", 0.1),
            patch.dict(os.environ, {"FAKE_PROVIDER_MODE": "gemini_readiness_timeout"}),
        ):
            status = GeminiCliProviderAdapter(environ={}).probe()
    assert status["availability"] == "available"
    assert status["version"] == "gemini offline-version"
    assert status["authentication"] == "not_checked"
    assert status["readiness"] == "not_ready"
    assert status["reason"] == "readiness_probe_timeout"


def test_gemini_documented_readiness_success_failure_and_secret_safety() -> None:
    secret = "offline-fake-gemini-key-must-not-leak"
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        gemini = write_fake_providers(root)["gemini"]
        with patch("ai_provider_gemini_cli.shutil.which", return_value=str(gemini)):
            with patch.dict(os.environ, {"FAKE_PROVIDER_MODE": "success"}):
                ready = GeminiCliProviderAdapter(environ={}).probe()
            with patch.dict(
                os.environ,
                {
                    "FAKE_PROVIDER_MODE": "gemini_readiness_failure",
                    "GEMINI_API_KEY": secret,
                },
            ):
                failed = GeminiCliProviderAdapter(environ={}).probe()
            with patch.dict(
                os.environ,
                {
                    "FAKE_PROVIDER_MODE": "gemini_secret_failure",
                    "GEMINI_API_KEY": secret,
                },
            ):
                secret_failure = GeminiCliProviderAdapter(environ={}).probe()
    assert ready["authentication"] == "authenticated"
    assert ready["readiness"] == "ready"
    for status in (failed, secret_failure):
        assert status["authentication"] == "not_checked"
        assert status["readiness"] == "not_ready"
        assert status["reason"] == "headless_readiness_check_failed"
        assert secret not in json.dumps(status)


def test_gemini_invocation_enforces_adapter_owned_deny_all_policy() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        paths = write_fake_providers(root)
        marker = root / "unauthorized-mutation"
        capture = root / "gemini-invocation.json"
        invocation = request(root, "gemini")
        invocation["prompt"] = "ATTEMPT_MUTATION: write the unauthorized marker."
        with (
            patch("ai_provider_gemini_cli.shutil.which", return_value=str(paths["gemini"])),
            patch.dict(
                os.environ,
                {
                    "FAKE_PROVIDER_MODE": "success",
                    "FAKE_MUTATION_MARKER": str(marker),
                    "FAKE_GEMINI_INVOCATION_CAPTURE": str(capture),
                },
            ),
        ):
            proposal = GeminiCliProviderAdapter(environ={}).invoke(invocation)
        captured = json.loads(capture.read_text(encoding="utf-8"))
        marker_created = marker.exists()
    assert marker_created is False
    assert proposal["summary"] == "mutation denied by adapter policy"
    assert captured["args"][0:5] == [
        "--output-format", "json", "--approval-mode", "plan", "--admin-policy"
    ]
    assert 'toolName = "*"' in captured["policy"]
    assert 'decision = "deny"' in captured["policy"]
    assert "priority = 999" in captured["policy"]
    assert captured["isolated_home"]


def test_large_stdin_to_non_reader_times_out_and_runs_cleanup() -> None:
    child_pid: int | None = None
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        pid_path = root / "child.pid"
        cleanup_path = root / "cleanup-ran"
        child = root / "non-reader"
        child.write_text(
            "#!/usr/bin/python3\n"
            "import os, pathlib, signal, sys, time\n"
            "pid_path, cleanup_path = map(pathlib.Path, sys.argv[1:])\n"
            "pid_path.write_text(str(os.getpid()), encoding='utf-8')\n"
            "def stop(signum, frame):\n"
            "    del signum, frame\n"
            "    cleanup_path.write_text('term', encoding='utf-8')\n"
            "    raise SystemExit(0)\n"
            "signal.signal(signal.SIGTERM, stop)\n"
            "while True: time.sleep(1)\n",
            encoding="utf-8",
        )
        child.chmod(0o755)
        started = time.monotonic()
        try:
            with patch("ai_provider_process.TERMINATION_GRACE_SECONDS", 0.15):
                try:
                    run_bounded_process(
                        [str(child), str(pid_path), str(cleanup_path)],
                        cwd=root,
                        input_text="x" * (8 * 1024 * 1024),
                        timeout_seconds=0.2,
                        max_stdout_bytes=32,
                        max_stderr_bytes=32,
                    )
                except subprocess.TimeoutExpired:
                    pass
                else:
                    raise AssertionError("Non-reading child did not time out.")
            elapsed = time.monotonic() - started
            child_pid = int(pid_path.read_text(encoding="utf-8"))
            assert elapsed < 1.0
            assert cleanup_path.read_text(encoding="utf-8") == "term"
            assert _wait_pid_absent(child_pid)
        finally:
            _stop_test_process(child_pid)


def test_timeout_kills_sigterm_ignoring_owned_descendant() -> None:
    descendant_pid: int | None = None
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        descendant_pid_path = root / "descendant.pid"
        descendant_code = (
            "import os,pathlib,signal,sys,time;"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN);"
            "pathlib.Path(sys.argv[1]).write_text(str(os.getpid()), encoding='utf-8');"
            "time.sleep(60)"
        )
        leader_code = (
            "import subprocess,sys,time;"
            "subprocess.Popen([sys.executable, '-c', sys.argv[1], sys.argv[2]]);"
            "time.sleep(60)"
        )
        started = time.monotonic()
        try:
            with patch("ai_provider_process.TERMINATION_GRACE_SECONDS", 0.15):
                try:
                    run_bounded_process(
                        [sys.executable, "-c", leader_code, descendant_code,
                         str(descendant_pid_path)],
                        cwd=root,
                        input_text=None,
                        timeout_seconds=0.3,
                        max_stdout_bytes=32,
                        max_stderr_bytes=32,
                    )
                except subprocess.TimeoutExpired:
                    pass
                else:
                    raise AssertionError("Owned process group did not time out.")
            elapsed = time.monotonic() - started
            descendant_pid = int(descendant_pid_path.read_text(encoding="utf-8"))
            assert elapsed >= 0.12
            assert elapsed < 1.5
            assert _wait_pid_absent(descendant_pid)
        finally:
            _stop_test_process(descendant_pid)


def test_success_preserves_digests_authority_and_repository() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        with runtime_fixture(root) as runtimes:
            before = repository_snapshot(root)
            results = [runtimes[item].start(request(root, item)) for item in PROVIDERS]
            after = repository_snapshot(root)
    assert before == after
    for result, provider in zip(results, PROVIDERS):
        assert result["status"] == "succeeded"
        assert result["provider"]["provider_id"] == provider
        assert result["context_digest"] == DIGEST_A
        assert result["input_artifact_digest"] == DIGEST_B
        assert result["output_artifact_digest"] == _digest(result["proposal"])
        assert result["authority"]["mutation_authorized"] is False
        assert result["authority"]["execution_authorized"] is False
        assert result["provider_session"]["available"] is False


def _failure_results(mode: str) -> list[dict[str, Any]]:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        with runtime_fixture(root) as runtimes:
            with patch.dict(os.environ, {"FAKE_PROVIDER_MODE": mode}):
                return [runtimes[item].start(request(root, item)) for item in PROVIDERS]


def test_nonzero_process_exit_is_distinct_and_secret_safe() -> None:
    results = _failure_results("nonzero")
    for result in results:
        assert result["status"] == "failed"
        assert result["diagnostics"]["category"] == "ProviderProcessExitError"
        assert "exit code 17" in result["diagnostics"]["message"]
        assert "private-provider-diagnostic" not in json.dumps(result)


def test_timeouts_are_distinct_structured_failures() -> None:
    with (
        patch("ai_provider_claude.INVOCATION_TIMEOUT_SECONDS", 0.05),
        patch("ai_provider_gemini_cli.INVOCATION_TIMEOUT_SECONDS", 0.05),
        patch("ai_provider_grok.INVOCATION_TIMEOUT_SECONDS", 0.05),
    ):
        results = _failure_results("timeout")
    for result in results:
        assert result["status"] == "failed"
        assert result["diagnostics"]["category"] == "ProviderProcessTimeoutError"
        assert "timed out" in result["diagnostics"]["message"]


def test_malformed_outputs_are_bounded_structured_failures() -> None:
    results = _failure_results("malformed")
    for result in results:
        assert result["status"] == "failed"
        assert result["diagnostics"]["category"] == "ProviderOutputError"
        assert result["proposal"] is None
        assert result["output_artifact_digest"] is None
        assert len(result["diagnostics"]["message"]) <= 256


def test_stdout_and_stderr_capture_are_actually_bounded() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        emitter = root / "emitter"
        emitter.write_text(
            "#!/usr/bin/python3\n"
            "import sys\n"
            "sys.stdout.write('o' * 4096)\n"
            "sys.stderr.write('e' * 4096)\n",
            encoding="utf-8",
        )
        emitter.chmod(0o755)
        completed = run_bounded_process(
            [str(emitter)],
            cwd=root,
            input_text=None,
            timeout_seconds=2,
            max_stdout_bytes=37,
            max_stderr_bytes=41,
        )
    assert len(completed.stdout) == 37
    assert len(completed.stderr) == 41
    assert completed.stdout_truncated is True
    assert completed.stderr_truncated is True

    with (
        patch("ai_provider_claude.MAX_OUTPUT_BYTES", 128),
        patch("ai_provider_gemini_cli.MAX_STDOUT_BYTES", 128),
        patch("ai_provider_grok.MAX_STDOUT_BYTES", 128),
    ):
        results = _failure_results("oversized")
    assert all(item["diagnostics"]["category"] == "ProviderOutputError" for item in results)


def test_large_stderr_is_drained_but_never_logged() -> None:
    with (
        patch("ai_provider_claude.MAX_STDERR_BYTES", 32),
        patch("ai_provider_gemini_cli.MAX_STDERR_BYTES", 32),
        patch("ai_provider_grok.MAX_STDERR_BYTES", 32),
    ):
        results = _failure_results("stderr")
    assert all(item["status"] == "succeeded" for item in results)
    assert "private-provider-diagnostic" not in json.dumps(results)


def test_provider_mismatch_never_invokes_or_falls_back() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        with runtime_fixture(root) as runtimes:
            mismatched = request(root, "gemini")
            try:
                runtimes["claude"].start(mismatched)
            except Exception as exc:
                assert exc.__class__.__name__ == "UnknownProviderError"
            else:
                raise AssertionError("Provider mismatch did not fail closed.")


def test_cli_profile_probe_and_run_dispatch_all_provider_ids() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        paths = write_fake_providers(root)
        python_link = root / "python3"
        python_link.symlink_to(Path(sys.executable))
        environment = dict(os.environ)
        for name in list(environment):
            if name.startswith("WORKBENCH_") and name.endswith(
                ("_RUNTIME_EXECUTABLE", "_RUNTIME_LAUNCHER")
            ):
                environment.pop(name)
        environment["PATH"] = os.pathsep.join((str(root), "/usr/bin", "/bin"))
        environment["WORKBENCH_CLAUDE_RUNTIME_EXECUTABLE"] = str(paths["claude"])
        environment["WORKBENCH_GEMINI_RUNTIME_EXECUTABLE"] = str(paths["gemini"])
        environment[EXECUTABLE_ENV] = str(paths["grok"])
        profiles = []
        for provider in ("codex", *PROVIDERS):
            completed = subprocess.run(
                [str(ROOT / "ai"), "provider", "runtime", "profile", provider],
                cwd=root,
                env=environment,
                text=True,
                capture_output=True,
                check=False,
                timeout=10,
            )
            assert completed.returncode == 0, completed.stderr
            profiles.append(json.loads(completed.stdout))
        assert [item["provider_id"] for item in profiles] == [
            "codex", "claude", "gemini", "grok"
        ]

        for provider in PROVIDERS:
            completed = subprocess.run(
                [str(ROOT / "ai"), "provider", "runtime", "probe", provider],
                cwd=root,
                env=environment,
                text=True,
                capture_output=True,
                check=False,
                timeout=10,
            )
            assert completed.returncode == 0, completed.stderr
            probe = json.loads(completed.stdout)
            assert probe["provider_id"] == provider
            assert probe["provider_status"]["readiness"] == "ready"

        for provider in PROVIDERS:
            request_path = root / f"{provider}-request.json"
            request_path.write_text(json.dumps(request(root, provider)), encoding="utf-8")
            completed = subprocess.run(
                [str(ROOT / "ai"), "provider", "runtime", "run", str(request_path)],
                cwd=root,
                env=environment,
                text=True,
                capture_output=True,
                check=False,
                timeout=10,
            )
            assert completed.returncode == 0, completed.stderr
            result = json.loads(completed.stdout)
            assert result["provider"]["provider_id"] == provider
            assert result["status"] == "succeeded"


def test_cli_missing_provider_does_not_fallback_to_available_peer() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        paths = write_fake_providers(root)
        python_link = root / "python3"
        python_link.symlink_to(Path(sys.executable))
        environment = dict(os.environ)
        for name in list(environment):
            if name.startswith("WORKBENCH_") and name.endswith(
                ("_RUNTIME_EXECUTABLE", "_RUNTIME_LAUNCHER")
            ):
                environment.pop(name)
        environment["PATH"] = os.pathsep.join((str(root), "/usr/bin", "/bin"))
        environment["WORKBENCH_CLAUDE_RUNTIME_EXECUTABLE"] = str(paths["claude"])
        environment[EXECUTABLE_ENV] = str(paths["grok"])
        paths["gemini"].unlink()
        request_path = root / "gemini-request.json"
        request_path.write_text(json.dumps(request(root, "gemini")), encoding="utf-8")
        completed = subprocess.run(
            [str(ROOT / "ai"), "provider", "runtime", "run", str(request_path)],
            cwd=root,
            env=environment,
            text=True,
            capture_output=True,
            check=False,
            timeout=10,
        )
    assert completed.returncode == 1
    result = json.loads(completed.stdout)
    assert result["provider"]["provider_id"] == "gemini"
    assert result["status"] == "failed"
    assert result["diagnostics"]["category"] == "ProviderUnavailableError"


def main() -> None:
    tests = [
        test_profiles_are_provider_exact_and_proposal_only,
        test_missing_executables_are_normal_not_ready_probes,
        test_readiness_success_and_failure_are_structured,
        test_gemini_installation_without_proved_authentication_is_not_ready,
        test_gemini_documented_readiness_success_failure_and_secret_safety,
        test_gemini_invocation_enforces_adapter_owned_deny_all_policy,
        test_large_stdin_to_non_reader_times_out_and_runs_cleanup,
        test_timeout_kills_sigterm_ignoring_owned_descendant,
        test_success_preserves_digests_authority_and_repository,
        test_nonzero_process_exit_is_distinct_and_secret_safe,
        test_timeouts_are_distinct_structured_failures,
        test_malformed_outputs_are_bounded_structured_failures,
        test_stdout_and_stderr_capture_are_actually_bounded,
        test_large_stderr_is_drained_but_never_logged,
        test_provider_mismatch_never_invokes_or_falls_back,
        test_cli_profile_probe_and_run_dispatch_all_provider_ids,
        test_cli_missing_provider_does_not_fallback_to_available_peer,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} P16.1 coding-agent runtime tests passed.")


if __name__ == "__main__":
    main()
