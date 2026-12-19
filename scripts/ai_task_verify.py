#!/usr/bin/env python3
"""Deterministically verify one completed TaskSpec proof capsule.

The verifier is deliberately read-only.

It does not:
- execute commands;
- edit files;
- retry failed tasks;
- apply patches;
- call an AI model;
- approve execution;
- commit;
- push.

Its responsibility is narrow:

    existing TaskSpec proof capsule
    -> required-artifact validation
    -> cross-artifact reconciliation
    -> contradiction detection
    -> PASS or STOP verdict

Verifier PASS does not mean that the task itself succeeded.
An ACCEPTANCE_FAILED task may receive verifier PASS when the proof
capsule consistently and completely proves that factual outcome.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


VERIFIER_SCHEMA_VERSION = 1

VERIFIER_EXIT_PASS = 0
VERIFIER_EXIT_INVALID_INPUT = 2
VERIFIER_EXIT_STOP = 3
VERIFIER_EXIT_INTERNAL_ERROR = 4

VERDICT_PASS = "PASS"
VERDICT_STOP = "STOP"

SUPPORTED_TASK_TERMINAL_OUTCOMES = {
    "DONE_SUCCESS",
    "ACCEPTANCE_FAILED",
}

REQUIRED_ARTIFACTS = {
    "report": "report.json",
    "state": "state.json",
    "journal": "journal.jsonl",
    "digest": "digest.md",
}

REQUIRED_SYSTEM_CRITERION_IDS = {
    "SYSTEM-AC-001",
    "SYSTEM-AC-002",
    "SYSTEM-AC-003",
    "SYSTEM-AC-004",
    "SYSTEM-AC-005",
}


def load_json_object(path: Path) -> dict[str, Any]:
    """Load one UTF-8 JSON file and require a top-level object."""

    try:
        value = json.loads(
            path.read_text(encoding="utf-8")
        )
    except OSError as exc:
        raise ValueError(
            f"cannot read {path.name}: {exc}"
        ) from exc
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"invalid JSON in {path.name}: {exc}"
        ) from exc

    if not isinstance(value, dict):
        raise ValueError(
            f"{path.name} must contain a JSON object"
        )

    return value


def load_jsonl_objects(path: Path) -> list[dict[str, Any]]:
    """Load one UTF-8 JSONL file as a non-empty list of objects."""

    try:
        lines = path.read_text(
            encoding="utf-8",
        ).splitlines()
    except OSError as exc:
        raise ValueError(
            f"cannot read {path.name}: {exc}"
        ) from exc

    if not lines:
        raise ValueError(
            f"{path.name} must not be empty"
        )

    records: list[dict[str, Any]] = []

    for line_number, line in enumerate(
        lines,
        start=1,
    ):
        if not line.strip():
            raise ValueError(
                f"{path.name} line {line_number} is empty"
            )

        try:
            value = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"invalid JSON in {path.name} "
                f"line {line_number}: {exc}"
            ) from exc

        if not isinstance(value, dict):
            raise ValueError(
                f"{path.name} line {line_number} "
                "must contain a JSON object"
            )

        records.append(value)

    return records


def extract_journal_state(
    record: dict[str, Any],
) -> str | None:
    """Return the factual state recorded by one journal event."""

    state = record.get("state")

    if isinstance(state, str) and state:
        return state

    current_state = record.get("current_state")

    if isinstance(current_state, str) and current_state:
        return current_state

    if isinstance(current_state, dict):
        nested_state = current_state.get("state")

        if (
            isinstance(nested_state, str)
            and nested_state
        ):
            return nested_state

    return None


def add_check(
    checks: list[dict[str, Any]],
    *,
    check_id: str,
    name: str,
    passed: bool,
    message: str,
) -> None:
    """Append one deterministic verification check."""

    checks.append(
        {
            "check_id": check_id,
            "name": name,
            "status": (
                VERDICT_PASS
                if passed
                else VERDICT_STOP
            ),
            "message": message,
        }
    )


def verify_task_capsule(
    capsule_dir: Path,
) -> dict[str, Any]:
    """Verify one completed TaskSpec proof capsule."""

    capsule_dir = capsule_dir.resolve()

    checks: list[dict[str, Any]] = []

    artifact_paths = {
        name: capsule_dir / filename
        for name, filename in REQUIRED_ARTIFACTS.items()
    }

    missing_artifacts = [
        path.name
        for path in artifact_paths.values()
        if not path.is_file()
    ]

    add_check(
        checks,
        check_id="PROOF-VERIFY-001",
        name="required_artifacts_present",
        passed=not missing_artifacts,
        message=(
            "all required proof artifacts are present"
            if not missing_artifacts
            else (
                "missing required proof artifacts: "
                + ", ".join(sorted(missing_artifacts))
            )
        ),
    )

    if missing_artifacts:
        return build_verdict(
            checks=checks,
            task_id=None,
            task_terminal_outcome=None,
            task_success=None,
        )

    try:
        report = load_json_object(
            artifact_paths["report"]
        )
        state = load_json_object(
            artifact_paths["state"]
        )
        journal = load_jsonl_objects(
            artifact_paths["journal"]
        )
        digest = artifact_paths["digest"].read_text(
            encoding="utf-8",
        )
    except (OSError, ValueError) as exc:
        add_check(
            checks,
            check_id="PROOF-VERIFY-002",
            name="artifact_parseability",
            passed=False,
            message=str(exc),
        )

        return build_verdict(
            checks=checks,
            task_id=None,
            task_terminal_outcome=None,
            task_success=None,
        )

    add_check(
        checks,
        check_id="PROOF-VERIFY-002",
        name="artifact_parseability",
        passed=True,
        message=(
            "report, state, journal, and digest "
            "are readable and parseable"
        ),
    )

    task_id = report.get("task_id")
    task_success = report.get("task_success")
    terminal_outcome = report.get(
        "terminal_outcome"
    )

    report_shape_valid = (
        isinstance(report.get("schema_version"), int)
        and isinstance(task_id, str)
        and bool(task_id)
        and type(task_success) is bool
        and terminal_outcome
        in SUPPORTED_TASK_TERMINAL_OUTCOMES
        and isinstance(
            report.get("state"),
            dict,
        )
        and isinstance(
            report.get("criteria"),
            dict,
        )
        and isinstance(
            report.get("evidence_coverage"),
            dict,
        )
        and isinstance(
            report.get("evidence_references"),
            dict,
        )
    )

    add_check(
        checks,
        check_id="PROOF-VERIFY-003",
        name="report_contract_shape",
        passed=report_shape_valid,
        message=(
            "required report contract fields are valid"
            if report_shape_valid
            else (
                "report contract is missing or has invalid "
                "required fields"
            )
        ),
    )

    if not report_shape_valid:
        return build_verdict(
            checks=checks,
            task_id=(
                task_id
                if isinstance(task_id, str)
                else None
            ),
            task_terminal_outcome=(
                terminal_outcome
                if isinstance(
                    terminal_outcome,
                    str,
                )
                else None
            ),
            task_success=(
                task_success
                if type(task_success) is bool
                else None
            ),
        )

    state_name = state.get("state")
    report_state = report["state"]
    report_current_state = report_state.get(
        "current_state"
    )

    terminal_consistent = (
        isinstance(report_current_state, str)
        and isinstance(state_name, str)
        and report_current_state == state_name
        and state_name == terminal_outcome
    )

    add_check(
        checks,
        check_id="PROOF-VERIFY-004",
        name="terminal_state_reconciliation",
        passed=terminal_consistent,
        message=(
            "report current_state, state.json, and "
            "terminal_outcome agree"
            if terminal_consistent
            else (
                "terminal-state contradiction between "
                "report current_state, state.json, or "
                "terminal_outcome"
            )
        ),
    )

    criteria = report["criteria"]

    task_criteria = criteria.get("task_criteria")
    system_criteria = criteria.get(
        "system_criteria"
    )
    all_task_passed = criteria.get(
        "all_task_criteria_passed"
    )
    all_system_passed = criteria.get(
        "all_system_criteria_passed"
    )

    criteria_shape_valid = (
        isinstance(task_criteria, list)
        and bool(task_criteria)
        and isinstance(system_criteria, list)
        and type(all_task_passed) is bool
        and type(all_system_passed) is bool
    )

    actual_system_ids: set[str] = set()

    if isinstance(system_criteria, list):
        for criterion in system_criteria:
            if not isinstance(criterion, dict):
                continue

            criterion_id = criterion.get(
                "criterion_id"
            )

            if isinstance(criterion_id, str):
                actual_system_ids.add(
                    criterion_id
                )

    system_ids_valid = (
        criteria_shape_valid
        and actual_system_ids
        == REQUIRED_SYSTEM_CRITERION_IDS
    )

    add_check(
        checks,
        check_id="PROOF-VERIFY-005",
        name="mandatory_system_criteria",
        passed=system_ids_valid,
        message=(
            "all five mandatory system criterion IDs "
            "are present exactly"
            if system_ids_valid
            else (
                "mandatory system criterion identities "
                "are missing, duplicated, or unexpected"
            )
        ),
    )

    criteria_consistent = False

    if criteria_shape_valid:
        expected_task_success = (
            all_task_passed
            and all_system_passed
        )

        expected_terminal_outcome = (
            "DONE_SUCCESS"
            if expected_task_success
            else "ACCEPTANCE_FAILED"
        )

        criteria_consistent = (
            task_success == expected_task_success
            and terminal_outcome
            == expected_terminal_outcome
        )

    add_check(
        checks,
        check_id="PROOF-VERIFY-006",
        name="criteria_result_reconciliation",
        passed=criteria_consistent,
        message=(
            "criteria aggregates, task_success, and "
            "terminal_outcome agree"
            if criteria_consistent
            else (
                "criteria aggregates, task_success, or "
                "terminal_outcome contradict each other"
            )
        ),
    )

    coverage = report["evidence_coverage"]

    criteria_total = coverage.get(
        "criteria_total"
    )
    criteria_with_factual_status = coverage.get(
        "criteria_with_factual_status"
    )
    coverage_complete = coverage.get("complete")

    expected_criteria_total = None

    if (
        isinstance(task_criteria, list)
        and isinstance(system_criteria, list)
    ):
        expected_criteria_total = (
            len(task_criteria)
            + len(system_criteria)
        )

    coverage_consistent = (
        type(criteria_total) is int
        and type(criteria_with_factual_status) is int
        and type(coverage_complete) is bool
        and expected_criteria_total is not None
        and criteria_total == expected_criteria_total
        and (
            coverage_complete
            == (
                criteria_with_factual_status
                == criteria_total
            )
        )
    )

    add_check(
        checks,
        check_id="PROOF-VERIFY-007",
        name="evidence_coverage_reconciliation",
        passed=coverage_consistent,
        message=(
            "evidence coverage counts and completeness agree"
            if coverage_consistent
            else (
                "evidence coverage counts, criteria total, "
                "or completeness contradict each other"
            )
        ),
    )

    journal_states = [
        extract_journal_state(record)
        for record in journal
    ]

    final_journal_state = journal_states[-1]

    journal_state_consistent = (
        final_journal_state is not None
        and final_journal_state == state_name
    )

    add_check(
        checks,
        check_id="PROOF-VERIFY-008",
        name="journal_state_reconciliation",
        passed=journal_state_consistent,
        message=(
            "final journal state agrees with state.json"
            if journal_state_consistent
            else (
                "final journal state is absent or "
                "contradicts state.json"
            )
        ),
    )

    event_ids = [
        record.get("event_id")
        for record in journal
    ]

    expected_event_ids = [
        f"evt-{index:06d}"
        for index in range(
            1,
            len(journal) + 1,
        )
    ]

    state_last_event_id = state.get(
        "last_journal_event_id"
    )

    report_last_event_id = report_state.get(
        "last_journal_event_id"
    )

    event_id_integrity = (
        all(
            isinstance(value, str)
            for value in event_ids
        )
        and event_ids == expected_event_ids
        and len(event_ids) == len(set(event_ids))
        and event_ids[-1]
        == state_last_event_id
        == report_last_event_id
    )

    add_check(
        checks,
        check_id="PROOF-VERIFY-009",
        name="journal_event_id_integrity",
        passed=event_id_integrity,
        message=(
            "journal event IDs are canonical, unique, "
            "ordered, and linked to state and report"
            if event_id_integrity
            else (
                "journal event IDs are malformed, "
                "duplicated, out of order, or not linked "
                "to state.json and report state"
            )
        ),
    )

    evidence_references = report[
        "evidence_references"
    ]

    artifact_references_valid = (
        evidence_references.get("state")
        == REQUIRED_ARTIFACTS["state"]
        and evidence_references.get("journal")
        == REQUIRED_ARTIFACTS["journal"]
        and evidence_references.get("digest")
        == REQUIRED_ARTIFACTS["digest"]
    )

    add_check(
        checks,
        check_id="PROOF-VERIFY-010",
        name="artifact_reference_reconciliation",
        passed=artifact_references_valid,
        message=(
            "report artifact references match the "
            "required capsule filenames"
            if artifact_references_valid
            else (
                "report artifact references do not match "
                "required capsule filenames"
            )
        ),
    )

    digest_consistent = (
        bool(digest.strip())
        and task_id in digest
        and terminal_outcome in digest
        and "report.json" in digest
    )

    add_check(
        checks,
        check_id="PROOF-VERIFY-011",
        name="digest_reconciliation",
        passed=digest_consistent,
        message=(
            "digest identifies the task, terminal outcome, "
            "and proof-carrying report"
            if digest_consistent
            else (
                "digest is empty or does not reconcile "
                "with task identity, terminal outcome, "
                "and report reference"
            )
        ),
    )

    return build_verdict(
        checks=checks,
        task_id=task_id,
        task_terminal_outcome=terminal_outcome,
        task_success=task_success,
    )


def build_verdict(
    *,
    checks: list[dict[str, Any]],
    task_id: str | None,
    task_terminal_outcome: str | None,
    task_success: bool | None,
) -> dict[str, Any]:
    """Build one deterministic machine-readable verifier verdict."""

    passed_count = sum(
        check["status"] == VERDICT_PASS
        for check in checks
    )

    verdict = (
        VERDICT_PASS
        if passed_count == len(checks)
        else VERDICT_STOP
    )

    return {
        "verifier_schema_version": (
            VERIFIER_SCHEMA_VERSION
        ),
        "verdict": verdict,
        "task_id": task_id,
        "task_terminal_outcome": (
            task_terminal_outcome
        ),
        "task_success": task_success,
        "checks_total": len(checks),
        "checks_passed": passed_count,
        "checks": checks,
    }


def parse_args(
    argv: list[str] | None = None,
) -> argparse.Namespace:
    """Parse CLI arguments."""

    parser = argparse.ArgumentParser(
        description=(
            "Deterministically verify one completed "
            "TaskSpec proof capsule."
        )
    )

    parser.add_argument(
        "capsule_dir",
        type=Path,
        help=(
            "Path to one completed "
            ".workbench/tasks/<task_id> capsule."
        ),
    )

    return parser.parse_args(argv)


def main(
    argv: list[str] | None = None,
) -> int:
    """Run the deterministic TaskSpec proof verifier CLI."""

    args = parse_args(argv)

    capsule_dir = args.capsule_dir

    if not capsule_dir.exists():
        print(
            json.dumps(
                {
                    "error_category": "invalid_input",
                    "message": (
                        "capsule directory does not exist: "
                        f"{capsule_dir}"
                    ),
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return VERIFIER_EXIT_INVALID_INPUT

    if not capsule_dir.is_dir():
        print(
            json.dumps(
                {
                    "error_category": "invalid_input",
                    "message": (
                        "capsule path is not a directory: "
                        f"{capsule_dir}"
                    ),
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return VERIFIER_EXIT_INVALID_INPUT

    try:
        result = verify_task_capsule(
            capsule_dir
        )
    except Exception as exc:
        print(
            json.dumps(
                {
                    "error_category": "internal_error",
                    "exception_type": (
                        type(exc).__name__
                    ),
                    "message": str(exc),
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return VERIFIER_EXIT_INTERNAL_ERROR

    print(
        json.dumps(
            result,
            sort_keys=True,
        )
    )

    if result["verdict"] == VERDICT_PASS:
        return VERIFIER_EXIT_PASS

    return VERIFIER_EXIT_STOP


if __name__ == "__main__":
    raise SystemExit(main())
