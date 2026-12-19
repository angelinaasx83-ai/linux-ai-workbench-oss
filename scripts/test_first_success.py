#!/usr/bin/env python3
"""Contract tests for the canonical P5.5 first-success path."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
GUIDE = ROOT / "FIRST_SUCCESS.md"
README = ROOT / "README.md"
INSTALL = ROOT / "INSTALL.md"
EXAMPLE = ROOT / "examples" / "first-success" / "run.sh"
TEMPLATE = ROOT / "examples" / "first-success" / "intent.template.json"
AI = ROOT / "ai"
TASK_ID = "FIRST-SUCCESS-001"


def run(
    argv: list[str],
    *,
    cwd: Path = ROOT,
    env: dict[str, str] | None = None,
    input_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        argv,
        cwd=cwd,
        env=env,
        input=input_text,
        text=True,
        capture_output=True,
        check=False,
    )


def git(repository: Path, *arguments: str) -> str:
    result = run(["git", *arguments], cwd=repository)
    assert result.returncode == 0, (
        f"git {' '.join(arguments)} failed\n"
        f"stdout:\n{result.stdout}\n"
        f"stderr:\n{result.stderr}"
    )
    return result.stdout


def create_demo_repository(parent: Path) -> Path:
    repository = parent / "repository"
    repository.mkdir()
    assert run(["git", "init", "-q"], cwd=repository).returncode == 0
    assert run(
        ["git", "config", "user.name", "First Success Test"],
        cwd=repository,
    ).returncode == 0
    assert run(
        ["git", "config", "user.email", "first-success-test@example.invalid"],
        cwd=repository,
    ).returncode == 0
    (repository / "welcome.txt").write_text(
        "Workbench is ready.\n", encoding="utf-8"
    )
    assert run(["git", "add", "welcome.txt"], cwd=repository).returncode == 0
    assert run(
        ["git", "commit", "-q", "-m", "Create baseline"],
        cwd=repository,
    ).returncode == 0
    return repository


def parse_output_path(stdout: str, field: str) -> Path:
    prefix = f"{field}: "
    values = [line[len(prefix) :] for line in stdout.splitlines() if line.startswith(prefix)]
    assert len(values) == 1, f"Missing or repeated {field} in:\n{stdout}"
    return Path(values[0])


def test_canonical_surface_is_discoverable() -> None:
    assert GUIDE.is_file()
    assert EXAMPLE.is_file()
    assert os.access(EXAMPLE, os.X_OK)
    assert TEMPLATE.is_file()
    assert "[FIRST_SUCCESS.md](FIRST_SUCCESS.md)" in README.read_text(encoding="utf-8")
    assert "[FIRST_SUCCESS.md](FIRST_SUCCESS.md)" in INSTALL.read_text(encoding="utf-8")

    capabilities = run([str(AI), "capabilities"])
    assert capabilities.returncode == 0, capabilities.stderr
    assert "Canonical provider-free first-success example" in capabilities.stdout
    assert "./examples/first-success/run.sh" in capabilities.stdout


def test_referenced_commands_match_real_cli_routing() -> None:
    help_result = run([str(AI), "help"])
    assert help_result.returncode == 0
    for command in (
        "doctor",
        "selftest",
        "./ai task execute <intent.json|->",
        "./ai task verify <capsule-dir>",
    ):
        assert command in help_result.stdout

    invalid_execute = run([str(AI), "task", "execute", "-"], input_text="{}\n")
    assert invalid_execute.returncode == 2
    assert "unknown task command" not in invalid_execute.stderr

    missing_capsule = run([str(AI), "task", "verify", "/tmp/no-such-first-success-capsule"])
    assert missing_capsule.returncode == 2
    assert "invalid_input" in missing_capsule.stderr


def test_versioned_intent_template_builds_a_valid_taskspec() -> None:
    template = json.loads(TEMPLATE.read_text(encoding="utf-8"))
    assert set(template) == {
        "acceptance_argv",
        "edit",
        "goal",
        "repository_root",
        "target_file",
        "task_id",
    }
    assert template["repository_root"] == "__DEMO_REPOSITORY_ROOT__"
    assert template["target_file"] == "welcome.txt"
    assert template["edit"]["type"] == "exact_text_replace"

    with tempfile.TemporaryDirectory(prefix="first-success-template-") as temp:
        temp_root = Path(temp)
        repository = create_demo_repository(temp_root)
        template["repository_root"] = str(repository.resolve())
        intent_path = temp_root / "intent.json"
        intent_path.write_text(json.dumps(template) + "\n", encoding="utf-8")

        built = run([str(AI), "task", "build", str(intent_path)])
        assert built.returncode == 0, built.stderr
        assert built.stderr == ""
        task_spec = json.loads(built.stdout)
        assert task_spec["record_type"] == "workbench_task"
        assert task_spec["schema_version"] == 1
        assert task_spec["task_id"] == TASK_ID
        assert task_spec["repository"]["root"] == str(repository.resolve())
        assert task_spec["target_file"] == "welcome.txt"
        assert not (repository / ".workbench").exists()
        assert git(repository, "status", "--porcelain=v1") == ""


def test_primary_path_runs_real_bounded_execution_and_proof() -> None:
    workbench_head = git(ROOT, "rev-parse", "HEAD").strip()
    workbench_status = git(ROOT, "status", "--porcelain=v1", "--untracked-files=all")

    with tempfile.TemporaryDirectory(prefix="first-success-contract-") as temp:
        temp_parent = Path(temp)
        environment = os.environ.copy()
        environment["FIRST_SUCCESS_PARENT"] = str(temp_parent)

        result = run([str(EXAMPLE)], env=environment)
        assert result.returncode == 0, (
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        assert result.stderr == ""
        for marker in (
            "FIRST_SUCCESS: PASS",
            "TASK_STATUS: DONE_SUCCESS",
            "TASK_EXIT_CODE: 0",
            "PROOF_VERDICT: PASS",
            "PROVIDER_REQUIRED: no",
        ):
            assert marker in result.stdout

        target = parse_output_path(result.stdout, "TARGET")
        capsule = parse_output_path(result.stdout, "CAPSULE")
        report_path = parse_output_path(result.stdout, "REPORT")
        digest_path = parse_output_path(result.stdout, "DIGEST")
        journal_path = parse_output_path(result.stdout, "JOURNAL")
        verifier_path = parse_output_path(result.stdout, "VERIFIER")
        repository = target.parent

        assert temp_parent in target.parents
        assert target.read_text(encoding="utf-8") == "Workbench completed one bounded task.\n"
        assert (repository / "unchanged.txt").read_text(
            encoding="utf-8"
        ) == "This control file must not change.\n"
        assert capsule == repository / ".workbench" / "tasks" / TASK_ID
        assert report_path.is_file()
        assert digest_path.is_file()
        assert journal_path.is_file()
        assert (capsule / "task.json").is_file()
        assert (capsule / "state.json").is_file()

        report = json.loads(report_path.read_text(encoding="utf-8"))
        assert report["terminal_outcome"] == "DONE_SUCCESS"
        assert report["task_success"] is True
        assert report["edit"]["changed_files"] == ["welcome.txt"]
        assert report["criteria"]["all_task_criteria_passed"] is True
        assert report["criteria"]["all_system_criteria_passed"] is True
        assert report["evidence_coverage"]["complete"] is True

        verifier = json.loads(verifier_path.read_text(encoding="utf-8"))
        assert verifier["verdict"] == "PASS"
        assert verifier["checks_passed"] == verifier["checks_total"]
        assert "DONE_SUCCESS" in digest_path.read_text(encoding="utf-8")
        assert git(repository, "status", "--short", "--untracked-files=normal") == (
            " M welcome.txt\n?? .workbench/\n"
        )

    assert git(ROOT, "rev-parse", "HEAD").strip() == workbench_head
    assert git(ROOT, "status", "--porcelain=v1", "--untracked-files=all") == workbench_status


def test_provider_requirement_is_accurately_described() -> None:
    guide = GUIDE.read_text(encoding="utf-8")
    script = EXAMPLE.read_text(encoding="utf-8")
    assert "Codex and provider credentials are not required" in guide
    assert "PROVIDER_REQUIRED: no" in script
    assert "codex" not in script.lower()
    assert "./ai agent" not in script


def test_blocked_and_failure_guidance_is_safe() -> None:
    guide = GUIDE.read_text(encoding="utf-8").lower()
    section = guide.split("## if the result is blocked or fails", maxsplit=1)[1]
    forbidden = (
        "sudo ",
        "git reset --hard",
        "git clean",
        "git stash",
        "push --force",
        "force push",
    )
    assert not any(command in section for command in forbidden)
    for exit_code in ("exit `1`", "`2`", "`3`", "`4`"):
        assert exit_code in section
    assert "do not reinterpret a non-zero exit as success" in section


def test_example_preserves_single_file_task_and_runtime_limits() -> None:
    template = json.loads(TEMPLATE.read_text(encoding="utf-8"))
    script = EXAMPLE.read_text(encoding="utf-8")
    assert template["target_file"] == "welcome.txt"
    assert template["edit"]["type"] == "exact_text_replace"
    assert template["acceptance_argv"]
    assert "task execute" in script
    assert "task verify" in script
    assert "workflow" not in script
    assert "agent" not in script
    for unsafe in (
        "sudo",
        "reset --hard",
        "push --force",
        "git clean",
        "git stash",
    ):
        assert unsafe not in script


def main() -> None:
    tests = [
        test_canonical_surface_is_discoverable,
        test_referenced_commands_match_real_cli_routing,
        test_versioned_intent_template_builds_a_valid_taskspec,
        test_primary_path_runs_real_bounded_execution_and_proof,
        test_provider_requirement_is_accurately_described,
        test_blocked_and_failure_guidance_is_safe,
        test_example_preserves_single_file_task_and_runtime_limits,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} first-success contract tests passed.")


if __name__ == "__main__":
    main()
