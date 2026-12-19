#!/usr/bin/env python3
"""Behavioral tests for deterministic TaskSpec proof verification."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path


SCRIPT_DIR = Path(__file__).resolve().parent
REPOSITORY_ROOT = SCRIPT_DIR.parent

sys.path.insert(
    0,
    str(SCRIPT_DIR),
)

from ai_task_verify import (  # noqa: E402
    REQUIRED_SYSTEM_CRITERION_IDS,
    VERDICT_PASS,
    VERDICT_STOP,
    verify_task_capsule,
)


def build_criterion(
    criterion_id: str,
    *,
    passed: bool,
) -> dict[str, object]:
    return {
        "criterion_id": criterion_id,
        "description": f"criterion {criterion_id}",
        "passed": passed,
        "factual_status": (
            "passed"
            if passed
            else "failed"
        ),
        "evidence": [],
    }


def write_capsule(
    capsule_dir: Path,
    *,
    terminal_outcome: str = "DONE_SUCCESS",
    task_success: bool = True,
) -> None:
    capsule_dir.mkdir(
        parents=True,
        exist_ok=False,
    )

    task_id = "T-VERIFY-001"

    task_criteria = [
        build_criterion(
            "TASK-AC-001",
            passed=task_success,
        )
    ]

    system_criteria = [
        build_criterion(
            criterion_id,
            passed=True,
        )
        for criterion_id in sorted(
            REQUIRED_SYSTEM_CRITERION_IDS
        )
    ]

    final_event_id = "evt-000008"

    state = {
        "schema_version": 1,
        "task_id": task_id,
        "state": terminal_outcome,
        "last_journal_event_id": final_event_id,
    }

    report = {
        "schema_version": 1,
        "task_id": task_id,
        "task_success": task_success,
        "terminal_outcome": terminal_outcome,
        "state": {
            "current_state": terminal_outcome,
            "last_journal_event_id": final_event_id,
        },
        "criteria": {
            "task_criteria": task_criteria,
            "system_criteria": system_criteria,
            "all_task_criteria_passed": (
                task_success
            ),
            "all_system_criteria_passed": True,
        },
        "evidence_references": {
            "acceptance": "evidence/acceptance-AC-001.json",
            "digest": "digest.md",
            "journal": "journal.jsonl",
            "state": "state.json",
            "stderr": "evidence/acceptance-AC-001.stderr.txt",
            "stdout": "evidence/acceptance-AC-001.stdout.txt",
            "task_spec": "task.json",
        },
        "evidence_coverage": {
            "criteria_total": 6,
            "criteria_with_factual_status": 6,
            "complete": True,
            "acceptance_evidence_reference_present": True,
            "journal_reference_present": True,
            "stdout_evidence_reference_present": True,
            "stderr_evidence_reference_present": True,
        },
    }

    journal = [
        {
            "schema_version": 1,
            "task_id": task_id,
            "state": "RECEIVED",
        },
        {
            "schema_version": 1,
            "task_id": task_id,
            "state": "VALIDATING",
        },
        {
            "schema_version": 1,
            "task_id": task_id,
            "state": "PREPARING",
        },
        {
            "schema_version": 1,
            "task_id": task_id,
            "state": "EXECUTING",
        },
        {
            "schema_version": 1,
            "task_id": task_id,
            "state": "CAPTURING",
        },
        {
            "schema_version": 1,
            "task_id": task_id,
            "state": "CHECKING",
        },
        {
            "schema_version": 1,
            "task_id": task_id,
            "state": "FINALIZING",
        },
        {
            "schema_version": 1,
            "task_id": task_id,
            "state": terminal_outcome,
        },
    ]

    for index, record in enumerate(
        journal,
        start=1,
    ):
        record["event_id"] = (
            f"evt-{index:06d}"
        )

    (
        capsule_dir / "report.json"
    ).write_text(
        json.dumps(
            report,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )

    (
        capsule_dir / "state.json"
    ).write_text(
        json.dumps(
            state,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )

    (
        capsule_dir / "journal.jsonl"
    ).write_text(
        "".join(
            json.dumps(
                record,
                sort_keys=True,
            )
            + "\n"
            for record in journal
        ),
        encoding="utf-8",
    )

    (
        capsule_dir / "digest.md"
    ).write_text(
        "\n".join(
            [
                "# Task proof digest",
                "",
                f"Task: {task_id}",
                (
                    "Terminal outcome: "
                    f"{terminal_outcome}"
                ),
                "Proof-carrying report: report.json",
                "",
            ]
        ),
        encoding="utf-8",
    )


def load_report(
    capsule_dir: Path,
) -> dict[str, object]:
    return json.loads(
        (
            capsule_dir / "report.json"
        ).read_text(
            encoding="utf-8",
        )
    )


def write_report(
    capsule_dir: Path,
    report: dict[str, object],
) -> None:
    (
        capsule_dir / "report.json"
    ).write_text(
        json.dumps(
            report,
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )


def test_done_success_capsule_verifies_pass() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        capsule_dir = Path(temp_dir) / "capsule"

        write_capsule(capsule_dir)

        result = verify_task_capsule(
            capsule_dir
        )

        assert result["verdict"] == VERDICT_PASS
        assert result["task_success"] is True
        assert (
            result["task_terminal_outcome"]
            == "DONE_SUCCESS"
        )
        assert (
            result["checks_passed"]
            == result["checks_total"]
        )


def test_acceptance_failed_capsule_can_verify_pass() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        capsule_dir = Path(temp_dir) / "capsule"

        write_capsule(
            capsule_dir,
            terminal_outcome=(
                "ACCEPTANCE_FAILED"
            ),
            task_success=False,
        )

        result = verify_task_capsule(
            capsule_dir
        )

        assert result["verdict"] == VERDICT_PASS
        assert result["task_success"] is False
        assert (
            result["task_terminal_outcome"]
            == "ACCEPTANCE_FAILED"
        )


def test_missing_required_artifact_stops() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        capsule_dir = Path(temp_dir) / "capsule"

        write_capsule(capsule_dir)

        (
            capsule_dir / "journal.jsonl"
        ).unlink()

        result = verify_task_capsule(
            capsule_dir
        )

        assert result["verdict"] == VERDICT_STOP
        assert result["checks"][0]["status"] == VERDICT_STOP


def test_terminal_state_contradiction_stops() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        capsule_dir = Path(temp_dir) / "capsule"

        write_capsule(capsule_dir)

        report = load_report(capsule_dir)

        report["terminal_outcome"] = (
            "ACCEPTANCE_FAILED"
        )

        write_report(
            capsule_dir,
            report,
        )

        result = verify_task_capsule(
            capsule_dir
        )

        assert result["verdict"] == VERDICT_STOP


def test_missing_system_criterion_stops() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        capsule_dir = Path(temp_dir) / "capsule"

        write_capsule(capsule_dir)

        report = load_report(capsule_dir)

        criteria = report["criteria"]
        assert isinstance(criteria, dict)

        system_criteria = criteria[
            "system_criteria"
        ]
        assert isinstance(system_criteria, list)

        system_criteria.pop()

        report["evidence_coverage"][
            "criteria_total"
        ] = 5

        report["evidence_coverage"][
            "criteria_with_factual_status"
        ] = 5

        write_report(
            capsule_dir,
            report,
        )

        result = verify_task_capsule(
            capsule_dir
        )

        assert result["verdict"] == VERDICT_STOP


def test_evidence_coverage_contradiction_stops() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        capsule_dir = Path(temp_dir) / "capsule"

        write_capsule(capsule_dir)

        report = load_report(capsule_dir)

        report["evidence_coverage"][
            "criteria_with_factual_status"
        ] = 5

        report["evidence_coverage"][
            "complete"
        ] = True

        write_report(
            capsule_dir,
            report,
        )

        result = verify_task_capsule(
            capsule_dir
        )

        assert result["verdict"] == VERDICT_STOP


def test_journal_final_state_contradiction_stops() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        capsule_dir = Path(temp_dir) / "capsule"

        write_capsule(capsule_dir)

        journal_path = (
            capsule_dir / "journal.jsonl"
        )

        records = [
            json.loads(line)
            for line in journal_path.read_text(
                encoding="utf-8",
            ).splitlines()
        ]

        records[-1]["state"] = (
            "ACCEPTANCE_FAILED"
        )

        journal_path.write_text(
            "".join(
                json.dumps(
                    record,
                    sort_keys=True,
                )
                + "\n"
                for record in records
            ),
            encoding="utf-8",
        )

        result = verify_task_capsule(
            capsule_dir
        )

        assert result["verdict"] == VERDICT_STOP


def test_duplicate_journal_event_id_stops() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        capsule_dir = Path(temp_dir) / "capsule"

        write_capsule(capsule_dir)

        journal_path = (
            capsule_dir / "journal.jsonl"
        )

        records = [
            json.loads(line)
            for line in journal_path.read_text(
                encoding="utf-8",
            ).splitlines()
        ]

        records[-1]["event_id"] = (
            records[-2]["event_id"]
        )

        journal_path.write_text(
            "".join(
                json.dumps(
                    record,
                    sort_keys=True,
                )
                + "\n"
                for record in records
            ),
            encoding="utf-8",
        )

        result = verify_task_capsule(
            capsule_dir
        )

        assert result["verdict"] == VERDICT_STOP


def test_cli_exit_codes_and_json_output() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        root = Path(temp_dir)

        valid_capsule = root / "valid"
        invalid_capsule = root / "invalid"

        write_capsule(valid_capsule)
        write_capsule(invalid_capsule)

        (
            invalid_capsule / "digest.md"
        ).unlink()

        valid_result = subprocess.run(
            [
                sys.executable,
                str(
                    SCRIPT_DIR
                    / "ai_task_verify.py"
                ),
                str(valid_capsule),
            ],
            cwd=REPOSITORY_ROOT,
            text=True,
            capture_output=True,
            check=False,
        )

        assert valid_result.returncode == 0
        assert valid_result.stderr == ""

        valid_json = json.loads(
            valid_result.stdout
        )

        assert (
            valid_json["verdict"]
            == VERDICT_PASS
        )

        invalid_result = subprocess.run(
            [
                sys.executable,
                str(
                    SCRIPT_DIR
                    / "ai_task_verify.py"
                ),
                str(invalid_capsule),
            ],
            cwd=REPOSITORY_ROOT,
            text=True,
            capture_output=True,
            check=False,
        )

        assert invalid_result.returncode == 3
        assert invalid_result.stderr == ""

        invalid_json = json.loads(
            invalid_result.stdout
        )

        assert (
            invalid_json["verdict"]
            == VERDICT_STOP
        )


def test_cli_missing_capsule_is_invalid_input() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        missing = (
            Path(temp_dir)
            / "does-not-exist"
        )

        result = subprocess.run(
            [
                sys.executable,
                str(
                    SCRIPT_DIR
                    / "ai_task_verify.py"
                ),
                str(missing),
            ],
            cwd=REPOSITORY_ROOT,
            text=True,
            capture_output=True,
            check=False,
        )

        assert result.returncode == 2
        assert result.stdout == ""

        error = json.loads(result.stderr)

        assert (
            error["error_category"]
            == "invalid_input"
        )


def main() -> int:
    tests = [
        test_done_success_capsule_verifies_pass,
        test_acceptance_failed_capsule_can_verify_pass,
        test_missing_required_artifact_stops,
        test_terminal_state_contradiction_stops,
        test_missing_system_criterion_stops,
        test_evidence_coverage_contradiction_stops,
        test_journal_final_state_contradiction_stops,
        test_duplicate_journal_event_id_stops,
        test_cli_exit_codes_and_json_output,
        test_cli_missing_capsule_is_invalid_input,
    ]

    failures = 0

    for test in tests:
        try:
            test()
            print(f"PASS: {test.__name__}")
        except Exception as exc:
            failures += 1
            print(
                f"FAIL: {test.__name__}: "
                f"{type(exc).__name__}: {exc}"
            )

    passed = len(tests) - failures

    print(
        f"PASSED TESTS: {passed}"
    )
    print(
        f"FAILED TESTS: {failures}"
    )

    if failures:
        print(
            "TASKSPEC PROOF VERIFIER TESTS: FAIL"
        )
        return 1

    print(
        "TASKSPEC PROOF VERIFIER TESTS: PASS"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
