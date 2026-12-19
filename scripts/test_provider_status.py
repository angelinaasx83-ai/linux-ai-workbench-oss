#!/usr/bin/env python3
"""Regression tests for the provider status and optional provider setup."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


def fake_codex(directory: Path, *, authenticated: bool) -> None:
    executable = directory / "codex"
    auth_exit = "0" if authenticated else "1"
    executable.write_text(
        "#!/usr/bin/env bash\n"
        "if [[ \"${1:-}\" == \"--version\" ]]; then\n"
        "  printf 'codex-cli test-version\\n'\n"
        "  exit 0\n"
        "fi\n"
        "if [[ \"${1:-}\" == \"login\" && \"${2:-}\" == \"status\" ]]; then\n"
        "  printf 'private-auth-output-must-not-escape\\n'\n"
        "  printf 'private-auth-error-must-not-escape\\n' >&2\n"
        f"  exit {auth_exit}\n"
        "fi\n"
        "exit 2\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)


def fake_claude(directory: Path, *, authentication_exit: int) -> None:
    executable = directory / "claude"
    executable.write_text(
        "#!/usr/bin/env bash\n"
        "if [[ \"${1:-}\" == \"--version\" ]]; then\n"
        "  printf '2.1.0 (Claude Code)\\n'\n"
        "  exit 0\n"
        "fi\n"
        "if [[ \"${1:-}\" == \"auth\" && \"${2:-}\" == \"status\" ]]; then\n"
        "  printf 'private-claude-auth-output-must-not-escape\\n'\n"
        "  printf 'private-claude-auth-error-must-not-escape\\n' >&2\n"
        f"  exit {authentication_exit}\n"
        "fi\n"
        "exit 2\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)


def run_status(path: str, *arguments: str) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    environment["PATH"] = path
    return subprocess.run(
        [str(ROOT / "ai"), "provider", "status", *arguments],
        cwd=ROOT,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
    )


def test_authenticated_provider_is_ready() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        fake_codex(directory, authenticated=True)
        result = run_status(f"{directory}:/usr/bin:/bin")
    assert result.returncode == 0
    assert "Version: codex-cli test-version" in result.stdout
    assert "Authentication: AUTHENTICATED" in result.stdout
    assert "READY: Codex provider is available and authenticated." in result.stdout


def test_unauthenticated_provider_fails_closed() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        fake_codex(directory, authenticated=False)
        result = run_status(f"{directory}:/usr/bin:/bin")
    assert result.returncode == 1
    assert "Authentication: NOT AUTHENTICATED" in result.stdout
    assert "NOT READY: Codex authentication check failed." in result.stdout


def test_missing_provider_does_not_claim_readiness() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        result = run_status(f"{temporary}:/usr/bin:/bin")
    assert result.returncode == 1
    assert "CLI: NOT FOUND" in result.stdout
    assert "NOT READY: Codex CLI is unavailable." in result.stdout


def test_claude_status_distinguishes_ready_and_unknown_authentication() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        fake_claude(directory, authentication_exit=0)
        ready = run_status(
            f"{directory}:/usr/bin:/bin",
            "claude",
            "--capability",
            "bounded_workflow_proposal",
            "--json",
        )
        fake_claude(directory, authentication_exit=2)
        unknown = run_status(
            f"{directory}:/usr/bin:/bin",
            "claude",
            "--capability",
            "bounded_workflow_proposal",
            "--json",
        )

    assert ready.returncode == 0, ready.stderr
    ready_status = json.loads(ready.stdout)
    assert ready_status["availability"] == "available"
    assert ready_status["authentication"] == "authenticated"
    assert ready_status["readiness"] == "ready"
    assert ready_status["requested_capability_supported"] is True
    assert unknown.returncode == 1, unknown.stderr
    unknown_status = json.loads(unknown.stdout)
    assert unknown_status["availability"] == "available"
    assert unknown_status["authentication"] == "not_checked"
    assert unknown_status["readiness"] == "not_ready"
    assert unknown_status["reason"] == "authentication_status_unknown"
    assert "private-claude-auth" not in ready.stdout + ready.stderr
    assert "private-claude-auth" not in unknown.stdout + unknown.stderr


def test_help_and_capabilities_report_provider_status_surface() -> None:
    help_result = subprocess.run(
        [str(ROOT / "ai"), "help"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    capability_result = subprocess.run(
        [str(ROOT / "ai"), "capabilities"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )
    assert help_result.returncode == 0
    assert "./ai provider status" in help_result.stdout
    assert "provider      Inspect provider availability, readiness, and capabilities." in help_result.stdout
    assert capability_result.returncode == 0
    assert "Provider-neutral capability and readiness inspection" in capability_result.stdout
    assert (
        "Codex CLI provider adapter: bounded workflow, repository answer and repository plan"
        in capability_result.stdout
    )
    assert (
        "Claude Code CLI provider adapter: bounded workflow, repository answer and repository plan"
        in capability_result.stdout
    )
    assert (
        "Checked-in provider task benchmarks: ./ai provider benchmark <request.json|->"
        in capability_result.stdout
    )
    assert (
        "Benchmark-driven provider routing with hard policy filters: "
        "./ai provider route <request.json|->"
        in capability_result.stdout
    )


def test_machine_status_distinguishes_runtime_and_capability_states() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        fake_codex(directory, authenticated=True)
        result = run_status(
            f"{directory}:/usr/bin:/bin",
            "codex",
            "--capability",
            "bounded_workflow_proposal",
            "--json",
        )
    assert result.returncode == 0, result.stderr
    status = json.loads(result.stdout)
    assert status["record_type"] == "provider_status"
    assert status["availability"] == "available"
    assert status["authentication"] == "authenticated"
    assert status["readiness"] == "ready"
    assert status["provider"]["capabilities"] == [
        "bounded_workflow_proposal",
        "repository_answer",
        "repository_plan",
    ]
    assert status["requested_capability_supported"] is True
    assert "private-auth" not in result.stdout
    assert "private-auth" not in result.stderr


def test_unknown_and_unsupported_provider_requests_fail_closed() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        directory = Path(temporary)
        fake_codex(directory, authenticated=True)
        path = f"{directory}:/usr/bin:/bin"
        unknown = run_status(path, "unknown-provider", "--json")
        unsupported = run_status(
            path,
            "codex",
            "--capability",
            "repository_mutation",
            "--json",
        )
    assert unknown.returncode == 2
    assert json.loads(unknown.stderr)["exception_type"] == (
        "UnknownProviderError"
    )
    assert unsupported.returncode == 1
    status = json.loads(unsupported.stdout)
    assert status["readiness"] == "ready"
    assert status["requested_capability_supported"] is False


def test_setup_document_preserves_secret_and_core_boundaries() -> None:
    text = (ROOT / "PROVIDER_SETUP.md").read_text(encoding="utf-8")
    normalized = " ".join(text.split())
    assert "The core Workbench does not require Codex." in normalized
    assert "Do not paste passwords, API keys, access tokens" in normalized
    assert "provider-neutral gateway" in normalized
    assert "declared capabilities" in normalized
    assert "never grants execution permission" in normalized
    assert "Claude Code is optional" in normalized
    assert '"provider":"claude"' in text
    assert "npm install -g @openai/codex" in text
    assert "codex --login" in text
    assert "claude auth login" in text
    assert "claude auth status" in text
    assert "./ai provider status" in text
    forbidden = (
        "sudo npm",
        "OPENAI_API_KEY=",
        "git reset --hard",
        "git push --force",
    )
    assert not any(value in text for value in forbidden)


def test_agent_planning_boundary_remains_read_only() -> None:
    codex_text = (ROOT / "scripts" / "ai_provider_codex.py").read_text(encoding="utf-8")
    claude_text = (ROOT / "scripts" / "ai_provider_claude.py").read_text(encoding="utf-8")
    assert '"exec"' in codex_text
    assert '"--ephemeral"' in codex_text
    assert '"--sandbox"' in codex_text
    assert '"read-only"' in codex_text
    assert '"--print"' in claude_text
    assert '"--max-turns"' in claude_text
    assert '"--permission-mode"' in claude_text
    assert '"plan"' in claude_text
    assert '"--dangerously-skip-permissions"' not in claude_text


def main() -> None:
    tests = [
        test_authenticated_provider_is_ready,
        test_unauthenticated_provider_fails_closed,
        test_missing_provider_does_not_claim_readiness,
        test_claude_status_distinguishes_ready_and_unknown_authentication,
        test_help_and_capabilities_report_provider_status_surface,
        test_machine_status_distinguishes_runtime_and_capability_states,
        test_unknown_and_unsupported_provider_requests_fail_closed,
        test_setup_document_preserves_secret_and_core_boundaries,
        test_agent_planning_boundary_remains_read_only,
    ]
    for test in tests:
        test()
    print(
        f"PASS: {len(tests)}/{len(tests)} "
        "provider setup contract tests passed."
    )


if __name__ == "__main__":
    main()
