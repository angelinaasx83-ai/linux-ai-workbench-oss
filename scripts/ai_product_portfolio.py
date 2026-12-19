#!/usr/bin/env python3
"""P11.3 Product portfolio listing and single-project resume.

Discovers Workbench-managed project checkouts under bounded local roots using
factual filesystem and Git evidence, then resumes exactly one selected project
from its own repo-native Memory. Read-only: never mutates projects, never
scans unbounded paths, never uses the network.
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
from typing import Any, Mapping, Sequence

from project_memory import (
    MemoryContractError,
    REQUIRED_STATE_KEYS,
    active_roadmap_rows,
    parse_frontmatter,
    section,
    validate_memory,
)


EXIT_SUCCESS = 0
EXIT_TASK_FAILED = 1
EXIT_INVALID_INPUT = 2
EXIT_POLICY_STOP = 3
EXIT_INFRASTRUCTURE = 4

SCHEMA_VERSION = 1
LIST_REQUEST_TYPE = "product_portfolio_list_request"
RESUME_REQUEST_TYPE = "product_portfolio_resume_request"
LIST_RECORD_TYPE = "product_portfolio_list_record"
RESUME_RECORD_TYPE = "product_portfolio_resume_record"

MAX_PATH_CHARS = 512
MAX_ROOTS = 8
MAX_CANDIDATES = 64
MAX_ARTIFACT_BYTES = 256 * 1024
MAX_SELECTOR_CHARS = 512
CLIP_LIMIT = 160
GIT_TIMEOUT_SECONDS = 15.0

MEMORY_FILES = ("AGENTS.md", "ROADMAP.md", "STATE.md")
STATE_SECTIONS = (
    "Product position",
    "Verified product state",
    "Current work item",
    "Active product milestone contract",
    "Stop conditions",
    "Exact next action",
)

LIST_REQUIRED_KEYS = {"schema_version", "record_type", "roots"}
LIST_OPTIONAL_KEYS = {"portfolio_id", "max_candidates"}
RESUME_REQUIRED_KEYS = {"schema_version", "record_type", "selector"}
RESUME_OPTIONAL_KEYS = {"roots", "resume_id", "max_candidates"}

SAFE_ID = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
HEX40 = re.compile(r"\A[0-9a-f]{40}\Z")
BLOCKER_RE = re.compile(r"(?im)^\s*[-*]\s*Blocker:\s*(.+?)\s*$")

POLICY = {
    "read_only": True,
    "mutation_performed": False,
    "network_allowed": False,
    "network_access": False,
    "git_write_allowed": False,
    "shell_arbitrary": False,
    "sudo": False,
    "force_push": False,
    "destructive_git": False,
    "portfolio_database": False,
    "credentials_access": False,
    "chdir_performed": False,
    "agent_launched": False,
    "auto_execute_next_action": False,
}


class PortfolioError(ValueError):
    """Local validation or contract failure for portfolio operations."""


class PortfolioPolicyError(RuntimeError):
    """Policy prerequisite failure (ambiguous selector, unsafe path, etc.)."""


class PortfolioInfrastructureError(RuntimeError):
    """Git or filesystem infrastructure failure."""


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _clip(text: str) -> str:
    compact = " ".join(text.split())
    if len(compact) <= CLIP_LIMIT:
        return compact
    return compact[: CLIP_LIMIT - 3] + "..."


def _sanitize_error_message(message: str) -> str:
    cleaned = re.sub(r"(?i)(authorization:\s*bearer\s+)\S+", r"\1[redacted]", message or "")
    cleaned = re.sub(r"(?i)(token[=:\s]+)\S+", r"\1[redacted]", cleaned)
    cleaned = re.sub(
        r"(?i)\b(ghp_|gho_|ghu_|ghs_|ghr_|github_pat_)[A-Za-z0-9_]{8,}\b",
        lambda m: f"{m.group(1)}[redacted]",
        cleaned,
    )
    return _clip(cleaned)


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, item in pairs:
        if key in result:
            raise PortfolioError(f"Duplicate JSON field is not allowed: {key}.")
        result[key] = item
    return result


def _load_json(path_value: str) -> Any:
    if path_value == "-":
        text = sys.stdin.read()
        if not text.strip():
            raise PortfolioError("stdin input must not be empty.")
        return json.loads(text, object_pairs_hook=_reject_duplicates)
    path = Path(path_value).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    path = path.resolve()
    with path.open(encoding="utf-8") as source:
        return json.load(source, object_pairs_hook=_reject_duplicates)


def _atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    payload = _canonical_bytes(value) + b"\n"
    if len(payload) > MAX_ARTIFACT_BYTES:
        raise PortfolioError("Artifact exceeds configured size budget.")
    temporary.write_bytes(payload)
    os.replace(temporary, path)


def _generated_id(prefix: str) -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"{prefix}-{stamp}-{secrets.token_hex(4)}"


def _git_env() -> dict[str, str]:
    return {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", ""),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "LC_ALL": os.environ.get("LC_ALL", os.environ.get("LANG", "C.UTF-8")),
        "GIT_CONFIG_GLOBAL": os.environ.get("GIT_CONFIG_GLOBAL", "/dev/null"),
        "GIT_CONFIG_SYSTEM": os.environ.get("GIT_CONFIG_SYSTEM", "/dev/null"),
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_OPTIONAL_LOCKS": "0",
        "LC_MESSAGES": "C",
    }


def run_git_readonly(
    root: Path,
    argv: Sequence[str],
    *,
    timeout_seconds: float = GIT_TIMEOUT_SECONDS,
) -> tuple[int, str, str]:
    """Run a fixed read-only git argv against root. Never uses shell."""
    if any(not isinstance(item, str) or item == "" for item in argv):
        raise PortfolioError("git argv items must be non-empty strings.")
    forbidden = {
        "push",
        "commit",
        "reset",
        "clean",
        "checkout",
        "merge",
        "rebase",
        "stash",
        "add",
        "rm",
        "mv",
        "tag",
        "fetch",
        "pull",
        "clone",
        "init",
        "config",
        "remote",
        "worktree",
        "filter-branch",
        "filter-repo",
        "gc",
        "prune",
        "reflog",
        "update-ref",
        "symbolic-ref",
    }
    if argv and argv[0] in forbidden:
        raise PortfolioError(f"Forbidden git subcommand refused: {argv[0]}")
    if any(flag in {"--force", "-f", "--hard", "--soft", "--mixed"} for flag in argv):
        raise PortfolioError("Forbidden git flag refused.")
    try:
        completed = subprocess.run(
            ["git", "-C", str(root), *argv],
            text=True,
            capture_output=True,
            check=False,
            shell=False,
            timeout=timeout_seconds,
            env=_git_env(),
        )
    except FileNotFoundError as exc:
        raise PortfolioInfrastructureError("git is not installed or not executable.") from exc
    except subprocess.TimeoutExpired as exc:
        raise PortfolioInfrastructureError("git timed out.") from exc
    except OSError as exc:
        raise PortfolioInfrastructureError(f"Unable to invoke git: {exc}") from exc
    return completed.returncode, completed.stdout or "", completed.stderr or ""


def _resolve_scan_root(raw: str) -> Path:
    if not isinstance(raw, str) or not raw.strip() or raw != raw.strip():
        raise PortfolioError("Each roots entry must be a non-empty trimmed path string.")
    if len(raw) > MAX_PATH_CHARS:
        raise PortfolioError("roots entry exceeds path length bound.")
    # Hard reject unbounded scan targets by string form before resolve.
    if raw in {"/", "~", "~/", "$HOME", "${HOME}"}:
        raise PortfolioPolicyError(
            f"Unbounded scan root refused: {raw}. Provide explicit bounded project parent directories."
        )
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    if candidate.is_symlink():
        raise PortfolioPolicyError(f"Scan root must not be a symlink: {candidate}")
    if not candidate.exists():
        raise PortfolioPolicyError(f"Scan root must be an existing directory: {candidate}")
    resolved = candidate.resolve()
    if resolved.is_symlink():
        raise PortfolioPolicyError(f"Scan root must not be a symlink: {resolved}")
    if not resolved.is_dir():
        raise PortfolioPolicyError(f"Scan root must be an existing directory: {resolved}")
    # Refuse filesystem root and home directory itself after expansion.
    home = Path.home().resolve()
    if resolved == Path("/") or resolved == home:
        raise PortfolioPolicyError(
            f"Unbounded scan root refused: {resolved}. Provide explicit bounded project parent directories."
        )
    return resolved


def _validate_roots(raw: Any) -> list[Path]:
    if not isinstance(raw, list) or not raw:
        raise PortfolioError("roots must be a non-empty list of path strings.")
    if len(raw) > MAX_ROOTS:
        raise PortfolioError(f"roots exceeds the {MAX_ROOTS}-entry bound.")
    resolved: list[Path] = []
    seen: set[str] = set()
    for index, item in enumerate(raw):
        if not isinstance(item, str):
            raise PortfolioError(f"roots[{index}] must be a string.")
        path = _resolve_scan_root(item)
        key = str(path)
        if key in seen:
            raise PortfolioError(f"Duplicate scan root after resolution: {path}")
        seen.add(key)
        resolved.append(path)
    return sorted(resolved, key=lambda p: str(p))


def _validate_max_candidates(raw: Any) -> int:
    if raw is None:
        return MAX_CANDIDATES
    if type(raw) is not int or isinstance(raw, bool):
        raise PortfolioError("max_candidates must be an integer.")
    if raw < 1 or raw > MAX_CANDIDATES:
        raise PortfolioError(f"max_candidates must be between 1 and {MAX_CANDIDATES}.")
    return raw


def _optional_id(raw: Mapping[str, Any], field: str) -> str | None:
    if field not in raw:
        return None
    value = raw[field]
    if not isinstance(value, str) or SAFE_ID.fullmatch(value) is None:
        raise PortfolioError(f"{field} must be a safe identifier when provided.")
    return value


def validate_list_request(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise PortfolioError("Request JSON top level must be an object.")
    keys = set(raw)
    if not LIST_REQUIRED_KEYS <= keys:
        missing = sorted(LIST_REQUIRED_KEYS - keys)
        raise PortfolioError(f"Request missing required fields: {missing}.")
    allowed = LIST_REQUIRED_KEYS | LIST_OPTIONAL_KEYS
    if not keys <= allowed:
        extra = sorted(keys - allowed)
        raise PortfolioError(f"Request contains unsupported fields: {extra}.")
    if type(raw.get("schema_version")) is not int or raw["schema_version"] != SCHEMA_VERSION:
        raise PortfolioError("schema_version must be integer 1.")
    if raw.get("record_type") != LIST_REQUEST_TYPE:
        raise PortfolioError(f'record_type must be "{LIST_REQUEST_TYPE}".')
    roots = _validate_roots(raw["roots"])
    max_candidates = _validate_max_candidates(raw.get("max_candidates"))
    portfolio_id = _optional_id(raw, "portfolio_id")
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": LIST_REQUEST_TYPE,
        "roots": [str(path) for path in roots],
        "max_candidates": max_candidates,
        "portfolio_id": portfolio_id,
    }


def validate_resume_request(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise PortfolioError("Request JSON top level must be an object.")
    keys = set(raw)
    if not RESUME_REQUIRED_KEYS <= keys:
        missing = sorted(RESUME_REQUIRED_KEYS - keys)
        raise PortfolioError(f"Request missing required fields: {missing}.")
    allowed = RESUME_REQUIRED_KEYS | RESUME_OPTIONAL_KEYS
    if not keys <= allowed:
        extra = sorted(keys - allowed)
        raise PortfolioError(f"Request contains unsupported fields: {extra}.")
    if type(raw.get("schema_version")) is not int or raw["schema_version"] != SCHEMA_VERSION:
        raise PortfolioError("schema_version must be integer 1.")
    if raw.get("record_type") != RESUME_REQUEST_TYPE:
        raise PortfolioError(f'record_type must be "{RESUME_REQUEST_TYPE}".')
    selector = raw["selector"]
    if not isinstance(selector, str) or not selector.strip() or selector != selector.strip():
        raise PortfolioError("selector must be a non-empty trimmed string.")
    if len(selector) > MAX_SELECTOR_CHARS:
        raise PortfolioError("selector exceeds length bound.")
    roots: list[str] = []
    if "roots" in raw:
        roots = [str(path) for path in _validate_roots(raw["roots"])]
    max_candidates = _validate_max_candidates(raw.get("max_candidates"))
    resume_id = _optional_id(raw, "resume_id")
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": RESUME_REQUEST_TYPE,
        "selector": selector,
        "roots": roots,
        "max_candidates": max_candidates,
        "resume_id": resume_id,
    }


def _is_regular_file(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _memory_presence(root: Path) -> dict[str, bool]:
    return {name: _is_regular_file(root / name) for name in MEMORY_FILES}


def _extract_blocker(state_text: str) -> str:
    match = BLOCKER_RE.search(state_text)
    if match is None:
        return "none"
    value = match.group(1).strip().rstrip(".")
    return value if value else "none"


def _live_git_facts(root: Path) -> dict[str, str]:
    """Capture live Git facts with fixed read-only argv only."""
    facts: dict[str, str] = {
        "branch": "UNAVAILABLE",
        "head": "UNAVAILABLE",
        "origin_main": "UNAVAILABLE",
        "worktree_state": "UNAVAILABLE",
        "is_git_toplevel": "false",
        "detached_head": "false",
        "origin_available": "false",
    }

    code, stdout, _ = run_git_readonly(root, ["rev-parse", "--is-inside-work-tree"])
    if code != 0 or stdout.strip() != "true":
        return facts

    code, stdout, _ = run_git_readonly(root, ["rev-parse", "--show-toplevel"])
    if code != 0:
        return facts
    top = Path(stdout.strip())
    try:
        top_resolved = top.resolve()
    except OSError:
        return facts
    if top_resolved != root.resolve():
        facts["is_git_toplevel"] = "false"
        return facts
    facts["is_git_toplevel"] = "true"

    code, stdout, _ = run_git_readonly(root, ["rev-parse", "HEAD"])
    if code == 0 and stdout.strip():
        facts["head"] = stdout.strip()

    code, stdout, _ = run_git_readonly(root, ["branch", "--show-current"])
    if code == 0:
        branch = stdout.strip()
        if branch:
            facts["branch"] = branch
            facts["detached_head"] = "false"
        else:
            facts["branch"] = "DETACHED"
            facts["detached_head"] = "true"

    code, stdout, _ = run_git_readonly(root, ["rev-parse", "origin/main"])
    if code == 0 and stdout.strip():
        facts["origin_main"] = stdout.strip()
        facts["origin_available"] = "true"
    else:
        facts["origin_main"] = "UNAVAILABLE"
        facts["origin_available"] = "false"

    code, stdout, _ = run_git_readonly(root, ["status", "--short", "--untracked-files=all"])
    if code != 0:
        facts["worktree_state"] = "UNAVAILABLE"
    elif stdout.strip():
        facts["worktree_state"] = "DIRTY"
    else:
        facts["worktree_state"] = "CLEAN"
    return facts


def _project_name_from_root(root: Path) -> str:
    return root.name


def inspect_candidate(path: Path) -> dict[str, Any]:
    """Inspect one directory as a potential managed project.

    Returns a classification dict with keys:
      classification: valid | invalid | non_candidate
      reasons: list[str]
      project: optional factual record for valid projects
    """
    reasons: list[str] = []
    if path.is_symlink():
        return {
            "classification": "invalid",
            "path": str(path),
            "reasons": ["candidate is a symlink"],
        }
    if not path.is_dir():
        return {"classification": "non_candidate", "path": str(path), "reasons": ["not a directory"]}

    try:
        root = path.resolve()
    except OSError as exc:
        return {
            "classification": "invalid",
            "path": str(path),
            "reasons": [f"unable to resolve path: {exc}"],
        }

    if root.is_symlink():
        return {
            "classification": "invalid",
            "path": str(root),
            "reasons": ["resolved candidate is a symlink"],
        }

    presence = _memory_presence(root)
    has_any_memory = any(presence.values())
    git_dir = root / ".git"
    looks_like_git = git_dir.exists()

    if not has_any_memory and not looks_like_git:
        return {
            "classification": "non_candidate",
            "path": str(root),
            "reasons": ["no git repository and no memory files"],
        }

    try:
        git = _live_git_facts(root)
    except PortfolioInfrastructureError as exc:
        return {
            "classification": "invalid",
            "path": str(root),
            "reasons": [str(exc)],
        }

    if git["is_git_toplevel"] != "true":
        if has_any_memory:
            return {
                "classification": "invalid",
                "path": str(root),
                "reasons": ["not a Git repository top-level"],
            }
        return {
            "classification": "non_candidate",
            "path": str(root),
            "reasons": ["not a Git repository top-level"],
        }

    # Symlinked Memory files are unsafe (check before presence).
    for name in MEMORY_FILES:
        path = root / name
        if path.is_symlink():
            return {
                "classification": "invalid",
                "path": str(root),
                "reasons": [f"memory file is a symlink: {name}"],
            }

    missing = [name for name, present in presence.items() if not present]
    if missing:
        return {
            "classification": "invalid",
            "path": str(root),
            "reasons": [f"missing memory files: {', '.join(missing)}"],
        }

    try:
        state_text = (root / "STATE.md").read_text(encoding="utf-8")
        agents_text = (root / "AGENTS.md").read_text(encoding="utf-8")
        roadmap_text = (root / "ROADMAP.md").read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        return {
            "classification": "invalid",
            "path": str(root),
            "reasons": [f"unable to read memory files: {exc}"],
        }

    try:
        frontmatter = parse_frontmatter(state_text)
    except MemoryContractError as exc:
        return {
            "classification": "invalid",
            "path": str(root),
            "reasons": [f"malformed Memory: {exc}"],
        }

    missing_keys = sorted(REQUIRED_STATE_KEYS - set(frontmatter))
    if missing_keys:
        return {
            "classification": "invalid",
            "path": str(root),
            "reasons": [f"STATE.md missing keys: {', '.join(missing_keys)}"],
        }

    for heading in STATE_SECTIONS:
        if f"## {heading}" not in state_text:
            reasons.append(f"STATE.md missing section: ## {heading}")
    if "## Handoff essentials" not in agents_text:
        reasons.append("AGENTS.md missing section: ## Handoff essentials")
    if reasons:
        return {
            "classification": "invalid",
            "path": str(root),
            "reasons": reasons,
        }

    memory_validity = "PASS"
    memory_error = ""
    try:
        validate_memory(root)
    except MemoryContractError as exc:
        memory_validity = "FAIL"
        memory_error = _sanitize_error_message(str(exc))
    except (OSError, UnicodeError) as exc:
        memory_validity = "FAIL"
        memory_error = _sanitize_error_message(str(exc))

    documented_checkpoint = frontmatter["last_verified_product_checkpoint"]
    live_head = git["head"]
    checkpoint_reconciliation = "matched"
    if documented_checkpoint in {"", "UNAVAILABLE"}:
        checkpoint_reconciliation = "documented_unavailable"
    elif live_head in {"", "UNAVAILABLE"}:
        checkpoint_reconciliation = "live_unavailable"
    elif documented_checkpoint == "initial_bootstrap":
        checkpoint_reconciliation = "bootstrap_placeholder"
    elif HEX40.fullmatch(documented_checkpoint) and HEX40.fullmatch(live_head):
        if documented_checkpoint != live_head:
            checkpoint_reconciliation = "stale"
        else:
            checkpoint_reconciliation = "matched"
    elif documented_checkpoint != live_head:
        checkpoint_reconciliation = "stale"

    active_row = None
    try:
        rows = active_roadmap_rows(roadmap_text)
        if rows:
            active_row = rows[0].strip()
    except Exception:  # noqa: BLE001 — defensive; active row is optional display
        active_row = None

    project_name = frontmatter.get("project") or _project_name_from_root(root)
    local_id = _project_name_from_root(root)
    blocker = _extract_blocker(state_text)

    try:
        exact_next_action = section(state_text, "Exact next action")
    except MemoryContractError:
        exact_next_action = ""

    project = {
        "local_id": local_id,
        "project_name": project_name,
        "repository_root": str(root),
        "branch": git["branch"],
        "head": git["head"],
        "origin_main": git["origin_main"],
        "origin_available": git["origin_available"] == "true",
        "worktree_state": git["worktree_state"],
        "detached_head": git["detached_head"] == "true",
        "documented_phase": frontmatter["current_phase"],
        "current_milestone": frontmatter["current_milestone"],
        "milestone_status": frontmatter["milestone_status"],
        "weighted_progress": frontmatter["weighted_progress"],
        "current_work_item": frontmatter["current_work_item"],
        "work_item_status": frontmatter["work_item_status"],
        "blocker": blocker,
        "documented_checkpoint": documented_checkpoint,
        "checkpoint_reconciliation": checkpoint_reconciliation,
        "memory_validity": memory_validity,
        "memory_error": memory_error,
        "active_roadmap_row": active_row,
        "exact_next_action": exact_next_action,
    }
    return {
        "classification": "valid",
        "path": str(root),
        "reasons": [],
        "project": project,
    }


def discover_portfolio(
    roots: Sequence[str | Path],
    *,
    max_candidates: int = MAX_CANDIDATES,
) -> dict[str, Any]:
    """Discover managed projects under bounded roots (direct children only)."""
    resolved_roots = [_resolve_scan_root(str(root)) for root in roots]
    # Deduplicate while preserving sorted order
    unique_roots = sorted({str(r): r for r in resolved_roots}.values(), key=lambda p: str(p))

    candidates_seen = 0
    valid: list[dict[str, Any]] = []
    invalid: list[dict[str, Any]] = []
    seen_paths: set[str] = set()
    limit_hit = False

    for root in unique_roots:
        try:
            children = sorted(root.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            invalid.append(
                {
                    "path": str(root),
                    "reasons": [f"unable to list scan root: {exc}"],
                }
            )
            continue
        for child in children:
            if candidates_seen >= max_candidates:
                limit_hit = True
                break
            # Only immediate children of configured roots.
            if child.name in {".", ".."}:
                continue
            candidates_seen += 1
            result = inspect_candidate(child)
            if result["classification"] == "non_candidate":
                continue
            path_key = result["path"]
            if path_key in seen_paths:
                invalid.append(
                    {
                        "path": path_key,
                        "reasons": ["duplicate canonical path"],
                    }
                )
                continue
            seen_paths.add(path_key)
            if result["classification"] == "valid":
                valid.append(result["project"])
            else:
                invalid.append(
                    {
                        "path": result["path"],
                        "reasons": list(result.get("reasons") or []),
                    }
                )
        if limit_hit:
            break

    # Deterministic sort: project_name, then repository_root.
    valid_sorted = sorted(
        valid,
        key=lambda item: (item["project_name"].casefold(), item["repository_root"]),
    )
    invalid_sorted = sorted(invalid, key=lambda item: item["path"])

    return {
        "roots": [str(r) for r in unique_roots],
        "max_candidates": max_candidates,
        "candidates_inspected": candidates_seen,
        "candidate_limit_hit": limit_hit,
        "projects": valid_sorted,
        "invalid_candidates": invalid_sorted,
        "project_count": len(valid_sorted),
        "invalid_count": len(invalid_sorted),
    }


def render_portfolio_text(discovery: dict[str, Any]) -> str:
    lines = [
        "== Workbench project portfolio ==",
        f"roots={','.join(discovery['roots'])}",
        f"project_count={discovery['project_count']}",
        f"invalid_count={discovery['invalid_count']}",
        f"candidates_inspected={discovery['candidates_inspected']}",
        f"candidate_limit_hit={str(discovery['candidate_limit_hit']).lower()}",
    ]
    if not discovery["projects"]:
        lines.append("no valid managed projects found")
    for index, project in enumerate(discovery["projects"], 1):
        lines.extend(
            [
                f"[{index}] {project['local_id']}",
                f"  project_name={project['project_name']}",
                f"  repository_root={project['repository_root']}",
                f"  branch={project['branch']} head={project['head']}",
                f"  worktree={project['worktree_state']} detached={str(project['detached_head']).lower()}",
                f"  phase={project['documented_phase']} milestone={project['current_milestone']} "
                f"progress={project['weighted_progress']}%",
                f"  work_item={project['current_work_item']} status={project['work_item_status']}",
                f"  blocker={project['blocker']}",
                f"  memory={project['memory_validity']} checkpoint={project['checkpoint_reconciliation']}",
            ]
        )
    if discovery["invalid_candidates"]:
        lines.append("invalid_candidates:")
        for item in discovery["invalid_candidates"]:
            reason = "; ".join(item["reasons"]) if item["reasons"] else "unspecified"
            lines.append(f"  - {item['path']}: {reason}")
    lines.append("read_only=true mutation_performed=false network_access=false")
    return "\n".join(lines)


def select_project(
    discovery: dict[str, Any],
    selector: str,
) -> dict[str, Any]:
    """Select exactly one project by path or local_id/name. Rejects ambiguity."""
    if not isinstance(selector, str) or not selector.strip():
        raise PortfolioError("selector must be a non-empty string.")
    selector = selector.strip()
    projects: list[dict[str, Any]] = list(discovery.get("projects") or [])

    # Prefer absolute path match after resolve when selector looks like a path.
    path_matches: list[dict[str, Any]] = []
    try:
        if selector.startswith("/") or selector.startswith("~") or selector.startswith("."):
            candidate = Path(selector).expanduser()
            if not candidate.is_absolute():
                candidate = Path.cwd() / candidate
            if candidate.exists() and not candidate.is_symlink():
                resolved = str(candidate.resolve())
                path_matches = [p for p in projects if p["repository_root"] == resolved]
    except OSError:
        path_matches = []

    if path_matches:
        if len(path_matches) != 1:
            raise PortfolioPolicyError(
                f"Ambiguous path selector matched {len(path_matches)} projects."
            )
        return path_matches[0]

    # Exact repository_root string match (already absolute).
    exact_root = [p for p in projects if p["repository_root"] == selector]
    if exact_root:
        if len(exact_root) != 1:
            raise PortfolioPolicyError("Ambiguous repository_root selector.")
        return exact_root[0]

    # local_id exact match
    by_id = [p for p in projects if p["local_id"] == selector]
    if len(by_id) == 1:
        return by_id[0]
    if len(by_id) > 1:
        roots = ", ".join(p["repository_root"] for p in by_id)
        raise PortfolioPolicyError(
            f"Ambiguous selector {selector!r} matches multiple local_id values: {roots}"
        )

    # project_name exact match
    by_name = [p for p in projects if p["project_name"] == selector]
    if len(by_name) == 1:
        return by_name[0]
    if len(by_name) > 1:
        roots = ", ".join(p["repository_root"] for p in by_name)
        raise PortfolioPolicyError(
            f"Ambiguous selector {selector!r} matches multiple project names: {roots}"
        )

    # Case-insensitive local_id / name as last resort if unique.
    lowered = selector.casefold()
    by_ci = [
        p
        for p in projects
        if p["local_id"].casefold() == lowered or p["project_name"].casefold() == lowered
    ]
    if len(by_ci) == 1:
        return by_ci[0]
    if len(by_ci) > 1:
        roots = ", ".join(p["repository_root"] for p in by_ci)
        raise PortfolioPolicyError(
            f"Ambiguous selector {selector!r} matches multiple projects: {roots}"
        )

    raise PortfolioPolicyError(f"No managed project matched selector: {selector}")


def build_resume_capsule(project_root: Path) -> dict[str, Any]:
    """Revalidate one project and build a continuation capsule from its Memory."""
    if project_root.is_symlink():
        raise PortfolioPolicyError(f"project root must not be a symlink: {project_root}")
    if not project_root.is_dir():
        raise PortfolioPolicyError(f"project root must be a directory: {project_root}")
    root = project_root.resolve()
    if root.is_symlink():
        raise PortfolioPolicyError(f"project root must not be a symlink: {root}")

    for name in MEMORY_FILES:
        path = root / name
        if path.is_symlink():
            raise PortfolioPolicyError(f"Memory file must not be a symlink: {name}")
        if not path.is_file():
            raise PortfolioPolicyError(f"Missing Memory file: {name}")

    git = _live_git_facts(root)
    if git["is_git_toplevel"] != "true":
        raise PortfolioPolicyError("Selected path is not a Git repository top-level.")

    try:
        agents_text = (root / "AGENTS.md").read_text(encoding="utf-8")
        roadmap_text = (root / "ROADMAP.md").read_text(encoding="utf-8")
        state_text = (root / "STATE.md").read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise PortfolioInfrastructureError(f"Unable to read Memory files: {exc}") from exc

    try:
        frontmatter = parse_frontmatter(state_text)
    except MemoryContractError as exc:
        raise PortfolioPolicyError(f"Malformed Memory: {exc}") from exc

    missing_keys = sorted(REQUIRED_STATE_KEYS - set(frontmatter))
    if missing_keys:
        raise PortfolioPolicyError(
            "STATE.md missing keys: " + ", ".join(missing_keys)
        )

    memory_validity = "PASS"
    memory_error = ""
    try:
        validate_memory(root)
    except MemoryContractError as exc:
        memory_validity = "FAIL"
        memory_error = _sanitize_error_message(str(exc))
    except (OSError, UnicodeError) as exc:
        memory_validity = "FAIL"
        memory_error = _sanitize_error_message(str(exc))

    documented_checkpoint = frontmatter["last_verified_product_checkpoint"]
    live_head = git["head"]
    if documented_checkpoint in {"", "UNAVAILABLE"}:
        checkpoint_reconciliation = "documented_unavailable"
    elif live_head in {"", "UNAVAILABLE"}:
        checkpoint_reconciliation = "live_unavailable"
    elif documented_checkpoint == "initial_bootstrap":
        checkpoint_reconciliation = "bootstrap_placeholder"
    elif HEX40.fullmatch(documented_checkpoint) and HEX40.fullmatch(live_head):
        checkpoint_reconciliation = (
            "matched" if documented_checkpoint == live_head else "stale"
        )
    elif documented_checkpoint != live_head:
        checkpoint_reconciliation = "stale"
    else:
        checkpoint_reconciliation = "matched"

    def _section_or_empty(heading: str) -> str:
        try:
            return section(state_text, heading)
        except MemoryContractError:
            return ""

    try:
        handoff_essentials = section(agents_text, "Handoff essentials")
    except MemoryContractError:
        handoff_essentials = ""

    active_rows = active_roadmap_rows(roadmap_text)
    active_row = active_rows[0].strip() if active_rows else None

    # Live Git overrides stale Memory facts for baseline fields.
    branch = git["branch"]
    head = git["head"]
    worktree_state = git["worktree_state"]
    origin_main = git["origin_main"]

    project_name = frontmatter.get("project") or _project_name_from_root(root)
    blocker = _extract_blocker(state_text)
    exact_next_action = _section_or_empty("Exact next action")
    milestone_contract = _section_or_empty("Active product milestone contract")
    stop_conditions = _section_or_empty("Stop conditions")
    current_work_item_section = _section_or_empty("Current work item")
    verified_state = _section_or_empty("Verified product state")

    warnings: list[str] = []
    if worktree_state == "DIRTY":
        warnings.append("worktree is DIRTY; live Git overrides documented clean assumptions")
    if git["detached_head"] == "true":
        warnings.append("HEAD is detached")
    if git["origin_available"] != "true":
        warnings.append("origin/main is unavailable")
    if checkpoint_reconciliation == "stale":
        warnings.append(
            "documented checkpoint differs from live HEAD; live Git is authoritative"
        )
    if memory_validity == "FAIL":
        warnings.append(f"memory contract FAIL: {memory_error}")

    capsule_text_lines = [
        "# Project continuation capsule",
        "",
        "Generated from the selected project's repo-native Memory and live Git.",
        "Live Git overrides stale Memory baseline facts.",
        "This capsule does not execute the next action.",
        "",
        "## Repository identity",
        "",
        f"- Project name: `{project_name}`",
        f"- Repository root: `{root}`",
        f"- Local id: `{_project_name_from_root(root)}`",
        "",
        "## Live baseline",
        "",
        f"- Branch: `{branch}`",
        f"- HEAD: `{head}`",
        f"- origin/main: `{origin_main}`",
        f"- Worktree: `{worktree_state}`",
        f"- Detached HEAD: `{git['detached_head']}`",
        f"- Documented product checkpoint: `{documented_checkpoint}`",
        f"- Checkpoint reconciliation: `{checkpoint_reconciliation}`",
        f"- Memory validity: `{memory_validity}`",
        "",
        "## Handoff essentials",
        "",
        handoff_essentials or "(missing)",
        "",
        "## Roadmap position",
        "",
        active_row or "No ACTIVE milestone row (project may be complete or incomplete).",
        f"- Weighted progress (documented): `{frontmatter['weighted_progress']}%`",
        f"- Current phase: `{frontmatter['current_phase']}`",
        f"- Current milestone: `{frontmatter['current_milestone']}`",
        f"- Milestone status: `{frontmatter['milestone_status']}`",
        "",
        "## Current verified state (documented)",
        "",
        verified_state or "(missing)",
        "",
        "## Current work item",
        "",
        current_work_item_section or (
            f"{frontmatter['current_work_item']} ({frontmatter['work_item_status']})"
        ),
        "",
        f"- Blocker: {blocker}",
        "",
        "## Active product milestone contract",
        "",
        milestone_contract or "(missing)",
        "",
        "## Stop conditions",
        "",
        stop_conditions or "(missing)",
        "",
        "## Exact next action",
        "",
        exact_next_action or "(missing)",
        "",
        "## Warnings",
        "",
    ]
    if warnings:
        for warning in warnings:
            capsule_text_lines.append(f"- {warning}")
    else:
        capsule_text_lines.append("- none")
    capsule_text_lines.extend(
        [
            "",
            "## Continuation instruction",
            "",
            "Reconcile live Git with this capsule. Follow only the exact next action.",
            "Do not mutate the selected project from this resume operation.",
            "Do not change the caller's shell directory or launch another agent automatically.",
            "",
        ]
    )
    capsule_text = "\n".join(capsule_text_lines)

    project_record = {
        "local_id": _project_name_from_root(root),
        "project_name": project_name,
        "repository_root": str(root),
        "branch": branch,
        "head": head,
        "origin_main": origin_main,
        "origin_available": git["origin_available"] == "true",
        "worktree_state": worktree_state,
        "detached_head": git["detached_head"] == "true",
        "documented_phase": frontmatter["current_phase"],
        "current_milestone": frontmatter["current_milestone"],
        "milestone_status": frontmatter["milestone_status"],
        "weighted_progress": frontmatter["weighted_progress"],
        "current_work_item": frontmatter["current_work_item"],
        "work_item_status": frontmatter["work_item_status"],
        "blocker": blocker,
        "documented_checkpoint": documented_checkpoint,
        "checkpoint_reconciliation": checkpoint_reconciliation,
        "memory_validity": memory_validity,
        "memory_error": memory_error,
        "active_roadmap_row": active_row,
        "exact_next_action": exact_next_action,
        "milestone_contract": milestone_contract,
        "stop_conditions": stop_conditions,
        "warnings": warnings,
    }

    return {
        "project": project_record,
        "capsule_text": capsule_text,
        "policy": dict(POLICY),
    }


def _evidence_dir(workbench_root: Path, kind: str, op_id: str) -> Path:
    return workbench_root / ".workbench" / "product-portfolio" / kind / op_id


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


def list_portfolio(
    request_raw: Any,
    *,
    workbench_root: Path,
) -> tuple[dict[str, Any], int]:
    request = validate_list_request(request_raw)
    portfolio_id = request["portfolio_id"] or _generated_id("portfolio")
    run_dir = _evidence_dir(workbench_root, "list", portfolio_id)
    if run_dir.exists():
        raise PortfolioError(f"Portfolio list artifact directory already exists: {run_dir}")

    discovery = discover_portfolio(
        request["roots"],
        max_candidates=request["max_candidates"],
    )
    human = render_portfolio_text(discovery)
    if discovery["project_count"] == 0:
        outcome = "NO_VALID_PROJECTS"
    else:
        outcome = "LIST_SUCCESS"

    record = {
        "schema_version": SCHEMA_VERSION,
        "record_type": LIST_RECORD_TYPE,
        "portfolio_id": portfolio_id,
        "outcome": outcome,
        "exit_code": EXIT_SUCCESS,
        "mutation_performed": False,
        "network_access": False,
        "request": {
            "schema_version": SCHEMA_VERSION,
            "record_type": LIST_REQUEST_TYPE,
            "roots": request["roots"],
            "max_candidates": request["max_candidates"],
            "portfolio_id": portfolio_id,
        },
        "discovery": {
            "roots": discovery["roots"],
            "max_candidates": discovery["max_candidates"],
            "candidates_inspected": discovery["candidates_inspected"],
            "candidate_limit_hit": discovery["candidate_limit_hit"],
            "project_count": discovery["project_count"],
            "invalid_count": discovery["invalid_count"],
            "projects": discovery["projects"],
            "invalid_candidates": discovery["invalid_candidates"],
        },
        "human_summary": human,
        "policy": dict(POLICY),
        "artifact_digest": "",
    }
    run_dir.mkdir(parents=True, exist_ok=True)
    finalized = _finalize_record(record, run_dir)
    return finalized, EXIT_SUCCESS


def resume_project(
    request_raw: Any,
    *,
    workbench_root: Path,
) -> tuple[dict[str, Any], int]:
    request = validate_resume_request(request_raw)
    resume_id = request["resume_id"] or _generated_id("resume")
    run_dir = _evidence_dir(workbench_root, "resume", resume_id)
    if run_dir.exists():
        raise PortfolioError(f"Portfolio resume artifact directory already exists: {run_dir}")

    selector = request["selector"]
    roots = request["roots"]

    # Direct path resume without roots: allow absolute existing path.
    selected_root: Path | None = None
    discovery: dict[str, Any] | None = None

    if roots:
        discovery = discover_portfolio(roots, max_candidates=request["max_candidates"])
        selected = select_project(discovery, selector)
        selected_root = Path(selected["repository_root"])
    else:
        # Selector must resolve to an existing project path when roots omitted.
        candidate = Path(selector).expanduser()
        if not candidate.is_absolute():
            # Relative path only — name-only selectors require roots.
            if "/" not in selector and not selector.startswith("."):
                raise PortfolioError(
                    "selector name requires roots when not an absolute or relative path."
                )
            candidate = Path.cwd() / candidate
        if candidate.is_symlink():
            raise PortfolioPolicyError(f"selector path must not be a symlink: {candidate}")
        if not candidate.exists():
            raise PortfolioPolicyError(f"selector path does not exist: {candidate}")
        selected_root = candidate.resolve()
        probe = inspect_candidate(selected_root)
        if probe["classification"] != "valid":
            reasons = "; ".join(probe.get("reasons") or ["invalid project"])
            raise PortfolioPolicyError(f"Selected project is invalid: {reasons}")

    assert selected_root is not None
    # Immediate revalidation before capsule.
    capsule = build_resume_capsule(selected_root)
    project = capsule["project"]

    outcome = "RESUME_SUCCESS"
    exit_code = EXIT_SUCCESS
    # Soft conditions remain success with factual warnings; hard invalid already raised.

    record = {
        "schema_version": SCHEMA_VERSION,
        "record_type": RESUME_RECORD_TYPE,
        "resume_id": resume_id,
        "outcome": outcome,
        "exit_code": exit_code,
        "mutation_performed": False,
        "network_access": False,
        "request": {
            "schema_version": SCHEMA_VERSION,
            "record_type": RESUME_REQUEST_TYPE,
            "selector": selector,
            "roots": roots,
            "max_candidates": request["max_candidates"],
            "resume_id": resume_id,
        },
        "project": project,
        "capsule_text": capsule["capsule_text"],
        "discovery_summary": (
            {
                "project_count": discovery["project_count"],
                "invalid_count": discovery["invalid_count"],
                "roots": discovery["roots"],
            }
            if discovery is not None
            else None
        ),
        "policy": dict(POLICY),
        "artifact_digest": "",
    }
    run_dir.mkdir(parents=True, exist_ok=True)
    finalized = _finalize_record(record, run_dir)
    return finalized, exit_code


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ai project",
        description="Product portfolio listing and single-project resume",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    list_parser = sub.add_parser(
        "list",
        help="List Workbench-managed projects under bounded local roots",
    )
    list_parser.add_argument("request", help="Portfolio list request JSON path or -")
    resume_parser = sub.add_parser(
        "resume",
        help="Resume one managed project from its own repo-native Memory",
    )
    resume_parser.add_argument("request", help="Portfolio resume request JSON path or -")
    args = parser.parse_args(list(argv) if argv is not None else None)

    workbench_root = Path.cwd().resolve()
    try:
        if args.command == "list":
            request_raw = _load_json(args.request)
            result, exit_code = list_portfolio(
                request_raw, workbench_root=workbench_root
            )
            # Human-readable summary on stdout first for operators; JSON record follows.
            print(result["human_summary"])
            print(_canonical_bytes(result).decode("utf-8"))
            return exit_code
        if args.command == "resume":
            request_raw = _load_json(args.request)
            result, exit_code = resume_project(
                request_raw, workbench_root=workbench_root
            )
            print(result["capsule_text"], end="" if result["capsule_text"].endswith("\n") else "\n")
            print(_canonical_bytes(result).decode("utf-8"))
            return exit_code
        raise PortfolioError(f"Unknown command: {args.command}")
    except (PortfolioError, json.JSONDecodeError, OSError, UnicodeError) as exc:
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
    except PortfolioPolicyError as exc:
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
    except PortfolioInfrastructureError as exc:
        message = _sanitize_error_message(str(exc))
        failure_class = "external_tool"
        if "not installed" in message.casefold():
            failure_class = "git_missing"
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
