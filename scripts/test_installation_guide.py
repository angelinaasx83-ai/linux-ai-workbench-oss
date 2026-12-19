#!/usr/bin/env python3
"""Contract tests for the canonical P5.1 installation guide."""

from __future__ import annotations

from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
GUIDE = ROOT / "INSTALL.md"
README = ROOT / "README.md"


def test_readme_points_to_one_canonical_guide() -> None:
    text = README.read_text(encoding="utf-8")
    assert text.count("[INSTALL.md](INSTALL.md)") == 1
    assert "single canonical installation path" in text


def test_guide_uses_canonical_repository_identity() -> None:
    text = GUIDE.read_text(encoding="utf-8")
    remote = "https://github.com/angelinaasx83-ai/linux-ai-workbench-oss.git"
    assert f"git clone {remote}" in text
    assert remote in text
    assert "~/projects/linux-ai-workbench-oss" in text


def test_guide_has_ordered_first_success_flow() -> None:
    text = GUIDE.read_text(encoding="utf-8")
    commands = [
        "command -v bash git python3",
        "git clone https://github.com/angelinaasx83-ai/linux-ai-workbench-oss.git",
        "./ai doctor",
        "./ai selftest",
        "./ai context",
    ]
    positions = [text.index(command) for command in commands]
    assert positions == sorted(positions)


def test_guide_preserves_no_privilege_boundary() -> None:
    text = GUIDE.read_text(encoding="utf-8").lower()
    forbidden = (
        "sudo apt",
        "sudo dnf",
        "sudo pacman",
        "git reset --hard",
        "git push --force",
    )
    assert not any(value in text for value in forbidden)
    assert "do not silently install packages, use `sudo`" in text


def test_guide_defines_acceptance_evidence() -> None:
    text = GUIDE.read_text(encoding="utf-8")
    assert "READY: core Workbench foundation is healthy." in text
    assert text.count("SELFTEST: PASS") >= 2
    assert "Memory contract: PASS" in text
    assert "worktree remained clean" in text


def test_provider_and_clipboard_integrations_are_optional() -> None:
    text = GUIDE.read_text(encoding="utf-8")
    assert "configuration belongs to P5.3." in text
    assert "`codex` is required only" in text
    assert "KDE Klipper and `qdbus`" in text
    assert "not prerequisites for the core installation" in text


def test_fresh_system_claim_is_bounded() -> None:
    text = GUIDE.read_text(encoding="utf-8")
    assert "fresh-system installation dogfood is planned for P5.6" in text
    assert "must be treated as unverified until that milestone passes" in text


def main() -> None:
    tests = [
        test_readme_points_to_one_canonical_guide,
        test_guide_uses_canonical_repository_identity,
        test_guide_has_ordered_first_success_flow,
        test_guide_preserves_no_privilege_boundary,
        test_guide_defines_acceptance_evidence,
        test_provider_and_clipboard_integrations_are_optional,
        test_fresh_system_claim_is_bounded,
    ]
    for test in tests:
        test()
    print(
        f"PASS: {len(tests)}/{len(tests)} "
        "installation guide contract tests passed."
    )


if __name__ == "__main__":
    main()
