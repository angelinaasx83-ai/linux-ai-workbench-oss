#!/usr/bin/env python3
"""Bounded Product Factory: new-project bootstrap with preview and confirmation.

Accepts a structured product brief, previews every GitHub and filesystem
mutation, and only after explicit "yes" creates a separate GitHub repository,
local checkout, repo-native Memory, and MVP entrypoints.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence, TextIO

from ai_external_tool import (
    CLASS_MISSING_EXECUTABLE,
    CLASS_NONZERO_EXIT,
    CLASS_OUTPUT_OVERFLOW,
    CLASS_TIMEOUT,
    ExternalToolError,
    ToolMissingError,
    ToolNonzeroExitError,
    ToolOutputError,
    ToolResult,
    ToolTimeoutError,
    run_external_tool,
)


EXIT_SUCCESS = 0
EXIT_TASK_FAILED = 1
EXIT_INVALID_INPUT = 2
EXIT_POLICY_STOP = 3
EXIT_INFRASTRUCTURE = 4

SCHEMA_VERSION = 1
BRIEF_RECORD_TYPE = "product_factory_brief"
PREVIEW_RECORD_TYPE = "product_factory_preview"
RESULT_RECORD_TYPE = "product_factory_bootstrap_record"

GH_EXECUTABLE = "gh"
GH_TIMEOUT_SECONDS = 60.0
GIT_TIMEOUT_SECONDS = 60.0
MAX_ARTIFACT_BYTES = 256 * 1024
MAX_PRODUCT_NAME_CHARS = 120
MAX_DESCRIPTION_BYTES = 350
MAX_TEXT_FIELD_BYTES = 16 * 1024
MAX_LIST_ITEMS = 32
MAX_LIST_ITEM_BYTES = 2 * 1024
MAX_WORK_ITEM_ID_CHARS = 64
MAX_PATH_CHARS = 512
CLIP_LIMIT = 160

REQUIRED_MEMORY_FILES = ("AGENTS.md", "ROADMAP.md", "STATE.md")
REQUIRED_ENTRYPOINTS = ("docs/PRODUCT_BRIEF.md", "docs/ARCHITECTURE.md")
REQUIRED_SOURCE_OF_TRUTH = REQUIRED_MEMORY_FILES + REQUIRED_ENTRYPOINTS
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
REQUIRED_STATE_SECTIONS = (
    "Product position",
    "Verified product state",
    "Current work item",
    "Active product milestone contract",
    "Stop conditions",
    "Exact next action",
)

BRIEF_REQUIRED_KEYS = {
    "schema_version",
    "record_type",
    "product_name",
    "repository",
    "visibility",
    "local_parent",
    "description",
    "mvp_objective",
    "non_goals",
    "acceptance",
    "first_work_item",
    "source_of_truth",
    "product_brief",
    "architecture",
}
BRIEF_OPTIONAL_KEYS = {"bootstrap_id"}
# Present only on normalized briefs produced by validate_brief; accepted on re-entry.
BRIEF_NORMALIZED_KEYS = {"repo_name"}
WORK_ITEM_KEYS = {"id", "summary", "status"}

REPO_NAME = re.compile(
    r"\A([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)/"
    r"([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\Z"
)
SAFE_ID = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
SAFE_WORK_ITEM_ID = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
RELATIVE_ENTRY_PATH = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._/-]{0,200}\Z")

FORBIDDEN_GH_FLAGS = frozenset({
    "--force",
    "--admin",
    "--merge",
    "--squash",
    "--rebase",
    "--auto",
    "--web",
    "--editor",
    "-w",
    "--source",
    "--push",
    "--remote",
    "--homepage",
    "--license",
    "--gitignore",
    "--template",
    "--include-all-branches",
    "--add-readme",
    "--clone",
    "-c",
})
FORBIDDEN_GIT_ARGS = frozenset({
    "--force",
    "-f",
    "--hard",
    "--mirror",
    "reset",
    "clean",
    "push",  # only allowed via explicit planned local_mutation
})


class FactoryError(ValueError):
    """Local validation or contract failure for the product factory."""


class FactoryPolicyError(RuntimeError):
    """Policy prerequisite failure before mutation."""


class FactoryInfrastructureError(RuntimeError):
    """External tool or Git infrastructure failure."""


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _content_digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    payload = _canonical_bytes(value) + b"\n"
    if len(payload) > MAX_ARTIFACT_BYTES:
        raise FactoryError("Artifact exceeds configured size budget.")
    temporary.write_bytes(payload)
    os.replace(temporary, path)


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, item in pairs:
        if key in result:
            raise FactoryError(f"Duplicate JSON field is not allowed: {key}.")
        result[key] = item
    return result


def _load_json(path_value: str) -> Any:
    if path_value == "-":
        text = sys.stdin.read()
        if not text.strip():
            raise FactoryError("stdin input must not be empty.")
        return json.loads(text, object_pairs_hook=_reject_duplicates)
    with Path(path_value).expanduser().resolve().open(encoding="utf-8") as source:
        return json.load(source, object_pairs_hook=_reject_duplicates)


def _bound_text(value: str, limit: int, field: str) -> str:
    raw = value.encode("utf-8")
    if len(raw) <= limit:
        return value
    raise FactoryError(f"{field} exceeds the {limit}-byte bound.")


def _clip(text: str) -> str:
    compact = " ".join(text.split())
    if len(compact) <= CLIP_LIMIT:
        return compact
    return compact[: CLIP_LIMIT - 3] + "..."


def _generated_id(prefix: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{prefix}-{stamp}-{secrets.token_hex(4)}"


def _confirmation_reader(request_from_stdin: bool) -> Callable[[], str]:
    if request_from_stdin and not sys.stdin.isatty():
        try:
            terminal = open("/dev/tty", "r", encoding="utf-8")
        except OSError:
            return sys.stdin.readline
        return terminal.readline
    return sys.stdin.readline


def _require_string_list(value: Any, field: str) -> list[str]:
    if not isinstance(value, list) or not value:
        raise FactoryError(f"{field} must be a non-empty list of strings.")
    if len(value) > MAX_LIST_ITEMS:
        raise FactoryError(f"{field} exceeds the {MAX_LIST_ITEMS}-item bound.")
    items: list[str] = []
    for index, item in enumerate(value):
        if not isinstance(item, str) or not item.strip() or item != item.strip():
            raise FactoryError(f"{field}[{index}] must be a non-empty trimmed string.")
        items.append(_bound_text(item, MAX_LIST_ITEM_BYTES, f"{field}[{index}]"))
    return items


def _parse_repository(value: str) -> tuple[str, str, str]:
    if not isinstance(value, str) or REPO_NAME.fullmatch(value) is None:
        raise FactoryError("repository must be owner/name.")
    owner, name = value.split("/", 1)
    return value, owner, name


def _resolve_local_paths(local_parent: str, repo_name: str) -> tuple[Path, Path]:
    if not isinstance(local_parent, str) or not local_parent.strip() or local_parent != local_parent.strip():
        raise FactoryError("local_parent must be a non-empty trimmed path string.")
    if len(local_parent) > MAX_PATH_CHARS:
        raise FactoryError("local_parent exceeds path length bound.")
    parent = Path(local_parent).expanduser()
    if not parent.is_absolute():
        parent = (Path.cwd() / parent).resolve()
    else:
        parent = parent.resolve()
    if not parent.is_dir():
        raise FactoryPolicyError(f"local_parent must be an existing directory: {parent}")
    checkout = (parent / repo_name).resolve()
    try:
        checkout.relative_to(parent)
    except ValueError as exc:
        raise FactoryPolicyError("Resolved checkout path escapes local_parent.") from exc
    if checkout.exists():
        raise FactoryPolicyError(
            f"local checkout path already exists and will not be overwritten: {checkout}"
        )
    return parent, checkout


def validate_brief(raw: Any) -> dict[str, Any]:
    """Validate and normalize a product factory brief."""
    if not isinstance(raw, dict):
        raise FactoryError("Brief JSON top level must be an object.")
    keys = set(raw)
    if not BRIEF_REQUIRED_KEYS <= keys:
        missing = sorted(BRIEF_REQUIRED_KEYS - keys)
        raise FactoryError(f"Brief missing required fields: {missing}.")
    allowed = BRIEF_REQUIRED_KEYS | BRIEF_OPTIONAL_KEYS | BRIEF_NORMALIZED_KEYS
    if not keys <= allowed:
        extra = sorted(keys - allowed)
        raise FactoryError(f"Brief contains unsupported fields: {extra}.")
    if type(raw.get("schema_version")) is not int or raw["schema_version"] != SCHEMA_VERSION:
        raise FactoryError("schema_version must be integer 1.")
    if raw.get("record_type") != BRIEF_RECORD_TYPE:
        raise FactoryError(f'record_type must be "{BRIEF_RECORD_TYPE}".')

    product_name = raw["product_name"]
    if not isinstance(product_name, str) or not product_name.strip() or product_name != product_name.strip():
        raise FactoryError("product_name must be a non-empty trimmed string.")
    if len(product_name) > MAX_PRODUCT_NAME_CHARS:
        raise FactoryError(f"product_name exceeds {MAX_PRODUCT_NAME_CHARS} characters.")

    repository, _owner, repo_name = _parse_repository(raw["repository"])
    visibility = raw["visibility"]
    if visibility not in {"private", "public"}:
        raise FactoryError('visibility must be "private" or "public".')

    description = raw["description"]
    if not isinstance(description, str) or not description.strip() or description != description.strip():
        raise FactoryError("description must be a non-empty trimmed string.")
    description = _bound_text(description, MAX_DESCRIPTION_BYTES, "description")

    mvp_objective = raw["mvp_objective"]
    if not isinstance(mvp_objective, str) or not mvp_objective.strip() or mvp_objective != mvp_objective.strip():
        raise FactoryError("mvp_objective must be a non-empty trimmed string.")
    mvp_objective = _bound_text(mvp_objective, MAX_TEXT_FIELD_BYTES, "mvp_objective")

    non_goals = _require_string_list(raw["non_goals"], "non_goals")
    acceptance = _require_string_list(raw["acceptance"], "acceptance")

    work_item = raw["first_work_item"]
    if not isinstance(work_item, dict) or set(work_item) != WORK_ITEM_KEYS:
        raise FactoryError(
            "first_work_item must contain exactly id, summary, and status."
        )
    work_id = work_item["id"]
    summary = work_item["summary"]
    status = work_item["status"]
    if not isinstance(work_id, str) or SAFE_WORK_ITEM_ID.fullmatch(work_id) is None:
        raise FactoryError("first_work_item.id must be a safe identifier.")
    if len(work_id) > MAX_WORK_ITEM_ID_CHARS:
        raise FactoryError("first_work_item.id exceeds length bound.")
    if not isinstance(summary, str) or not summary.strip() or summary != summary.strip():
        raise FactoryError("first_work_item.summary must be a non-empty trimmed string.")
    summary = _bound_text(summary, MAX_LIST_ITEM_BYTES, "first_work_item.summary")
    if status != "READY":
        raise FactoryError('first_work_item.status must be "READY".')

    source = raw["source_of_truth"]
    if not isinstance(source, list) or not source:
        raise FactoryError("source_of_truth must be a non-empty list of relative paths.")
    if len(source) > MAX_LIST_ITEMS:
        raise FactoryError("source_of_truth exceeds item bound.")
    normalized_source: list[str] = []
    for index, item in enumerate(source):
        if not isinstance(item, str) or RELATIVE_ENTRY_PATH.fullmatch(item) is None:
            raise FactoryError(f"source_of_truth[{index}] must be a safe relative path.")
        if ".." in item.split("/"):
            raise FactoryError(f"source_of_truth[{index}] must not contain '..'.")
        normalized_source.append(item)
    for required in REQUIRED_SOURCE_OF_TRUTH:
        if required not in normalized_source:
            raise FactoryError(
                f"source_of_truth must include required entrypoint: {required}."
            )

    product_brief = raw["product_brief"]
    architecture = raw["architecture"]
    if not isinstance(product_brief, str) or not product_brief.strip():
        raise FactoryError("product_brief must be non-empty markdown text.")
    if not isinstance(architecture, str) or not architecture.strip():
        raise FactoryError("architecture must be non-empty markdown text.")
    product_brief = _bound_text(product_brief, MAX_TEXT_FIELD_BYTES, "product_brief")
    architecture = _bound_text(architecture, MAX_TEXT_FIELD_BYTES, "architecture")

    bootstrap_id = raw.get("bootstrap_id")
    if bootstrap_id is None:
        bootstrap_id = _generated_id("factory")
    elif not isinstance(bootstrap_id, str) or SAFE_ID.fullmatch(bootstrap_id) is None:
        raise FactoryError("bootstrap_id must be a safe identifier when provided.")

    parent, checkout = _resolve_local_paths(raw["local_parent"], repo_name)
    # checkout is validated for non-existence/escape; path is attached by preview builder.

    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": BRIEF_RECORD_TYPE,
        "product_name": product_name,
        "repository": repository,
        "repo_name": repo_name,
        "visibility": visibility,
        "local_parent": str(parent),
        "description": description,
        "mvp_objective": mvp_objective,
        "non_goals": non_goals,
        "acceptance": acceptance,
        "first_work_item": {
            "id": work_id,
            "summary": summary,
            "status": status,
        },
        "source_of_truth": normalized_source,
        "product_brief": product_brief,
        "architecture": architecture,
        "bootstrap_id": bootstrap_id,
        # Carried only for path revalidation; never part of input contract.
        "_local_checkout": str(checkout),
    }


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def render_agents_md(brief: dict[str, Any]) -> str:
    sot = "\n".join(f"{index}. `{path}`" for index, path in enumerate(brief["source_of_truth"], 1))
    return "\n".join(
        [
            f"# {brief['product_name']} — Agent Contract",
            "",
            "## Product",
            "",
            brief["mvp_objective"],
            "",
            "## Source-of-truth order",
            "",
            sot,
            "",
            "When live evidence conflicts with documentation, report the conflict and use live evidence.",
            "",
            "## Safety boundaries",
            "",
            "Never use or recommend as a shortcut:",
            "",
            "- `sudo` or privilege escalation;",
            "- `git reset --hard`;",
            "- force push or history rewriting;",
            "- automatic stash, rollback or destructive cleanup;",
            "- access to credentials, private keys or secrets;",
            "- hidden shell execution;",
            "- unbounded retry or autonomous background mutation.",
            "",
            "## Handoff essentials",
            "",
            f"- Product: {brief['product_name']}.",
            f"- Repository: `{brief['repository']}`.",
            f"- MVP objective: {brief['mvp_objective']}",
            f"- First work item: `{brief['first_work_item']['id']}` — {brief['first_work_item']['summary']}",
            "- Memory: `AGENTS.md` + `ROADMAP.md` + `STATE.md` in Git.",
            "- Safety: no sudo, destructive Git, hidden execution or unbounded loops.",
            "",
        ]
    )


def render_roadmap_md(brief: dict[str, Any]) -> str:
    return "\n".join(
        [
            f"# {brief['product_name']} — Capability Roadmap",
            "",
            "## Status and progress",
            "",
            "```text",
            "completed weight / 100 × 100%",
            "current verified progress: 0 / 100 = 0%",
            "```",
            "",
            "## Milestones",
            "",
            "| ID | Capability | Weight | Status | New practical user action |",
            "|---|---|---:|---|---|",
            f"| P1.1 | MVP vertical slice | 60 | ACTIVE | {brief['mvp_objective']} |",
            "| P1.2 | Hardening and release readiness | 40 | PLANNED | Ship a reviewable MVP with acceptance proof. |",
            "",
            "## Active milestone rule",
            "",
            "Exactly one product milestone must be ACTIVE until the project is complete.",
            "",
        ]
    )


def render_state_md(brief: dict[str, Any]) -> str:
    work = brief["first_work_item"]
    non_goals = "\n".join(f"- {item}" for item in brief["non_goals"])
    acceptance = "\n".join(f"- {item}" for item in brief["acceptance"])
    return "\n".join(
        [
            "---",
            "schema_version: 2",
            f"project: {brief['product_name']}",
            "current_phase: P1",
            "current_milestone: P1.1",
            "milestone_status: ACTIVE",
            "weighted_progress: 0",
            "last_verified_product_checkpoint: initial_bootstrap",
            f"current_work_item: {work['id']}",
            f"work_item_status: {work['status']}",
            f"updated_at: {_today()}",
            "---",
            "",
            f"# {brief['product_name']} — Current State",
            "",
            "## Product position",
            "",
            f"{brief['product_name']} is bootstrapped and ready for bounded MVP delivery.",
            f"Repository: `{brief['repository']}`.",
            "",
            "## Verified product state",
            "",
            "- Product Factory bootstrap created this repository with repo-native Memory.",
            f"- MVP objective: {brief['mvp_objective']}",
            "- Checkpoint token: `initial_bootstrap` (replace with a real commit SHA after the first accepted capability).",
            "- Blocker: none.",
            "",
            "## Current work item",
            "",
            f"{work['id']}: {work['summary']}",
            "",
            "Non-goals:",
            non_goals,
            "",
            "Acceptance:",
            acceptance,
            "",
            "## Active product milestone contract",
            "",
            f"- Deliver the MVP objective: {brief['mvp_objective']}",
            "- Keep Memory (`AGENTS.md`, `ROADMAP.md`, `STATE.md`) accurate after material checkpoints.",
            "- Prefer deterministic, bounded changes with explicit acceptance evidence.",
            "",
            "## Stop conditions",
            "",
            "Stop if unrelated worktree changes appear, mutation proceeds without explicit confirmation,",
            "credentials or billing are touched, or scope expands beyond the active MVP work item.",
            "",
            "## Exact next action",
            "",
            f"Begin `{work['id']}`: {work['summary']}",
            "",
        ]
    )


def render_readme_md(brief: dict[str, Any]) -> str:
    return "\n".join(
        [
            f"# {brief['product_name']}",
            "",
            brief["description"],
            "",
            "## MVP objective",
            "",
            brief["mvp_objective"],
            "",
            "## Memory",
            "",
            "Canonical project memory:",
            "",
            "- `AGENTS.md`",
            "- `ROADMAP.md`",
            "- `STATE.md`",
            "",
            "Product entrypoints:",
            "",
            "- `docs/PRODUCT_BRIEF.md`",
            "- `docs/ARCHITECTURE.md`",
            "",
            "Bootstrapped by Linux AI Workbench Product Factory (P11.1).",
            "",
        ]
    )


def render_gitignore() -> str:
    return "\n".join(
        [
            ".workbench/",
            ".env",
            ".env.*",
            "__pycache__/",
            "*.pyc",
            ".venv/",
            "venv/",
            "",
        ]
    )


def build_planned_files(brief: dict[str, Any]) -> list[dict[str, str]]:
    contents = {
        "AGENTS.md": render_agents_md(brief),
        "ROADMAP.md": render_roadmap_md(brief),
        "STATE.md": render_state_md(brief),
        "docs/PRODUCT_BRIEF.md": brief["product_brief"].rstrip() + "\n",
        "docs/ARCHITECTURE.md": brief["architecture"].rstrip() + "\n",
        "README.md": render_readme_md(brief),
        ".gitignore": render_gitignore(),
    }
    planned: list[dict[str, str]] = []
    for path in (
        "AGENTS.md",
        "ROADMAP.md",
        "STATE.md",
        "docs/PRODUCT_BRIEF.md",
        "docs/ARCHITECTURE.md",
        "README.md",
        ".gitignore",
    ):
        text = contents[path]
        planned.append(
            {
                "path": path,
                "content_sha256": _content_digest(text),
                "preview": _clip(text),
                "bytes": str(len(text.encode("utf-8"))),
            }
        )
    return planned


def _planned_file_bodies(brief: dict[str, Any]) -> dict[str, str]:
    return {
        "AGENTS.md": render_agents_md(brief),
        "ROADMAP.md": render_roadmap_md(brief),
        "STATE.md": render_state_md(brief),
        "docs/PRODUCT_BRIEF.md": brief["product_brief"].rstrip() + "\n",
        "docs/ARCHITECTURE.md": brief["architecture"].rstrip() + "\n",
        "README.md": render_readme_md(brief),
        ".gitignore": render_gitignore(),
    }


def _public_brief(brief: dict[str, Any]) -> dict[str, Any]:
    """Brief fields safe for preview/record JSON (no internal path cache)."""
    return {key: value for key, value in brief.items() if not key.startswith("_")}


def build_bootstrap_preview(brief_input: Any) -> dict[str, Any]:
    brief = validate_brief(brief_input)
    local_checkout = brief["_local_checkout"]
    public_brief = _public_brief(brief)
    visibility_flag = f"--{brief['visibility']}"
    gh_argv = [
        "repo",
        "create",
        brief["repository"],
        visibility_flag,
        "--description",
        brief["description"],
        "--confirm",
    ]
    if any(flag in FORBIDDEN_GH_FLAGS for flag in gh_argv):
        raise FactoryError("Internal gh argv contains a forbidden flag.")

    planned_files = build_planned_files(public_brief)
    external_mutations = [
        {
            "tool": "gh",
            "argv": gh_argv,
            "effect": "create_github_repository",
            "force": False,
            "billing": False,
            "credentials": False,
        }
    ]
    local_mutations = [
        {
            "step": 1,
            "effect": "git_clone_empty_repository",
            "checkout": local_checkout,
            "repository": brief["repository"],
        },
        {
            "step": 2,
            "effect": "write_project_skeleton_files",
            "paths": [item["path"] for item in planned_files],
        },
        {
            "step": 3,
            "effect": "git_commit_initial_skeleton",
            "message": "Initialize product factory project skeleton",
            "force": False,
            "amend": False,
        },
        {
            "step": 4,
            "effect": "git_push_set_upstream",
            "remote": "origin",
            "refspec": "HEAD",
            "force": False,
        },
    ]
    confirmation_state = {
        "bootstrap_id": brief["bootstrap_id"],
        "repository": brief["repository"],
        "visibility": brief["visibility"],
        "local_checkout": local_checkout,
        "local_parent": brief["local_parent"],
        "description": brief["description"],
        "planned_files": planned_files,
        "external_mutations": external_mutations,
        "local_mutations": local_mutations,
        "mvp_objective": brief["mvp_objective"],
        "first_work_item": brief["first_work_item"],
        "source_of_truth": brief["source_of_truth"],
    }
    preview = {
        "schema_version": SCHEMA_VERSION,
        "record_type": PREVIEW_RECORD_TYPE,
        "bootstrap_id": brief["bootstrap_id"],
        "brief": public_brief,
        "repository": brief["repository"],
        "visibility": brief["visibility"],
        "local_parent": brief["local_parent"],
        "local_checkout": local_checkout,
        "planned_files": planned_files,
        "external_mutations": external_mutations,
        "local_mutations": local_mutations,
        "execution_policy": {
            "preview_only": True,
            "approval_required": True,
            "approval_granted": False,
            "auto_execute": False,
            "execution_performed": False,
            "force_push": False,
            "destructive_git": False,
            "sudo": False,
            "hidden_repository_creation": False,
            "portfolio_database": False,
        },
        "confirmation_fingerprint": _digest(confirmation_state),
        "artifact_digest": "",
    }
    preview["artifact_digest"] = _digest(
        {key: value for key, value in preview.items() if key != "artifact_digest"}
    )
    return preview


def render_bootstrap_preview(preview: dict[str, Any]) -> str:
    lines = [
        "== Product Factory new-project bootstrap preview ==",
        f"bootstrap_id={preview['bootstrap_id']}",
        f"product_name={preview['brief']['product_name']}",
        f"repository={preview['repository']}",
        f"visibility={preview['visibility']}",
        f"local_parent={preview['local_parent']}",
        f"local_checkout={preview['local_checkout']}",
        f"mvp_objective={preview['brief']['mvp_objective']}",
        f"first_work_item={preview['brief']['first_work_item']['id']}: "
        f"{preview['brief']['first_work_item']['summary']}",
        "source_of_truth:",
    ]
    for path in preview["brief"]["source_of_truth"]:
        lines.append(f"  - {path}")
    lines.append("planned_files:")
    for item in preview["planned_files"]:
        lines.append(
            f"  - {item['path']} sha256={item['content_sha256'][:12]}… bytes={item['bytes']}"
        )
        lines.append(f"    preview: {item['preview']}")
    lines.append("external_mutations:")
    for index, mutation in enumerate(preview["external_mutations"], 1):
        lines.append(
            f"  [{index}] tool={mutation['tool']} effect={mutation['effect']} "
            f"force={str(mutation['force']).lower()} argv={mutation['argv']}"
        )
    lines.append("local_mutations:")
    for mutation in preview["local_mutations"]:
        lines.append(f"  [{mutation['step']}] effect={mutation['effect']}")
    lines.extend(
        [
            f"preview_digest={preview['artifact_digest']}",
            "no GitHub mutation has occurred",
            "no filesystem project checkout has been created",
            "no force push, sudo, credentials access, or portfolio database will be used",
        ]
    )
    return "\n".join(lines)


def check_project_structure(root: Path) -> dict[str, Any]:
    """Lightweight structure check for a newly bootstrapped project."""
    root = root.resolve()
    errors: list[str] = []
    texts: dict[str, str] = {}
    for name in REQUIRED_MEMORY_FILES:
        path = root / name
        if not path.is_file():
            errors.append(f"missing memory file: {name}")
            continue
        texts[name] = path.read_text(encoding="utf-8")
    for name in REQUIRED_ENTRYPOINTS:
        if not (root / name).is_file():
            errors.append(f"missing product entrypoint: {name}")
    if "STATE.md" in texts:
        state_text = texts["STATE.md"]
        lines = state_text.splitlines()
        if not lines or lines[0] != "---":
            errors.append("STATE.md must start with frontmatter")
        else:
            try:
                end = lines.index("---", 1)
            except ValueError:
                errors.append("STATE.md frontmatter is not closed")
            else:
                values: dict[str, str] = {}
                for raw in lines[1:end]:
                    if not raw.strip() or raw.lstrip().startswith("#"):
                        continue
                    if ":" not in raw:
                        errors.append(f"malformed STATE.md frontmatter line: {raw}")
                        continue
                    key, value = raw.split(":", 1)
                    values[key.strip()] = value.strip()
                missing = sorted(REQUIRED_STATE_KEYS - set(values))
                if missing:
                    errors.append("STATE.md missing keys: " + ", ".join(missing))
        for heading in REQUIRED_STATE_SECTIONS:
            if f"## {heading}" not in state_text:
                errors.append(f"STATE.md missing section: ## {heading}")
    if "AGENTS.md" in texts and "## Handoff essentials" not in texts["AGENTS.md"]:
        errors.append("AGENTS.md missing section: ## Handoff essentials")
    if "ROADMAP.md" in texts and "| P1.1 |" not in texts["ROADMAP.md"]:
        errors.append("ROADMAP.md missing ACTIVE milestone row for P1.1")
    if errors:
        raise FactoryError("; ".join(errors))
    return {"root": str(root), "memory_files": list(REQUIRED_MEMORY_FILES)}


# GitHub personal / OAuth / installation / refresh token prefixes.
_GITHUB_TOKEN_RE = re.compile(
    r"(?i)\b("
    r"ghp_|gho_|ghu_|ghs_|ghr_|github_pat_"
    r")[A-Za-z0-9_]{8,}\b"
)


def _sanitize_tool_text(value: str) -> str:
    """Redact credential material; never preserve the full secret string.

    Label-style secrets keep their non-sensitive label. GitHub token forms keep
    only a short prefix (``ghp_``, ``gho_``, ``github_pat_``, …) plus
    ``[redacted]``.
    """
    if not isinstance(value, str) or not value:
        return "" if value is None else value
    cleaned = value
    cleaned = re.sub(
        r"(?i)(authorization:\s*bearer\s+)\S+",
        r"\1[redacted]",
        cleaned,
    )
    cleaned = re.sub(r"(?i)(token[=:\s]+)\S+", r"\1[redacted]", cleaned)
    cleaned = _GITHUB_TOKEN_RE.sub(lambda match: f"{match.group(1)}[redacted]", cleaned)
    return cleaned


def _sanitize_error_message(message: str) -> str:
    """Bound and redact a diagnostic message for records and exceptions."""
    return _clip(_sanitize_tool_text(message or ""))


def _finalize_record(record: dict[str, Any], run_dir: Path) -> dict[str, Any]:
    """Atomically write record.json with a fresh artifact digest."""
    payload = dict(record)
    payload["artifact_digest"] = ""
    payload["artifact_digest"] = _digest(
        {key: value for key, value in payload.items() if key != "artifact_digest"}
    )
    path = run_dir / "record.json"
    _atomic_json(path, payload)
    payload["run_reference"] = str(path)
    return payload


def _exit_code_for_factory_exc(exc: BaseException) -> int:
    if isinstance(exc, FactoryPolicyError):
        return EXIT_POLICY_STOP
    if isinstance(exc, FactoryError):
        return EXIT_INVALID_INPUT
    if isinstance(exc, FactoryInfrastructureError):
        return EXIT_INFRASTRUCTURE
    return EXIT_INFRASTRUCTURE


def run_gh(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    timeout_seconds: float = GH_TIMEOUT_SECONDS,
    env: Mapping[str, str] | None = None,
    check: bool = True,
    runner: Callable[..., ToolResult] | None = None,
) -> ToolResult:
    if any(not isinstance(item, str) or item == "" for item in argv):
        raise FactoryError("gh argv items must be non-empty strings.")
    if any(item in FORBIDDEN_GH_FLAGS for item in argv):
        raise FactoryError("Forbidden gh mutation flag refused.")
    invoke = runner or run_external_tool
    process_env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", os.environ.get("LANG", "C.UTF-8")),
        "GH_PROMPT_DISABLED": "1",
        "GH_NO_UPDATE_NOTIFIER": "1",
        "NO_COLOR": "1",
        "TERM": "dumb",
    }
    if env:
        process_env.update({str(key): str(value) for key, value in env.items()})
    for key in ("GH_TOKEN", "GITHUB_TOKEN", "GH_HOST", "GH_ENTERPRISE_TOKEN", "GH_CONFIG_DIR"):
        if key in os.environ and key not in process_env:
            process_env[key] = os.environ[key]
    try:
        return invoke(
            GH_EXECUTABLE,
            list(argv),
            cwd=cwd,
            timeout_seconds=timeout_seconds,
            env=process_env,
            check=check,
        )
    except ToolMissingError as exc:
        raise FactoryInfrastructureError(
            "GitHub CLI (gh) is not installed or not executable."
        ) from exc
    except ToolTimeoutError as exc:
        raise FactoryInfrastructureError("GitHub CLI (gh) timed out.") from exc
    except ToolOutputError as exc:
        raise FactoryInfrastructureError("GitHub CLI (gh) output exceeded bounds.") from exc
    except ToolNonzeroExitError as exc:
        raw = (exc.result.stderr if exc.result else "") or (exc.result.stdout if exc.result else "") or str(exc)
        detail = _sanitize_tool_text(raw)
        combined = detail.casefold()
        if "auth" in combined or "login" in combined or "http 401" in combined:
            raise FactoryInfrastructureError(
                "GitHub CLI (gh) is unauthenticated or authorization was refused."
            ) from exc
        raise FactoryInfrastructureError(
            f"GitHub CLI (gh) failed: {detail.strip() or 'gh_nonzero_exit'}"
        ) from exc
    except ExternalToolError as exc:
        raise FactoryInfrastructureError(_sanitize_tool_text(str(exc))) from exc


def _git_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", os.environ.get("LANG", "C.UTF-8")),
        "GIT_CONFIG_GLOBAL": os.environ.get("GIT_CONFIG_GLOBAL", "/dev/null"),
        "GIT_CONFIG_SYSTEM": os.environ.get("GIT_CONFIG_SYSTEM", "/dev/null"),
        "GIT_TERMINAL_PROMPT": "0",
    }
    if extra:
        env.update({str(k): str(v) for k, v in extra.items()})
    return env


def run_git(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    timeout_seconds: float = GIT_TIMEOUT_SECONDS,
    check: bool = True,
    runner: Callable[..., ToolResult] | None = None,
    env: Mapping[str, str] | None = None,
) -> ToolResult:
    if any(not isinstance(item, str) or item == "" for item in argv):
        raise FactoryError("git argv items must be non-empty strings.")
    # Allow push only when the first arg is exactly "push" (optional leading -C)
    # with non-force flags. Also allow fixed-argv `git -C <path> …` probes.
    effective = list(argv)
    if len(effective) >= 3 and effective[0] == "-C":
        # Drop -C <path> for policy classification of the real subcommand.
        effective = effective[2:]
    if effective and effective[0] == "push":
        if any(flag in {"--force", "-f", "--force-with-lease"} for flag in effective):
            raise FactoryError("Force push is forbidden.")
    elif any(item in FORBIDDEN_GIT_ARGS for item in effective):
        raise FactoryError("Forbidden git argument refused.")
    invoke = runner or run_external_tool
    process_env = _git_env(env)
    try:
        return invoke(
            "git",
            list(argv),
            cwd=cwd,
            timeout_seconds=timeout_seconds,
            env=process_env,
            check=check,
        )
    except ToolMissingError as exc:
        raise FactoryInfrastructureError("git is not installed or not executable.") from exc
    except ToolTimeoutError as exc:
        raise FactoryInfrastructureError("git timed out.") from exc
    except ToolOutputError as exc:
        raise FactoryInfrastructureError("git output exceeded bounds.") from exc
    except ToolNonzeroExitError as exc:
        raw = (exc.result.stderr if exc.result else "") or (exc.result.stdout if exc.result else "") or str(exc)
        detail = _sanitize_tool_text(raw)
        raise FactoryInfrastructureError(
            f"git failed: {detail.strip() or 'git_nonzero_exit'}"
        ) from exc
    except ExternalToolError as exc:
        raise FactoryInfrastructureError(_sanitize_tool_text(str(exc))) from exc


def _github_identity_from_remote(url: str) -> str:
    """Return owner/name from a canonical GitHub HTTPS or SSH remote URL."""
    text = (url or "").strip()
    if not text or any(ch.isspace() for ch in text):
        raise FactoryPolicyError("GitHub remote URL is missing or ambiguous.")
    if "?" in text or "#" in text:
        raise FactoryPolicyError("GitHub remote URL must not include query or fragment.")
    if text.startswith("http://"):
        raise FactoryPolicyError("GitHub remote URL must use https://, not http://.")

    owner: str | None = None
    name: str | None = None
    if text.startswith("https://"):
        # Reject credential-bearing hosts: https://user:pass@github.com/...
        host_and_path = text[len("https://") :]
        if "@" in host_and_path.split("/", 1)[0]:
            raise FactoryPolicyError("GitHub remote URL must not embed credentials.")
        if not host_and_path.startswith("github.com/"):
            raise FactoryPolicyError(
                "GitHub remote URL is not a supported canonical HTTPS or SSH form."
            )
        rest = host_and_path[len("github.com/") :]
        parts = rest.split("/")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise FactoryPolicyError(
                "GitHub remote URL is not a supported canonical HTTPS or SSH form."
            )
        owner, name = parts[0], parts[1]
    elif text.startswith("git@github.com:"):
        rest = text[len("git@github.com:") :]
        parts = rest.split("/")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            raise FactoryPolicyError(
                "GitHub remote URL is not a supported canonical HTTPS or SSH form."
            )
        owner, name = parts[0], parts[1]
    else:
        raise FactoryPolicyError(
            "GitHub remote URL is not a supported canonical HTTPS or SSH form."
        )

    if name.endswith(".git"):
        name = name[: -len(".git")]
    if not name or REPO_NAME.fullmatch(f"{owner}/{name}") is None:
        raise FactoryPolicyError(
            "GitHub remote URL owner/repository segments are malformed."
        )
    return f"{owner}/{name}"


def _is_remote_url_candidate(value: str) -> bool:
    lower = value.casefold()
    return (
        value.startswith("http://")
        or value.startswith("https://")
        or value.startswith("git@")
        or value.startswith("ssh://")
        or "github.com" in lower
    )


def _clone_source_from_create_output(stdout: str, repository: str) -> str:
    """Resolve and validate the clone source from gh repo create stdout."""
    text = (stdout or "").strip()
    if not text:
        return f"https://github.com/{repository}.git"
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return f"https://github.com/{repository}.git"
    if len(lines) != 1 and not all(not _is_remote_url_candidate(line) for line in lines[:-1]):
        # Multiple non-notice lines that look like URLs are ambiguous.
        url_like = [line for line in lines if _is_remote_url_candidate(line)]
        if len(url_like) > 1:
            raise FactoryPolicyError("gh create output contains ambiguous repository URLs.")
    candidate = lines[-1]
    if _is_remote_url_candidate(candidate):
        identity = _github_identity_from_remote(candidate)
        if identity != repository:
            raise FactoryPolicyError(
                f"gh create returned repository identity {identity}, expected {repository}."
            )
        if candidate.startswith("https://") and not candidate.endswith(".git"):
            return candidate + ".git"
        return candidate
    # Local bare path returned by injected test doubles only.
    path = Path(candidate).expanduser()
    if not path.is_absolute() or not path.exists():
        raise FactoryPolicyError(
            "gh create output is not a usable clone source for the expected repository."
        )
    return str(path.resolve())


def _verify_clone_origin(
    checkout: Path,
    *,
    expected_repository: str,
    expected_clone_source: str,
    git_runner: Callable[..., ToolResult] | None,
) -> str:
    """Run fixed-argv `git -C <checkout> remote get-url origin` and validate."""
    result = run_git(
        ["-C", str(checkout), "remote", "get-url", "origin"],
        runner=git_runner,
    )
    origin = (result.stdout or "").strip()
    if not origin or any(ch.isspace() for ch in origin):
        raise FactoryPolicyError("git remote get-url origin returned missing or ambiguous output.")
    if _is_remote_url_candidate(origin):
        identity = _github_identity_from_remote(origin)
        if identity != expected_repository:
            raise FactoryPolicyError(
                f"Clone origin identity {identity} does not match expected {expected_repository}."
            )
        return origin
    try:
        origin_path = Path(origin).expanduser().resolve()
        expected_path = Path(expected_clone_source).expanduser().resolve()
    except OSError as exc:
        raise FactoryPolicyError("Unable to resolve clone origin path.") from exc
    if origin_path != expected_path:
        raise FactoryPolicyError(
            "Clone origin path does not match the expected clone source."
        )
    return origin


def _assert_empty_clone(
    checkout: Path,
    *,
    git_runner: Callable[..., ToolResult] | None,
) -> None:
    """Fail closed if the clone has unexpected files, symlinks, or history."""
    if checkout.is_symlink() or not checkout.is_dir():
        raise FactoryPolicyError("Checkout is not a real directory.")
    try:
        entries = list(checkout.iterdir())
    except OSError as exc:
        raise FactoryPolicyError(f"Unable to inspect clone checkout: {exc}") from exc
    names = {entry.name for entry in entries}
    if ".git" not in names:
        raise FactoryPolicyError("Clone is missing .git directory.")
    unexpected = sorted(names - {".git"})
    if unexpected:
        raise FactoryPolicyError(
            "Clone is not empty; unexpected paths present and will not be deleted or overwritten: "
            + ", ".join(unexpected)
        )
    for entry in entries:
        if entry.is_symlink():
            raise FactoryPolicyError(f"Clone contains symlink and will not be modified: {entry.name}")
        if entry.name == ".git" and (entry.is_symlink() or not entry.is_dir()):
            raise FactoryPolicyError(".git must be a real directory.")

    head = run_git(
        ["-C", str(checkout), "rev-parse", "--verify", "HEAD"],
        runner=git_runner,
        check=False,
    )
    if head.exit_code == 0 and (head.stdout or "").strip():
        raise FactoryPolicyError(
            "Clone has pre-existing commit history; refusing to write skeleton."
        )
    rev_list = run_git(
        ["-C", str(checkout), "rev-list", "--all", "--count"],
        runner=git_runner,
        check=False,
    )
    if rev_list.exit_code == 0:
        count_text = (rev_list.stdout or "").strip()
        if count_text and count_text != "0":
            raise FactoryPolicyError(
                "Clone has pre-existing commit history; refusing to write skeleton."
            )


def _write_skeleton(checkout: Path, brief: dict[str, Any]) -> list[str]:
    bodies = _planned_file_bodies(brief)
    written: list[str] = []
    for relative, content in bodies.items():
        path = checkout / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        written.append(relative)
    return written


def _partial_mutation_record(
    *,
    preview: dict[str, Any],
    bootstrap_id: str,
    confirmation_fingerprint: str,
    brief: dict[str, Any],
    checkout: Path | None,
    completed_steps: list[str],
    failed_step: str,
    exc: BaseException,
) -> dict[str, Any]:
    sanitized = _sanitize_error_message(str(exc))
    exit_code = _exit_code_for_factory_exc(exc)
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": RESULT_RECORD_TYPE,
        "bootstrap_id": bootstrap_id,
        "confirmation_status": "approved",
        "outcome": "PARTIAL_MUTATION",
        "exit_code": exit_code,
        "preview": preview,
        "mutation_performed": True,
        "remote_repository_created": True,
        "confirmation_fingerprint": confirmation_fingerprint,
        "repository": brief["repository"],
        "local_checkout": str(checkout) if checkout is not None and checkout.exists() else None,
        "initial_commit": None,
        "completed_steps": list(completed_steps),
        "failed_step": failed_step,
        "error": {
            "message": sanitized,
            "error_type": type(exc).__name__,
        },
        "rollback_claimed": False,
        "cleanup_claimed": False,
        "artifact_digest": "",
    }


def bootstrap_project(
    brief_input: Any,
    *,
    workbench_root: Path,
    confirmation_reader: Callable[[], str],
    output: TextIO,
    gh_runner: Callable[..., ToolResult] | None = None,
    git_runner: Callable[..., ToolResult] | None = None,
) -> tuple[dict[str, Any], int]:
    """Preview, confirm, and bootstrap a new project."""
    workbench_root = workbench_root.resolve()
    preview = build_bootstrap_preview(brief_input)
    brief = preview["brief"]
    bootstrap_id = brief["bootstrap_id"]
    run_dir = workbench_root / ".workbench" / "product-factory" / bootstrap_id
    if run_dir.exists():
        raise FactoryError(f"Bootstrap artifact directory already exists: {run_dir}")

    print(render_bootstrap_preview(preview), file=output)
    print("Create this exact new project? Type yes to continue: ", end="", file=output)
    output.flush()

    try:
        answer = confirmation_reader()
    except EOFError:
        answer = ""
    if answer is None:
        answer = ""
    # Explicit reject, empty input, and EOF all refuse mutation.
    if answer.strip().casefold() != "yes":
        record = {
            "schema_version": SCHEMA_VERSION,
            "record_type": RESULT_RECORD_TYPE,
            "bootstrap_id": bootstrap_id,
            "confirmation_status": "rejected",
            "outcome": "USER_REJECTED",
            "exit_code": EXIT_TASK_FAILED,
            "preview": preview,
            "mutation_performed": False,
            "remote_repository_created": False,
            "local_checkout": None,
            "initial_commit": None,
            "completed_steps": [],
            "artifact_digest": "",
        }
        _atomic_json(run_dir / "preview.json", preview)
        return _finalize_record(record, run_dir), EXIT_TASK_FAILED

    confirmation_fingerprint = preview.get("confirmation_fingerprint")
    if not isinstance(confirmation_fingerprint, str) or len(confirmation_fingerprint) != 64:
        raise FactoryError("Preview is missing a confirmation fingerprint.")

    # Rebuild mutation-critical fingerprint immediately after confirmation.
    revalidated = build_bootstrap_preview(preview["brief"])
    if (
        revalidated.get("confirmation_fingerprint") != confirmation_fingerprint
        or revalidated.get("artifact_digest") != preview.get("artifact_digest")
        or revalidated.get("external_mutations") != preview.get("external_mutations")
        or revalidated.get("local_mutations") != preview.get("local_mutations")
        or revalidated.get("repository") != preview.get("repository")
        or revalidated.get("local_checkout") != preview.get("local_checkout")
    ):
        raise FactoryPolicyError(
            "Mutation-critical state changed after confirmation; refusing bootstrap mutation."
        )
    preview = revalidated
    brief = preview["brief"]

    # Re-check path policy immediately before mutation.
    parent, checkout = _resolve_local_paths(brief["local_parent"], brief["repo_name"])
    if str(checkout) != preview["local_checkout"]:
        raise FactoryPolicyError("Resolved checkout path diverged from preview.")

    pre_record = {
        "schema_version": SCHEMA_VERSION,
        "record_type": RESULT_RECORD_TYPE,
        "bootstrap_id": bootstrap_id,
        "confirmation_status": "approved",
        "outcome": "BOOTSTRAP_PENDING",
        "exit_code": EXIT_INFRASTRUCTURE,
        "preview": preview,
        "mutation_performed": False,
        "remote_repository_created": False,
        "confirmation_fingerprint": confirmation_fingerprint,
        "local_checkout": None,
        "initial_commit": None,
        "completed_steps": [],
        "artifact_digest": "",
    }
    _atomic_json(run_dir / "preview.json", preview)
    _finalize_record(pre_record, run_dir)

    mutation = preview["external_mutations"][0]
    gh_argv = list(mutation["argv"])
    if any(flag in FORBIDDEN_GH_FLAGS for flag in gh_argv):
        raise FactoryError("Internal gh argv contains forbidden flags.")
    if gh_argv[:2] != ["repo", "create"] or gh_argv[2] != brief["repository"]:
        raise FactoryError("Internal gh argv does not match create contract.")

    try:
        create_result = run_gh(gh_argv, cwd=workbench_root, runner=gh_runner)
    except FactoryInfrastructureError as exc:
        failed = {
            "schema_version": SCHEMA_VERSION,
            "record_type": RESULT_RECORD_TYPE,
            "bootstrap_id": bootstrap_id,
            "confirmation_status": "approved",
            "outcome": "BOOTSTRAP_FAILED",
            "exit_code": EXIT_INFRASTRUCTURE,
            "preview": preview,
            "mutation_performed": False,
            "remote_repository_created": False,
            "confirmation_fingerprint": confirmation_fingerprint,
            "local_checkout": None,
            "initial_commit": None,
            "completed_steps": [],
            "failed_step": "create_github_repository",
            "error": {
                "message": _sanitize_error_message(str(exc)),
                "error_type": type(exc).__name__,
            },
            "artifact_digest": "",
        }
        return _finalize_record(failed, run_dir), EXIT_INFRASTRUCTURE

    # Remote repository exists from this point. Later failures are partial mutations.
    completed_steps: list[str] = ["create_github_repository"]
    failed_step = "post_create"
    clone_source: str | None = None

    try:
        failed_step = "resolve_clone_source"
        clone_source = _clone_source_from_create_output(
            create_result.stdout, brief["repository"]
        )
        completed_steps.append("resolve_clone_source")

        failed_step = "git_clone_empty_repository"
        if checkout.exists():
            raise FactoryPolicyError(
                f"Checkout path appeared before clone and will not be overwritten: {checkout}"
            )
        run_git(
            ["clone", clone_source, str(checkout)],
            cwd=parent,
            runner=git_runner,
        )
        if checkout.is_symlink() or not checkout.is_dir():
            raise FactoryInfrastructureError(
                "git clone did not create a real checkout directory."
            )
        completed_steps.append("git_clone_empty_repository")

        failed_step = "verify_clone_origin"
        _verify_clone_origin(
            checkout,
            expected_repository=brief["repository"],
            expected_clone_source=clone_source,
            git_runner=git_runner,
        )
        completed_steps.append("verify_clone_origin")

        failed_step = "verify_empty_clone"
        _assert_empty_clone(checkout, git_runner=git_runner)
        completed_steps.append("verify_empty_clone")

        failed_step = "write_project_skeleton_files"
        run_git(
            ["config", "user.name", "Product Factory"],
            cwd=checkout,
            runner=git_runner,
            check=True,
        )
        run_git(
            ["config", "user.email", "product-factory@workbench.local"],
            cwd=checkout,
            runner=git_runner,
            check=True,
        )
        written = _write_skeleton(checkout, brief)
        check_project_structure(checkout)
        completed_steps.append("write_project_skeleton_files")

        failed_step = "git_commit_initial_skeleton"
        run_git(["add", "--", *written], cwd=checkout, runner=git_runner)
        run_git(
            ["commit", "-m", "Initialize product factory project skeleton"],
            cwd=checkout,
            runner=git_runner,
        )
        head = run_git(
            ["rev-parse", "HEAD"], cwd=checkout, runner=git_runner
        ).stdout.strip()
        if not re.fullmatch(r"[0-9a-f]{40}", head):
            raise FactoryInfrastructureError("Unable to resolve initial commit SHA.")
        completed_steps.append("git_commit_initial_skeleton")

        failed_step = "git_push_set_upstream"
        run_git(["push", "-u", "origin", "HEAD"], cwd=checkout, runner=git_runner)
        completed_steps.append("git_push_set_upstream")
    except (FactoryError, FactoryPolicyError, FactoryInfrastructureError) as exc:
        record = _partial_mutation_record(
            preview=preview,
            bootstrap_id=bootstrap_id,
            confirmation_fingerprint=confirmation_fingerprint,
            brief=brief,
            checkout=checkout,
            completed_steps=completed_steps,
            failed_step=failed_step,
            exc=exc,
        )
        finalized = _finalize_record(record, run_dir)
        return finalized, int(finalized["exit_code"])

    record = {
        "schema_version": SCHEMA_VERSION,
        "record_type": RESULT_RECORD_TYPE,
        "bootstrap_id": bootstrap_id,
        "confirmation_status": "approved",
        "outcome": "DONE_SUCCESS",
        "exit_code": EXIT_SUCCESS,
        "preview": preview,
        "mutation_performed": True,
        "remote_repository_created": True,
        "confirmation_fingerprint": confirmation_fingerprint,
        "repository": brief["repository"],
        "local_checkout": str(checkout),
        "initial_commit": head,
        "written_files": written,
        "structure_check": "PASS",
        "completed_steps": completed_steps,
        "artifact_digest": "",
    }
    return _finalize_record(record, run_dir), EXIT_SUCCESS


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ai project",
        description="Product Factory new-project bootstrap",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    create_parser = sub.add_parser(
        "create",
        help="Preview and create a new project from a bounded product brief",
    )
    create_parser.add_argument("brief", help="Product brief JSON path or -")
    args = parser.parse_args(list(argv) if argv is not None else None)

    try:
        brief_raw = _load_json(args.brief)
        result, exit_code = bootstrap_project(
            brief_raw,
            workbench_root=Path.cwd().resolve(),
            confirmation_reader=_confirmation_reader(args.brief == "-"),
            output=sys.stdout,
        )
        print(_canonical_bytes(result).decode("utf-8"))
        return exit_code
    except (FactoryError, json.JSONDecodeError, OSError, UnicodeError) as exc:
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
    except FactoryPolicyError as exc:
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
    except FactoryInfrastructureError as exc:
        message = _sanitize_error_message(str(exc))
        failure_class = "external_tool"
        if "not installed" in message.casefold():
            failure_class = "gh_missing" if "gh" in message.casefold() else "git_missing"
        elif "unauthenticated" in message.casefold():
            failure_class = "gh_unauthenticated"
        print(
            json.dumps(
                {
                    "error_category": "infrastructure",
                    "failure_class": failure_class,
                    "message": message,
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return EXIT_INFRASTRUCTURE


if __name__ == "__main__":
    raise SystemExit(main())
