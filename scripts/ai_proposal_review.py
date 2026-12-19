#!/usr/bin/env python3

"""Read-only human review projection for structured safe AI proposals.

This module does not:

- call an AI model;
- grant approval;
- create execution authorization;
- execute suggested commands;
- edit source files;
- retry commands;
- apply patches;
- fix code;
- create commits;
- persist a new review artifact.

Its deliberately narrow responsibility is:

    validated structured safe proposal
    + optional validated analysis-result source
    -> strict proposal validation
    -> optional exact source-linkage verification
    -> deterministic human-readable review projection

Core boundaries:

    proposal != approval
    approval != execution
    suggested command != executable authorization
    machine validity != human reviewability
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from ai_analysis_result import load_ai_analysis_result
from ai_proposal import (
    load_ai_proposal,
    validate_ai_proposal_contract,
    validate_proposal_source_linkage,
)


def _append_numbered_values(
    lines: list[str],
    *,
    title: str,
    label: str,
    values: list[str],
) -> None:
    """Append an explicit numbered list to the review projection."""

    lines.append("")
    lines.append(f"{title}:")

    if not values:
        lines.append("(none)")
        return

    for index, value in enumerate(values, start=1):
        lines.append(
            f"{label}[{index}]={value!r}"
        )


def render_ai_proposal_human_review(
    *,
    proposal: dict[str, Any],
    analysis_result: dict[str, Any] | None = None,
) -> str:
    """Return a deterministic human-readable proposal review projection."""

    validate_ai_proposal_contract(proposal)

    source_linkage = (
        "not_verified_no_analysis_result"
    )

    if analysis_result is not None:
        validate_proposal_source_linkage(
            proposal=proposal,
            analysis_result=analysis_result,
        )
        source_linkage = "verified"

    source = proposal["source"]
    proposal_data = proposal["proposal"]
    review = proposal["review"]
    execution_policy = proposal["execution_policy"]
    risk = proposal_data["risk"]
    fingerprint = source[
        "analysis_result_fingerprint"
    ]

    lines = [
        "== AI proposal human review ==",
        "",
        f"schema_version={proposal['schema_version']!r}",
        f"record_type={proposal['record_type']!r}",
        f"created_at={proposal['created_at']!r}",
        (
            "source_fingerprint_algorithm="
            f"{fingerprint['algorithm']!r}"
        ),
        (
            "source_fingerprint_digest="
            f"{fingerprint['digest']!r}"
        ),
        f"source_linkage={source_linkage!r}",
        "",
        f"proposal_type={proposal_data['proposal_type']!r}",
        f"summary={proposal_data['summary']!r}",
        f"rationale={proposal_data['rationale']!r}",
        (
            "recommended_next_step="
            f"{proposal_data['recommended_next_step']!r}"
        ),
        "",
        "risk:",
        f"level={risk['level']!r}",
        f"basis={risk['basis']!r}",
        (
            "deterministic_classification_performed="
            f"{risk['deterministic_classification_performed']!r}"
        ),
    ]

    _append_numbered_values(
        lines,
        title="exact target files",
        label="target_file",
        values=proposal_data["target_files"],
    )

    _append_numbered_values(
        lines,
        title="suggested command strings",
        label="suggested_command",
        values=proposal_data["suggested_commands"],
    )

    lines.extend(
        [
            "",
            (
                "suggested_command_note="
                "'suggested command strings are not resolved "
                "executable argv and do not grant execution "
                "authorization'"
            ),
        ]
    )

    _append_numbered_values(
        lines,
        title="proposal evidence",
        label="evidence",
        values=proposal_data["evidence"],
    )

    lines.extend(
        [
            "",
            "review policy:",
            (
                "human_review_required="
                f"{review['human_review_required']!r}"
            ),
            (
                "approval_required="
                f"{review['approval_required']!r}"
            ),
            "",
            "execution policy:",
            (
                "proposal_only="
                f"{execution_policy['proposal_only']!r}"
            ),
            (
                "command_execution_allowed="
                f"{execution_policy['command_execution_allowed']!r}"
            ),
            (
                "file_edit_allowed="
                f"{execution_policy['file_edit_allowed']!r}"
            ),
            (
                "approval_granted="
                f"{execution_policy['approval_granted']!r}"
            ),
            (
                "auto_execute="
                f"{execution_policy['auto_execute']!r}"
            ),
            (
                "auto_retry="
                f"{execution_policy['auto_retry']!r}"
            ),
            (
                "auto_patch="
                f"{execution_policy['auto_patch']!r}"
            ),
            (
                "auto_fix="
                f"{execution_policy['auto_fix']!r}"
            ),
            (
                "auto_commit="
                f"{execution_policy['auto_commit']!r}"
            ),
            "",
            "boundaries:",
            "proposal != approval",
            "approval != execution",
            "suggested command != executable authorization",
            "machine validity != human reviewability",
            "",
            "THIS OUTPUT DOES NOT GRANT APPROVAL.",
            "THIS OUTPUT DOES NOT CREATE EXECUTION AUTHORIZATION.",
            "THIS OUTPUT DOES NOT EXECUTE COMMANDS.",
            "THIS OUTPUT DOES NOT EDIT FILES.",
        ]
    )

    return "\n".join(lines)


def parse_args(
    argv: list[str] | None = None,
) -> argparse.Namespace:
    """Parse command-line arguments."""

    parser = argparse.ArgumentParser(
        description=(
            "Render a read-only human review projection "
            "from a validated structured safe AI proposal."
        )
    )

    parser.add_argument(
        "--proposal-result",
        required=True,
        type=Path,
        help=(
            "Path to the validated structured safe "
            "AI proposal JSON artifact."
        ),
    )

    parser.add_argument(
        "--analysis-result",
        type=Path,
        help=(
            "Optional matching validated AI analysis-result "
            "artifact for exact source-linkage verification."
        ),
    )

    return parser.parse_args(argv)


def main(
    argv: list[str] | None = None,
) -> int:
    """Run the read-only human review projection CLI."""

    args = parse_args(argv)

    try:
        analysis_result = None

        if args.analysis_result is not None:
            analysis_result = load_ai_analysis_result(
                input_path=args.analysis_result,
            )

        proposal = load_ai_proposal(
            input_path=args.proposal_result,
            analysis_result=analysis_result,
        )

        output = render_ai_proposal_human_review(
            proposal=proposal,
            analysis_result=analysis_result,
        )

    except (
        OSError,
        json.JSONDecodeError,
        ValueError,
    ) as exc:
        print(
            "ERROR: cannot build AI proposal human review: "
            f"{type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 2

    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
