#!/usr/bin/env python3
"""Validate and project the repo-native Linux AI Workbench memory."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path
from typing import Any


ACTIVE_FILES = ("AGENTS.md", "ROADMAP.md", "STATE.md")
LINE_LIMITS = {"AGENTS.md": 220, "ROADMAP.md": 180, "STATE.md": 180}
LEGACY_ROOT_FILES = (
    "AI_ENTRYPOINT.md",
    "ARCHITECTURE.md",
    "DEVELOPMENT_LOG.md",
    "DEVELOPMENT_WORKFLOW.md",
    "PRODUCT_VISION.md",
    "PROJECT_STATE.md",
    "SESSION_HANDOFF.md",
    "INSTALL_FOR_AI.md",
    "MASTER_PROMPT.md",
    "SECURITY_POLICY.md",
)
REQUIRED_STATE_KEYS = {
    "schema_version",
    "project",
    "current_phase",
    "current_milestone",
    "milestone_status",
    "weighted_progress",
    "last_verified_product_checkpoint",
    "current_work_item",
    "work_item_status",
    "updated_at",
}
REQUIRED_SECTIONS = {
    "AGENTS.md": ("Handoff essentials",),
    "STATE.md": (
        "Product position",
        "Verified product state",
        "Current work item",
        "Active product milestone contract",
        "Stop conditions",
        "Exact next action",
    ),
}
TERMINAL_VALUE = "PROJECT_COMPLETE"
TERMINAL_STATUS = "COMPLETE"


class MemoryContractError(RuntimeError):
    """Raised when project memory is missing, ambiguous, or inconsistent."""


def _read(root: Path, name: str) -> str:
    path = root / name
    if not path.is_file():
        raise MemoryContractError(f"missing active memory file: {name}")
    return path.read_text(encoding="utf-8")


def parse_frontmatter(text: str) -> dict[str, str]:
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        raise MemoryContractError("STATE.md must start with YAML-like frontmatter")
    progress = -1
    try:
        end = lines.index("---", 1)
    except ValueError as exc:
        raise MemoryContractError("STATE.md frontmatter is not closed") from exc
    values: dict[str, str] = {}
    for raw in lines[1:end]:
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if ":" not in raw:
            raise MemoryContractError(f"malformed STATE.md frontmatter line: {raw}")
        key, value = raw.split(":", 1)
        key = key.strip()
        value = value.strip()
        if not key or not value or key in values:
            raise MemoryContractError(f"invalid STATE.md frontmatter key: {key!r}")
        values[key] = value
    return values


def section(text: str, heading: str) -> str:
    marker = f"## {heading}"
    lines = text.splitlines()
    try:
        start = lines.index(marker) + 1
    except ValueError as exc:
        raise MemoryContractError(f"missing section: {marker}") from exc
    collected: list[str] = []
    for line in lines[start:]:
        if line.startswith("## "):
            break
        collected.append(line)
    value = "\n".join(collected).strip()
    if not value:
        raise MemoryContractError(f"empty section: {marker}")
    return value


def active_roadmap_rows(text: str) -> list[str]:
    rows = []
    for line in text.splitlines():
        parts = [part.strip() for part in line.split("|")]
        if len(parts) < 6:
            continue
        milestone_id = parts[1]
        status = parts[4]
        if milestone_id.count(".") == 1 and milestone_id.startswith("P") and status == "ACTIVE":
            rows.append(line)
    return rows


def weighted_roadmap_rows(text: str) -> list[tuple[str, int, str]]:
    marker = "<!-- ACTIVE_WEIGHTED_CYCLE:"
    marked = [index for index, line in enumerate(text.splitlines()) if line.startswith(marker)]
    if marked:
        text = "\n".join(text.splitlines()[marked[-1] + 1 :])
    rows: list[tuple[str, int, str]] = []
    for line in text.splitlines():
        parts = [part.strip() for part in line.split("|")]
        if len(parts) < 6:
            continue
        milestone_id = parts[1]
        if milestone_id.count(".") != 1 or not milestone_id.startswith("P"):
            continue
        try:
            weight = int(parts[3])
        except ValueError:
            continue
        if weight > 0:
            rows.append((milestone_id, weight, parts[4]))
    return rows


def validate_memory(root: Path) -> dict[str, Any]:
    root = root.resolve()
    texts = {name: _read(root, name) for name in ACTIVE_FILES}
    errors: list[str] = []

    for name, text in texts.items():
        lines = len(text.splitlines())
        if lines > LINE_LIMITS[name]:
            errors.append(f"{name} exceeds line limit: {lines}>{LINE_LIMITS[name]}")

    for name in LEGACY_ROOT_FILES:
        if (root / name).exists():
            errors.append(f"legacy memory file remains active at repository root: {name}")

    state = parse_frontmatter(texts["STATE.md"])
    missing = sorted(REQUIRED_STATE_KEYS - set(state))
    extra = sorted(set(state) - REQUIRED_STATE_KEYS)
    if missing:
        errors.append("STATE.md missing keys: " + ", ".join(missing))
    if extra:
        errors.append("STATE.md unexpected keys: " + ", ".join(extra))

    rows = active_roadmap_rows(texts["ROADMAP.md"])
    weighted_rows = weighted_roadmap_rows(texts["ROADMAP.md"])
    done_weight = sum(weight for _, weight, status in weighted_rows if status == "DONE")

    try:
        progress = int(state.get("weighted_progress", ""))
    except ValueError:
        errors.append("STATE.md weighted_progress must be an integer")
    else:
        if not 0 <= progress <= 100:
            errors.append("STATE.md weighted_progress must be between 0 and 100")
        elif progress != done_weight:
            errors.append(
                f"STATE.md weighted_progress does not match ROADMAP.md DONE weight: "
                f"state={progress}; roadmap={done_weight}"
            )

    terminal_fields = {
        "current_phase": state.get("current_phase"),
        "current_milestone": state.get("current_milestone"),
        "milestone_status": state.get("milestone_status"),
        "current_work_item": state.get("current_work_item"),
        "work_item_status": state.get("work_item_status"),
    }
    terminal_declared = any(
        value in {TERMINAL_VALUE, TERMINAL_STATUS} for value in terminal_fields.values()
    )
    if len(rows) > 1:
        errors.append(f"ROADMAP.md must contain at most one ACTIVE milestone row; found={len(rows)}")
    elif len(rows) == 1:
        if f"| {state.get('current_milestone', '')} |" not in rows[0]:
            errors.append("STATE.md current_milestone does not match ROADMAP.md ACTIVE row")
        if state.get("milestone_status") != "ACTIVE":
            errors.append("STATE.md milestone_status must be ACTIVE")
        if terminal_declared:
            errors.append("Active project state must not use terminal completion fields")
    else:
        if progress != 100:
            errors.append("Zero ACTIVE milestones require weighted_progress exactly 100")
        if not weighted_rows or any(status != "DONE" for _, _, status in weighted_rows):
            errors.append("Terminal project state requires every weighted milestone to be DONE")
        expected_terminal = {
            "current_phase": TERMINAL_VALUE,
            "current_milestone": TERMINAL_VALUE,
            "milestone_status": TERMINAL_STATUS,
            "current_work_item": TERMINAL_VALUE,
            "work_item_status": TERMINAL_STATUS,
        }
        if terminal_fields != expected_terminal:
            errors.append("Terminal project state fields must use PROJECT_COMPLETE/COMPLETE exactly")

    for name, required_sections in REQUIRED_SECTIONS.items():
        for required in required_sections:
            try:
                section(texts[name], required)
            except MemoryContractError as exc:
                errors.append(str(exc))

    for name in (*ACTIVE_FILES, "scripts/context.sh", "scripts/handoff.sh"):
        path = root / name
        if path.is_file():
            content = path.read_text(encoding="utf-8")
            if "drive.google.com" in content or "AUTHORITATIVE_DRIVE" in content:
                errors.append(f"operational Google Drive dependency remains in {name}")

    if errors:
        raise MemoryContractError("; ".join(errors))

    return {
        "root": str(root),
        "state": state,
        "active_row": rows[0] if rows else None,
        "line_counts": {name: len(text.splitlines()) for name, text in texts.items()},
    }


def _git(root: Path, *argv: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(root), *argv],
        text=True,
        capture_output=True,
        check=False,
    )
    if completed.returncode != 0:
        return "UNAVAILABLE"
    return completed.stdout.strip() or "EMPTY"


def git_facts(root: Path) -> dict[str, str]:
    return {
        "branch": _git(root, "branch", "--show-current"),
        "head": _git(root, "rev-parse", "HEAD"),
        "origin_main": _git(root, "rev-parse", "origin/main"),
        "status": _git(root, "status", "--short", "--untracked-files=all"),
    }


def build_context(root: Path) -> str:
    result = validate_memory(root)
    state = result["state"]
    facts = git_facts(root)
    clean = facts["status"] in ("EMPTY", "")
    return "\n".join(
        [
            "Linux AI Workbench context",
            f"Repository: {root.resolve()}",
            f"Branch: {facts['branch']}",
            f"HEAD: {facts['head']}",
            f"origin/main: {facts['origin_main']}",
            f"Worktree: {'CLEAN' if clean else 'DIRTY'}",
            f"Documented product checkpoint: {state['last_verified_product_checkpoint']}",
            f"Current phase: {state['current_phase']}",
            f"Current milestone: {state['current_milestone']}",
            f"Weighted progress: {state['weighted_progress']}%",
            f"Current work item: {state['current_work_item']}",
            f"Work item status: {state['work_item_status']}",
            "Memory contract: PASS",
        ]
    )


def build_handoff(root: Path) -> str:
    result = validate_memory(root)
    state_text = _read(root, "STATE.md")
    agents_text = _read(root, "AGENTS.md")
    state = result["state"]
    facts = git_facts(root)
    clean = facts["status"] in ("EMPTY", "")
    parts = [
        "# Linux AI Workbench — Continuation Capsule",
        "",
        "Generated from repo-native Memory v2 and live Git.",
        "",
        "## Live baseline",
        "",
        f"- Branch: `{facts['branch']}`",
        f"- HEAD: `{facts['head']}`",
        f"- origin/main: `{facts['origin_main']}`",
        f"- Worktree: `{'CLEAN' if clean else 'DIRTY'}`",
        f"- Documented product checkpoint: `{state['last_verified_product_checkpoint']}`",
        "",
        "## Handoff essentials",
        "",
        section(agents_text, "Handoff essentials"),
        "",
        "## Roadmap position",
        "",
        result["active_row"] or "Project complete: all weighted milestones DONE.",
        f"- Weighted progress: `{state['weighted_progress']}%`",
        "",
        "## Current verified state",
        "",
        section(state_text, "Verified product state"),
        "",
        "## Current work item",
        "",
        section(state_text, "Current work item"),
        "",
        "## Active product milestone contract",
        "",
        section(state_text, "Active product milestone contract"),
        "",
        "## Stop conditions",
        "",
        section(state_text, "Stop conditions"),
        "",
        "## Exact next action",
        "",
        section(state_text, "Exact next action"),
        "",
        "## Continuation instruction",
        "",
        "Reconcile live Git with this capsule. Follow only the exact next action.",
        "Do not restore archived memory files or invent an alternative project state.",
    ]
    return "\n".join(parts).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("check", "context", "handoff"))
    parser.add_argument("--root", default=str(Path(__file__).resolve().parent.parent))
    args = parser.parse_args(argv)
    root = Path(args.root)
    try:
        if args.command == "check":
            result = validate_memory(root)
            print("MEMORY CONTRACT: PASS")
            for name, count in result["line_counts"].items():
                print(f"{name}: {count}/{LINE_LIMITS[name]} lines")
            if result["active_row"] is None:
                print("PROJECT STATE: COMPLETE")
            else:
                print(f"ACTIVE MILESTONE: {result['state']['current_milestone']}")
                print(f"CURRENT WORK ITEM: {result['state']['current_work_item']}")
        elif args.command == "context":
            print(build_context(root))
        else:
            print(build_handoff(root), end="")
        return 0
    except (OSError, UnicodeError, MemoryContractError) as exc:
        print(f"MEMORY CONTRACT: FAIL: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
