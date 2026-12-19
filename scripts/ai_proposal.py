#!/usr/bin/env python3

"""Structured safe proposal contract for the local AI Workbench.

This module does not call an AI model, execute commands, edit files,
retry failed commands, apply patches, fix code, approve proposals,
or create commits.

Its responsibility is deliberately narrow:

    valid structured AI analysis result
    -> structured proposal data
    -> deterministic proposal contract validation
    -> proposal-only artifact
    -> mandatory human review
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ai_analysis_result import (
    AI_ANALYSIS_RESULT_RECORD_TYPE,
    AI_ANALYSIS_RESULT_SCHEMA_VERSION,
    AnalysisResultContractError,
    validate_ai_analysis_result_contract,
)


AI_PROPOSAL_SCHEMA_VERSION = 2
AI_PROPOSAL_RECORD_TYPE = "ai_safe_proposal"
ANALYSIS_RESULT_FINGERPRINT_ALGORITHM = "sha256"

SUPPORTED_PROPOSAL_TYPES = {
    "diagnostic",
    "code_change",
    "test_change",
    "documentation_change",
    "workflow_change",
}

SUPPORTED_RISK_LEVELS = {
    "low",
    "medium",
    "high",
}

EXPECTED_REVIEW = {
    "human_review_required": True,
    "approval_required": True,
}

EXPECTED_EXECUTION_POLICY = {
    "proposal_only": True,
    "command_execution_allowed": False,
    "file_edit_allowed": False,
    "approval_granted": False,
    "auto_execute": False,
    "auto_retry": False,
    "auto_patch": False,
    "auto_fix": False,
    "auto_commit": False,
}


class ProposalContractError(ValueError):
    """Raised when a structured safe proposal violates the contract."""


def utc_now_iso() -> str:
    """Return the current UTC timestamp in ISO 8601 format."""
    return datetime.now(timezone.utc).isoformat()


def _require_nonempty_string(
    value: Any,
    *,
    field_name: str,
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ProposalContractError(
            f"{field_name} must be a non-empty string"
        )

    return value.strip()


def _require_exact_keys(
    value: dict[str, Any],
    *,
    expected_keys: set[str],
    field_name: str,
) -> None:
    actual_keys = set(value)

    if actual_keys == expected_keys:
        return

    missing = sorted(expected_keys - actual_keys)
    unexpected = sorted(actual_keys - expected_keys)

    details: list[str] = []

    if missing:
        details.append(
            "missing=" + ", ".join(missing)
        )

    if unexpected:
        details.append(
            "unexpected=" + ", ".join(unexpected)
        )

    raise ProposalContractError(
        f"{field_name} keys do not match contract: "
        + "; ".join(details)
    )


def _validate_string_list(
    value: Any,
    *,
    field_name: str,
) -> list[str]:
    if not isinstance(value, list):
        raise ProposalContractError(
            f"{field_name} must be a list"
        )

    validated: list[str] = []

    for index, item in enumerate(value):
        validated.append(
            _require_nonempty_string(
                item,
                field_name=f"{field_name}[{index}]",
            )
        )

    return validated


def validate_analysis_result_source_contract(
    analysis_result: Any,
) -> None:
    """Validate the structured analysis result accepted as proposal source."""

    try:
        validate_ai_analysis_result_contract(analysis_result)
    except AnalysisResultContractError as exc:
        raise ProposalContractError(
            "invalid source analysis result contract: "
            f"{exc}"
        ) from exc


def build_analysis_result_fingerprint(
    analysis_result: dict[str, Any],
) -> str:
    """Return SHA-256 of canonical JSON for a valid analysis result."""

    validate_analysis_result_source_contract(
        analysis_result
    )

    try:
        canonical_json = json.dumps(
            analysis_result,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError) as exc:
        raise ProposalContractError(
            "analysis result must be JSON-serializable "
            "for deterministic fingerprinting"
        ) from exc

    return hashlib.sha256(
        canonical_json.encode("utf-8")
    ).hexdigest()


def build_ai_proposal(
    *,
    analysis_result: dict[str, Any],
    proposal_type: str,
    summary: str,
    rationale: str,
    evidence: list[str],
    recommended_next_step: str,
    target_files: list[str],
    suggested_commands: list[str],
    risk_level: str,
    risk_basis: str,
) -> dict[str, Any]:
    """Build and validate a structured proposal-only artifact."""

    validate_analysis_result_source_contract(
        analysis_result
    )

    analysis_result_fingerprint = (
        build_analysis_result_fingerprint(
            analysis_result
        )
    )

    proposal: dict[str, Any] = {
        "schema_version": AI_PROPOSAL_SCHEMA_VERSION,
        "record_type": AI_PROPOSAL_RECORD_TYPE,
        "created_at": utc_now_iso(),
        "source": {
            "analysis_result_schema_version": (
                analysis_result["schema_version"]
            ),
            "analysis_result_record_type": (
                analysis_result["record_type"]
            ),
            "analysis_result_fingerprint": {
                "algorithm": (
                    ANALYSIS_RESULT_FINGERPRINT_ALGORITHM
                ),
                "digest": analysis_result_fingerprint,
            },
        },
        "proposal": {
            "proposal_type": proposal_type,
            "summary": summary,
            "rationale": rationale,
            "evidence": evidence,
            "recommended_next_step": recommended_next_step,
            "target_files": target_files,
            "suggested_commands": suggested_commands,
            "risk": {
                "level": risk_level,
                "basis": risk_basis,
                "deterministic_classification_performed": False,
            },
        },
        "review": dict(EXPECTED_REVIEW),
        "execution_policy": dict(
            EXPECTED_EXECUTION_POLICY
        ),
    }

    validate_ai_proposal_contract(proposal)
    validate_proposal_source_linkage(
        proposal=proposal,
        analysis_result=analysis_result,
    )

    return proposal


def validate_ai_proposal_contract(
    proposal: Any,
) -> None:
    """Deterministically validate a structured safe proposal artifact."""

    if not isinstance(proposal, dict):
        raise ProposalContractError(
            "proposal artifact must be a dictionary"
        )

    _require_exact_keys(
        proposal,
        expected_keys={
            "schema_version",
            "record_type",
            "created_at",
            "source",
            "proposal",
            "review",
            "execution_policy",
        },
        field_name="proposal artifact",
    )

    if (
        proposal.get("schema_version")
        != AI_PROPOSAL_SCHEMA_VERSION
    ):
        raise ProposalContractError(
            "unsupported proposal schema_version: "
            f"{proposal.get('schema_version')!r}"
        )

    if (
        proposal.get("record_type")
        != AI_PROPOSAL_RECORD_TYPE
    ):
        raise ProposalContractError(
            "unsupported proposal record_type: "
            f"{proposal.get('record_type')!r}"
        )

    _require_nonempty_string(
        proposal.get("created_at"),
        field_name="created_at",
    )

    source = proposal.get("source")

    if not isinstance(source, dict):
        raise ProposalContractError(
            "source must be a dictionary"
        )

    _require_exact_keys(
        source,
        expected_keys={
            "analysis_result_schema_version",
            "analysis_result_record_type",
            "analysis_result_fingerprint",
        },
        field_name="source",
    )

    if (
        source.get("analysis_result_schema_version")
        != AI_ANALYSIS_RESULT_SCHEMA_VERSION
    ):
        raise ProposalContractError(
            "source.analysis_result_schema_version "
            "does not match the supported source contract"
        )

    if (
        source.get("analysis_result_record_type")
        != AI_ANALYSIS_RESULT_RECORD_TYPE
    ):
        raise ProposalContractError(
            "source.analysis_result_record_type "
            "does not match the supported source contract"
        )

    fingerprint = source.get(
        "analysis_result_fingerprint"
    )

    if not isinstance(fingerprint, dict):
        raise ProposalContractError(
            "source.analysis_result_fingerprint "
            "must be a dictionary"
        )

    _require_exact_keys(
        fingerprint,
        expected_keys={
            "algorithm",
            "digest",
        },
        field_name="source.analysis_result_fingerprint",
    )

    if (
        fingerprint.get("algorithm")
        != ANALYSIS_RESULT_FINGERPRINT_ALGORITHM
    ):
        raise ProposalContractError(
            "unsupported analysis result fingerprint algorithm"
        )

    digest = fingerprint.get("digest")

    if (
        not isinstance(digest, str)
        or len(digest) != 64
        or any(
            character not in "0123456789abcdef"
            for character in digest
        )
    ):
        raise ProposalContractError(
            "source analysis result fingerprint digest "
            "must be 64 lowercase hexadecimal characters"
        )

    proposal_data = proposal.get("proposal")

    if not isinstance(proposal_data, dict):
        raise ProposalContractError(
            "proposal must be a dictionary"
        )

    _require_exact_keys(
        proposal_data,
        expected_keys={
            "proposal_type",
            "summary",
            "rationale",
            "evidence",
            "recommended_next_step",
            "target_files",
            "suggested_commands",
            "risk",
        },
        field_name="proposal",
    )

    proposal_type = proposal_data.get(
        "proposal_type"
    )

    if proposal_type not in SUPPORTED_PROPOSAL_TYPES:
        raise ProposalContractError(
            "proposal.proposal_type must be one of: "
            + ", ".join(
                sorted(SUPPORTED_PROPOSAL_TYPES)
            )
        )

    _require_nonempty_string(
        proposal_data.get("summary"),
        field_name="proposal.summary",
    )

    _require_nonempty_string(
        proposal_data.get("rationale"),
        field_name="proposal.rationale",
    )

    _validate_string_list(
        proposal_data.get("evidence"),
        field_name="proposal.evidence",
    )

    _require_nonempty_string(
        proposal_data.get("recommended_next_step"),
        field_name="proposal.recommended_next_step",
    )

    _validate_string_list(
        proposal_data.get("target_files"),
        field_name="proposal.target_files",
    )

    _validate_string_list(
        proposal_data.get("suggested_commands"),
        field_name="proposal.suggested_commands",
    )

    risk = proposal_data.get("risk")

    if not isinstance(risk, dict):
        raise ProposalContractError(
            "proposal.risk must be a dictionary"
        )

    _require_exact_keys(
        risk,
        expected_keys={
            "level",
            "basis",
            "deterministic_classification_performed",
        },
        field_name="proposal.risk",
    )

    risk_level = risk.get("level")

    if risk_level not in SUPPORTED_RISK_LEVELS:
        raise ProposalContractError(
            "proposal.risk.level must be one of: "
            + ", ".join(
                sorted(SUPPORTED_RISK_LEVELS)
            )
        )

    _require_nonempty_string(
        risk.get("basis"),
        field_name="proposal.risk.basis",
    )

    if (
        risk.get(
            "deterministic_classification_performed"
        )
        is not False
    ):
        raise ProposalContractError(
            "proposal.risk must not claim deterministic "
            "classification at this layer"
        )

    if proposal.get("review") != EXPECTED_REVIEW:
        raise ProposalContractError(
            "review must require human review "
            "and explicit approval"
        )

    if (
        proposal.get("execution_policy")
        != EXPECTED_EXECUTION_POLICY
    ):
        raise ProposalContractError(
            "execution_policy does not match "
            "the proposal-only safety contract"
        )


def validate_proposal_source_linkage(
    *,
    proposal: Any,
    analysis_result: Any,
) -> None:
    """Verify proposal linkage to the exact analysis-result content."""

    validate_ai_proposal_contract(proposal)
    validate_analysis_result_source_contract(
        analysis_result
    )

    expected_fingerprint = (
        build_analysis_result_fingerprint(
            analysis_result
        )
    )

    source = proposal["source"]

    if (
        source["analysis_result_schema_version"]
        != analysis_result["schema_version"]
    ):
        raise ProposalContractError(
            "proposal source schema_version does not match "
            "the supplied analysis result"
        )

    if (
        source["analysis_result_record_type"]
        != analysis_result["record_type"]
    ):
        raise ProposalContractError(
            "proposal source record_type does not match "
            "the supplied analysis result"
        )

    actual_fingerprint = source[
        "analysis_result_fingerprint"
    ]["digest"]

    if actual_fingerprint != expected_fingerprint:
        raise ProposalContractError(
            "proposal source fingerprint does not match "
            "the supplied analysis result"
        )


def write_ai_proposal(
    *,
    proposal: dict[str, Any],
    output_path: Path,
    analysis_result: dict[str, Any] | None = None,
) -> None:
    """Validate and atomically persist a structured AI proposal."""

    validate_ai_proposal_contract(proposal)

    if analysis_result is not None:
        validate_proposal_source_linkage(
            proposal=proposal,
            analysis_result=analysis_result,
        )

    output_path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    temporary_path = output_path.with_name(
        f"{output_path.name}.tmp"
    )

    temporary_path.write_text(
        json.dumps(
            proposal,
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    temporary_path.replace(output_path)


def load_ai_proposal(
    *,
    input_path: Path,
    analysis_result: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Load and validate a persisted structured AI proposal."""

    proposal = json.loads(
        input_path.read_text(
            encoding="utf-8",
        )
    )

    validate_ai_proposal_contract(proposal)

    if analysis_result is not None:
        validate_proposal_source_linkage(
            proposal=proposal,
            analysis_result=analysis_result,
        )

    return proposal


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Validate an externally supplied structured AI proposal "
            "against one exact AI analysis result and persist the "
            "validated proposal artifact."
        )
    )

    parser.add_argument(
        "--analysis-result",
        required=True,
        help=(
            "Path to the source validated AI analysis-result JSON file."
        ),
    )

    parser.add_argument(
        "--proposal-input",
        required=True,
        help=(
            "Path to the externally supplied structured AI proposal "
            "JSON file."
        ),
    )

    parser.add_argument(
        "--output",
        required=True,
        help="Path to the validated AI proposal JSON output.",
    )

    return parser.parse_args()


def main() -> int:
    args = parse_args()

    analysis_result_path = (
        Path(args.analysis_result)
        .expanduser()
        .resolve()
    )

    proposal_input_path = (
        Path(args.proposal_input)
        .expanduser()
        .resolve()
    )

    output_path = (
        Path(args.output)
        .expanduser()
        .resolve()
    )

    if not analysis_result_path.is_file():
        print(
            "ERROR: analysis result does not exist: "
            f"{analysis_result_path}",
            file=sys.stderr,
        )
        return 2

    if not proposal_input_path.is_file():
        print(
            "ERROR: proposal input does not exist: "
            f"{proposal_input_path}",
            file=sys.stderr,
        )
        return 2

    if output_path in {
        analysis_result_path,
        proposal_input_path,
    }:
        print(
            "ERROR: output path must differ from "
            "analysis result and proposal input paths.",
            file=sys.stderr,
        )
        return 2

    try:
        analysis_result = json.loads(
            analysis_result_path.read_text(
                encoding="utf-8",
            )
        )

        validate_analysis_result_source_contract(
            analysis_result
        )

        proposal = load_ai_proposal(
            input_path=proposal_input_path,
            analysis_result=analysis_result,
        )

        write_ai_proposal(
            proposal=proposal,
            output_path=output_path,
            analysis_result=analysis_result,
        )
    except (
        OSError,
        json.JSONDecodeError,
        ValueError,
    ) as exc:
        print(
            f"ERROR: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 2

    print(f"AI_PROPOSAL={output_path}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
