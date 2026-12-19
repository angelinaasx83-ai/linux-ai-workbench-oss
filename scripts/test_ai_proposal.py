#!/usr/bin/env python3

"""Focused tests for the structured safe AI proposal contract."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from ai_proposal import (
    AI_PROPOSAL_RECORD_TYPE,
    AI_PROPOSAL_SCHEMA_VERSION,
    EXPECTED_EXECUTION_POLICY,
    EXPECTED_REVIEW,
    ProposalContractError,
    build_ai_proposal,
    build_analysis_result_fingerprint,
    load_ai_proposal,
    validate_ai_proposal_contract,
    validate_proposal_source_linkage,
    write_ai_proposal,
)


def run_proposal_cli(
    *args: str,
) -> subprocess.CompletedProcess[str]:
    script_path = (
        Path(__file__).resolve().parent
        / "ai_proposal.py"
    )

    return subprocess.run(
        [
            sys.executable,
            str(script_path),
            *args,
        ],
        capture_output=True,
        text=True,
        check=False,
    )


def build_valid_analysis_result() -> dict:
    return {
        "schema_version": 2,
        "record_type": "ai_analysis_result",
        "created_at": "2026-07-10T12:00:00+00:00",
        "source": {
            "task_package_schema_version": 3,
            "task_package_type": "ai_command_execution_task",
            "task_package_fingerprint": {
                "algorithm": "sha256",
                "digest": "a" * 64,
            },
        },
        "analysis": {
            "summary": (
                "The observed command failed with a nonzero exit code."
            ),
            "diagnosis": (
                "The supplied structured evidence shows a deterministic "
                "command failure that still requires human review."
            ),
            "evidence": [
                "execution status is command_failed",
                "exit code is nonzero",
            ],
            "recommended_next_step": (
                "Prepare a proposal for the next safe diagnostic step."
            ),
            "confidence": "high",
        },
        "review": {
            "human_review_required": True,
        },
        "execution_policy": {
            "analysis_only": True,
            "command_execution_allowed": False,
            "file_edit_allowed": False,
            "auto_retry": False,
            "auto_patch": False,
            "auto_fix": False,
            "auto_commit": False,
        },
    }


def build_valid_proposal() -> dict:
    return build_ai_proposal(
        analysis_result=build_valid_analysis_result(),
        proposal_type="diagnostic",
        summary=(
            "Inspect the focused failure evidence before changing code."
        ),
        rationale=(
            "The analysis identifies a command failure, but no source "
            "change is yet justified by the supplied evidence."
        ),
        evidence=[
            "analysis confidence is high",
            "automatic fixes remain prohibited",
        ],
        recommended_next_step=(
            "Review the exact failing assertion manually."
        ),
        target_files=[
            "scripts/test_ai_analysis_result.py",
        ],
        suggested_commands=[
            (
                "Run the focused AI analysis-result tests manually "
                "after human review."
            ),
        ],
        risk_level="low",
        risk_basis=(
            "The proposal is diagnostic-only and grants no execution "
            "or file-edit capability."
        ),
    )


def assert_contract_error(
    proposal: dict,
    expected_message: str,
) -> None:
    try:
        validate_ai_proposal_contract(proposal)
    except ProposalContractError as exc:
        assert expected_message in str(exc), str(exc)
    else:
        raise AssertionError(
            "expected ProposalContractError"
        )


def test_valid_proposal() -> None:
    proposal = build_valid_proposal()

    assert (
        proposal["schema_version"]
        == AI_PROPOSAL_SCHEMA_VERSION
    )
    assert (
        proposal["record_type"]
        == AI_PROPOSAL_RECORD_TYPE
    )

    analysis_result = build_valid_analysis_result()

    assert proposal["source"] == {
        "analysis_result_schema_version": 2,
        "analysis_result_record_type": "ai_analysis_result",
        "analysis_result_fingerprint": {
            "algorithm": "sha256",
            "digest": build_analysis_result_fingerprint(
                analysis_result
            ),
        },
    }

    validate_proposal_source_linkage(
        proposal=proposal,
        analysis_result=analysis_result,
    )

    assert (
        proposal["proposal"]["proposal_type"]
        == "diagnostic"
    )

    assert proposal["proposal"]["risk"] == {
        "level": "low",
        "basis": (
            "The proposal is diagnostic-only and grants no execution "
            "or file-edit capability."
        ),
        "deterministic_classification_performed": False,
    }

    assert proposal["review"] == EXPECTED_REVIEW

    assert (
        proposal["execution_policy"]
        == EXPECTED_EXECUTION_POLICY
    )

    validate_ai_proposal_contract(proposal)


def test_analysis_result_fingerprint_is_deterministic() -> None:
    analysis_result = build_valid_analysis_result()

    first = build_analysis_result_fingerprint(
        analysis_result
    )
    second = build_analysis_result_fingerprint(
        deepcopy(analysis_result)
    )

    assert first == second
    assert len(first) == 64


def test_analysis_result_fingerprint_changes_with_content() -> None:
    original = build_valid_analysis_result()
    changed = deepcopy(original)

    changed["analysis"]["summary"] = (
        "Changed analysis content."
    )

    assert (
        build_analysis_result_fingerprint(original)
        != build_analysis_result_fingerprint(changed)
    )


def test_rejects_malformed_analysis_result_fingerprint() -> None:
    proposal = deepcopy(build_valid_proposal())

    proposal["source"][
        "analysis_result_fingerprint"
    ]["digest"] = "not-a-valid-sha256"

    assert_contract_error(
        proposal,
        "fingerprint digest must be 64 lowercase",
    )


def test_rejects_wrong_analysis_result_source_linkage() -> None:
    original = build_valid_analysis_result()

    proposal = build_ai_proposal(
        analysis_result=original,
        proposal_type="diagnostic",
        summary=(
            "Inspect the focused failure evidence before changing code."
        ),
        rationale=(
            "The analysis identifies a command failure, but no source "
            "change is yet justified by the supplied evidence."
        ),
        evidence=[
            "analysis confidence is high",
            "automatic fixes remain prohibited",
        ],
        recommended_next_step=(
            "Review the exact failing assertion manually."
        ),
        target_files=[
            "scripts/test_ai_analysis_result.py",
        ],
        suggested_commands=[
            (
                "Run the focused AI analysis-result tests manually "
                "after human review."
            ),
        ],
        risk_level="low",
        risk_basis=(
            "The proposal is diagnostic-only and grants no execution "
            "or file-edit capability."
        ),
    )

    changed = deepcopy(original)
    changed["analysis"]["diagnosis"] = (
        "Changed diagnosis from a different analysis artifact."
    )

    try:
        validate_proposal_source_linkage(
            proposal=proposal,
            analysis_result=changed,
        )
    except ProposalContractError as exc:
        assert (
            "proposal source fingerprint does not match"
            in str(exc)
        ), str(exc)
    else:
        raise AssertionError(
            "expected ProposalContractError"
        )


def test_write_and_load_ai_proposal_round_trip() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)

        analysis_result = build_valid_analysis_result()

        proposal = build_ai_proposal(
            analysis_result=analysis_result,
            proposal_type="diagnostic",
            summary=(
                "Inspect the focused failure evidence before changing code."
            ),
            rationale=(
                "The analysis identifies a command failure, but no source "
                "change is yet justified by the supplied evidence."
            ),
            evidence=[
                "analysis confidence is high",
                "automatic fixes remain prohibited",
            ],
            recommended_next_step=(
                "Review the exact failing assertion manually."
            ),
            target_files=[
                "scripts/test_ai_analysis_result.py",
            ],
            suggested_commands=[
                (
                    "Run the focused AI analysis-result tests manually "
                    "after human review."
                ),
            ],
            risk_level="low",
            risk_basis=(
                "The proposal is diagnostic-only and grants no execution "
                "or file-edit capability."
            ),
        )

        output_path = (
            temp_path
            / "artifacts"
            / "ai-proposal.json"
        )

        write_ai_proposal(
            proposal=proposal,
            output_path=output_path,
            analysis_result=analysis_result,
        )

        assert output_path.exists()

        temporary_path = output_path.with_name(
            f"{output_path.name}.tmp"
        )

        assert not temporary_path.exists()

        persisted_text = output_path.read_text(
            encoding="utf-8"
        )

        assert persisted_text.endswith("\n")

        loaded = load_ai_proposal(
            input_path=output_path,
            analysis_result=analysis_result,
        )

        assert loaded == proposal


def test_write_rejects_wrong_source_linkage() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        output_path = (
            Path(temp_dir)
            / "ai-proposal.json"
        )

        original_analysis = build_valid_analysis_result()

        proposal = build_ai_proposal(
            analysis_result=original_analysis,
            proposal_type="diagnostic",
            summary="Inspect the original analysis evidence.",
            rationale=(
                "Persistence must preserve exact source provenance."
            ),
            evidence=[
                "proposal is linked to one exact analysis result",
            ],
            recommended_next_step="Review manually.",
            target_files=[],
            suggested_commands=[],
            risk_level="low",
            risk_basis=(
                "No execution or file editing is authorized."
            ),
        )

        different_analysis = deepcopy(original_analysis)
        different_analysis["analysis"]["summary"] = (
            "Different valid analysis content."
        )

        try:
            write_ai_proposal(
                proposal=proposal,
                output_path=output_path,
                analysis_result=different_analysis,
            )
        except ProposalContractError as exc:
            assert (
                "proposal source fingerprint does not match"
                in str(exc)
            ), str(exc)
        else:
            raise AssertionError(
                "expected mismatched proposal source linkage "
                "to block persistence"
            )

        assert not output_path.exists()


def test_load_validates_ai_proposal_contract() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        input_path = (
            Path(temp_dir)
            / "invalid-ai-proposal.json"
        )

        invalid_proposal = deepcopy(
            build_valid_proposal()
        )
        invalid_proposal["schema_version"] = 999

        input_path.write_text(
            json.dumps(
                invalid_proposal,
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        try:
            load_ai_proposal(
                input_path=input_path,
            )
        except ProposalContractError as exc:
            assert (
                "unsupported proposal schema_version"
                in str(exc)
            ), str(exc)
        else:
            raise AssertionError(
                "expected invalid loaded proposal contract "
                "to be rejected"
            )


def test_load_rejects_wrong_source_linkage() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        input_path = (
            Path(temp_dir)
            / "ai-proposal.json"
        )

        original_analysis = build_valid_analysis_result()

        proposal = build_ai_proposal(
            analysis_result=original_analysis,
            proposal_type="diagnostic",
            summary="Persist exact proposal provenance.",
            rationale=(
                "The persisted proposal must remain linked "
                "to the exact source analysis result."
            ),
            evidence=[
                "exact analysis-result fingerprint",
            ],
            recommended_next_step="Review manually.",
            target_files=[],
            suggested_commands=[],
            risk_level="low",
            risk_basis=(
                "No execution or file editing is authorized."
            ),
        )

        write_ai_proposal(
            proposal=proposal,
            output_path=input_path,
            analysis_result=original_analysis,
        )

        different_analysis = deepcopy(original_analysis)
        different_analysis["analysis"]["diagnosis"] = (
            "Different valid diagnosis content."
        )

        try:
            load_ai_proposal(
                input_path=input_path,
                analysis_result=different_analysis,
            )
        except ProposalContractError as exc:
            assert (
                "proposal source fingerprint does not match"
                in str(exc)
            ), str(exc)
        else:
            raise AssertionError(
                "expected mismatched proposal source linkage "
                "to be rejected on load"
            )


def test_load_missing_file_preserves_file_not_found_error() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        input_path = (
            Path(temp_dir)
            / "missing-ai-proposal.json"
        )

        try:
            load_ai_proposal(
                input_path=input_path,
            )
        except FileNotFoundError:
            pass
        else:
            raise AssertionError(
                "expected missing proposal file to preserve "
                "FileNotFoundError"
            )


def test_load_invalid_json_preserves_json_decode_error() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        input_path = (
            Path(temp_dir)
            / "invalid-json-ai-proposal.json"
        )

        input_path.write_text(
            '{"schema_version": ',
            encoding="utf-8",
        )

        try:
            load_ai_proposal(
                input_path=input_path,
            )
        except json.JSONDecodeError:
            pass
        else:
            raise AssertionError(
                "expected malformed proposal JSON to preserve "
                "JSONDecodeError"
            )


def test_load_rejects_non_dictionary_json() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        input_path = (
            Path(temp_dir)
            / "list-ai-proposal.json"
        )

        input_path.write_text(
            json.dumps(
                [
                    "not",
                    "a",
                    "proposal",
                    "dictionary",
                ],
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        try:
            load_ai_proposal(
                input_path=input_path,
            )
        except ProposalContractError as exc:
            assert (
                "proposal artifact must be a dictionary"
                in str(exc)
            ), str(exc)
        else:
            raise AssertionError(
                "expected non-dictionary proposal JSON "
                "to be rejected"
            )


def test_load_preserves_permission_error() -> None:
    input_path = Path(
        "/virtual/permission-denied-ai-proposal.json"
    )

    with patch.object(
        Path,
        "read_text",
        side_effect=PermissionError(
            "permission denied for deterministic test"
        ),
    ):
        try:
            load_ai_proposal(
                input_path=input_path,
            )
        except PermissionError as exc:
            assert "permission denied" in str(exc)
        else:
            raise AssertionError(
                "expected proposal load to preserve "
                "PermissionError"
            )


def test_load_preserves_os_error() -> None:
    input_path = Path(
        "/virtual/os-error-ai-proposal.json"
    )

    with patch.object(
        Path,
        "read_text",
        side_effect=OSError(
            "simulated read failure"
        ),
    ):
        try:
            load_ai_proposal(
                input_path=input_path,
            )
        except OSError as exc:
            assert "simulated read failure" in str(exc)
        else:
            raise AssertionError(
                "expected proposal load to preserve OSError"
            )


def test_proposal_cli_validates_and_persists_linked_proposal() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)

        analysis_result = build_valid_analysis_result()

        proposal = build_ai_proposal(
            analysis_result=analysis_result,
            proposal_type="diagnostic",
            summary="Inspect the validated failure evidence.",
            rationale=(
                "The exact source analysis supports a diagnostic-only "
                "proposal without authorizing execution."
            ),
            evidence=[
                "analysis result contract is valid",
                "source fingerprint matches exactly",
            ],
            recommended_next_step="Review manually.",
            target_files=[],
            suggested_commands=[],
            risk_level="low",
            risk_basis=(
                "The proposal grants no execution or edit capability."
            ),
        )

        analysis_result_path = (
            temp_path
            / "analysis-result.json"
        )

        proposal_input_path = (
            temp_path
            / "external-proposal.json"
        )

        output_path = (
            temp_path
            / "validated-proposal.json"
        )

        analysis_result_path.write_text(
            json.dumps(
                analysis_result,
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        proposal_input_path.write_text(
            json.dumps(
                proposal,
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        result = run_proposal_cli(
            "--analysis-result",
            str(analysis_result_path),
            "--proposal-input",
            str(proposal_input_path),
            "--output",
            str(output_path),
        )

        assert result.returncode == 0, result.stderr

        assert (
            f"AI_PROPOSAL={output_path.resolve()}"
            in result.stdout
        )

        assert result.stderr == ""
        assert output_path.exists()

        loaded = load_ai_proposal(
            input_path=output_path,
            analysis_result=analysis_result,
        )

        assert loaded == proposal


def test_proposal_cli_rejects_missing_analysis_result() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)

        missing_analysis_path = (
            temp_path
            / "missing-analysis-result.json"
        )

        proposal_input_path = (
            temp_path
            / "external-proposal.json"
        )

        output_path = (
            temp_path
            / "validated-proposal.json"
        )

        proposal_input_path.write_text(
            "{}\n",
            encoding="utf-8",
        )

        result = run_proposal_cli(
            "--analysis-result",
            str(missing_analysis_path),
            "--proposal-input",
            str(proposal_input_path),
            "--output",
            str(output_path),
        )

        assert result.returncode == 2
        assert (
            "analysis result does not exist"
            in result.stderr
        )
        assert not output_path.exists()


def test_proposal_cli_rejects_missing_proposal_input() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)

        analysis_result_path = (
            temp_path
            / "analysis-result.json"
        )

        missing_proposal_path = (
            temp_path
            / "missing-proposal.json"
        )

        output_path = (
            temp_path
            / "validated-proposal.json"
        )

        analysis_result_path.write_text(
            json.dumps(
                build_valid_analysis_result(),
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        result = run_proposal_cli(
            "--analysis-result",
            str(analysis_result_path),
            "--proposal-input",
            str(missing_proposal_path),
            "--output",
            str(output_path),
        )

        assert result.returncode == 2
        assert (
            "proposal input does not exist"
            in result.stderr
        )
        assert not output_path.exists()


def test_proposal_cli_rejects_invalid_proposal_json() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)

        analysis_result_path = (
            temp_path
            / "analysis-result.json"
        )

        proposal_input_path = (
            temp_path
            / "invalid-proposal.json"
        )

        output_path = (
            temp_path
            / "validated-proposal.json"
        )

        analysis_result_path.write_text(
            json.dumps(
                build_valid_analysis_result(),
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        proposal_input_path.write_text(
            '{"schema_version": ',
            encoding="utf-8",
        )

        result = run_proposal_cli(
            "--analysis-result",
            str(analysis_result_path),
            "--proposal-input",
            str(proposal_input_path),
            "--output",
            str(output_path),
        )

        assert result.returncode == 2
        assert "JSONDecodeError" in result.stderr
        assert not output_path.exists()


def test_proposal_cli_rejects_wrong_source_linkage() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)

        original_analysis = build_valid_analysis_result()

        proposal = build_ai_proposal(
            analysis_result=original_analysis,
            proposal_type="diagnostic",
            summary="Inspect the original analysis.",
            rationale=(
                "The proposal is linked to one exact analysis result."
            ),
            evidence=[
                "exact original analysis fingerprint",
            ],
            recommended_next_step="Review manually.",
            target_files=[],
            suggested_commands=[],
            risk_level="low",
            risk_basis="No execution is authorized.",
        )

        different_analysis = deepcopy(
            original_analysis
        )

        different_analysis["analysis"]["summary"] = (
            "Different valid analysis content."
        )

        analysis_result_path = (
            temp_path
            / "different-analysis-result.json"
        )

        proposal_input_path = (
            temp_path
            / "external-proposal.json"
        )

        output_path = (
            temp_path
            / "validated-proposal.json"
        )

        analysis_result_path.write_text(
            json.dumps(
                different_analysis,
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        proposal_input_path.write_text(
            json.dumps(
                proposal,
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        result = run_proposal_cli(
            "--analysis-result",
            str(analysis_result_path),
            "--proposal-input",
            str(proposal_input_path),
            "--output",
            str(output_path),
        )

        assert result.returncode == 2
        assert (
            "proposal source fingerprint does not match"
            in result.stderr
        )
        assert not output_path.exists()


def test_proposal_cli_rejects_output_path_collision() -> None:
    with tempfile.TemporaryDirectory() as temp_dir:
        temp_path = Path(temp_dir)

        analysis_result = build_valid_analysis_result()

        proposal = build_ai_proposal(
            analysis_result=analysis_result,
            proposal_type="diagnostic",
            summary="Path collision protection proof.",
            rationale=(
                "Validated input artifacts must not be overwritten."
            ),
            evidence=[
                "proposal input and output paths are identical",
            ],
            recommended_next_step=(
                "Choose a separate validated output path."
            ),
            target_files=[],
            suggested_commands=[],
            risk_level="low",
            risk_basis="No execution is authorized.",
        )

        analysis_result_path = (
            temp_path
            / "analysis-result.json"
        )

        proposal_input_path = (
            temp_path
            / "external-proposal.json"
        )

        analysis_result_path.write_text(
            json.dumps(
                analysis_result,
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        proposal_input_path.write_text(
            json.dumps(
                proposal,
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        result = run_proposal_cli(
            "--analysis-result",
            str(analysis_result_path),
            "--proposal-input",
            str(proposal_input_path),
            "--output",
            str(proposal_input_path),
        )

        assert result.returncode == 2
        assert (
            "output path must differ from "
            "analysis result and proposal input paths"
            in result.stderr
        )


def test_rejects_non_dictionary_artifact() -> None:
    try:
        validate_ai_proposal_contract([])
    except ProposalContractError as exc:
        assert (
            "proposal artifact must be a dictionary"
            in str(exc)
        )
    else:
        raise AssertionError(
            "expected ProposalContractError"
        )


def test_rejects_unexpected_top_level_key() -> None:
    proposal = deepcopy(build_valid_proposal())
    proposal["unexpected"] = True

    assert_contract_error(
        proposal,
        "proposal artifact keys do not match contract",
    )


def test_rejects_unsupported_schema_version() -> None:
    proposal = deepcopy(build_valid_proposal())
    proposal["schema_version"] = 999

    assert_contract_error(
        proposal,
        "unsupported proposal schema_version",
    )


def test_rejects_unsupported_record_type() -> None:
    proposal = deepcopy(build_valid_proposal())
    proposal["record_type"] = "unsafe_proposal"

    assert_contract_error(
        proposal,
        "unsupported proposal record_type",
    )


def test_rejects_invalid_source_analysis_contract() -> None:
    analysis_result = deepcopy(
        build_valid_analysis_result()
    )
    analysis_result["schema_version"] = 999

    try:
        build_ai_proposal(
            analysis_result=analysis_result,
            proposal_type="diagnostic",
            summary="Inspect the failure.",
            rationale="The source analysis requires review.",
            evidence=["nonzero exit code"],
            recommended_next_step="Review manually.",
            target_files=[],
            suggested_commands=[],
            risk_level="low",
            risk_basis="No execution is authorized.",
        )
    except ProposalContractError as exc:
        assert (
            "invalid source analysis result contract"
            in str(exc)
        ), str(exc)
    else:
        raise AssertionError(
            "expected ProposalContractError"
        )


def test_rejects_invalid_proposal_type() -> None:
    proposal = deepcopy(build_valid_proposal())
    proposal["proposal"]["proposal_type"] = (
        "execute_everything"
    )

    assert_contract_error(
        proposal,
        "proposal.proposal_type must be one of",
    )


def test_rejects_invalid_evidence_type() -> None:
    proposal = deepcopy(build_valid_proposal())
    proposal["proposal"]["evidence"] = (
        "not a list"
    )

    assert_contract_error(
        proposal,
        "proposal.evidence must be a list",
    )


def test_rejects_invalid_target_files_type() -> None:
    proposal = deepcopy(build_valid_proposal())
    proposal["proposal"]["target_files"] = (
        "scripts/example.py"
    )

    assert_contract_error(
        proposal,
        "proposal.target_files must be a list",
    )


def test_rejects_invalid_suggested_commands_type() -> None:
    proposal = deepcopy(build_valid_proposal())
    proposal["proposal"]["suggested_commands"] = (
        "run something"
    )

    assert_contract_error(
        proposal,
        "proposal.suggested_commands must be a list",
    )


def test_rejects_invalid_risk_level() -> None:
    proposal = deepcopy(build_valid_proposal())
    proposal["proposal"]["risk"]["level"] = (
        "guaranteed_safe"
    )

    assert_contract_error(
        proposal,
        "proposal.risk.level must be one of",
    )


def test_rejects_deterministic_risk_claim() -> None:
    proposal = deepcopy(build_valid_proposal())
    proposal["proposal"]["risk"][
        "deterministic_classification_performed"
    ] = True

    assert_contract_error(
        proposal,
        "must not claim deterministic classification",
    )


def test_rejects_disabled_human_review() -> None:
    proposal = deepcopy(build_valid_proposal())
    proposal["review"][
        "human_review_required"
    ] = False

    assert_contract_error(
        proposal,
        "review must require human review",
    )


def test_rejects_disabled_approval_requirement() -> None:
    proposal = deepcopy(build_valid_proposal())
    proposal["review"]["approval_required"] = False

    assert_contract_error(
        proposal,
        "review must require human review",
    )


def test_rejects_command_execution_permission() -> None:
    proposal = deepcopy(build_valid_proposal())
    proposal["execution_policy"][
        "command_execution_allowed"
    ] = True

    assert_contract_error(
        proposal,
        "execution_policy does not match",
    )


def test_rejects_file_edit_permission() -> None:
    proposal = deepcopy(build_valid_proposal())
    proposal["execution_policy"][
        "file_edit_allowed"
    ] = True

    assert_contract_error(
        proposal,
        "execution_policy does not match",
    )


def test_rejects_granted_approval() -> None:
    proposal = deepcopy(build_valid_proposal())
    proposal["execution_policy"][
        "approval_granted"
    ] = True

    assert_contract_error(
        proposal,
        "execution_policy does not match",
    )


def test_rejects_auto_execute() -> None:
    proposal = deepcopy(build_valid_proposal())
    proposal["execution_policy"][
        "auto_execute"
    ] = True

    assert_contract_error(
        proposal,
        "execution_policy does not match",
    )


def test_rejects_auto_retry() -> None:
    proposal = deepcopy(build_valid_proposal())
    proposal["execution_policy"]["auto_retry"] = True

    assert_contract_error(
        proposal,
        "execution_policy does not match",
    )


def test_rejects_auto_patch() -> None:
    proposal = deepcopy(build_valid_proposal())
    proposal["execution_policy"]["auto_patch"] = True

    assert_contract_error(
        proposal,
        "execution_policy does not match",
    )


def test_rejects_auto_fix() -> None:
    proposal = deepcopy(build_valid_proposal())
    proposal["execution_policy"]["auto_fix"] = True

    assert_contract_error(
        proposal,
        "execution_policy does not match",
    )


def test_rejects_auto_commit() -> None:
    proposal = deepcopy(build_valid_proposal())
    proposal["execution_policy"]["auto_commit"] = True

    assert_contract_error(
        proposal,
        "execution_policy does not match",
    )


if __name__ == "__main__":
    test_valid_proposal()
    test_analysis_result_fingerprint_is_deterministic()
    test_analysis_result_fingerprint_changes_with_content()
    test_rejects_malformed_analysis_result_fingerprint()
    test_rejects_wrong_analysis_result_source_linkage()
    test_write_and_load_ai_proposal_round_trip()
    test_write_rejects_wrong_source_linkage()
    test_load_validates_ai_proposal_contract()
    test_load_rejects_wrong_source_linkage()
    test_load_missing_file_preserves_file_not_found_error()
    test_load_invalid_json_preserves_json_decode_error()
    test_load_rejects_non_dictionary_json()
    test_load_preserves_permission_error()
    test_load_preserves_os_error()
    test_proposal_cli_validates_and_persists_linked_proposal()
    test_proposal_cli_rejects_missing_analysis_result()
    test_proposal_cli_rejects_missing_proposal_input()
    test_proposal_cli_rejects_invalid_proposal_json()
    test_proposal_cli_rejects_wrong_source_linkage()
    test_proposal_cli_rejects_output_path_collision()
    test_rejects_non_dictionary_artifact()
    test_rejects_unexpected_top_level_key()
    test_rejects_unsupported_schema_version()
    test_rejects_unsupported_record_type()
    test_rejects_invalid_source_analysis_contract()
    test_rejects_invalid_proposal_type()
    test_rejects_invalid_evidence_type()
    test_rejects_invalid_target_files_type()
    test_rejects_invalid_suggested_commands_type()
    test_rejects_invalid_risk_level()
    test_rejects_deterministic_risk_claim()
    test_rejects_disabled_human_review()
    test_rejects_disabled_approval_requirement()
    test_rejects_command_execution_permission()
    test_rejects_file_edit_permission()
    test_rejects_granted_approval()
    test_rejects_auto_execute()
    test_rejects_auto_retry()
    test_rejects_auto_patch()
    test_rejects_auto_fix()
    test_rejects_auto_commit()

    print("OK: ai proposal tests passed")
