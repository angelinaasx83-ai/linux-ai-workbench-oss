#!/usr/bin/env python3
"""P11.2 Product Factory: grounded MVP specification and first vertical slice.

Operates on an existing Product Factory project checkout. Reads the product
brief and repo-native Memory, produces a deterministic MVP specification,
practical architecture, first end-to-end vertical-slice definition, and the
minimum ordered work items needed to implement that slice. Mutates only after
explicit "yes" confirmation.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence, TextIO

from ai_product_factory import (
    CLIP_LIMIT,
    EXIT_INFRASTRUCTURE,
    EXIT_INVALID_INPUT,
    EXIT_POLICY_STOP,
    EXIT_SUCCESS,
    EXIT_TASK_FAILED,
    MAX_ARTIFACT_BYTES,
    MAX_PATH_CHARS,
    REQUIRED_ENTRYPOINTS,
    REQUIRED_MEMORY_FILES,
    REQUIRED_STATE_KEYS,
    REQUIRED_STATE_SECTIONS,
    FactoryError,
    FactoryInfrastructureError,
    FactoryPolicyError,
    _atomic_json,
    _bound_text,
    _canonical_bytes,
    _clip,
    _confirmation_reader,
    _content_digest,
    _digest,
    _load_json,
    _reject_duplicates,
    _sanitize_error_message,
    check_project_structure,
)


SCHEMA_VERSION = 1
REQUEST_RECORD_TYPE = "product_mvp_specify_request"
PREVIEW_RECORD_TYPE = "product_mvp_specify_preview"
RESULT_RECORD_TYPE = "product_mvp_specify_record"
WORK_PLAN_RECORD_TYPE = "product_mvp_work_plan"

MAX_TEXT_FIELD_BYTES = 16 * 1024
MAX_LIST_ITEMS = 32
MAX_LIST_ITEM_BYTES = 2 * 1024
MAX_WORK_ITEMS = 3
MAX_WORK_ITEM_ID_CHARS = 64
SAFE_ID = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
SAFE_REL_PATH = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._/-]{0,200}\Z")
SLUG_RE = re.compile(r"[^a-z0-9]+")

REQUEST_REQUIRED_KEYS = {
    "schema_version",
    "record_type",
    "project_root",
}
REQUEST_OPTIONAL_KEYS = {"specify_id"}

# Paths written into the target product project.
CREATE_ONLY_PATHS = (
    "docs/MVP_SPEC.md",
    "docs/VERTICAL_SLICE.md",
    "docs/mvp-work-plan.json",
)
REPLACE_PATHS = ("docs/ARCHITECTURE.md",)
ALLOWLIST_PATHS = (
    "docs/MVP_SPEC.md",
    "docs/ARCHITECTURE.md",
    "docs/VERTICAL_SLICE.md",
    "docs/mvp-work-plan.json",
)

FORBIDDEN_OVERWRITE = (
    "AGENTS.md",
    "ROADMAP.md",
    "STATE.md",
    "README.md",
    ".gitignore",
    "docs/PRODUCT_BRIEF.md",
)

SOURCE_READ_PATHS = REQUIRED_MEMORY_FILES + REQUIRED_ENTRYPOINTS + ("README.md",)


class MvpError(FactoryError):
    """Local validation or contract failure for MVP specify."""


class MvpPolicyError(FactoryPolicyError):
    """Policy prerequisite failure before mutation."""


class MvpInfrastructureError(FactoryInfrastructureError):
    """Infrastructure failure during MVP specify."""


def _require_string_list(value: Any, field: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise MvpError(f"{field} must be a non-empty list of strings.")
    if len(value) > MAX_LIST_ITEMS:
        raise MvpError(f"{field} exceeds the {MAX_LIST_ITEMS}-item bound.")
    items: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip() or item != item.strip():
            raise MvpError(f"{field}[{index}] must be a non-empty trimmed string.")
        items.append(_bound_text(item, MAX_LIST_ITEM_BYTES, f"{field}[{index}]"))
    return items


def _slugify(value: str) -> str:
    slug = SLUG_RE.sub("-", value.strip().casefold()).strip("-")
    if not slug:
        return "product"
    return slug[:64]


def _parse_state_frontmatter(text: str) -> dict[str, str]:
    lines = text.splitlines()
    if not lines or lines[0] != "---":
        raise MvpError("STATE.md must start with YAML frontmatter.")
    try:
        end = lines.index("---", 1)
    except ValueError as exc:
        raise MvpError("STATE.md frontmatter is not closed.") from exc
    values: dict[str, str] = {}
    for raw in lines[1:end]:
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if ":" not in raw:
            raise MvpError(f"malformed STATE.md frontmatter line: {raw}")
        key, value = raw.split(":", 1)
        values[key.strip()] = value.strip()
    missing = sorted(REQUIRED_STATE_KEYS - set(values))
    if missing:
        raise MvpError("STATE.md missing keys: " + ", ".join(missing))
    for heading in REQUIRED_STATE_SECTIONS:
        if f"## {heading}" not in text:
            raise MvpError(f"STATE.md missing section: ## {heading}")
    return values


def _extract_bullets_after(text: str, label: str) -> list[str]:
    """Extract consecutive '- ' bullets immediately after a label line."""
    lines = text.splitlines()
    start: int | None = None
    for index, line in enumerate(lines):
        if line.strip() == label or line.strip() == f"{label}:":
            start = index + 1
            break
    if start is None:
        # Allow label as a markdown heading fragment.
        for index, line in enumerate(lines):
            if line.strip().casefold() == label.casefold():
                start = index + 1
                break
    if start is None:
        return []
    items: list[str] = []
    for line in lines[start:]:
        stripped = line.strip()
        if not stripped:
            if items:
                break
            continue
        if stripped.startswith("- "):
            items.append(stripped[2:].strip())
            continue
        break
    return items


def _extract_mvp_objective(state_text: str, frontmatter: Mapping[str, str]) -> str:
    for line in state_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("- MVP objective:"):
            value = stripped[len("- MVP objective:") :].strip()
            if value:
                return _bound_text(value, MAX_TEXT_FIELD_BYTES, "mvp_objective")
    # Fallback: first non-empty line under Current work item is not objective.
    raise MvpError("STATE.md does not contain a grounded MVP objective line.")


def _extract_work_item(state_text: str, frontmatter: Mapping[str, str]) -> dict[str, str]:
    work_id = frontmatter["current_work_item"]
    if not SAFE_ID.fullmatch(work_id):
        raise MvpError("STATE.md current_work_item is not a safe identifier.")
    status = frontmatter["work_item_status"]
    summary = ""
    in_section = False
    for line in state_text.splitlines():
        if line.strip() == "## Current work item":
            in_section = True
            continue
        if in_section and line.startswith("## "):
            break
        if in_section and line.strip().startswith(f"{work_id}:"):
            summary = line.strip()[len(work_id) + 1 :].strip()
            break
        if in_section and line.strip() and not line.strip().startswith(("-", "Non-goals", "Acceptance")):
            # First prose line after heading when id prefix is absent.
            if ":" in line and line.strip().split(":", 1)[0] == work_id:
                summary = line.strip().split(":", 1)[1].strip()
                break
    if not summary:
        # Try exact next-action line.
        in_next = False
        for line in state_text.splitlines():
            if line.strip() == "## Exact next action":
                in_next = True
                continue
            if in_next and line.strip():
                summary = line.strip()
                if summary.startswith("Begin "):
                    summary = summary[len("Begin ") :].strip()
                if summary.startswith(f"`{work_id}`:"):
                    summary = summary[len(f"`{work_id}`:") :].strip()
                break
    if not summary:
        raise MvpError("Unable to extract first work item summary from STATE.md.")
    return {
        "id": work_id,
        "summary": _bound_text(summary, MAX_LIST_ITEM_BYTES, "first_work_item.summary"),
        "status": status,
    }


def _read_text_file(path: Path, *, field: str) -> str:
    if path.is_symlink():
        raise MvpPolicyError(f"{field} must not be a symlink: {path}")
    if not path.is_file():
        raise MvpError(f"missing required project file: {field}")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise MvpInfrastructureError(f"Unable to read {field}: {exc}") from exc
    if not text.strip():
        raise MvpError(f"{field} must not be empty.")
    return _bound_text(text, MAX_TEXT_FIELD_BYTES * 4, field)


def _resolve_project_root(raw: str) -> Path:
    if not isinstance(raw, str) or not raw.strip() or raw != raw.strip():
        raise MvpError("project_root must be a non-empty trimmed path string.")
    if len(raw) > MAX_PATH_CHARS:
        raise MvpError("project_root exceeds path length bound.")
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    # Reject symlink roots before resolve (resolve would silently follow).
    if candidate.is_symlink():
        raise MvpPolicyError(f"project_root must not be a symlink: {candidate}")
    if not candidate.exists():
        raise MvpPolicyError(f"project_root must be an existing directory: {candidate}")
    candidate = candidate.resolve()
    if candidate.is_symlink():
        raise MvpPolicyError(f"project_root must not be a symlink: {candidate}")
    if not candidate.is_dir():
        raise MvpPolicyError(f"project_root must be an existing directory: {candidate}")
    # Exact Git top-level required.
    try:
        result = __import__("subprocess").run(
            ["git", "-C", str(candidate), "rev-parse", "--show-toplevel"],
            check=False,
            capture_output=True,
            text=True,
            shell=False,
            env={
                "PATH": os.environ.get("PATH", ""),
                "HOME": os.environ.get("HOME", ""),
                "LANG": os.environ.get("LANG", "C.UTF-8"),
                "GIT_CONFIG_GLOBAL": "/dev/null",
                "GIT_CONFIG_SYSTEM": "/dev/null",
                "GIT_TERMINAL_PROMPT": "0",
            },
        )
    except OSError as exc:
        raise MvpInfrastructureError(f"Unable to invoke git: {exc}") from exc
    if result.returncode != 0:
        raise MvpPolicyError("project_root must be a Git repository top-level.")
    top = Path(result.stdout.strip()).resolve()
    if top != candidate:
        raise MvpPolicyError(
            f"project_root must be the Git top-level directory (got {candidate}, top-level {top})."
        )
    return candidate


def validate_request(raw: Any) -> dict[str, Any]:
    """Validate and normalize a product MVP specify request."""
    if not isinstance(raw, dict):
        raise MvpError("Request JSON top level must be an object.")
    keys = set(raw)
    if not REQUEST_REQUIRED_KEYS <= keys:
        missing = sorted(REQUEST_REQUIRED_KEYS - keys)
        raise MvpError(f"Request missing required fields: {missing}.")
    allowed = REQUEST_REQUIRED_KEYS | REQUEST_OPTIONAL_KEYS
    if not keys <= allowed:
        extra = sorted(keys - allowed)
        raise MvpError(f"Request contains unsupported fields: {extra}.")
    if type(raw.get("schema_version")) is not int or raw["schema_version"] != SCHEMA_VERSION:
        raise MvpError("schema_version must be integer 1.")
    if raw.get("record_type") != REQUEST_RECORD_TYPE:
        raise MvpError(f'record_type must be "{REQUEST_RECORD_TYPE}".')
    if "specify_id" in raw:
        specify_id = raw["specify_id"]
        if not isinstance(specify_id, str) or SAFE_ID.fullmatch(specify_id) is None:
            raise MvpError("specify_id must be a safe identifier when provided.")
    else:
        specify_id = None
    project_root = _resolve_project_root(raw["project_root"])
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": REQUEST_RECORD_TYPE,
        "project_root": str(project_root),
        "specify_id": specify_id,
    }


def load_project_context(project_root: Path) -> dict[str, Any]:
    """Load and validate a Product Factory project checkout for MVP specify."""
    root = project_root.resolve()
    if root.is_symlink():
        raise MvpPolicyError(f"project_root must not be a symlink: {root}")
    # Structure check reuses Product Factory contract.
    check_project_structure(root)

    texts: dict[str, str] = {}
    for relative in SOURCE_READ_PATHS:
        path = root / relative
        if relative == "README.md" and not path.exists():
            continue
        texts[relative] = _read_text_file(path, field=relative)

    frontmatter = _parse_state_frontmatter(texts["STATE.md"])
    product_name = frontmatter["project"]
    if not product_name:
        raise MvpError("STATE.md project name is empty.")
    mvp_objective = _extract_mvp_objective(texts["STATE.md"], frontmatter)
    non_goals = _extract_bullets_after(texts["STATE.md"], "Non-goals")
    if not non_goals:
        raise MvpError("STATE.md must list Non-goals bullets under Current work item.")
    acceptance = _extract_bullets_after(texts["STATE.md"], "Acceptance")
    if not acceptance:
        raise MvpError("STATE.md must list Acceptance bullets under Current work item.")
    first_work_item = _extract_work_item(texts["STATE.md"], frontmatter)

    # Refuse if specify already completed (create-only artifacts present).
    existing_create = [p for p in CREATE_ONLY_PATHS if (root / p).exists()]
    if existing_create:
        raise MvpPolicyError(
            "MVP specify artifacts already exist and will not be overwritten: "
            + ", ".join(existing_create)
        )

    # Refuse unexpected pre-existing allowlist collisions outside replace set.
    for relative in FORBIDDEN_OVERWRITE:
        # Read-only; presence is required for memory/entrypoints already checked.
        path = root / relative
        if path.exists() and path.is_symlink():
            raise MvpPolicyError(f"Project file must not be a symlink: {relative}")

    architecture_path = root / "docs/ARCHITECTURE.md"
    if architecture_path.is_symlink():
        raise MvpPolicyError("docs/ARCHITECTURE.md must not be a symlink.")

    product_slug = _slugify(product_name)
    entry_module = f"src/{product_slug}/cli.py"
    acceptance_module = f"src/{product_slug}/acceptance.py"
    package_init = f"src/{product_slug}/__init__.py"

    return {
        "project_root": str(root),
        "product_name": product_name,
        "product_slug": product_slug,
        "mvp_objective": mvp_objective,
        "non_goals": non_goals,
        "acceptance": acceptance,
        "first_work_item": first_work_item,
        "frontmatter": dict(frontmatter),
        "product_brief": texts["docs/PRODUCT_BRIEF.md"],
        "architecture_source": texts["docs/ARCHITECTURE.md"],
        "agents": texts["AGENTS.md"],
        "state": texts["STATE.md"],
        "roadmap": texts["ROADMAP.md"],
        "entry_module": entry_module,
        "acceptance_module": acceptance_module,
        "package_init": package_init,
    }


def _assumption(text: str) -> str:
    return f"ASSUMPTION: {text}"


def build_mvp_spec_markdown(ctx: dict[str, Any]) -> str:
    """Grounded MVP specification derived only from project sources + marked assumptions."""
    product_name = ctx["product_name"]
    objective = ctx["mvp_objective"]
    non_goals = ctx["non_goals"]
    acceptance = ctx["acceptance"]
    work = ctx["first_work_item"]
    brief = ctx["product_brief"].rstrip()

    # Target user is rarely explicit in bootstrap; mark as assumption unless brief states it.
    brief_lower = brief.casefold()
    if "target user" in brief_lower or "primary user" in brief_lower or "operator" in brief_lower:
        target_user = (
            "See product brief for user/operator wording. "
            "Do not expand beyond statements present in the brief."
        )
        target_is_assumption = False
    else:
        target_user = _assumption(
            "Primary operator is the product owner running this product locally "
            "from a terminal on their own machine."
        )
        target_is_assumption = True

    journey_steps = [
        f"Operator opens the product repository for {product_name}.",
        f"Operator runs the first vertical-slice entrypoint to pursue: {objective}",
        f"Operator observes the accepted result defined for work item `{work['id']}`.",
        "Operator stops when acceptance criteria pass or a stop condition is hit.",
    ]

    scope_items = [
        f"Implement work item `{work['id']}`: {work['summary']}",
        f"Deliver the MVP objective: {objective}",
        "Keep the first delivery inside one end-to-end vertical slice.",
        "Use repo-native Memory (AGENTS.md, ROADMAP.md, STATE.md) as source of truth.",
    ]

    constraints = [
        "No sudo or privilege escalation.",
        "No destructive Git, force push, history rewriting, automatic stash or rollback.",
        "No credentials, private keys, billing or secret material in product code or docs.",
        "No hidden shell execution or unbounded autonomous mutation loops.",
        "No portfolio database, swarm agents, embeddings/vector databases, Web UI, or new model router in the MVP.",
        "Provider or model output is untrusted proposal data, not execution permission.",
    ]

    assumptions = [
        target_user if target_is_assumption else None,
        _assumption(
            "The first vertical slice is the smallest end-to-end path that makes "
            f"`{work['id']}` observable without expanding into later roadmap milestones."
        ),
        _assumption(
            "Implementation will use a small local code layout under "
            f"`src/{ctx['product_slug']}/` unless the product brief already mandates another layout."
        ),
        _assumption(
            "Acceptance will be proven with a deterministic local command (exit code 0), "
            "not narrative claims."
        ),
    ]
    assumptions = [item for item in assumptions if item]

    lines = [
        f"# {product_name} — MVP Specification",
        "",
        "Grounded from the Product Factory project brief and repo-native Memory.",
        "Derived statements that are not explicit in source materials are marked "
        "with the prefix `ASSUMPTION:`.",
        "",
        "## Product objective",
        "",
        objective,
        "",
        "## Target user or operator",
        "",
        target_user,
        "",
        "## Primary user journey",
        "",
    ]
    for index, step in enumerate(journey_steps, 1):
        lines.append(f"{index}. {step}")
    lines.extend(
        [
            "",
            "## MVP scope",
            "",
        ]
    )
    for item in scope_items:
        lines.append(f"- {item}")
    lines.extend(["", "## Explicit non-goals", ""])
    for item in non_goals:
        lines.append(f"- {item}")
    lines.extend(
        [
            "- Multi-tenant billing and portfolio management",
            "- Speculative distributed architecture",
            "",
            "## Acceptance criteria",
            "",
        ]
    )
    for item in acceptance:
        lines.append(f"- {item}")
    lines.extend(
        [
            f"- First work item `{work['id']}` has a deterministic acceptance command path",
            "- Vertical-slice evidence is reviewable in the repository",
            "",
            "## Constraints and safety boundaries",
            "",
        ]
    )
    for item in constraints:
        lines.append(f"- {item}")
    lines.extend(["", "## Assumptions that require validation", ""])
    for item in assumptions:
        lines.append(f"- {item}")
    lines.extend(
        [
            "",
            "## Source grounding",
            "",
            "Factual sources used (no network, no model call):",
            "",
            "- `docs/PRODUCT_BRIEF.md`",
            "- `docs/ARCHITECTURE.md` (bootstrap entrypoint, replaced by this specify step)",
            "- `STATE.md`",
            "- `AGENTS.md`",
            "- `ROADMAP.md`",
            "",
            "### Product brief excerpt",
            "",
            "```markdown",
            _clip(brief) if len(brief) > CLIP_LIMIT else brief,
            "```",
            "",
            f"### Bootstrap work item",
            "",
            f"- id: `{work['id']}`",
            f"- summary: {work['summary']}",
            f"- status: {work['status']}",
            "",
            "Generated by Linux AI Workbench Product Factory (P11.2).",
            "",
        ]
    )
    return "\n".join(lines)


def build_architecture_markdown(ctx: dict[str, Any]) -> str:
    """Smallest architecture sufficient for the first vertical slice."""
    product_name = ctx["product_name"]
    objective = ctx["mvp_objective"]
    work = ctx["first_work_item"]
    entry = ctx["entry_module"]
    acceptance_mod = ctx["acceptance_module"]
    package_init = ctx["package_init"]
    slug = ctx["product_slug"]

    lines = [
        f"# {product_name} — Architecture (first vertical slice)",
        "",
        "Practical architecture for the first end-to-end slice only.",
        "This is not a speculative multi-system design.",
        "",
        "## Goal of this architecture",
        "",
        objective,
        "",
        f"Bootstrap work item: `{work['id']}` — {work['summary']}",
        "",
        "## Component responsibilities",
        "",
        f"1. **CLI entry (`{entry}`)** — operator-facing command surface for the first slice.",
        f"2. **Slice core (`src/{slug}/slice.py`)** — pure-ish application logic for the one user journey.",
        f"3. **Acceptance surface (`{acceptance_mod}`)** — deterministic check the operator (or Workbench) can run.",
        f"4. **Package marker (`{package_init}`)** — importable package boundary.",
        "5. **Repo-native Memory** — `AGENTS.md`, `ROADMAP.md`, `STATE.md` remain the product source of truth.",
        "6. **Specification docs** — `docs/MVP_SPEC.md`, `docs/VERTICAL_SLICE.md`, `docs/mvp-work-plan.json`.",
        "",
        "## Data flow",
        "",
        "```text",
        "operator argv",
        "  -> CLI entry",
        "  -> slice core (in-process)",
        "  -> observable result on stdout / exit code",
        "  -> acceptance surface re-runs the same check deterministically",
        "```",
        "",
        "No remote service bus. No message queue. No portfolio database.",
        "",
        "## Interfaces",
        "",
        f"- Public operator interface: `python3 -m {slug.replace('-', '_')}` or `python3 {entry}` (exact argv fixed by implementation tasks).",
        "- Internal interface: slice core exposes one pure function or small module API used by CLI and acceptance.",
        "- Acceptance interface: fixed argv returning exit code 0 on success.",
        "",
        "## Persistence and state boundaries",
        "",
        "- Default: no durable application database for the first slice.",
        "- Allowed: repository files under the product root that the slice explicitly owns.",
        "- Forbidden in MVP: centralized portfolio DB, cloud state stores, credential stores.",
        "",
        "## External dependencies",
        "",
        "- Python 3 standard library only for the first slice unless the product brief already requires a named dependency.",
        "- Git remains the product VCS; Workbench execution stays outside this product architecture.",
        "",
        "## Failure handling",
        "",
        "- Invalid argv or missing inputs → non-zero exit with explicit stderr message.",
        "- Partial writes → leave files in place; never auto-rollback or auto-delete.",
        "- Acceptance failure → FAIL with evidence; do not claim success in docs.",
        "",
        "## Acceptance and evidence surfaces",
        "",
        f"- Implementation tasks record acceptance argv against `{acceptance_mod}` or an equivalent fixed command.",
        "- Proof is command exit code plus repository evidence, never persuasive narrative alone.",
        "- Workbench TaskSpec/workflow may later bind these work items; this architecture does not add a second executor.",
        "",
        "## Explicit non-architecture",
        "",
        "- No embeddings or vector databases.",
        "- No LangGraph, CrewAI, AutoGen, swarm, or async multi-agent orchestration.",
        "- No Web UI and no new model router.",
        "",
        "Generated by Linux AI Workbench Product Factory (P11.2).",
        "",
    ]
    return "\n".join(lines)


def build_vertical_slice_markdown(ctx: dict[str, Any]) -> str:
    product_name = ctx["product_name"]
    objective = ctx["mvp_objective"]
    work = ctx["first_work_item"]
    acceptance = ctx["acceptance"]
    entry = ctx["entry_module"]
    acceptance_mod = ctx["acceptance_module"]
    slug = ctx["product_slug"]

    lines = [
        f"# {product_name} — First vertical slice",
        "",
        "## Slice identity",
        "",
        "- id: `VS-001`",
        f"- name: First end-to-end delivery for `{work['id']}`",
        f"- bootstrap_work_item: `{work['id']}`",
        f"- objective: {objective}",
        "",
        "## Why this slice",
        "",
        "It is the smallest path that crosses operator input → product logic → "
        "observable result → deterministic acceptance, delivering usable value "
        "toward the MVP objective without expanding into non-goals.",
        "",
        "## End-to-end flow",
        "",
        "1. Operator invokes the slice CLI entrypoint.",
        f"2. CLI delegates to `src/{slug}/slice.py` core logic.",
        "3. Core logic produces one observable success result (stdout summary + exit 0).",
        f"4. Acceptance module `{acceptance_mod}` re-validates the same success condition.",
        "5. Repository evidence (code + optional result file under an allowlisted path) remains for review.",
        "",
        "## Layers crossed",
        "",
        "- Operator / CLI boundary",
        "- Application/slice core",
        "- Deterministic acceptance/evidence",
        "- Repo-native Memory updates only when a later implementation checkpoint requires them",
        "",
        "## Observable result",
        "",
        f"Running the slice entrypoint for {product_name} prints a stable success marker "
        f"tied to `{work['id']}` and exits 0. Acceptance re-runs and exits 0 only when "
        "that marker and the core post-condition hold.",
        "",
        "## Acceptance mechanism",
        "",
        "Preferred fixed acceptance argv (to be realized by ordered work items):",
        "",
        "```text",
        f"python3 {acceptance_mod}",
        "```",
        "",
        "Bootstrap acceptance reminders from Memory:",
        "",
    ]
    for item in acceptance:
        lines.append(f"- {item}")
    lines.extend(
        [
            "",
            "## Boundedness",
            "",
            "- At most three ordered implementation work items (Workbench workflow limit).",
            "- Each item targets a single primary file where possible (TaskSpec v1 atomicity).",
            "- No network mutation, no GitHub repository creation, no credentials access.",
            "",
            "## Stop conditions",
            "",
            "- Unrelated worktree changes appear during a work item.",
            "- Scope expands beyond VS-001.",
            "- Acceptance cannot be expressed as a deterministic command.",
            "- Any attempt to add portfolio DB, swarm, Web UI, or second executor.",
            "",
            "Generated by Linux AI Workbench Product Factory (P11.2).",
            "",
        ]
    )
    return "\n".join(lines)


def build_work_plan(ctx: dict[str, Any], *, plan_id: str) -> dict[str, Any]:
    """Minimum ordered work items for VS-001, TaskSpec-compatible fields without frozen HEAD.

    Each work item owns exactly one primary file (TaskSpec v1 single-file atomicity).
    A separate cli.py is intentionally not part of the first three-item plan; the
    slice module may expose a bounded callable or ``__main__`` entry for VS-001.
    """
    work = ctx["first_work_item"]
    objective = ctx["mvp_objective"]
    package_init = ctx["package_init"]
    acceptance_mod = ctx["acceptance_module"]
    slice_mod = f"src/{ctx['product_slug']}/slice.py"
    slug = ctx["product_slug"]

    items = [
        {
            "id": "MVP-SLICE-01-PACKAGE",
            "goal": (
                f"Create package marker `{package_init}` so `{slug}` is an importable "
                f"product package for the first vertical slice of `{work['id']}`."
            ),
            "scope": {
                "allowed_paths": [package_init],
                "max_files": 1,
                "primary_target": package_init,
            },
            "dependencies": [],
            "acceptance": [
                f"File `{package_init}` exists and is non-empty",
                f"test -s {package_init}",
            ],
            "stop_conditions": [
                "Any path outside the allowed_paths is required",
                "Unrelated worktree changes appear",
                "Package layout diverges from docs/ARCHITECTURE.md without Memory update",
            ],
            "status": "READY",
        },
        {
            "id": "MVP-SLICE-02-CORE",
            "goal": (
                f"Implement slice core `{slice_mod}` that performs the end-to-end "
                f"VS-001 flow for objective: {objective}. The module may expose a "
                f"bounded callable or ``__main__`` entrypoint; do not add a separate "
                f"cli.py in this work item."
            ),
            "scope": {
                "allowed_paths": [slice_mod],
                "max_files": 1,
                "primary_target": slice_mod,
            },
            "dependencies": ["MVP-SLICE-01-PACKAGE"],
            "acceptance": [
                f"python3 {slice_mod} exits 0",
                "Stdout includes a stable success marker for VS-001",
            ],
            "stop_conditions": [
                "Network access is required",
                "Credentials or billing surfaces are introduced",
                "Scope expands beyond VS-001",
                "A second owned file such as cli.py is required inside this work item",
            ],
            "status": "BLOCKED",
        },
        {
            "id": "MVP-SLICE-03-ACCEPTANCE",
            "goal": (
                f"Add deterministic acceptance module `{acceptance_mod}` that proves "
                f"VS-001 without narrative claims, enabling later TaskSpec binding."
            ),
            "scope": {
                "allowed_paths": [acceptance_mod],
                "max_files": 1,
                "primary_target": acceptance_mod,
            },
            "dependencies": ["MVP-SLICE-02-CORE"],
            "acceptance": [
                f"python3 {acceptance_mod} exits 0",
                "Acceptance fails (non-zero) when the slice success marker is absent",
            ],
            "stop_conditions": [
                "Acceptance depends on network or non-deterministic clocks",
                "Acceptance cannot be expressed as fixed argv",
                "Unrelated files must be modified",
            ],
            "status": "BLOCKED",
        },
    ]
    if len(items) != 3:
        raise MvpError("Internal work plan must contain exactly three ordered items.")
    if len(items) > MAX_WORK_ITEMS:
        raise MvpError("Internal work plan exceeds MAX_WORK_ITEMS.")
    for item in items:
        if not SAFE_ID.fullmatch(item["id"]) or len(item["id"]) > MAX_WORK_ITEM_ID_CHARS:
            raise MvpError(f"Invalid work item id: {item['id']}")
        scope = item["scope"]
        paths = scope.get("allowed_paths")
        primary = scope.get("primary_target")
        max_files = scope.get("max_files")
        if not isinstance(paths, list) or len(paths) != 1:
            raise MvpError(
                f"Work item {item['id']} must own exactly one allowed path (TaskSpec single-file)."
            )
        if max_files != 1:
            raise MvpError(f"Work item {item['id']} max_files must be 1.")
        if primary != paths[0]:
            raise MvpError(
                f"Work item {item['id']} primary_target must equal its single allowed path."
            )
        if paths[0].endswith("/cli.py") or paths[0].endswith("cli.py"):
            # First three-item plan never owns a separate cli.py module.
            if item["id"] == "MVP-SLICE-02-CORE":
                raise MvpError("CORE work item must not own cli.py.")
        for path in paths:
            if SAFE_REL_PATH.fullmatch(path) is None or ".." in path.split("/"):
                raise MvpError(f"Unsafe work item path: {path}")
            if path != primary:
                raise MvpError(f"Work item {item['id']} has non-primary allowed path: {path}")

    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": WORK_PLAN_RECORD_TYPE,
        "plan_id": plan_id,
        "vertical_slice_id": "VS-001",
        "product_name": ctx["product_name"],
        "bootstrap_work_item": work,
        "mvp_objective": objective,
        "ordered_items": items,
        "taskspec_binding_notes": [
            "Each ordered item maps to TaskSpec v1 single-file atomicity: exactly one "
            "primary_target, allowed_paths of length 1, and max_files=1.",
            "A separate cli.py is out of scope for the first three-item plan; bind it later "
            "as its own TaskSpec if needed. Slice may expose a bounded __main__ entry.",
            "Do not generate frozen created_from_head here; bind HEAD at task build time.",
            "Workflow limit remains 1–3 ordered steps; this plan has exactly three items.",
            "Do not introduce a second executor; use Workbench task/workflow surfaces.",
        ],
    }


def _work_plan_json_text(plan: dict[str, Any]) -> str:
    return _canonical_bytes(plan).decode("utf-8") + "\n"


def build_planned_artifacts(ctx: dict[str, Any], *, specify_id: str) -> dict[str, Any]:
    mvp_spec = build_mvp_spec_markdown(ctx)
    architecture = build_architecture_markdown(ctx)
    vertical = build_vertical_slice_markdown(ctx)
    plan = build_work_plan(ctx, plan_id=f"{specify_id}-plan")
    plan_text = _work_plan_json_text(plan)

    bodies = {
        "docs/MVP_SPEC.md": mvp_spec if mvp_spec.endswith("\n") else mvp_spec + "\n",
        "docs/ARCHITECTURE.md": architecture if architecture.endswith("\n") else architecture + "\n",
        "docs/VERTICAL_SLICE.md": vertical if vertical.endswith("\n") else vertical + "\n",
        "docs/mvp-work-plan.json": plan_text,
    }
    planned: list[dict[str, str]] = []
    for path in ALLOWLIST_PATHS:
        text = bodies[path]
        mode = "create" if path in CREATE_ONLY_PATHS else "replace"
        planned.append(
            {
                "path": path,
                "mode": mode,
                "content_sha256": _content_digest(text),
                "preview": _clip(text),
                "bytes": str(len(text.encode("utf-8"))),
            }
        )
    return {
        "bodies": bodies,
        "planned_files": planned,
        "work_plan": plan,
        "mvp_spec_sha256": _content_digest(bodies["docs/MVP_SPEC.md"]),
        "architecture_sha256": _content_digest(bodies["docs/ARCHITECTURE.md"]),
        "vertical_slice_sha256": _content_digest(bodies["docs/VERTICAL_SLICE.md"]),
        "work_plan_sha256": _content_digest(bodies["docs/mvp-work-plan.json"]),
    }


def _default_specify_id(ctx: dict[str, Any]) -> str:
    material = {
        "product_name": ctx["product_name"],
        "mvp_objective": ctx["mvp_objective"],
        "first_work_item": ctx["first_work_item"],
        "project_root": ctx["project_root"],
    }
    digest = _digest(material)[:12]
    return f"mvp-{digest}"


def build_specify_preview(request_input: Any) -> dict[str, Any]:
    request = validate_request(request_input)
    project_root = Path(request["project_root"])
    ctx = load_project_context(project_root)
    specify_id = request["specify_id"] or _default_specify_id(ctx)
    if SAFE_ID.fullmatch(specify_id) is None:
        raise MvpError("specify_id must be a safe identifier.")

    artifacts = build_planned_artifacts(ctx, specify_id=specify_id)
    confirmation_state = {
        "specify_id": specify_id,
        "project_root": ctx["project_root"],
        "product_name": ctx["product_name"],
        "mvp_objective": ctx["mvp_objective"],
        "first_work_item": ctx["first_work_item"],
        "planned_files": artifacts["planned_files"],
        "work_plan_ids": [item["id"] for item in artifacts["work_plan"]["ordered_items"]],
        "create_only_paths": list(CREATE_ONLY_PATHS),
        "replace_paths": list(REPLACE_PATHS),
    }
    preview = {
        "schema_version": SCHEMA_VERSION,
        "record_type": PREVIEW_RECORD_TYPE,
        "specify_id": specify_id,
        "request": {
            "schema_version": SCHEMA_VERSION,
            "record_type": REQUEST_RECORD_TYPE,
            "project_root": ctx["project_root"],
            "specify_id": specify_id,
        },
        "project_root": ctx["project_root"],
        "product_name": ctx["product_name"],
        "mvp_objective": ctx["mvp_objective"],
        "first_work_item": ctx["first_work_item"],
        "planned_files": artifacts["planned_files"],
        "work_plan": artifacts["work_plan"],
        "assumptions_marked": True,
        "grounding_sources": [
            "docs/PRODUCT_BRIEF.md",
            "docs/ARCHITECTURE.md",
            "STATE.md",
            "AGENTS.md",
            "ROADMAP.md",
        ],
        "local_mutations": [
            {
                "step": 1,
                "effect": "write_allowlisted_mvp_artifacts",
                "paths": list(ALLOWLIST_PATHS),
            }
        ],
        "external_mutations": [],
        "execution_policy": {
            "preview_only": True,
            "approval_required": True,
            "approval_granted": False,
            "auto_execute": False,
            "execution_performed": False,
            "force_push": False,
            "destructive_git": False,
            "sudo": False,
            "network_mutation": False,
            "github_mutation": False,
            "portfolio_database": False,
            "second_executor": False,
        },
        "confirmation_fingerprint": _digest(confirmation_state),
        "artifact_digest": "",
        # Internal bodies for write path; stripped from public preview export.
        "_bodies": artifacts["bodies"],
    }
    public_for_digest = {
        key: value for key, value in preview.items() if not key.startswith("_") and key != "artifact_digest"
    }
    preview["artifact_digest"] = _digest(public_for_digest)
    return preview


def _public_preview(preview: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in preview.items() if not key.startswith("_")}


def render_specify_preview(preview: dict[str, Any]) -> str:
    lines = [
        "== Product Factory MVP specify preview ==",
        f"specify_id={preview['specify_id']}",
        f"product_name={preview['product_name']}",
        f"project_root={preview['project_root']}",
        f"mvp_objective={preview['mvp_objective']}",
        f"first_work_item={preview['first_work_item']['id']}: "
        f"{preview['first_work_item']['summary']}",
        f"vertical_slice_id={preview['work_plan']['vertical_slice_id']}",
        "ordered_work_items:",
    ]
    for item in preview["work_plan"]["ordered_items"]:
        deps = ",".join(item["dependencies"]) if item["dependencies"] else "-"
        lines.append(
            f"  - {item['id']} status={item['status']} deps={deps} "
            f"primary={item['scope']['primary_target']}"
        )
    lines.append("planned_files:")
    for item in preview["planned_files"]:
        lines.append(
            f"  - {item['path']} mode={item['mode']} "
            f"sha256={item['content_sha256'][:12]}… bytes={item['bytes']}"
        )
        lines.append(f"    preview: {item['preview']}")
    lines.extend(
        [
            "external_mutations: none",
            "local_mutations:",
        ]
    )
    for mutation in preview["local_mutations"]:
        lines.append(f"  [{mutation['step']}] effect={mutation['effect']}")
    lines.extend(
        [
            f"preview_digest={preview['artifact_digest']}",
            "no filesystem mutation has occurred",
            "no network or GitHub mutation will be used",
            "no force push, sudo, credentials access, portfolio database, or second executor will be used",
            "assumptions in MVP_SPEC are explicitly marked with ASSUMPTION:",
        ]
    )
    return "\n".join(lines)


def _safe_project_path(project_root: Path, relative: str) -> Path:
    if SAFE_REL_PATH.fullmatch(relative) is None or ".." in relative.split("/"):
        raise MvpError(f"Refusing unsafe relative path: {relative}")
    if relative not in ALLOWLIST_PATHS:
        raise MvpPolicyError(f"Path is not on the MVP specify allowlist: {relative}")
    root = project_root.resolve()
    target = (root / relative).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise MvpPolicyError(f"Resolved path escapes project_root: {relative}") from exc
    if target.is_symlink():
        raise MvpPolicyError(f"Refusing to write through symlink: {relative}")
    return target


def _write_allowlisted_files(
    project_root: Path,
    bodies: Mapping[str, str],
    planned_files: Sequence[Mapping[str, str]],
) -> list[str]:
    """Write planned files. Returns written paths. Never rolls back partial writes."""
    written: list[str] = []
    # Preflight create-only and replace policies before any write.
    for item in planned_files:
        relative = item["path"]
        mode = item["mode"]
        target = _safe_project_path(project_root, relative)
        if mode == "create" and target.exists():
            raise MvpPolicyError(
                f"Create-only artifact already exists and will not be overwritten: {relative}"
            )
        if mode == "replace" and target.exists() and target.is_symlink():
            raise MvpPolicyError(f"Refusing to replace symlink: {relative}")
        if relative in FORBIDDEN_OVERWRITE:
            raise MvpPolicyError(f"Refusing to overwrite protected file: {relative}")

    for item in planned_files:
        relative = item["path"]
        target = _safe_project_path(project_root, relative)
        content = bodies[relative]
        expected = item["content_sha256"]
        if _content_digest(content) != expected:
            raise MvpError(f"Internal body digest mismatch for {relative}.")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.parent.resolve() != project_root.resolve() and target.parent.is_symlink():
                raise MvpPolicyError(f"Refusing to write under symlink parent: {relative}")
            # Also reject if any parent between root and target is a symlink.
            cursor = target.parent
            root_resolved = project_root.resolve()
            while cursor != root_resolved and cursor != cursor.parent:
                if cursor.is_symlink():
                    raise MvpPolicyError(
                        f"Refusing to write under symlink parent: {relative}"
                    )
                cursor = cursor.parent
            temporary = target.with_name(target.name + ".mvp-tmp")
            if temporary.exists():
                temporary.unlink()
            temporary.write_text(content, encoding="utf-8")
            if temporary.is_symlink():
                temporary.unlink()
                raise MvpPolicyError(f"Refusing symlink temporary for {relative}")
            os.replace(temporary, target)
            written.append(relative)
        except OSError as exc:
            # Attach partial written list on the exception message context via attribute.
            error = MvpInfrastructureError(f"Failed writing {relative}: {exc}")
            error.written_files = list(written)  # type: ignore[attr-defined]
            raise error from exc
        except (MvpError, MvpPolicyError) as exc:
            exc.written_files = list(written)  # type: ignore[attr-defined]
            raise
    return written


def _finalize_record(record: dict[str, Any], run_dir: Path) -> dict[str, Any]:
    payload = dict(record)
    payload["artifact_digest"] = ""
    payload["artifact_digest"] = _digest(
        {key: value for key, value in payload.items() if key != "artifact_digest"}
    )
    path = run_dir / "record.json"
    _atomic_json(path, payload)
    payload["run_reference"] = str(path)
    return payload


def _exit_code_for_exc(exc: BaseException) -> int:
    if isinstance(exc, MvpPolicyError):
        return EXIT_POLICY_STOP
    if isinstance(exc, MvpError):
        return EXIT_INVALID_INPUT
    if isinstance(exc, MvpInfrastructureError):
        return EXIT_INFRASTRUCTURE
    if isinstance(exc, FactoryPolicyError):
        return EXIT_POLICY_STOP
    if isinstance(exc, FactoryError):
        return EXIT_INVALID_INPUT
    if isinstance(exc, FactoryInfrastructureError):
        return EXIT_INFRASTRUCTURE
    return EXIT_INFRASTRUCTURE


def specify_project(
    request_input: Any,
    *,
    workbench_root: Path,
    confirmation_reader: Callable[[], str],
    output: TextIO,
) -> tuple[dict[str, Any], int]:
    """Preview, confirm, and write grounded MVP artifacts into a product project."""
    workbench_root = workbench_root.resolve()
    preview = build_specify_preview(request_input)
    specify_id = preview["specify_id"]
    run_dir = workbench_root / ".workbench" / "product-mvp" / specify_id
    if run_dir.exists():
        raise MvpError(f"Specify artifact directory already exists: {run_dir}")

    print(render_specify_preview(preview), file=output)
    print(
        "Write these exact MVP specification artifacts into the project? Type yes to continue: ",
        end="",
        file=output,
    )
    output.flush()

    try:
        answer = confirmation_reader()
    except EOFError:
        answer = ""
    if answer is None:
        answer = ""
    if answer.strip().casefold() != "yes":
        record = {
            "schema_version": SCHEMA_VERSION,
            "record_type": RESULT_RECORD_TYPE,
            "specify_id": specify_id,
            "confirmation_status": "rejected",
            "outcome": "USER_REJECTED",
            "exit_code": EXIT_TASK_FAILED,
            "preview": _public_preview(preview),
            "mutation_performed": False,
            "written_files": [],
            "completed_steps": [],
            "project_root": preview["project_root"],
            "artifact_digest": "",
        }
        run_dir.mkdir(parents=True, exist_ok=True)
        _atomic_json(run_dir / "preview.json", _public_preview(preview))
        return _finalize_record(record, run_dir), EXIT_TASK_FAILED

    confirmation_fingerprint = preview.get("confirmation_fingerprint")
    if not isinstance(confirmation_fingerprint, str) or len(confirmation_fingerprint) != 64:
        raise MvpError("Preview is missing a confirmation fingerprint.")

    # Rebuild mutation-critical fingerprint immediately after confirmation.
    revalidated = build_specify_preview(preview["request"])
    if (
        revalidated.get("confirmation_fingerprint") != confirmation_fingerprint
        or revalidated.get("artifact_digest") != preview.get("artifact_digest")
        or revalidated.get("planned_files") != preview.get("planned_files")
        or revalidated.get("project_root") != preview.get("project_root")
        or revalidated.get("work_plan") != preview.get("work_plan")
    ):
        raise MvpPolicyError(
            "Mutation-critical state changed after confirmation; refusing specify mutation."
        )
    preview = revalidated
    bodies = preview["_bodies"]
    public = _public_preview(preview)

    pre_record = {
        "schema_version": SCHEMA_VERSION,
        "record_type": RESULT_RECORD_TYPE,
        "specify_id": specify_id,
        "confirmation_status": "approved",
        "outcome": "SPECIFY_PENDING",
        "exit_code": EXIT_INFRASTRUCTURE,
        "preview": public,
        "mutation_performed": False,
        "confirmation_fingerprint": confirmation_fingerprint,
        "written_files": [],
        "completed_steps": [],
        "project_root": preview["project_root"],
        "artifact_digest": "",
    }
    run_dir.mkdir(parents=True, exist_ok=True)
    _atomic_json(run_dir / "preview.json", public)
    _finalize_record(pre_record, run_dir)

    project_root = Path(preview["project_root"])
    completed_steps: list[str] = []
    written: list[str] = []
    try:
        # Re-load project context to catch drift (new create-only files, etc.).
        load_project_context(project_root)
        completed_steps.append("revalidate_project_context")
        written = _write_allowlisted_files(
            project_root,
            bodies,
            preview["planned_files"],
        )
        completed_steps.append("write_allowlisted_mvp_artifacts")
    except (MvpError, MvpPolicyError, MvpInfrastructureError, FactoryError, FactoryPolicyError) as exc:
        partial = list(getattr(exc, "written_files", written) or written)
        outcome = "PARTIAL_MUTATION" if partial else "SPECIFY_FAILED"
        exit_code = _exit_code_for_exc(exc)
        record = {
            "schema_version": SCHEMA_VERSION,
            "record_type": RESULT_RECORD_TYPE,
            "specify_id": specify_id,
            "confirmation_status": "approved",
            "outcome": outcome,
            "exit_code": exit_code,
            "preview": public,
            "mutation_performed": bool(partial),
            "confirmation_fingerprint": confirmation_fingerprint,
            "written_files": partial,
            "completed_steps": completed_steps,
            "failed_step": (
                "write_allowlisted_mvp_artifacts"
                if "revalidate_project_context" in completed_steps
                else "revalidate_project_context"
            ),
            "project_root": preview["project_root"],
            "error": {
                "message": _sanitize_error_message(str(exc)),
                "error_type": type(exc).__name__,
            },
            "rollback_claimed": False,
            "cleanup_claimed": False,
            "artifact_digest": "",
        }
        return _finalize_record(record, run_dir), exit_code

    # Post-condition: create-only files exist with expected digests.
    for item in preview["planned_files"]:
        path = project_root / item["path"]
        if not path.is_file():
            record = {
                "schema_version": SCHEMA_VERSION,
                "record_type": RESULT_RECORD_TYPE,
                "specify_id": specify_id,
                "confirmation_status": "approved",
                "outcome": "PARTIAL_MUTATION",
                "exit_code": EXIT_INFRASTRUCTURE,
                "preview": public,
                "mutation_performed": True,
                "confirmation_fingerprint": confirmation_fingerprint,
                "written_files": written,
                "completed_steps": completed_steps,
                "failed_step": "post_write_verify",
                "project_root": preview["project_root"],
                "error": {
                    "message": _sanitize_error_message(
                        f"Expected artifact missing after write: {item['path']}"
                    ),
                    "error_type": "MvpInfrastructureError",
                },
                "rollback_claimed": False,
                "cleanup_claimed": False,
                "artifact_digest": "",
            }
            return _finalize_record(record, run_dir), EXIT_INFRASTRUCTURE
        actual = _content_digest(path.read_text(encoding="utf-8"))
        if actual != item["content_sha256"]:
            record = {
                "schema_version": SCHEMA_VERSION,
                "record_type": RESULT_RECORD_TYPE,
                "specify_id": specify_id,
                "confirmation_status": "approved",
                "outcome": "PARTIAL_MUTATION",
                "exit_code": EXIT_INFRASTRUCTURE,
                "preview": public,
                "mutation_performed": True,
                "confirmation_fingerprint": confirmation_fingerprint,
                "written_files": written,
                "completed_steps": completed_steps,
                "failed_step": "post_write_verify",
                "project_root": preview["project_root"],
                "error": {
                    "message": _sanitize_error_message(
                        f"Artifact digest mismatch after write: {item['path']}"
                    ),
                    "error_type": "MvpInfrastructureError",
                },
                "rollback_claimed": False,
                "cleanup_claimed": False,
                "artifact_digest": "",
            }
            return _finalize_record(record, run_dir), EXIT_INFRASTRUCTURE

    completed_steps.append("post_write_verify")
    record = {
        "schema_version": SCHEMA_VERSION,
        "record_type": RESULT_RECORD_TYPE,
        "specify_id": specify_id,
        "confirmation_status": "approved",
        "outcome": "DONE_SUCCESS",
        "exit_code": EXIT_SUCCESS,
        "preview": public,
        "mutation_performed": True,
        "confirmation_fingerprint": confirmation_fingerprint,
        "written_files": written,
        "completed_steps": completed_steps,
        "project_root": preview["project_root"],
        "work_plan_ids": [item["id"] for item in preview["work_plan"]["ordered_items"]],
        "vertical_slice_id": preview["work_plan"]["vertical_slice_id"],
        "rollback_claimed": False,
        "cleanup_claimed": False,
        "network_mutation": False,
        "github_mutation": False,
        "artifact_digest": "",
    }
    return _finalize_record(record, run_dir), EXIT_SUCCESS


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ai project",
        description="Product Factory MVP specification and vertical slice",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    specify_parser = sub.add_parser(
        "specify",
        help="Preview and write grounded MVP spec, architecture, vertical slice, and work plan",
    )
    specify_parser.add_argument("request", help="Specify request JSON path or -")
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        request_raw = _load_json(args.request)
        result, exit_code = specify_project(
            request_raw,
            workbench_root=Path.cwd().resolve(),
            confirmation_reader=_confirmation_reader(args.request == "-"),
            output=sys.stdout,
        )
        print(_canonical_bytes(result).decode("utf-8"))
        return exit_code
    except (MvpError, FactoryError, json.JSONDecodeError, OSError, UnicodeError) as exc:
        print(
            json.dumps(
                {
                    "error_category": "invalid_input",
                    "failure_class": "local_validation",
                    "message": _sanitize_error_message(str(exc)),
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return EXIT_INVALID_INPUT
    except (MvpPolicyError, FactoryPolicyError) as exc:
        print(
            json.dumps(
                {
                    "error_category": "policy_stop",
                    "failure_class": "local_validation",
                    "message": _sanitize_error_message(str(exc)),
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return EXIT_POLICY_STOP
    except (MvpInfrastructureError, FactoryInfrastructureError) as exc:
        print(
            json.dumps(
                {
                    "error_category": "infrastructure",
                    "failure_class": "external_tool",
                    "message": _sanitize_error_message(str(exc)),
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return EXIT_INFRASTRUCTURE


if __name__ == "__main__":
    sys.exit(main())
