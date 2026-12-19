#!/usr/bin/env python3
"""Focused tests for repo-native project memory."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from project_memory import MemoryContractError, build_handoff, validate_memory


AGENTS = """# A

## Product
Product.

## Handoff essentials
- Rule.
"""

ROADMAP = """# R

| ID | Capability | Weight | Status | Evidence |
|---|---|---:|---|---|
| P4.9 | Delivered | 55 | DONE | Git |
| P4.10 | Test selection | 45 | ACTIVE | STATE.md |
"""

STATE = """---
schema_version: 2
project: Linux AI Workbench
current_phase: P4
current_milestone: P4.10
milestone_status: ACTIVE
weighted_progress: 55
last_verified_product_checkpoint: ddf8a2c1f071d48e7a852a9d400b0138ea9117cd
current_work_item: MEMORY_V2_MIGRATION
work_item_status: IMPLEMENTED_PENDING_GIT_CHECKPOINT
updated_at: 2026-07-16
---

# State

## Product position
Position.

## Verified product state
Verified.

## Current work item
Current.

## Active product milestone contract
Contract.

## Stop conditions
Stop.

## Exact next action
Next.
"""


def write_fixture(root: Path) -> None:
    (root / "scripts").mkdir()
    (root / "AGENTS.md").write_text(AGENTS, encoding="utf-8")
    (root / "ROADMAP.md").write_text(ROADMAP, encoding="utf-8")
    (root / "STATE.md").write_text(STATE, encoding="utf-8")
    (root / "scripts/context.sh").write_text("", encoding="utf-8")
    (root / "scripts/handoff.sh").write_text("", encoding="utf-8")


def expect_failure(root: Path, message: str) -> None:
    try:
        validate_memory(root)
    except MemoryContractError:
        return
    raise AssertionError(message)


def main() -> int:
    passed = 0

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        write_fixture(root)
        result = validate_memory(root)
        assert result["state"]["current_milestone"] == "P4.10"
        passed += 1

        (root / "STATE.md").write_text(
            STATE.replace("## Active product milestone contract", "## Removed contract"),
            encoding="utf-8",
        )
        expect_failure(root, "missing active product milestone contract must fail")
        (root / "STATE.md").write_text(STATE, encoding="utf-8")
        passed += 1

        handoff = build_handoff(root)
        assert "Continuation Capsule" in handoff
        assert "## Exact next action" in handoff
        assert "P4.10" in handoff
        passed += 1

        (root / "PROJECT_STATE.md").write_text("legacy", encoding="utf-8")
        expect_failure(root, "legacy root file must fail")
        (root / "PROJECT_STATE.md").unlink()
        passed += 1

        (root / "ROADMAP.md").write_text(
            ROADMAP + "| P5.1 | Other | 1 | ACTIVE | STATE.md |\n",
            encoding="utf-8",
        )
        expect_failure(root, "two active milestones must fail")
        (root / "ROADMAP.md").write_text(ROADMAP, encoding="utf-8")
        passed += 1

        (root / "STATE.md").write_text(
            STATE.replace("current_milestone: P4.10", "current_milestone: P4.9"),
            encoding="utf-8",
        )
        expect_failure(root, "state/roadmap mismatch must fail")
        passed += 1

        completed_roadmap = ROADMAP.replace(
            "| P4.10 | Test selection | 45 | ACTIVE | STATE.md |",
            "| P4.10 | Test selection | 45 | DONE | Git |",
        )
        completed_state = (
            STATE.replace("current_phase: P4", "current_phase: PROJECT_COMPLETE")
            .replace("current_milestone: P4.10", "current_milestone: PROJECT_COMPLETE")
            .replace("milestone_status: ACTIVE", "milestone_status: COMPLETE")
            .replace("weighted_progress: 55", "weighted_progress: 100")
            .replace("current_work_item: MEMORY_V2_MIGRATION", "current_work_item: PROJECT_COMPLETE")
            .replace("work_item_status: IMPLEMENTED_PENDING_GIT_CHECKPOINT", "work_item_status: COMPLETE")
        )

        (root / "ROADMAP.md").write_text(completed_roadmap, encoding="utf-8")
        (root / "STATE.md").write_text(completed_state, encoding="utf-8")
        assert validate_memory(root)["active_row"] is None
        passed += 1

        (root / "STATE.md").write_text(
            completed_state.replace("weighted_progress: 100", "weighted_progress: 99"), encoding="utf-8"
        )
        expect_failure(root, "zero active milestones below 100 must fail")
        passed += 1

        (root / "ROADMAP.md").write_text(ROADMAP.replace("weighted", "weighted"), encoding="utf-8")
        (root / "STATE.md").write_text(completed_state, encoding="utf-8")
        expect_failure(root, "100 percent with unfinished milestone must fail")
        passed += 1

        (root / "ROADMAP.md").write_text(completed_roadmap, encoding="utf-8")
        (root / "STATE.md").write_text(
            completed_state.replace("milestone_status: COMPLETE", "milestone_status: ACTIVE"), encoding="utf-8"
        )
        expect_failure(root, "completed roadmap with active state fields must fail")
        passed += 1

        (root / "STATE.md").write_text(
            completed_state.replace("current_work_item: PROJECT_COMPLETE", "current_work_item: P7_FAKE"), encoding="utf-8"
        )
        expect_failure(root, "fabricated terminal work item must fail")
        passed += 1

        (root / "STATE.md").write_text(
            completed_state.replace("weighted_progress: 100", "weighted_progress: 99"), encoding="utf-8"
        )
        expect_failure(root, "weighted progress mismatch must fail")
        passed += 1

        cycle_roadmap = (
            completed_roadmap
            + "\n<!-- ACTIVE_WEIGHTED_CYCLE: V5 -->\n"
            + "| P20.1 | Mission kit | 40 | DONE | Git |\n"
            + "| P20.2 | Live hardening | 60 | ACTIVE | STATE.md |\n"
        )
        cycle_state = (
            STATE.replace("current_phase: P4", "current_phase: P20")
            .replace("current_milestone: P4.10", "current_milestone: P20.2")
            .replace("weighted_progress: 55", "weighted_progress: 40")
        )
        (root / "ROADMAP.md").write_text(cycle_roadmap, encoding="utf-8")
        (root / "STATE.md").write_text(cycle_state, encoding="utf-8")
        assert validate_memory(root)["state"]["weighted_progress"] == "40"
        passed += 1

    print(f"PASS: {passed}/13 project memory tests passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
