#!/usr/bin/env python3
"""Build a deterministic, bounded, read-only relevant-context package."""

from __future__ import annotations

import argparse
import fnmatch
import json
import math
import os
import stat
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any

from ai_task_runner import (
    RepositoryBaselineError,
    RepositoryIdentityError,
    capture_repository_baseline,
)


SCHEMA_VERSION = 1
REQUEST_TYPE = "relevant_context_request"
PACKAGE_TYPE = "relevant_context_package"
BUDGETS = {
    "max_seed_paths": 8,
    "max_discovered_candidates": 1000,
    "max_original_bytes_per_file": 65536,
    "max_included_files": 8,
    "max_included_bytes": 131072,
    "max_included_lines": 2000,
    "max_included_characters": 32000,
    "max_estimated_tokens": 8000,
    "max_read_bytes_per_candidate": 1048576,
    "max_read_bytes_total": 4194304,
    "max_source_lines_inspected": 16000,
    "max_path_bytes": 240,
}
DENY_GLOBS = (
    ".env*", "*credential*", "*secret*", "*token*", "id_rsa*",
    "id_ed25519*", "*.pem", "*.key", "*.p12", "*.pfx", "*.kdbx",
    "netrc", "credentials",
)


class ContextInputError(RuntimeError):
    """Malformed, unsafe, or corrupt request/candidate data (exit 2)."""


class ContextPolicyStop(RuntimeError):
    """Repository identity, discovery, or drift STOP (exit 3)."""


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ContextInputError(f"duplicate JSON field: {key}")
        result[key] = value
    return result


def load_request(source_name: str) -> dict[str, Any]:
    try:
        if source_name == "-":
            text = sys.stdin.read()
        else:
            text = Path(source_name).read_text(encoding="utf-8")
        value = json.loads(text, object_pairs_hook=_json_object)
    except ContextInputError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ContextInputError(f"unable to load canonical request JSON: {exc}") from exc
    if not isinstance(value, dict):
        raise ContextInputError("request must be one JSON object")
    return validate_request(value)


def _validate_path(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise ContextInputError("each seed path must be a non-empty string")
    if "\0" in value or "\\" in value or value.startswith("/"):
        raise ContextInputError(f"unsafe seed path: {value!r}")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ContextInputError(f"non-canonical seed path: {value!r}")
    if PurePosixPath(value).as_posix() != value:
        raise ContextInputError(f"non-canonical seed path: {value!r}")
    if len(value.encode("utf-8")) > BUDGETS["max_path_bytes"]:
        raise ContextInputError(f"seed path exceeds {BUDGETS['max_path_bytes']} UTF-8 bytes")
    return value


def validate_request(value: dict[str, Any]) -> dict[str, Any]:
    expected = {"schema_version", "record_type", "repository_root", "seed_paths"}
    if set(value) != expected:
        raise ContextInputError(
            "request fields must be exactly: " + ", ".join(sorted(expected))
        )
    if value["schema_version"] != SCHEMA_VERSION or isinstance(value["schema_version"], bool):
        raise ContextInputError("schema_version must equal 1")
    if value["record_type"] != REQUEST_TYPE:
        raise ContextInputError(f"record_type must equal {REQUEST_TYPE!r}")
    root = value["repository_root"]
    if not isinstance(root, str) or not root or not Path(root).is_absolute():
        raise ContextInputError("repository_root must be an absolute path")
    seeds = value["seed_paths"]
    if not isinstance(seeds, list) or not 1 <= len(seeds) <= BUDGETS["max_seed_paths"]:
        raise ContextInputError("seed_paths must contain 1-8 paths")
    canonical = [_validate_path(item) for item in seeds]
    if len(set(canonical)) != len(canonical):
        raise ContextInputError("seed_paths must be unique")
    folded = [item.casefold() for item in canonical]
    if len(set(folded)) != len(folded):
        raise ContextInputError("seed_paths contain a case-fold collision")
    return {
        "schema_version": SCHEMA_VERSION,
        "record_type": REQUEST_TYPE,
        "repository_root": root,
        "seed_paths": canonical,
    }


def _git(root: Path, *args: str) -> bytes:
    completed = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, check=False
    )
    if completed.returncode != 0:
        raise ContextPolicyStop(f"Git command failed: git {' '.join(args)}")
    return completed.stdout


def _denied(path: str) -> bool:
    parts = path.split("/")
    if any(part.startswith(".") for part in parts):
        return True
    lower_names = [part.casefold() for part in parts]
    return any(
        fnmatch.fnmatchcase(name, pattern) for name in lower_names for pattern in DENY_GLOBS
    )


def _ensure_safe_existing_path(root: Path, relative: str) -> Path:
    current = root
    for component in relative.split("/"):
        current = current / component
        try:
            mode = current.lstat().st_mode
        except OSError as exc:
            raise ContextInputError(f"seed does not exist: {relative}") from exc
        if stat.S_ISLNK(mode):
            raise ContextInputError(f"symlink seed/component is forbidden: {relative}")
    try:
        current.resolve().relative_to(root)
    except (OSError, ValueError) as exc:
        raise ContextInputError(f"seed escapes repository: {relative}") from exc
    return current


def _nested_git_root(root: Path, seed: Path) -> bool:
    directories = [seed] if seed.is_dir() else list(seed.parents)
    for directory in directories:
        if directory == root:
            continue
        if root not in directory.parents:
            continue
        if (directory / ".git").exists():
            return True
    return False


def _status_map(root: Path, paths: list[str], tracked: set[str]) -> dict[str, str]:
    result = {path: ("tracked" if path in tracked else "??") for path in paths}
    raw = _git(root, "status", "--short", "-z", "--untracked-files=all", "--", *paths)
    fields = raw.decode("utf-8", errors="strict").split("\0")
    index = 0
    while index < len(fields) and fields[index]:
        record = fields[index]
        shown = record[3:]
        status = record[:2]
        if status[0] in ("R", "C"):
            index += 1
        if shown in result:
            result[shown] = status
        index += 1
    return result


def _line_count(text: str) -> int:
    return len(text.splitlines())


def _truncate(text: str, byte_limit: int, line_limit: int, char_limit: int) -> str:
    if byte_limit <= 0 or line_limit <= 0 or char_limit <= 0:
        return ""
    output: list[str] = []
    used_bytes = used_lines = used_chars = 0
    for line in text.splitlines(keepends=True):
        line_bytes = len(line.encode("utf-8"))
        line_chars = len(line)
        if used_bytes + line_bytes > byte_limit or used_chars + line_chars > char_limit:
            break
        output.append(line)
        used_bytes += line_bytes
        used_chars += line_chars
        used_lines += 1
        if used_lines >= line_limit:
            break
    return "".join(output)


def build_package(request: dict[str, Any]) -> dict[str, Any]:
    request = validate_request(request)
    declared = Path(request["repository_root"])
    try:
        baseline = capture_repository_baseline(declared)
    except (RepositoryIdentityError, RepositoryBaselineError) as exc:
        raise ContextPolicyStop(str(exc)) from exc
    root = Path(baseline["repository_root"])
    if str(root) != request["repository_root"]:
        raise ContextPolicyStop("repository_root must be the canonical exact Git root")
    branch = _git(root, "branch", "--show-current").decode("utf-8").strip()

    tracked_raw = _git(root, "ls-files", "--cached", "-z")
    eligible_raw = _git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z")
    try:
        tracked = set(filter(None, tracked_raw.decode("utf-8").split("\0")))
        eligible = set(filter(None, eligible_raw.decode("utf-8").split("\0")))
    except UnicodeError as exc:
        raise ContextPolicyStop("Git returned a non-UTF-8 path") from exc
    eligible = {path for path in eligible if (root / path).is_file() or (root / path).is_symlink()}
    if len(eligible) > BUDGETS["max_discovered_candidates"]:
        raise ContextPolicyStop("discovered candidate hard bound exceeded")
    folded: dict[str, str] = {}
    for path in eligible:
        prior = folded.setdefault(path.casefold(), path)
        if prior != path:
            raise ContextInputError(f"ambiguous case-fold paths: {prior}, {path}")

    selected: dict[str, str] = {}
    seed_selected: set[str] = set()
    for seed in request["seed_paths"]:
        if _denied(seed):
            raise ContextInputError(f"denied seed path: {seed}")
        seed_path = _ensure_safe_existing_path(root, seed)
        if _nested_git_root(root, seed_path):
            raise ContextPolicyStop(f"nested Git root encountered: {seed}")
        matches = sorted([
            path for path in eligible
            if path == seed or (seed_path.is_dir() and path.startswith(seed + "/"))
        ], key=lambda item: item.encode("utf-8"))
        if seed_path.is_file() and seed not in eligible:
            raise ContextInputError(f"seed is not an eligible tracked/untracked file: {seed}")
        for path in matches:
            selected.setdefault(path, "seed")
            seed_selected.add(path)

    excluded: list[dict[str, Any]] = []
    for path in sorted(seed_selected, key=lambda item: item.encode("utf-8")):
        if not path.endswith(".py"):
            continue
        posix = PurePosixPath(path)
        stem = posix.stem
        choices = [
            str(posix.with_name(f"test_{stem}.py")),
            str(posix.with_name(f"{stem}_test.py")),
            f"tests/test_{stem}.py",
            f"scripts/test_{stem}.py",
        ]
        for companion in choices:
            if companion not in tracked:
                continue
            candidate = root / companion
            if candidate.is_symlink() or not candidate.is_file():
                continue
            if _denied(companion):
                excluded.append({"path": companion, "source": "companion_test", "reason": "denied_path"})
            else:
                selected.setdefault(companion, "companion_test")
            break

    # Preserve the caller's explicit seed priority.  Approved task targets are
    # supplied first by the task context compiler and must not lose their
    # content budget to later, merely relevant, goal-derived seeds.
    ordered = list(selected.items())
    statuses = _status_map(root, [path for path, _ in ordered], tracked)
    included: list[dict[str, Any]] = []
    truncated: list[dict[str, Any]] = []
    total_read = inspected_lines = 0
    totals = {"original_bytes": 0, "original_lines": 0, "original_characters": 0,
              "included_bytes": 0, "included_lines": 0, "included_characters": 0,
              "estimated_tokens": 0}

    for path, source in ordered:
        _validate_path(path)
        if _denied(path):
            excluded.append({"path": path, "source": source, "reason": "denied_path"})
            continue
        candidate = root / path
        if candidate.is_symlink():
            if source == "seed":
                raise ContextInputError(f"symlink seed is forbidden: {path}")
            excluded.append({"path": path, "source": source, "reason": "symlink"})
            continue
        try:
            with candidate.open("rb") as source_file:
                size = os.fstat(source_file.fileno()).st_size
                if size > BUDGETS["max_read_bytes_per_candidate"]:
                    raise ContextPolicyStop(f"per-candidate read hard bound exceeded: {path}")
                if total_read + size > BUDGETS["max_read_bytes_total"]:
                    raise ContextPolicyStop("total read hard bound exceeded")
                data = source_file.read(size)
                if len(data) != size:
                    raise ContextPolicyStop(f"candidate changed during read: {path}")
        except OSError as exc:
            raise ContextPolicyStop(f"candidate became unreadable: {path}") from exc
        total_read += len(data)
        if b"\0" in data:
            if source == "seed":
                raise ContextInputError(f"binary seed is forbidden: {path}")
            excluded.append({"path": path, "source": source, "reason": "binary"})
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeError as exc:
            if source == "seed":
                raise ContextInputError(f"non-UTF-8 seed is forbidden: {path}") from exc
            excluded.append({"path": path, "source": source, "reason": "non_utf8"})
            continue
        original_lines = _line_count(text)
        inspected_lines += original_lines
        if inspected_lines > BUDGETS["max_source_lines_inspected"]:
            raise ContextPolicyStop("source-lines-inspected hard bound exceeded")
        totals["original_bytes"] += len(data)
        totals["original_lines"] += original_lines
        totals["original_characters"] += len(text)
        if len(included) >= BUDGETS["max_included_files"]:
            excluded.append({"path": path, "source": source, "reason": "file_count_budget"})
            continue
        byte_limit = min(
            BUDGETS["max_original_bytes_per_file"],
            BUDGETS["max_included_bytes"] - totals["included_bytes"],
        )
        line_limit = BUDGETS["max_included_lines"] - totals["included_lines"]
        char_limit = min(
            BUDGETS["max_included_characters"] - totals["included_characters"],
            BUDGETS["max_estimated_tokens"] * 4 - totals["included_characters"],
        )
        content = _truncate(text, byte_limit, line_limit, char_limit)
        if not content and text:
            excluded.append({"path": path, "source": source, "reason": "budget_exhausted"})
            continue
        included_bytes = len(content.encode("utf-8"))
        included_lines = _line_count(content)
        was_truncated = content != text
        item = {
            "path": path, "source": source, "git_state": statuses[path], "content": content,
            "original_bytes": len(data), "included_bytes": included_bytes,
            "original_lines": original_lines, "included_lines": included_lines,
            "original_characters": len(text), "included_characters": len(content),
            "estimated_tokens": math.ceil(len(content) / 4), "truncated": was_truncated,
        }
        included.append(item)
        totals["included_bytes"] += included_bytes
        totals["included_lines"] += included_lines
        totals["included_characters"] += len(content)
        totals["estimated_tokens"] = math.ceil(totals["included_characters"] / 4)
        if was_truncated:
            truncated.append({
                "path": path, "source": source,
                "omitted_bytes": len(data) - included_bytes,
                "omitted_lines": original_lines - included_lines,
                "omitted_characters": len(text) - len(content),
                "reason": "soft_budget",
            })

    try:
        after = capture_repository_baseline(root)
    except (RepositoryIdentityError, RepositoryBaselineError) as exc:
        raise ContextPolicyStop(str(exc)) from exc
    after_branch = _git(root, "branch", "--show-current").decode("utf-8").strip()
    if (after["head"] != baseline["head"] or
            after["status_short"] != baseline["status_short"] or
            after_branch != branch):
        raise ContextPolicyStop("repository drift detected during collection")
    excluded.sort(key=lambda item: item["path"].encode("utf-8"))
    truncated.sort(key=lambda item: item["path"].encode("utf-8"))
    totals.update({
        "candidate_count": len(included) + len(excluded), "included_count": len(included),
        "excluded_count": len(excluded), "truncated_count": len(truncated),
    })
    return {
        "schema_version": SCHEMA_VERSION, "record_type": PACKAGE_TYPE,
        "repository": {"root": str(root), "head": baseline["head"], "branch": branch,
                       "status_short": baseline["status_short"]},
        "request": request, "budgets": dict(BUDGETS), "included": included,
        "excluded": excluded, "truncated": truncated, "totals": totals,
    }


def serialize_package(package: dict[str, Any]) -> str:
    return json.dumps(package, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("source")
    try:
        args = parser.parse_args(argv)
        print(serialize_package(build_package(load_request(args.source))), end="")
        return 0
    except ContextInputError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    except ContextPolicyStop as exc:
        print(f"STOP: {exc}", file=sys.stderr)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
