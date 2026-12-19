#!/usr/bin/env python3
"""Bounded GitHub issue intake and reviewable PR publication via system gh."""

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
from ai_task_verify import (
    REQUIRED_ARTIFACTS,
    VERDICT_PASS,
    verify_task_capsule,
)


EXIT_SUCCESS = 0
EXIT_TASK_FAILED = 1
EXIT_INVALID_INPUT = 2
EXIT_POLICY_STOP = 3
EXIT_INFRASTRUCTURE = 4

SCHEMA_VERSION = 1
ISSUE_RECORD_TYPE = "github_issue_context"
PR_REQUEST_TYPE = "github_pr_publish_request"
PR_PREVIEW_TYPE = "github_pr_publish_preview"
PR_RESULT_TYPE = "github_pr_publish_record"

MAX_ISSUE_BODY_BYTES = 32 * 1024
MAX_PR_BODY_BYTES = 32 * 1024
MAX_PR_TITLE_CHARS = 240
MAX_LABELS = 32
MAX_LABEL_CHARS = 64
MAX_CHANGED_FILES = 200
MAX_DIFF_SUMMARY_CHARS = 8 * 1024
MAX_ARTIFACT_BYTES = 128 * 1024

GH_EXECUTABLE = "gh"
GH_TIMEOUT_SECONDS = 30.0
SAFE_ID = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
FULL_SHA = re.compile(r"\A[0-9a-f]{40}\Z")
ISSUE_NUMBER_REF = re.compile(r"\A#?([1-9][0-9]{0,8})\Z")
ISSUE_REPO_REF = re.compile(
    r"\A([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)"
    r"/([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)#([1-9][0-9]{0,8})\Z"
)
ISSUE_URL_REF = re.compile(
    r"\Ahttps://github\.com/"
    r"([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)/"
    r"([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)/"
    r"issues/([1-9][0-9]{0,8})/?\Z"
)
PR_URL_REF = re.compile(
    r"\Ahttps://github\.com/"
    r"([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)/"
    r"([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)/"
    r"pull/([1-9][0-9]{0,8})/?\Z"
)
REPO_NAME = re.compile(
    r"\A([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)/"
    r"([A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?)\Z"
)
BRANCH_NAME = re.compile(r"\A(?!-)[A-Za-z0-9][A-Za-z0-9._/-]{0,200}(?<!/)\Z")

ISSUE_JSON_FIELDS = "number,title,body,state,labels,url"
PR_CREATE_JSON_FIELDS = "url,number"
FORBIDDEN_PR_FLAGS = frozenset({
    "--merge", "--squash", "--rebase", "--auto", "--admin", "--fill",
    "--web", "--editor", "-w", "--fill-verbose", "--fill-first",
})


class GitHubBridgeError(ValueError):
    """Local validation or contract failure for the GitHub bridge."""


class GitHubPolicyError(RuntimeError):
    """Repository policy or proof prerequisite failure."""


class GitHubInfrastructureError(RuntimeError):
    """External tool or Git infrastructure failure."""


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    payload = _canonical_bytes(value) + b"\n"
    if len(payload) > MAX_ARTIFACT_BYTES:
        raise GitHubBridgeError("Artifact exceeds configured size budget.")
    temporary.write_bytes(payload)
    os.replace(temporary, path)


def _exact_keys(value: dict[str, Any], allowed: set[str], required: set[str], context: str) -> None:
    keys = set(value)
    if not required <= keys or not keys <= allowed:
        raise GitHubBridgeError(
            f"{context} must contain required fields {sorted(required)} "
            f"and only optional fields {sorted(allowed - required)}."
        )


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, item in pairs:
        if key in result:
            raise GitHubBridgeError(f"Duplicate JSON field is not allowed: {key}.")
        result[key] = item
    return result


def _load_json(path_value: str) -> Any:
    if path_value == "-":
        text = sys.stdin.read()
        if not text.strip():
            raise GitHubBridgeError("stdin input must not be empty.")
        return json.loads(text, object_pairs_hook=_reject_duplicates)
    with Path(path_value).expanduser().resolve().open(encoding="utf-8") as source:
        return json.load(source, object_pairs_hook=_reject_duplicates)


def _bound_text(value: str, limit: int, field: str) -> str:
    raw = value.encode("utf-8")
    if len(raw) <= limit:
        return value
    raise GitHubBridgeError(f"{field} exceeds the {limit}-byte bound.")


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


def _git(repository: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", *arguments],
        cwd=repository,
        text=True,
        capture_output=True,
        check=False,
        shell=False,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or f"git {' '.join(arguments)} failed"
        raise GitHubInfrastructureError(detail)
    return result.stdout.strip()


def _git_ok(repository: Path, *arguments: str) -> bool:
    result = subprocess.run(
        ["git", *arguments],
        cwd=repository,
        text=True,
        capture_output=True,
        check=False,
        shell=False,
    )
    return result.returncode == 0


def _sanitize_tool_text(value: str) -> str:
    """Strip obvious credential material before storage or logging."""
    cleaned = value
    patterns = (
        r"(?i)(authorization:\s*bearer\s+)\S+",
        r"(?i)(token[=:\s]+)\S+",
        r"(?i)(ghp_[A-Za-z0-9]{20,})",
        r"(?i)(gho_[A-Za-z0-9]{20,})",
        r"(?i)(github_pat_[A-Za-z0-9_]{20,})",
    )
    for pattern in patterns:
        cleaned = re.sub(pattern, r"\1[redacted]", cleaned)
    return cleaned


def _classify_gh_failure(exc: ExternalToolError) -> str:
    result = exc.result
    stderr = (result.stderr if result else "") or ""
    stdout = (result.stdout if result else "") or ""
    combined = f"{stderr}\n{stdout}".casefold()
    if exc.classification == CLASS_MISSING_EXECUTABLE:
        return "gh_missing"
    if exc.classification == CLASS_TIMEOUT:
        return "gh_timeout"
    if exc.classification == CLASS_OUTPUT_OVERFLOW:
        return "gh_output_overflow"
    if "auth" in combined or "login" in combined or "http 401" in combined or "http 403" in combined:
        return "gh_unauthenticated"
    if exc.classification == CLASS_NONZERO_EXIT:
        return "gh_nonzero_exit"
    return "gh_infrastructure"


def run_gh(
    argv: Sequence[str],
    *,
    cwd: Path | None = None,
    timeout_seconds: float = GH_TIMEOUT_SECONDS,
    env: Mapping[str, str] | None = None,
    check: bool = True,
    runner: Callable[..., ToolResult] | None = None,
) -> ToolResult:
    """Invoke system gh with fixed argv through the external-tool bridge."""
    if any(not isinstance(item, str) or item == "" for item in argv):
        raise GitHubBridgeError("gh argv items must be non-empty strings.")
    if any(item in FORBIDDEN_PR_FLAGS for item in argv):
        raise GitHubBridgeError("Forbidden gh mutation flag refused.")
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
    # Preserve authentication environment without logging it.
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
        raise GitHubInfrastructureError("GitHub CLI (gh) is not installed or not executable.") from exc
    except ToolTimeoutError as exc:
        raise GitHubInfrastructureError("GitHub CLI (gh) timed out.") from exc
    except ToolOutputError as exc:
        raise GitHubInfrastructureError("GitHub CLI (gh) output exceeded bounds.") from exc
    except ToolNonzeroExitError as exc:
        failure = _classify_gh_failure(exc)
        detail = _sanitize_tool_text((exc.result.stderr if exc.result else "") or str(exc))
        if failure == "gh_unauthenticated":
            raise GitHubInfrastructureError(
                "GitHub CLI (gh) is unauthenticated or authorization was refused."
            ) from exc
        raise GitHubInfrastructureError(f"GitHub CLI (gh) failed: {detail.strip() or failure}") from exc
    except ExternalToolError as exc:
        raise GitHubInfrastructureError(str(exc)) from exc


def parse_issue_reference(value: str) -> dict[str, Any]:
    """Parse an explicit GitHub issue reference into repository/number fields."""
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise GitHubBridgeError("Issue reference must be a non-empty trimmed string.")
    text = value.strip()
    match = ISSUE_URL_REF.fullmatch(text)
    if match:
        return {
            "repository": f"{match.group(1)}/{match.group(2)}",
            "issue_number": int(match.group(3)),
            "reference": text,
        }
    match = ISSUE_REPO_REF.fullmatch(text)
    if match:
        return {
            "repository": f"{match.group(1)}/{match.group(2)}",
            "issue_number": int(match.group(3)),
            "reference": text,
        }
    match = ISSUE_NUMBER_REF.fullmatch(text)
    if match:
        return {
            "repository": None,
            "issue_number": int(match.group(1)),
            "reference": text,
        }
    raise GitHubBridgeError(
        "Unsupported issue reference. Use #N, owner/repo#N, or https://github.com/owner/repo/issues/N."
    )


def resolve_repository(
    repository: Path,
    *,
    explicit: str | None = None,
    runner: Callable[..., ToolResult] | None = None,
) -> str:
    if explicit is not None:
        if not isinstance(explicit, str) or REPO_NAME.fullmatch(explicit) is None:
            raise GitHubBridgeError("repository must be owner/name.")
        return explicit
    result = run_gh(["repo", "view", "--json", "nameWithOwner"], cwd=repository, runner=runner)
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise GitHubInfrastructureError("gh repo view returned malformed JSON.") from exc
    name = payload.get("nameWithOwner") if isinstance(payload, dict) else None
    if not isinstance(name, str) or REPO_NAME.fullmatch(name) is None:
        raise GitHubInfrastructureError("gh repo view did not provide a valid nameWithOwner.")
    return name


def _normalize_labels(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise GitHubBridgeError("Issue labels must be a list.")
    if len(value) > MAX_LABELS:
        raise GitHubBridgeError(f"Issue labels exceed the {MAX_LABELS} item bound.")
    labels: list[str] = []
    for item in value:
        if isinstance(item, str):
            name = item
        elif isinstance(item, dict) and isinstance(item.get("name"), str):
            name = item["name"]
        else:
            raise GitHubBridgeError("Issue label entries must be strings or objects with name.")
        if not name or len(name) > MAX_LABEL_CHARS:
            raise GitHubBridgeError("Issue label is empty or oversized.")
        labels.append(name)
    return labels


def normalize_issue_payload(
    payload: Any,
    *,
    repository: str,
    issue_number: int,
    reference: str,
) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise GitHubBridgeError("Issue JSON top level must be an object.")
    required = {"number", "title", "body", "state", "labels", "url"}
    missing = sorted(required - set(payload))
    if missing:
        raise GitHubBridgeError(f"Issue JSON missing required fields: {missing}.")
    number = payload["number"]
    if type(number) is not int or number != issue_number or number < 1:
        raise GitHubBridgeError("Issue number mismatch or invalid.")
    title = payload["title"]
    body = payload["body"]
    state = payload["state"]
    url = payload["url"]
    if not isinstance(title, str) or not title.strip():
        raise GitHubBridgeError("Issue title must be a non-empty string.")
    if body is None:
        body = ""
    if not isinstance(body, str):
        raise GitHubBridgeError("Issue body must be a string.")
    body = _bound_text(body, MAX_ISSUE_BODY_BYTES, "issue body")
    if not isinstance(state, str) or not state.strip():
        raise GitHubBridgeError("Issue state must be a non-empty string.")
    if not isinstance(url, str) or not url.startswith("https://github.com/"):
        raise GitHubBridgeError("Issue url must be an https://github.com URL.")
    expected_url = f"https://github.com/{repository}/issues/{issue_number}"
    if url.rstrip("/") != expected_url:
        raise GitHubBridgeError("Issue url does not match repository and number.")
    labels = _normalize_labels(payload["labels"])
    record = {
        "schema_version": SCHEMA_VERSION,
        "record_type": ISSUE_RECORD_TYPE,
        "repository": repository,
        "issue_number": issue_number,
        "title": title.strip(),
        "body": body,
        "state": state.strip().upper(),
        "labels": labels,
        "url": url,
        "reference": reference,
        "source_digest": "",
    }
    digest_payload = {key: value for key, value in record.items() if key != "source_digest"}
    record["source_digest"] = _digest(digest_payload)
    return record


def read_github_issue(
    *,
    repository_name: str,
    issue_number: int,
    cwd: Path | None = None,
    runner: Callable[..., ToolResult] | None = None,
    reference: str | None = None,
) -> dict[str, Any]:
    """Read-only issue intake by explicit owner/name and issue number.

    Uses fixed ``gh`` argv through the external-tool bridge. Performs no
    GitHub mutation. Intended for reuse by CLI issue intake and bounded
    tool calling; callers remain responsible for any workspace policy.
    """
    if not isinstance(repository_name, str) or REPO_NAME.fullmatch(repository_name) is None:
        raise GitHubBridgeError("repository must be owner/name.")
    if type(issue_number) is not int or issue_number < 1:
        raise GitHubBridgeError("issue_number must be a positive integer.")
    ref = reference if reference is not None else f"{repository_name}#{issue_number}"
    argv = [
        "issue",
        "view",
        str(issue_number),
        "--repo",
        repository_name,
        "--json",
        ISSUE_JSON_FIELDS,
    ]
    result = run_gh(argv, cwd=cwd, runner=runner)
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise GitHubBridgeError("gh issue view returned malformed JSON.") from exc
    return normalize_issue_payload(
        payload,
        repository=repository_name,
        issue_number=issue_number,
        reference=ref,
    )


def fetch_issue(
    reference: str,
    *,
    repository: Path,
    expected_repository: str | None = None,
    runner: Callable[..., ToolResult] | None = None,
) -> dict[str, Any]:
    """Read-only issue intake. Performs no GitHub mutation."""
    parsed = parse_issue_reference(reference)
    if expected_repository is not None:
        if not isinstance(expected_repository, str) or REPO_NAME.fullmatch(expected_repository) is None:
            raise GitHubBridgeError("repository must be owner/name.")

    # Resolve the live workspace repository independently of the issue reference
    # and any explicit --repository argument, then reject every deterministic mismatch.
    workspace_repository = resolve_repository(repository, explicit=None, runner=runner)
    if expected_repository is not None and expected_repository != workspace_repository:
        raise GitHubBridgeError(
            f"Repository mismatch: expected {expected_repository}, "
            f"workspace {workspace_repository}."
        )
    if parsed["repository"] is not None and parsed["repository"] != workspace_repository:
        raise GitHubBridgeError(
            f"Repository mismatch: reference {parsed['repository']} != "
            f"workspace {workspace_repository}."
        )

    return read_github_issue(
        repository_name=workspace_repository,
        issue_number=parsed["issue_number"],
        cwd=repository,
        runner=runner,
        reference=parsed["reference"],
    )


def validate_pr_request(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise GitHubBridgeError("PR publish request JSON top level must be an object.")
    value = dict(value)
    _exact_keys(
        value,
        {
            "schema_version",
            "record_type",
            "repository",
            "base_branch",
            "head_branch",
            "title",
            "body",
            "issue_number",
            "issue_url",
            "draft",
            "proof_reference",
            "expected_head_commit",
            "worktree_path",
            "changed_files",
            "publish_id",
        },
        {
            "schema_version",
            "record_type",
            "repository",
            "base_branch",
            "head_branch",
            "title",
            "proof_reference",
        },
        "PR publish request",
    )
    if value["schema_version"] != SCHEMA_VERSION or type(value["schema_version"]) is not int:
        raise GitHubBridgeError("Unsupported PR publish request schema_version.")
    if value["record_type"] != PR_REQUEST_TYPE:
        raise GitHubBridgeError("Unsupported PR publish request record_type.")
    if not isinstance(value["repository"], str) or REPO_NAME.fullmatch(value["repository"]) is None:
        raise GitHubBridgeError("repository must be owner/name.")
    for field in ("base_branch", "head_branch"):
        branch = value[field]
        if not isinstance(branch, str) or BRANCH_NAME.fullmatch(branch) is None:
            raise GitHubBridgeError(f"{field} is malformed.")
    if value["base_branch"] == value["head_branch"]:
        raise GitHubBridgeError("base_branch and head_branch must differ.")
    title = value["title"]
    if not isinstance(title, str) or not title.strip() or len(title) > MAX_PR_TITLE_CHARS:
        raise GitHubBridgeError("title must be a non-empty string within the character bound.")
    body = value.get("body", "")
    if body is None:
        body = ""
    if not isinstance(body, str):
        raise GitHubBridgeError("body must be a string.")
    body = _bound_text(body, MAX_PR_BODY_BYTES, "PR body")
    draft = value.get("draft", True)
    if type(draft) is not bool:
        raise GitHubBridgeError("draft must be a boolean.")
    if draft is not True:
        raise GitHubBridgeError("P9.2 publishes draft PRs only.")
    proof_reference = value["proof_reference"]
    if not isinstance(proof_reference, str) or not proof_reference.strip():
        raise GitHubBridgeError("proof_reference must be a non-empty path.")
    issue_number = value.get("issue_number")
    if issue_number is not None and (type(issue_number) is not int or issue_number < 1):
        raise GitHubBridgeError("issue_number must be a positive integer when provided.")
    issue_url = value.get("issue_url")
    if issue_url is not None and (not isinstance(issue_url, str) or not issue_url.startswith("https://github.com/")):
        raise GitHubBridgeError("issue_url must be an https://github.com URL when provided.")
    expected_head = value.get("expected_head_commit")
    if expected_head is not None and (not isinstance(expected_head, str) or FULL_SHA.fullmatch(expected_head) is None):
        raise GitHubBridgeError("expected_head_commit must be a 40-character lowercase SHA.")
    worktree_path = value.get("worktree_path")
    if worktree_path is not None and (not isinstance(worktree_path, str) or not worktree_path.strip()):
        raise GitHubBridgeError("worktree_path must be a non-empty path when provided.")
    changed_files = value.get("changed_files")
    if changed_files is not None:
        if (
            not isinstance(changed_files, list)
            or not changed_files
            or any(not isinstance(item, str) or not item or item.startswith("/") for item in changed_files)
        ):
            raise GitHubBridgeError("changed_files must be a non-empty list of relative paths.")
        if len(changed_files) > MAX_CHANGED_FILES:
            raise GitHubBridgeError(f"changed_files exceeds the {MAX_CHANGED_FILES} item bound.")
    publish_id = value.get("publish_id")
    if publish_id is not None and (
        not isinstance(publish_id, str) or not SAFE_ID.fullmatch(publish_id) or publish_id in {".", ".."}
    ):
        raise GitHubBridgeError("publish_id must be safe for path use.")
    value["title"] = title.strip()
    value["body"] = body
    value["draft"] = True
    value["proof_reference"] = proof_reference.strip()
    return value


def _resolve_proof_capsule(proof_reference: str, *, repository: Path) -> Path:
    """Resolve proof_reference to a TaskSpec capsule directory fail-closed."""
    path = Path(proof_reference).expanduser()
    if not path.is_absolute():
        path = repository / path
    try:
        path = path.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise GitHubPolicyError(f"Unable to resolve proof reference: {exc}") from exc

    if path.is_dir():
        capsule_dir = path
    elif path.name == "report.json" and path.parent.is_dir():
        capsule_dir = path.parent
    else:
        if not path.exists():
            raise GitHubPolicyError(f"Proof reference does not exist: {path}")
        raise GitHubPolicyError(
            "Proof reference must be a TaskSpec capsule directory or report.json path."
        )

    if not capsule_dir.is_dir():
        raise GitHubPolicyError(f"Proof capsule is not a directory: {capsule_dir}")

    for filename in REQUIRED_ARTIFACTS.values():
        artifact = capsule_dir / filename
        if not artifact.exists():
            raise GitHubPolicyError(
                f"Proof capsule missing required artifact {filename}: {capsule_dir}"
            )
        if artifact.is_symlink() or not artifact.is_file():
            raise GitHubPolicyError(
                f"Proof artifact is not a regular file: {artifact}"
            )
        try:
            if not artifact.stat().st_mode or not artifact.is_file():
                raise GitHubPolicyError(
                    f"Proof artifact is not a regular file: {artifact}"
                )
        except OSError as exc:
            raise GitHubPolicyError(f"Unable to stat proof artifact: {exc}") from exc
    return capsule_dir.resolve()


def _load_proof(proof_reference: str, *, repository: Path) -> dict[str, Any]:
    """Load and canonically verify a TaskSpec proof capsule for PR publication.

    Uses the repository's authoritative proof verifier. A user-authored JSON
    object that merely contains DONE_SUCCESS is not accepted.
    """
    capsule_dir = _resolve_proof_capsule(proof_reference, repository=repository)
    try:
        verdict = verify_task_capsule(capsule_dir)
    except (OSError, UnicodeError, ValueError, TypeError, KeyError) as exc:
        raise GitHubPolicyError(f"Proof verification failed closed: {exc}") from exc
    except Exception as exc:  # noqa: BLE001 - fail closed on unexpected verifier errors
        raise GitHubPolicyError(f"Proof verification failed closed: {exc}") from exc

    if not isinstance(verdict, dict) or verdict.get("verdict") != VERDICT_PASS:
        detail = ""
        if isinstance(verdict, dict):
            failed = [
                check.get("check_id", "?")
                for check in verdict.get("checks", [])
                if isinstance(check, dict) and check.get("status") != VERDICT_PASS
            ]
            if failed:
                detail = f" failed_checks={failed[:8]}"
        raise GitHubPolicyError(
            "Proof verification STOP: capsule did not receive verifier PASS."
            f"{detail}"
        )

    terminal = verdict.get("task_terminal_outcome")
    task_success = verdict.get("task_success")
    if terminal != "DONE_SUCCESS" or task_success is not True:
        raise GitHubPolicyError(
            "Proof/acceptance prerequisite failed: terminal outcome is not DONE_SUCCESS."
        )

    task_id = verdict.get("task_id")
    if not isinstance(task_id, str) or not task_id:
        raise GitHubPolicyError("Proof capsule missing valid task_id after verification.")

    return {
        "path": str(capsule_dir),
        "terminal_outcome": "DONE_SUCCESS",
        "task_id": task_id,
        "task_success": True,
        "verifier_verdict": VERDICT_PASS,
    }


def _branch_commit(repository: Path, branch: str) -> str:
    if not _git_ok(repository, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"):
        raise GitHubPolicyError(f"Local branch does not exist: {branch}")
    commit = _git(repository, "rev-parse", branch)
    if FULL_SHA.fullmatch(commit) is None:
        raise GitHubInfrastructureError(f"Unable to resolve full SHA for branch {branch}.")
    return commit


def _require_remote_head(repository: Path, branch: str, expected_commit: str) -> None:
    # Fail closed if the branch is not already present on origin; never allow
    # gh pr create to perform an interactive/implicit push.
    remote_lines = _git(repository, "ls-remote", "--heads", "origin", branch)
    if not remote_lines.strip():
        raise GitHubPolicyError(
            f"Remote branch origin/{branch} is absent; push the head branch before PR publication."
        )
    remote_sha = remote_lines.split()[0].strip()
    if remote_sha != expected_commit:
        raise GitHubPolicyError(
            f"Remote origin/{branch} is at {remote_sha}, expected local head {expected_commit}."
        )


def _changed_files(repository: Path, base_branch: str, head_branch: str) -> list[str]:
    text = _git(repository, "diff", "--name-only", f"{base_branch}...{head_branch}")
    files = [line for line in text.splitlines() if line]
    if not files:
        raise GitHubPolicyError("No changed files between base and head; refusing empty PR.")
    if len(files) > MAX_CHANGED_FILES:
        raise GitHubPolicyError(f"Changed file set exceeds the {MAX_CHANGED_FILES} item bound.")
    return files


def _diff_summary(repository: Path, base_branch: str, head_branch: str) -> str:
    text = _git(repository, "diff", "--stat", f"{base_branch}...{head_branch}")
    if len(text) > MAX_DIFF_SUMMARY_CHARS:
        return text[:MAX_DIFF_SUMMARY_CHARS] + "\n...[truncated]"
    return text


def _status_short(repository: Path) -> str:
    return _git(repository, "status", "--short")


def _git_common_dir(repository: Path) -> Path:
    """Return the absolute canonical Git common directory for a worktree."""
    raw = _git(repository, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not raw:
        raise GitHubInfrastructureError("Unable to resolve git common directory.")
    return Path(raw).resolve()


def _worktree_paths(repository: Path) -> set[Path]:
    """Return canonical worktree top-level paths owned by repository."""
    listing = _git(repository, "worktree", "list", "--porcelain")
    paths: set[Path] = set()
    for line in listing.splitlines():
        if line.startswith("worktree "):
            paths.add(Path(line[len("worktree "):]).resolve())
    if not paths:
        raise GitHubInfrastructureError("git worktree list returned no worktrees.")
    return paths


def _resolve_owned_worktree(parent_repository: Path, worktree_path: str | None) -> Path:
    """Resolve work_root and require same-repository Git worktree ownership."""
    parent = parent_repository.resolve()
    if not parent.is_dir():
        raise GitHubPolicyError(f"Publication repository path does not exist: {parent}")

    try:
        parent_top = Path(_git(parent, "rev-parse", "--show-toplevel")).resolve()
    except GitHubInfrastructureError as exc:
        raise GitHubPolicyError(
            "Publication path is not a Git repository worktree."
        ) from exc
    if parent_top != parent:
        raise GitHubPolicyError(
            "Publication repository path must be a Git worktree top-level directory."
        )

    if worktree_path is None:
        return parent

    work_root = Path(worktree_path).expanduser()
    try:
        work_root = work_root.resolve(strict=False)
    except (OSError, RuntimeError) as exc:
        raise GitHubPolicyError(f"Unable to resolve worktree_path: {exc}") from exc
    if not work_root.is_dir():
        raise GitHubPolicyError(f"worktree_path does not exist: {work_root}")

    try:
        work_top = Path(_git(work_root, "rev-parse", "--show-toplevel")).resolve()
    except GitHubInfrastructureError as exc:
        raise GitHubPolicyError(
            "worktree_path is not a Git worktree top-level directory."
        ) from exc
    if work_top != work_root:
        raise GitHubPolicyError(
            "worktree_path must be a Git worktree top-level directory."
        )

    try:
        parent_common = _git_common_dir(parent)
        work_common = _git_common_dir(work_root)
    except GitHubInfrastructureError as exc:
        raise GitHubPolicyError(
            "Unable to validate worktree ownership against the publication repository."
        ) from exc
    if parent_common != work_common:
        raise GitHubPolicyError(
            "worktree_path is not a worktree of the publication repository."
        )

    try:
        owned = _worktree_paths(parent)
    except GitHubInfrastructureError as exc:
        raise GitHubPolicyError(
            "Unable to list publication repository worktrees for ownership validation."
        ) from exc
    if work_root not in owned:
        raise GitHubPolicyError(
            "worktree_path is not listed as a worktree of the publication repository."
        )
    return work_root


def _compose_body(request: dict[str, Any], proof: dict[str, Any], changed_files: list[str]) -> str:
    body = request.get("body") or ""
    lines = []
    if body.strip():
        lines.append(body.rstrip())
        lines.append("")
    if request.get("issue_number") is not None:
        lines.append(f"Related issue: #{request['issue_number']}")
        if request.get("issue_url"):
            lines.append(f"Issue URL: {request['issue_url']}")
        lines.append("")
    lines.extend([
        "## Workbench evidence",
        f"- proof_reference: `{proof['path']}`",
        f"- terminal_outcome: `{proof['terminal_outcome']}`",
        f"- base_branch: `{request['base_branch']}`",
        f"- head_branch: `{request['head_branch']}`",
        "- changed_files:",
    ])
    for path in changed_files:
        lines.append(f"  - `{path}`")
    lines.extend([
        "",
        "This pull request was prepared by Linux AI Workbench P9.2.",
        "It is published as a draft for human review and is not merged automatically.",
    ])
    composed = "\n".join(lines) + "\n"
    return _bound_text(composed, MAX_PR_BODY_BYTES, "composed PR body")


def build_pr_preview(
    request: dict[str, Any],
    *,
    repository: Path,
    runner: Callable[..., ToolResult] | None = None,
) -> dict[str, Any]:
    request = validate_pr_request(request)
    repository = repository.resolve()
    work_root = _resolve_owned_worktree(repository, request.get("worktree_path"))

    resolved_repo = resolve_repository(work_root, explicit=None, runner=runner)
    if resolved_repo != request["repository"]:
        raise GitHubPolicyError(
            f"Repository identity mismatch: request {request['repository']} != live {resolved_repo}."
        )

    status = _status_short(work_root)
    if status:
        raise GitHubPolicyError(
            "DIRTY_REPOSITORY_BASELINE: PR publication requires a clean worktree."
        )

    base_commit = _branch_commit(work_root, request["base_branch"])
    head_commit = _branch_commit(work_root, request["head_branch"])
    if request.get("expected_head_commit") and request["expected_head_commit"] != head_commit:
        raise GitHubPolicyError(
            "expected_head_commit does not match the local head branch tip."
        )
    live_head = _git(work_root, "rev-parse", "HEAD")
    if FULL_SHA.fullmatch(live_head) is None:
        raise GitHubInfrastructureError("Unable to resolve local HEAD SHA.")
    _require_remote_head(work_root, request["head_branch"], head_commit)

    proof = _load_proof(request["proof_reference"], repository=work_root)
    if request.get("changed_files") is not None:
        changed_files = list(request["changed_files"])
        live = _changed_files(work_root, request["base_branch"], request["head_branch"])
        if changed_files != live:
            raise GitHubPolicyError(
                "changed_files does not match live git diff between base and head."
            )
    else:
        changed_files = _changed_files(work_root, request["base_branch"], request["head_branch"])
    diff_summary = _diff_summary(work_root, request["base_branch"], request["head_branch"])
    body = _compose_body(request, proof, changed_files)

    external_mutations = [
        {
            "tool": "gh",
            "argv": [
                "pr",
                "create",
                "--repo", request["repository"],
                "--base", request["base_branch"],
                "--head", request["head_branch"],
                "--title", request["title"],
                "--body", body,
                "--draft",
                "--json", PR_CREATE_JSON_FIELDS,
            ],
            "effect": "create_draft_pull_request",
            "merge": False,
            "auto_merge": False,
            "push": False,
            "commit": False,
        }
    ]
    confirmation_state = {
        "repository": request["repository"],
        "worktree_path": str(work_root),
        "base_branch": request["base_branch"],
        "head_branch": request["head_branch"],
        "base_commit": base_commit,
        "head_commit": head_commit,
        "live_head": live_head,
        "title": request["title"],
        "body": body,
        "draft": True,
        "changed_files": changed_files,
        "proof_reference": proof["path"],
        "proof_task_id": proof["task_id"],
        "proof_terminal_outcome": proof["terminal_outcome"],
        "issue_number": request.get("issue_number"),
        "issue_url": request.get("issue_url"),
    }
    confirmation_fingerprint = _digest(confirmation_state)
    preview = {
        "schema_version": SCHEMA_VERSION,
        "record_type": PR_PREVIEW_TYPE,
        "repository": request["repository"],
        "base_branch": request["base_branch"],
        "head_branch": request["head_branch"],
        "base_commit": base_commit,
        "head_commit": head_commit,
        "live_head": live_head,
        "title": request["title"],
        "body": body,
        "draft": True,
        "issue_number": request.get("issue_number"),
        "issue_url": request.get("issue_url"),
        "issue_linkage": (
            f"#{request['issue_number']}" if request.get("issue_number") is not None else None
        ),
        "changed_files": changed_files,
        "diff_summary": diff_summary,
        "proof_reference": proof["path"],
        "proof": proof,
        "worktree_path": str(work_root),
        "worktree_clean": True,
        "confirmation_fingerprint": confirmation_fingerprint,
        "external_mutations": external_mutations,
        "execution_policy": {
            "preview_only": True,
            "approval_required": True,
            "approval_granted": False,
            "auto_execute": False,
            "execution_performed": False,
            "merge": False,
            "auto_merge": False,
            "implicit_push": False,
            "commit": False,
        },
        "artifact_digest": "",
    }
    preview["artifact_digest"] = _digest(
        {key: value for key, value in preview.items() if key != "artifact_digest"}
    )
    return preview


def render_pr_preview(preview: dict[str, Any]) -> str:
    lines = [
        "== GitHub draft PR publish preview ==",
        f"repository={preview['repository']}",
        f"base_branch={preview['base_branch']}",
        f"head_branch={preview['head_branch']}",
        f"base_commit={preview['base_commit']}",
        f"head_commit={preview['head_commit']}",
        f"issue_linkage={preview['issue_linkage'] or 'none'}",
        f"title={preview['title']}",
        f"draft={str(preview['draft']).lower()}",
        f"proof_reference={preview['proof_reference']}",
        f"worktree_path={preview['worktree_path']}",
        f"worktree_clean={str(preview['worktree_clean']).lower()}",
        "changed_files:",
    ]
    for path in preview["changed_files"]:
        lines.append(f"  - {path}")
    lines.extend([
        "diff_summary:",
        preview["diff_summary"] or "(empty)",
        "bounded_body:",
        preview["body"].rstrip(),
        "external_mutations:",
    ])
    for index, mutation in enumerate(preview["external_mutations"], 1):
        lines.append(
            f"  [{index}] tool={mutation['tool']} effect={mutation['effect']} "
            f"merge={str(mutation['merge']).lower()} push={str(mutation['push']).lower()} "
            f"argv={mutation['argv']}"
        )
    lines.extend([
        f"preview_digest={preview['artifact_digest']}",
        "no GitHub mutation has occurred",
        "no merge, auto-merge, commit, or implicit push will be performed",
    ])
    return "\n".join(lines)


def _normalize_pr_result(payload: Any, *, repository: str) -> dict[str, Any]:
    """Structurally validate gh pr create success JSON against the expected repository."""
    if not isinstance(payload, dict):
        raise GitHubBridgeError("gh pr create returned malformed JSON object.")
    # Success shape is exactly the requested --json fields; reject extras that
    # could indicate an alternate unsupported response contract.
    allowed = {"url", "number"}
    keys = set(payload)
    if not allowed <= keys or not keys <= allowed:
        raise GitHubBridgeError(
            "gh pr create result must contain exactly url and number fields."
        )
    number = payload.get("number")
    url = payload.get("url")
    if type(number) is not int or isinstance(number, bool) or number < 1:
        raise GitHubBridgeError("gh pr create result missing valid number.")
    if not isinstance(url, str):
        raise GitHubBridgeError("gh pr create result missing valid url.")
    match = PR_URL_REF.fullmatch(url)
    if match is None:
        raise GitHubBridgeError(
            "gh pr create result URL must be https://github.com/<owner>/<repo>/pull/<n>."
        )
    url_repository = f"{match.group(1)}/{match.group(2)}"
    url_number = int(match.group(3))
    if url_repository != repository:
        raise GitHubBridgeError(
            f"gh pr create result URL repository {url_repository} "
            f"does not match expected {repository}."
        )
    if url_number != number:
        raise GitHubBridgeError(
            f"gh pr create result number {number} contradicts URL pull/{url_number}."
        )
    return {"number": number, "url": url}


def publish_pr(
    request: dict[str, Any],
    *,
    repository: Path,
    confirmation_reader: Callable[[], str],
    output: TextIO,
    runner: Callable[..., ToolResult] | None = None,
) -> tuple[dict[str, Any], int]:
    request = validate_pr_request(request)
    repository = repository.resolve()
    publish_id = request.get("publish_id") or _generated_id("pr")
    run_dir = repository / ".workbench" / "github-prs" / publish_id
    if run_dir.exists():
        raise GitHubBridgeError(f"Publish artifact directory already exists: {run_dir}")

    preview = build_pr_preview(request, repository=repository, runner=runner)
    print(render_pr_preview(preview), file=output)
    print("Publish this exact draft pull request? Type yes to continue: ", end="", file=output)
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
            "record_type": PR_RESULT_TYPE,
            "publish_id": publish_id,
            "confirmation_status": "rejected",
            "outcome": "USER_REJECTED",
            "exit_code": EXIT_TASK_FAILED,
            "preview": preview,
            "request": request,
            "pull_request": None,
            "mutation_performed": False,
            "artifact_digest": "",
        }
        record["artifact_digest"] = _digest(
            {key: value for key, value in record.items() if key != "artifact_digest"}
        )
        path = run_dir / "record.json"
        _atomic_json(path, record)
        _atomic_json(run_dir / "preview.json", preview)
        record["run_reference"] = str(path)
        return record, EXIT_TASK_FAILED

    # Affirmative confirmation is bound to the preview fingerprint. Re-run all
    # mutation-critical read-only checks before any gh pr create call.
    confirmation_fingerprint = preview.get("confirmation_fingerprint")
    if not isinstance(confirmation_fingerprint, str) or len(confirmation_fingerprint) != 64:
        raise GitHubBridgeError("Preview is missing a confirmation fingerprint.")

    revalidated = build_pr_preview(request, repository=repository, runner=runner)
    if (
        revalidated.get("confirmation_fingerprint") != confirmation_fingerprint
        or revalidated.get("artifact_digest") != preview.get("artifact_digest")
        or revalidated.get("external_mutations") != preview.get("external_mutations")
        or revalidated.get("head_commit") != preview.get("head_commit")
        or revalidated.get("base_commit") != preview.get("base_commit")
        or revalidated.get("live_head") != preview.get("live_head")
        or revalidated.get("repository") != preview.get("repository")
        or revalidated.get("worktree_path") != preview.get("worktree_path")
    ):
        raise GitHubPolicyError(
            "Mutation-critical state changed after confirmation; refusing GitHub mutation."
        )
    preview = revalidated

    # Mutation only after exact affirmative confirmation and revalidation.
    mutation = preview["external_mutations"][0]
    gh_argv = list(mutation["argv"])
    if "--draft" not in gh_argv:
        raise GitHubBridgeError("Internal PR argv lost required --draft flag.")
    if any(flag in gh_argv for flag in FORBIDDEN_PR_FLAGS):
        raise GitHubBridgeError("Internal PR argv contains forbidden flags.")

    pre_record = {
        "schema_version": SCHEMA_VERSION,
        "record_type": PR_RESULT_TYPE,
        "publish_id": publish_id,
        "confirmation_status": "approved",
        "outcome": "PUBLICATION_PENDING",
        "exit_code": EXIT_INFRASTRUCTURE,
        "preview": preview,
        "request": request,
        "pull_request": None,
        "mutation_performed": False,
        "confirmation_fingerprint": confirmation_fingerprint,
        "artifact_digest": "",
    }
    pre_record["artifact_digest"] = _digest(
        {key: value for key, value in pre_record.items() if key != "artifact_digest"}
    )
    _atomic_json(run_dir / "preview.json", preview)
    _atomic_json(run_dir / "record.json", pre_record)

    result = run_gh(gh_argv, cwd=Path(preview["worktree_path"]), runner=runner)
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        failure = {
            "schema_version": SCHEMA_VERSION,
            "record_type": PR_RESULT_TYPE,
            "publish_id": publish_id,
            "confirmation_status": "approved",
            "outcome": "MALFORMED_PR_RESULT",
            "exit_code": EXIT_INFRASTRUCTURE,
            "preview": preview,
            "request": request,
            "pull_request": None,
            "mutation_performed": True,
            "tool_classification": "malformed_output",
            "stdout_digest": hashlib.sha256(result.stdout.encode("utf-8")).hexdigest(),
            "stderr_digest": hashlib.sha256(result.stderr.encode("utf-8")).hexdigest(),
            "artifact_digest": "",
        }
        failure["artifact_digest"] = _digest(
            {key: value for key, value in failure.items() if key != "artifact_digest"}
        )
        path = run_dir / "record.json"
        _atomic_json(path, failure)
        failure["run_reference"] = str(path)
        raise GitHubInfrastructureError("gh pr create returned malformed JSON.") from exc

    try:
        pull_request = _normalize_pr_result(payload, repository=preview["repository"])
    except GitHubBridgeError as exc:
        failure = {
            "schema_version": SCHEMA_VERSION,
            "record_type": PR_RESULT_TYPE,
            "publish_id": publish_id,
            "confirmation_status": "approved",
            "outcome": "MALFORMED_PR_RESULT",
            "exit_code": EXIT_INFRASTRUCTURE,
            "preview": preview,
            "request": request,
            "pull_request": None,
            "mutation_performed": True,
            "tool_classification": "malformed_output",
            "message": str(exc),
            "artifact_digest": "",
        }
        failure["artifact_digest"] = _digest(
            {key: value for key, value in failure.items() if key != "artifact_digest"}
        )
        path = run_dir / "record.json"
        _atomic_json(path, failure)
        raise GitHubInfrastructureError(str(exc)) from exc
    record = {
        "schema_version": SCHEMA_VERSION,
        "record_type": PR_RESULT_TYPE,
        "publish_id": publish_id,
        "confirmation_status": "approved",
        "outcome": "DONE_SUCCESS",
        "exit_code": EXIT_SUCCESS,
        "preview": preview,
        "request": request,
        "pull_request": pull_request,
        "mutation_performed": True,
        "confirmation_fingerprint": confirmation_fingerprint,
        "artifact_digest": "",
    }
    record["artifact_digest"] = _digest(
        {key: value for key, value in record.items() if key != "artifact_digest"}
    )
    path = run_dir / "record.json"
    _atomic_json(path, record)
    record["run_reference"] = str(path)
    return record, EXIT_SUCCESS


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ai_github_bridge.py")
    sub = parser.add_subparsers(dest="command", required=True)

    issue_parser = sub.add_parser("issue", help="Read-only GitHub issue intake")
    issue_parser.add_argument("reference", help="Issue reference: #N, owner/repo#N, or issue URL")
    issue_parser.add_argument("--repository", help="Optional expected owner/name")
    issue_parser.add_argument("--json", action="store_true", help="Emit machine-readable JSON (default)")

    pr_parser = sub.add_parser("pr-publish", help="Preview and publish a draft PR")
    pr_parser.add_argument("request", help="PR publish request JSON path or -")

    args = parser.parse_args(argv)
    repository = Path.cwd().resolve()

    try:
        if args.command == "issue":
            issue = fetch_issue(
                args.reference,
                repository=repository,
                expected_repository=args.repository,
            )
            print(_canonical_bytes(issue).decode("utf-8"))
            return EXIT_SUCCESS

        request = validate_pr_request(_load_json(args.request))
        result, exit_code = publish_pr(
            request,
            repository=repository,
            confirmation_reader=_confirmation_reader(args.request == "-"),
            output=sys.stdout,
        )
        print(_canonical_bytes(result).decode("utf-8"))
        return exit_code
    except (GitHubBridgeError, json.JSONDecodeError, OSError, UnicodeError) as exc:
        print(
            json.dumps(
                {
                    "error_category": "invalid_input",
                    "failure_class": "local_validation",
                    "message": str(exc),
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return EXIT_INVALID_INPUT
    except GitHubPolicyError as exc:
        print(
            json.dumps(
                {
                    "error_category": "policy_stop",
                    "failure_class": "local_validation",
                    "message": str(exc),
                },
                sort_keys=True,
            ),
            file=sys.stderr,
        )
        return EXIT_POLICY_STOP
    except GitHubInfrastructureError as exc:
        message = str(exc)
        failure_class = "external_tool"
        if "not installed" in message.casefold():
            failure_class = "gh_missing"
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
