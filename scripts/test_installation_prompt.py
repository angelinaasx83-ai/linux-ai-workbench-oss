#!/usr/bin/env python3
"""Contract tests for the canonical P5.2 installation prompt."""

from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
PROMPT = ROOT / "INSTALL_PROMPT.md"
README = ROOT / "README.md"


def prompt_text() -> str:
    return PROMPT.read_text(encoding="utf-8")


def test_readme_points_to_prompt_once() -> None:
    text = README.read_text(encoding="utf-8")
    assert text.count("[INSTALL_PROMPT.md](INSTALL_PROMPT.md)") == 1
    assert "AI-guided installation" in text


def test_install_guide_remains_authoritative() -> None:
    text = prompt_text()
    assert "`INSTALL.md` is the canonical procedure" in text
    assert "not a second installation architecture" in text
    assert "Treat INSTALL.md" in text


def test_prompt_enforces_one_step_at_a_time() -> None:
    text = prompt_text()
    assert "Give exactly one command block at a time." in text
    assert "ask the user to paste the factual terminal output" in text
    assert "Never claim PASS without matching terminal evidence." in text


def test_prompt_preserves_stop_conditions() -> None:
    text = prompt_text()
    required = [
        "If a prerequisite is missing, stop",
        "If the public HTTPS clone fails, stop",
        "If the target directory already exists, stop",
        "If repository path, branch, origin URL or worktree state differs",
        "If ./ai doctor fails, stop",
        "If ./ai selftest fails",
    ]
    for value in required:
        assert value in text


def test_prompt_does_not_request_secrets_or_privilege() -> None:
    text = prompt_text().lower()
    assert "never request passwords" in text
    assert "ssh private keys" in text
    assert "never use sudo" in text
    forbidden = (
        "sudo apt",
        "sudo dnf",
        "sudo pacman",
        "git reset --hard",
        "git push --force",
    )
    assert not any(value in text for value in forbidden)


def test_prompt_preserves_canonical_identity_and_order() -> None:
    text = prompt_text()
    ordered = [
        "Step 1 — prerequisites",
        "Step 2 — canonical clone",
        "Step 3 — repository identity",
        "Step 4 — health",
        "Step 5 — first factual success",
        "Step 6 — project context",
    ]
    positions = [text.index(value) for value in ordered]
    assert positions == sorted(positions)
    assert "~/projects/linux-ai-workbench-oss" in text
    assert "https://github.com/angelinaasx83-ai/linux-ai-workbench-oss.git" in text


def test_prompt_requires_factual_completion_evidence() -> None:
    text = prompt_text()
    assert "READY: core Workbench foundation is healthy." in text
    assert text.count("SELFTEST: PASS") >= 2
    assert text.count("Memory contract: PASS") >= 2
    assert "INSTALLATION PASS" in text
    assert "INSTALLATION STOP" in text


def test_provider_configuration_is_deferred() -> None:
    text = prompt_text()
    assert "Provider and Codex configuration belong to P5.3." in text
    assert "KDE clipboard integration is optional." in text


def main() -> None:
    tests = [
        test_readme_points_to_prompt_once,
        test_install_guide_remains_authoritative,
        test_prompt_enforces_one_step_at_a_time,
        test_prompt_preserves_stop_conditions,
        test_prompt_does_not_request_secrets_or_privilege,
        test_prompt_preserves_canonical_identity_and_order,
        test_prompt_requires_factual_completion_evidence,
        test_provider_configuration_is_deferred,
    ]
    for test in tests:
        test()
    print(
        f"PASS: {len(tests)}/{len(tests)} "
        "installation prompt contract tests passed."
    )


if __name__ == "__main__":
    main()
