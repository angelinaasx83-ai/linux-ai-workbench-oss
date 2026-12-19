#!/usr/bin/env python3
"""Focused behavioral tests for trusted low-risk workflow profiles."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
from copy import deepcopy
from pathlib import Path

from ai_policy_registry import CANONICAL_REGISTRY
from ai_task_runner import TaskSpecContractError
from ai_workflow_profile import (
    CANONICAL_PROFILE,
    CANONICAL_PROFILE_REGISTRY,
    PROFILE_ID,
    WorkflowProfileError,
    inspect_profile,
    load_profiles,
    match_profile,
    validate_profile,
    validate_profile_registry,
)


ROOT = Path(__file__).resolve().parent.parent


def command(argv: list[str], cwd: Path) -> str:
    result = subprocess.run(argv, cwd=cwd, text=True, capture_output=True, check=True)
    return result.stdout.strip()


def create_repository(root: Path) -> tuple[Path, str]:
    repository = root / "repository"
    repository.mkdir()
    command(["git", "init", "-q"], repository)
    command(["git", "config", "user.name", "Profile Test"], repository)
    command(["git", "config", "user.email", "profile@example.invalid"], repository)
    (repository / "one.txt").write_text("one\n", encoding="utf-8")
    (repository / "two.txt").write_text("two\n", encoding="utf-8")
    command(["git", "add", "one.txt", "two.txt"], repository)
    command(["git", "commit", "-qm", "baseline"], repository)
    return repository, command(["git", "rev-parse", "HEAD"], repository)


def task(repository: Path, head: str, *, task_id: str = "PROFILE-1",
         target: str = "one.txt", operation: str = "exact_text_replace",
         goal: str = "Update one bounded fixture.") -> dict:
    edit = (
        {"type": "exact_text_replace", "old_text": "one\n", "new_text": "ONE\n"}
        if operation == "exact_text_replace"
        else {"type": "unified_diff", "patch": "--- a/one.txt\n+++ b/one.txt\n@@ -1 +1 @@\n-one\n+ONE\n"}
    )
    return {
        "schema_version": 1, "record_type": "workbench_task", "task_id": task_id,
        "goal": goal, "repository": {"root": str(repository), "created_from_head": head},
        "target_file": target, "edit": edit,
        "acceptance_criteria": [{
            "criterion_id": "AC-001", "type": "command_exit",
            "argv": ["python3", "-c", "raise SystemExit(0)"], "expected_exit_code": 0,
        }],
        "budgets": {"max_files_changed": 1, "max_lines_changed": 40,
                    "max_commands": 1, "max_retries": 0, "timeout_seconds": 120},
    }


def workflow(repository: Path, head: str, *, target: str = "one.txt",
             operation: str = "exact_text_replace", verify: bool = True,
             goal: str = "Update one bounded fixture.") -> dict:
    return {
        "schema_version": 1, "record_type": "bounded_workflow",
        "workflow_id": "WF-PROFILE", "goal": goal,
        "steps": [{"task_spec": task(repository, head, target=target, operation=operation, goal=goal),
                   "verify_proof": verify}],
    }


def rejected(callable_value, message: str) -> None:
    try:
        callable_value()
    except (WorkflowProfileError, ValueError) as exc:
        assert message in str(exc), str(exc)
    else:
        raise AssertionError("expected fail-closed profile rejection")


def test_canonical_profile_loading_listing_and_inspection_are_deterministic() -> None:
    first = load_profiles()
    second = load_profiles()
    assert first == second == CANONICAL_PROFILE_REGISTRY
    assert first is not CANONICAL_PROFILE_REGISTRY
    inspection = inspect_profile(PROFILE_ID)
    assert inspection == inspect_profile(PROFILE_ID)
    assert inspection["registered_policy"]["policy"]["id"] == "bounded_exact_text_replace_verified"
    assert inspection["registered_policy"]["risk_class"]["id"] == "low"


def test_exact_low_risk_match_is_digest_bound_and_byte_stable() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository, head = create_repository(Path(temporary))
        source = workflow(repository, head)
        before = (repository / "one.txt").read_bytes()
        first = match_profile(PROFILE_ID, source)
        second = match_profile(PROFILE_ID, source)
        assert first == second
        assert json.dumps(first, sort_keys=True, separators=(",", ":")) == json.dumps(second, sort_keys=True, separators=(",", ":"))
        assert first["matched"] is True and first["reason_codes"] == []
        expected_workflow_digest = hashlib.sha256(json.dumps(source, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        assert first["workflow_digest"] == expected_workflow_digest
        artifact = dict(first); digest = artifact.pop("artifact_digest")
        assert digest == hashlib.sha256(json.dumps(artifact, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        assert (repository / "one.txt").read_bytes() == before
        assert command(["git", "status", "--porcelain=v1"], repository) == ""
        assert not (repository / ".workbench").exists()


def test_unknown_profile_policy_duplicate_version_and_malformed_rejected() -> None:
    rejected(lambda: inspect_profile("provider-profile"), "Unknown profile identifier")
    profile = deepcopy(CANONICAL_PROFILE); profile["policy_id"] = "unknown-policy"
    rejected(lambda: validate_profile(profile), "Unknown profile policy linkage")
    profile = deepcopy(CANONICAL_PROFILE); profile["risk_class"] = "provider-low"
    rejected(lambda: validate_profile(profile), "exact registered low risk class")
    registry = deepcopy(CANONICAL_PROFILE_REGISTRY); registry["profiles"].append(deepcopy(CANONICAL_PROFILE))
    rejected(lambda: validate_profile_registry(registry), "Duplicate profile identifier")
    profile = deepcopy(CANONICAL_PROFILE); profile["schema_version"] = 2
    rejected(lambda: validate_profile(profile), "Unsupported profile schema_version")
    profile = deepcopy(CANONICAL_PROFILE); profile["extra"] = True
    rejected(lambda: validate_profile(profile), "must contain exactly")


def test_boolean_rejected_where_exact_integer_required() -> None:
    profile = deepcopy(CANONICAL_PROFILE); profile["schema_version"] = True
    rejected(lambda: validate_profile(profile), "Unsupported profile schema_version")
    profile = deepcopy(CANONICAL_PROFILE); profile["workflow_shape"]["max_workflow_steps"] = True
    rejected(lambda: validate_profile(profile), "must be an integer")
    profile = deepcopy(CANONICAL_PROFILE); profile["budgets"]["timeout_seconds"] = True
    rejected(lambda: validate_profile(profile), "must be an integer")


def test_provider_labels_are_not_authority() -> None:
    provider_data = {"profile_id": PROFILE_ID, "policy_id": "bounded_exact_text_replace_verified", "risk_class": "low"}
    assert provider_data not in load_profiles()["profiles"]
    assert CANONICAL_REGISTRY["execution_policy"]["provider_labels_authoritative"] is False
    with tempfile.TemporaryDirectory() as temporary:
        repository, head = create_repository(Path(temporary))
        source = workflow(repository, head); source["provider_profile"] = provider_data
        rejected(lambda: match_profile(PROFILE_ID, source), "must contain exactly")


def test_multi_step_and_multiple_target_are_factual_non_matches() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository, head = create_repository(Path(temporary))
        source = workflow(repository, head)
        source["steps"].append({
            "task_spec": task(repository, head, task_id="PROFILE-2", target="two.txt"),
            "verify_proof": True,
        })
        result = match_profile(PROFILE_ID, source)
        assert result["matched"] is False
        assert "one_workflow_step" in result["reason_codes"]
        assert "one_target_file" in result["reason_codes"]


def test_operation_proof_and_budget_non_matches() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository, head = create_repository(Path(temporary))
        broader = match_profile(PROFILE_ID, workflow(repository, head, operation="unified_diff"))
        assert "exact_text_replace_only" in broader["reason_codes"]
        unverified = match_profile(PROFILE_ID, workflow(repository, head, verify=False))
        assert "proof_verification_enabled" in unverified["reason_codes"]
        source = workflow(repository, head); source["steps"][0]["task_spec"]["budgets"]["timeout_seconds"] = 121
        over_budget = match_profile(PROFILE_ID, source)
        assert "task_budgets_within_profile" in over_budget["reason_codes"]


def test_control_script_memory_and_acceptance_surfaces_do_not_match() -> None:
    cases = [
        ("ai", "excluded_control_surface_top_level_ai"),
        ("scripts/example.py", "excluded_control_surface_scripts"),
        ("STATE.md", "excluded_control_surface_project_memory"),
        ("one.txt", "excluded_control_surface_acceptance"),
    ]
    with tempfile.TemporaryDirectory() as temporary:
        repository, head = create_repository(Path(temporary))
        for index, (target, reason) in enumerate(cases):
            goal = "Update acceptance surface." if index == 3 else "Update one bounded fixture."
            if target == "STATE.md":
                # Protected memory is rejected earlier by the canonical TaskSpec gate.
                try:
                    match_profile(PROFILE_ID, workflow(repository, head, target=target, goal=goal))
                except TaskSpecContractError as exc:
                    assert "repository Memory files" in str(exc)
                else:
                    raise AssertionError("Protected Memory target was accepted")
            else:
                result = match_profile(PROFILE_ID, workflow(repository, head, target=target, goal=goal))
                assert result["matched"] is False and reason in result["reason_codes"]


def test_profile_presence_grants_no_approval_execution_or_bypass() -> None:
    authority = inspect_profile(PROFILE_ID)["authority"]
    assert authority["matching_evidence_only"] is True
    assert authority["approval_granted"] is False
    assert authority["execution_authorized"] is False
    assert authority["execution_performed"] is False
    assert authority["currently_consumed_by_executor"] is False
    assert authority["preview_bypass_allowed"] is False
    assert authority["approval_bypass_allowed"] is False


def test_cli_list_inspect_match_stdin_and_errors() -> None:
    listing = subprocess.run([str(ROOT / "ai"), "profile", "list"], cwd=ROOT, text=True, capture_output=True, check=False)
    assert listing.returncode == 0 and json.loads(listing.stdout) == load_profiles()
    inspection = subprocess.run([str(ROOT / "ai"), "profile", "inspect", PROFILE_ID], cwd=ROOT, text=True, capture_output=True, check=False)
    assert inspection.returncode == 0
    unknown = subprocess.run([str(ROOT / "ai"), "profile", "inspect", "unknown"], cwd=ROOT, text=True, capture_output=True, check=False)
    assert unknown.returncode == 2 and unknown.stdout == ""
    with tempfile.TemporaryDirectory() as temporary:
        repository, head = create_repository(Path(temporary))
        source = workflow(repository, head)
        matched = subprocess.run(
            [str(ROOT / "ai"), "profile", "match", PROFILE_ID, "-"], cwd=ROOT,
            input=json.dumps(source), text=True, capture_output=True, check=False,
        )
        assert matched.returncode == 0 and json.loads(matched.stdout)["matched"] is True
    usage = subprocess.run([str(ROOT / "ai"), "profile"], cwd=ROOT, text=True, capture_output=True, check=False)
    assert usage.returncode == 2 and "Usage:" in usage.stderr


def test_inspection_creates_no_project_or_workbench_evidence() -> None:
    status_before = command(["git", "status", "--porcelain=v1", "--untracked-files=all"], ROOT)
    workbench = ROOT / ".workbench"
    before = sorted(str(path.relative_to(ROOT)) for path in workbench.rglob("*") if path.is_file()) if workbench.exists() else []
    load_profiles(); inspect_profile(PROFILE_ID)
    result = subprocess.run([str(ROOT / "ai"), "profile", "list"], cwd=ROOT, text=True, capture_output=True, check=False)
    assert result.returncode == 0
    status_after = command(["git", "status", "--porcelain=v1", "--untracked-files=all"], ROOT)
    after = sorted(str(path.relative_to(ROOT)) for path in workbench.rglob("*") if path.is_file()) if workbench.exists() else []
    assert status_before == status_after and before == after


def main() -> None:
    tests = [
        test_canonical_profile_loading_listing_and_inspection_are_deterministic,
        test_exact_low_risk_match_is_digest_bound_and_byte_stable,
        test_unknown_profile_policy_duplicate_version_and_malformed_rejected,
        test_boolean_rejected_where_exact_integer_required,
        test_provider_labels_are_not_authority,
        test_multi_step_and_multiple_target_are_factual_non_matches,
        test_operation_proof_and_budget_non_matches,
        test_control_script_memory_and_acceptance_surfaces_do_not_match,
        test_profile_presence_grants_no_approval_execution_or_bypass,
        test_cli_list_inspect_match_stdin_and_errors,
        test_inspection_creates_no_project_or_workbench_evidence,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} trusted workflow profile tests passed.")


if __name__ == "__main__":
    main()
