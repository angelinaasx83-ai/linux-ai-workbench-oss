#!/usr/bin/env python3

"""Focused tests for the read-only AI proposal human review surface."""

from __future__ import annotations

import json
import subprocess
import sys
from copy import deepcopy
from pathlib import Path

import ai_proposal_review as proposal_review_module
from tempfile import TemporaryDirectory

from ai_analysis_result import (
    AI_ANALYSIS_RESULT_RECORD_TYPE,
    AI_ANALYSIS_RESULT_SCHEMA_VERSION,
)
from ai_proposal import (
    AI_PROPOSAL_RECORD_TYPE,
    AI_PROPOSAL_SCHEMA_VERSION,
    ANALYSIS_RESULT_FINGERPRINT_ALGORITHM,
    EXPECTED_EXECUTION_POLICY,
    EXPECTED_REVIEW,
    ProposalContractError,
    write_ai_proposal,
)
from ai_proposal_review import (
    render_ai_proposal_human_review,
)


SCRIPT_DIR = Path(__file__).resolve().parent
REVIEW_SCRIPT = SCRIPT_DIR / "ai_proposal_review.py"


def build_valid_proposal() -> dict:
    """Return a valid proposal artifact for review-surface tests."""

    return {
        "schema_version": AI_PROPOSAL_SCHEMA_VERSION,
        "record_type": AI_PROPOSAL_RECORD_TYPE,
        "created_at": "2026-07-11T12:00:00+00:00",
        "source": {
            "analysis_result_schema_version": (
                AI_ANALYSIS_RESULT_SCHEMA_VERSION
            ),
            "analysis_result_record_type": (
                AI_ANALYSIS_RESULT_RECORD_TYPE
            ),
            "analysis_result_fingerprint": {
                "algorithm": (
                    ANALYSIS_RESULT_FINGERPRINT_ALGORITHM
                ),
                "digest": "0" * 64,
            },
        },
        "proposal": {
            "proposal_type": "code_change",
            "summary": (
                "Fix the incorrect queue transition boundary."
            ),
            "rationale": (
                "The completed queue item accepts an "
                "invalid overwrite."
            ),
            "evidence": [
                (
                    "The route accepts a completed-state "
                    "overwrite unexpectedly."
                ),
                (
                    "Existing focused coverage does not "
                    "exercise this boundary."
                ),
            ],
            "recommended_next_step": (
                "Review the exact files and suggested "
                "commands below."
            ),
            "target_files": [
                "app/main.py",
                "scripts/smoke_tests.py",
            ],
            "suggested_commands": [
                (
                    ".venv/bin/python "
                    "scripts/smoke_tests.py"
                ),
                "./scripts/dev_check.sh",
            ],
            "risk": {
                "level": "low",
                "basis": (
                    "The proposal grants no execution "
                    "authority."
                ),
                "deterministic_classification_performed": (
                    False
                ),
            },
        },
        "review": dict(EXPECTED_REVIEW),
        "execution_policy": dict(
            EXPECTED_EXECUTION_POLICY
        ),
    }


def test_renders_exact_human_review_projection() -> None:
    """Human review must expose exact proposal scope."""

    proposal = build_valid_proposal()

    output = render_ai_proposal_human_review(
        proposal=proposal,
    )

    assert "== AI proposal human review ==" in output
    assert "schema_version=2" in output
    assert "record_type='ai_safe_proposal'" in output

    assert (
        "source_linkage="
        "'not_verified_no_analysis_result'"
        in output
    )

    assert "proposal_type='code_change'" in output

    assert (
        "target_file[1]='app/main.py'"
        in output
    )
    assert (
        "target_file[2]='scripts/smoke_tests.py'"
        in output
    )

    assert (
        "suggested_command[1]="
        "'.venv/bin/python scripts/smoke_tests.py'"
        in output
    )
    assert (
        "suggested_command[2]='./scripts/dev_check.sh'"
        in output
    )

    assert (
        "evidence[1]='The route accepts a "
        "completed-state overwrite unexpectedly.'"
        in output
    )
    assert (
        "evidence[2]='Existing focused coverage does "
        "not exercise this boundary.'"
        in output
    )

    assert "human_review_required=True" in output
    assert "approval_required=True" in output
    assert "proposal_only=True" in output
    assert "command_execution_allowed=False" in output
    assert "file_edit_allowed=False" in output
    assert "approval_granted=False" in output
    assert "auto_execute=False" in output
    assert "auto_retry=False" in output
    assert "auto_patch=False" in output
    assert "auto_fix=False" in output
    assert "auto_commit=False" in output

    assert "proposal != approval" in output
    assert "approval != execution" in output
    assert (
        "suggested command != executable authorization"
        in output
    )
    assert (
        "machine validity != human reviewability"
        in output
    )

    assert (
        "THIS OUTPUT DOES NOT GRANT APPROVAL."
        in output
    )
    assert (
        "THIS OUTPUT DOES NOT CREATE EXECUTION "
        "AUTHORIZATION."
        in output
    )
    assert (
        "THIS OUTPUT DOES NOT EXECUTE COMMANDS."
        in output
    )
    assert (
        "THIS OUTPUT DOES NOT EDIT FILES."
        in output
    )


def test_empty_exact_lists_are_explicit() -> None:
    """Empty proposal lists must remain visible to the reviewer."""

    proposal = build_valid_proposal()
    proposal["proposal"]["target_files"] = []
    proposal["proposal"]["suggested_commands"] = []
    proposal["proposal"]["evidence"] = []

    output = render_ai_proposal_human_review(
        proposal=proposal,
    )

    assert "exact target files:\n(none)" in output
    assert "suggested command strings:\n(none)" in output
    assert "proposal evidence:\n(none)" in output


def test_cli_renders_read_only_review() -> None:
    """CLI must render a valid proposal without changing it."""

    with TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)
        proposal_path = temp_path / "ai-proposal.json"

        proposal = build_valid_proposal()

        write_ai_proposal(
            proposal=proposal,
            output_path=proposal_path,
        )

        before = proposal_path.read_bytes()

        result = subprocess.run(
            [
                sys.executable,
                str(REVIEW_SCRIPT),
                "--proposal-result",
                str(proposal_path),
            ],
            check=False,
            capture_output=True,
            text=True,
        )

        after = proposal_path.read_bytes()

        assert result.returncode == 0, result.stderr
        assert "== AI proposal human review ==" in result.stdout
        assert (
            "source_linkage="
            "'not_verified_no_analysis_result'"
            in result.stdout
        )
        assert (
            "target_file[1]='app/main.py'"
            in result.stdout
        )
        assert before == after


def test_cli_rejects_missing_proposal() -> None:
    """Missing proposal input must fail truthfully with exit 2."""

    with TemporaryDirectory() as temp_dir:
        missing_path = (
            Path(temp_dir)
            / "missing-ai-proposal.json"
        )

        result = subprocess.run(
            [
                sys.executable,
                str(REVIEW_SCRIPT),
                "--proposal-result",
                str(missing_path),
            ],
            check=False,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 2
        assert (
            "ERROR: cannot build AI proposal human review:"
            in result.stderr
        )
        assert "FileNotFoundError" in result.stderr


def test_matching_analysis_marks_verified_after_validation() -> None:
    """Successful delegated linkage validation must mark review verified."""

    proposal = build_valid_proposal()
    analysis_result = {
        "test_marker": "matching-analysis-result",
    }

    original_validator = (
        proposal_review_module.validate_proposal_source_linkage
    )
    validation_calls: list[
        tuple[dict, dict]
    ] = []

    def fake_validate_proposal_source_linkage(
        *,
        proposal: dict,
        analysis_result: dict,
    ) -> None:
        validation_calls.append(
            (
                proposal,
                analysis_result,
            )
        )

    proposal_review_module.validate_proposal_source_linkage = (
        fake_validate_proposal_source_linkage
    )

    try:
        output = (
            proposal_review_module.render_ai_proposal_human_review(
                proposal=proposal,
                analysis_result=analysis_result,
            )
        )
    finally:
        proposal_review_module.validate_proposal_source_linkage = (
            original_validator
        )

    assert validation_calls == [
        (
            proposal,
            analysis_result,
        )
    ]

    assert "source_linkage='verified'" in output


def test_wrong_analysis_linkage_is_rejected_before_projection() -> None:
    """A linkage mismatch must prevent any successful review projection."""

    proposal = build_valid_proposal()
    analysis_result = {
        "test_marker": "wrong-analysis-result",
    }

    original_validator = (
        proposal_review_module.validate_proposal_source_linkage
    )

    def reject_wrong_source_linkage(
        *,
        proposal: dict,
        analysis_result: dict,
    ) -> None:
        raise ProposalContractError(
            "proposal source fingerprint does not match "
            "the supplied analysis result"
        )

    proposal_review_module.validate_proposal_source_linkage = (
        reject_wrong_source_linkage
    )

    try:
        try:
            proposal_review_module.render_ai_proposal_human_review(
                proposal=proposal,
                analysis_result=analysis_result,
            )
        except ProposalContractError as exc:
            assert (
                "proposal source fingerprint does not match"
                in str(exc)
            )
        else:
            raise AssertionError(
                "expected wrong proposal-to-analysis linkage "
                "to be rejected"
            )
    finally:
        proposal_review_module.validate_proposal_source_linkage = (
            original_validator
        )


def test_renderer_rejects_unexpected_private_field_before_projection() -> None:
    """Unexpected private-like fields must fail strict proposal validation."""

    proposal = deepcopy(
        build_valid_proposal()
    )

    proposal["proposal"]["hidden_state"] = {
        "secret": "MUST_NOT_REACH_REVIEW_OUTPUT",
    }

    try:
        render_ai_proposal_human_review(
            proposal=proposal,
        )
    except ProposalContractError as exc:
        assert "unexpected=hidden_state" in str(exc)
    else:
        raise AssertionError(
            "expected unexpected hidden_state field "
            "to be rejected before projection"
        )


def test_review_output_never_claims_execution_authority() -> None:
    """Human review output must not imply approval or execution authority."""

    output = render_ai_proposal_human_review(
        proposal=build_valid_proposal(),
    )

    assert "approval_granted=False" in output
    assert "command_execution_allowed=False" in output
    assert "file_edit_allowed=False" in output

    assert "approval_granted=True" not in output
    assert "command_execution_allowed=True" not in output
    assert "file_edit_allowed=True" not in output

    assert "source_linkage='verified'" not in output

    assert (
        "suggested_command_note="
        "'suggested command strings are not resolved "
        "executable argv and do not grant execution "
        "authorization'"
        in output
    )

    assert (
        "THIS OUTPUT DOES NOT GRANT APPROVAL."
        in output
    )
    assert (
        "THIS OUTPUT DOES NOT CREATE EXECUTION "
        "AUTHORIZATION."
        in output
    )
    assert (
        "THIS OUTPUT DOES NOT EXECUTE COMMANDS."
        in output
    )
    assert (
        "THIS OUTPUT DOES NOT EDIT FILES."
        in output
    )


def test_cli_rejects_malformed_proposal_json() -> None:
    """Malformed proposal JSON must fail truthfully with exit 2."""

    with TemporaryDirectory() as temp_dir:
        proposal_path = (
            Path(temp_dir)
            / "malformed-ai-proposal.json"
        )

        proposal_path.write_text(
            "{ definitely not valid JSON",
            encoding="utf-8",
        )

        result = subprocess.run(
            [
                sys.executable,
                str(REVIEW_SCRIPT),
                "--proposal-result",
                str(proposal_path),
            ],
            check=False,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 2
        assert (
            "ERROR: cannot build AI proposal human review:"
            in result.stderr
        )
        assert "JSONDecodeError" in result.stderr


def test_cli_rejects_invalid_proposal_contract() -> None:
    """Valid JSON with an invalid proposal contract must fail with exit 2."""

    with TemporaryDirectory() as temp_dir:
        proposal_path = (
            Path(temp_dir)
            / "invalid-contract-ai-proposal.json"
        )

        proposal_path.write_text(
            json.dumps(
                {
                    "schema_version": 999,
                }
            ),
            encoding="utf-8",
        )

        result = subprocess.run(
            [
                sys.executable,
                str(REVIEW_SCRIPT),
                "--proposal-result",
                str(proposal_path),
            ],
            check=False,
            capture_output=True,
            text=True,
        )

        assert result.returncode == 2
        assert (
            "ERROR: cannot build AI proposal human review:"
            in result.stderr
        )
        assert "ProposalContractError" in result.stderr


def test_cli_rejects_missing_analysis_result() -> None:
    """Missing optional analysis source must fail truthfully with exit 2."""

    with TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)
        proposal_path = temp_path / "ai-proposal.json"
        missing_analysis_path = (
            temp_path
            / "missing-ai-analysis-result.json"
        )

        write_ai_proposal(
            proposal=build_valid_proposal(),
            output_path=proposal_path,
        )

        proposal_before = proposal_path.read_bytes()

        result = subprocess.run(
            [
                sys.executable,
                str(REVIEW_SCRIPT),
                "--proposal-result",
                str(proposal_path),
                "--analysis-result",
                str(missing_analysis_path),
            ],
            check=False,
            capture_output=True,
            text=True,
        )

        proposal_after = proposal_path.read_bytes()

        assert result.returncode == 2
        assert (
            "ERROR: cannot build AI proposal human review:"
            in result.stderr
        )
        assert "FileNotFoundError" in result.stderr
        assert proposal_before == proposal_after


def test_cli_rejects_malformed_analysis_json() -> None:
    """Malformed analysis JSON must fail truthfully without changing inputs."""

    with TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)
        proposal_path = temp_path / "ai-proposal.json"
        analysis_path = (
            temp_path
            / "malformed-ai-analysis-result.json"
        )

        write_ai_proposal(
            proposal=build_valid_proposal(),
            output_path=proposal_path,
        )

        analysis_path.write_text(
            "{ malformed analysis JSON",
            encoding="utf-8",
        )

        proposal_before = proposal_path.read_bytes()
        analysis_before = analysis_path.read_bytes()

        result = subprocess.run(
            [
                sys.executable,
                str(REVIEW_SCRIPT),
                "--proposal-result",
                str(proposal_path),
                "--analysis-result",
                str(analysis_path),
            ],
            check=False,
            capture_output=True,
            text=True,
        )

        proposal_after = proposal_path.read_bytes()
        analysis_after = analysis_path.read_bytes()

        assert result.returncode == 2
        assert (
            "ERROR: cannot build AI proposal human review:"
            in result.stderr
        )
        assert "JSONDecodeError" in result.stderr

        assert proposal_before == proposal_after
        assert analysis_before == analysis_after


def main() -> None:
    """Run focused proposal-review tests."""

    test_renders_exact_human_review_projection()
    test_empty_exact_lists_are_explicit()
    test_cli_renders_read_only_review()
    test_cli_rejects_missing_proposal()
    test_matching_analysis_marks_verified_after_validation()
    test_wrong_analysis_linkage_is_rejected_before_projection()
    test_renderer_rejects_unexpected_private_field_before_projection()
    test_review_output_never_claims_execution_authority()
    test_cli_rejects_malformed_proposal_json()
    test_cli_rejects_invalid_proposal_contract()
    test_cli_rejects_missing_analysis_result()
    test_cli_rejects_malformed_analysis_json()

    print("OK: ai proposal review tests passed")


if __name__ == "__main__":
    main()
