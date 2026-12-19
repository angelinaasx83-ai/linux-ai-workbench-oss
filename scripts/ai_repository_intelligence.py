#!/usr/bin/env python3
"""Deterministic symbol-aware repository map and read-only ask/plan modes."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

from ai_provider_gateway import (
    CAPABILITY_REPOSITORY_ANSWER,
    CAPABILITY_REPOSITORY_PLAN,
    DEFAULT_PROVIDER_ID,
    ProviderGateway,
    ProviderGatewayError,
    default_provider_gateway,
    make_provider_invocation,
)
from ai_relevant_context import build_package, serialize_package
from ai_task_runner import capture_repository_baseline


MAP_VERSION = 1
MAX_MAP_FILES = 80
MAX_MAP_SYMBOLS = 400
MAX_CONTEXT_FILES = 8
MAX_QUERY_CHARS = 2000
MAX_PRIOR_CONTEXT_CHARS = 12000
_TERM = re.compile(r"[A-Za-z_][A-Za-z0-9_.-]*")
_SHELL_FUNCTION = re.compile(r"^\s*(?:function\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*(?:\(\s*\))?\s*\{")
_SHELL_SOURCE = re.compile(r"^\s*(?:source|\.)\s+['\"]?([^'\"\s]+)")
_MARKDOWN_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*$")


class RepositoryIntelligenceError(ValueError):
    """Invalid query, repository data, or provider result."""


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(root), *args], text=True, capture_output=True, check=False
    )
    if result.returncode != 0:
        raise RepositoryIntelligenceError(f"Git inspection failed: {' '.join(args)}")
    return result.stdout


def _tracked_files(root: Path) -> list[str]:
    return sorted(
        path for path in _git(root, "ls-files", "-z").split("\0")
        if path
        and not path.startswith("docs/archive/")
        and not any(part.startswith(".") for part in Path(path).parts)
    )


def _python_symbols(path: str, text: str) -> tuple[list[dict[str, Any]], list[str]]:
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return [], []
    symbols: list[dict[str, Any]] = []
    imports: list[str] = []

    def visit(body: list[ast.stmt], prefix: str = "") -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                kind = "class" if isinstance(node, ast.ClassDef) else "function"
                if prefix and kind == "function":
                    kind = "method"
                name = f"{prefix}.{node.name}" if prefix else node.name
                symbols.append({"name": name, "kind": kind, "line": node.lineno})
                if isinstance(node, ast.ClassDef):
                    visit(node.body, name)
            elif isinstance(node, ast.Import):
                imports.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imports.append(node.module)

    visit(tree.body)
    return symbols, sorted(set(imports))


def _other_symbols(path: str, text: str) -> tuple[list[dict[str, Any]], list[str]]:
    symbols: list[dict[str, Any]] = []
    imports: list[str] = []
    for line_number, line in enumerate(text.splitlines(), 1):
        if path.endswith((".sh",)) or (line_number == 1 and "sh" in line):
            match = _SHELL_FUNCTION.match(line)
            if match:
                symbols.append({"name": match.group(1), "kind": "shell_function", "line": line_number})
            source = _SHELL_SOURCE.match(line)
            if source:
                imports.append(source.group(1))
        if path.endswith((".md", ".markdown")):
            heading = _MARKDOWN_HEADING.match(line)
            if heading:
                symbols.append({"name": heading.group(2), "kind": "heading", "line": line_number})
    return symbols, sorted(set(imports))


def _terms(query: str) -> list[str]:
    return sorted({term.casefold() for term in _TERM.findall(query) if len(term) > 1})


def _score(record: dict[str, Any], terms: list[str]) -> int:
    if not terms:
        return 0
    path = record["path"].casefold()
    symbol_names = " ".join(item["name"] for item in record["symbols"]).casefold()
    imports = " ".join(record["imports"]).casefold()
    score = 0
    for term in terms:
        if term == path or term == Path(path).name:
            score += 100
        elif term in path:
            score += 30
        if term in symbol_names:
            score += 50
        if term in imports:
            score += 15
    return score


def build_repository_map(root: Path, query: str = "") -> dict[str, Any]:
    root = root.expanduser().resolve()
    if len(query) > MAX_QUERY_CHARS:
        raise RepositoryIntelligenceError(f"Query exceeds {MAX_QUERY_CHARS} characters.")
    baseline = capture_repository_baseline(root)
    tracked = _tracked_files(root)
    executable = set(_git(root, "ls-files", "-s").splitlines())
    records: list[dict[str, Any]] = []
    module_by_name: dict[str, str] = {}
    for path in tracked:
        if path.endswith(".py"):
            module_by_name[Path(path).stem] = path
    for path in tracked:
        absolute = root / path
        try:
            text = absolute.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            text = ""
        if path.endswith(".py"):
            symbols, imports = _python_symbols(path, text)
        else:
            symbols, imports = _other_symbols(path, text)
        relationships = sorted(
            {module_by_name[name.split(".")[0]] for name in imports if name.split(".")[0] in module_by_name}
        )
        name = Path(path).name
        if name.startswith("test_") and name[5:] in {Path(item).name for item in tracked}:
            relationships.append(next(item for item in tracked if Path(item).name == name[5:]))
        if path.startswith("scripts/test_"):
            implementation = "scripts/" + name[5:]
            if implementation in tracked:
                relationships.append(implementation)
        records.append({
            "path": path,
            "language": "python" if path.endswith(".py") else "shell" if path.endswith(".sh") or path == "ai" else "markdown" if path.endswith(".md") else "text",
            "executable": any(line.startswith("100755 ") and line.endswith("\t" + path) for line in executable),
            "symbols": symbols,
            "imports": imports,
            "relationships": sorted(set(relationships)),
        })
    terms = _terms(query)
    for record in records:
        record["relevance_score"] = _score(record, terms)
    records.sort(key=lambda item: (-item["relevance_score"], item["path"]))
    selected: list[dict[str, Any]] = []
    symbol_count = 0
    for record in records[:MAX_MAP_FILES]:
        remaining = MAX_MAP_SYMBOLS - symbol_count
        record = {**record, "symbols": record["symbols"][:max(0, remaining)]}
        symbol_count += len(record["symbols"])
        selected.append(record)
    payload = {
        "schema_version": MAP_VERSION,
        "record_type": "symbol_aware_repository_map",
        "repository": {"root": str(root), "head": baseline["head"], "status_short": baseline["status_short"]},
        "query": query,
        "budgets": {"max_files": MAX_MAP_FILES, "max_symbols": MAX_MAP_SYMBOLS, "max_context_files": MAX_CONTEXT_FILES},
        "files": selected,
        "totals": {"tracked_files": len(tracked), "included_files": len(selected), "included_symbols": symbol_count},
    }
    payload["map_digest"] = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()
    return payload


def serialize_map(value: dict[str, Any]) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"


def render_map(value: dict[str, Any]) -> str:
    lines = [
        "Linux AI Workbench repository map",
        f"HEAD: {value['repository']['head']}",
        f"Query: {value['query'] or '(none)'}",
        f"Files: {value['totals']['included_files']}/{value['totals']['tracked_files']}",
        f"Symbols: {value['totals']['included_symbols']}",
    ]
    for record in value["files"]:
        if value["query"] and record["relevance_score"] == 0:
            continue
        names = ", ".join(f"{item['kind']} {item['name']}:{item['line']}" for item in record["symbols"][:8])
        lines.append(f"- {record['path']} [score={record['relevance_score']}]" + (f" — {names}" if names else ""))
    lines.append(f"Map digest: {value['map_digest']}")
    return "\n".join(lines)


def _schema(mode: str) -> dict[str, Any]:
    if mode == "ask":
        properties = {
            "answer": {"type": "string"},
            "evidence": {"type": "array", "items": {"type": "object", "properties": {"path": {"type": "string"}, "symbol": {"type": ["string", "null"]}, "explanation": {"type": "string"}}, "required": ["path", "symbol", "explanation"], "additionalProperties": False}},
            "inferences": {"type": "array", "items": {"type": "string"}},
        }
    else:
        properties = {name: {"type": "array", "items": {"type": "string"}} for name in ("target_files", "affected_tests", "steps", "acceptance_commands", "assumptions")}
        properties["summary"] = {"type": "string"}
    return {"type": "object", "properties": properties, "required": sorted(properties), "additionalProperties": False}


def _validate_result(mode: str, value: Any, root: Path) -> dict[str, Any]:
    expected = {"answer", "evidence", "inferences"} if mode == "ask" else {"summary", "target_files", "affected_tests", "steps", "acceptance_commands", "assumptions"}
    if not isinstance(value, dict) or set(value) != expected:
        raise RepositoryIntelligenceError(f"Provider returned malformed {mode} data.")
    if mode == "ask":
        if not isinstance(value["answer"], str) or not value["answer"].strip() or not isinstance(value["inferences"], list) or any(not isinstance(item, str) for item in value["inferences"]):
            raise RepositoryIntelligenceError("Provider returned malformed ask data.")
        if not isinstance(value["evidence"], list):
            raise RepositoryIntelligenceError("Provider returned malformed ask evidence.")
        tracked = set(_tracked_files(root))
        for item in value["evidence"]:
            if not isinstance(item, dict) or set(item) != {"path", "symbol", "explanation"}:
                raise RepositoryIntelligenceError("Provider returned malformed repository evidence.")
            if item.get("path") not in tracked:
                raise RepositoryIntelligenceError(
                    f"Provider cited an untracked repository path: {item.get('path')!r}."
                )
            if item.get("symbol") is not None and not isinstance(item.get("symbol"), str) or not isinstance(item.get("explanation"), str):
                raise RepositoryIntelligenceError("Provider returned malformed repository evidence fields.")
    else:
        if not isinstance(value["summary"], str) or not value["summary"].strip():
            raise RepositoryIntelligenceError("Provider returned malformed plan data.")
        for field in expected - {"summary"}:
            if not isinstance(value[field], list) or any(not isinstance(item, str) for item in value[field]):
                raise RepositoryIntelligenceError("Provider returned malformed plan data.")
    return value


def run_read_only(
    mode: str, text: str, root: Path, provider: str,
    gateway: ProviderGateway | None = None, *, prior_context: str = "",
) -> tuple[dict[str, Any], dict[str, Any]]:
    text = text.strip()
    if not text:
        raise RepositoryIntelligenceError(f"Repository {mode} input must not be empty.")
    root = root.resolve()
    if len(prior_context) > MAX_PRIOR_CONTEXT_CHARS:
        raise RepositoryIntelligenceError(
            f"Prior context exceeds {MAX_PRIOR_CONTEXT_CHARS} characters."
        )
    before = capture_repository_baseline(root)
    repository_map = build_repository_map(root, text)
    relevant = [item["path"] for item in repository_map["files"] if item["relevance_score"] > 0][:MAX_CONTEXT_FILES]
    if not relevant:
        relevant = [item["path"] for item in repository_map["files"][:MAX_CONTEXT_FILES]]
    package = build_package({"schema_version": 1, "record_type": "relevant_context_request", "repository_root": str(root), "seed_paths": relevant})
    capability = CAPABILITY_REPOSITORY_ANSWER if mode == "ask" else CAPABILITY_REPOSITORY_PLAN
    prompt = (
        f"Perform a read-only repository {mode}. Ground every claim in the supplied map and context. "
        "Return only JSON matching the schema. Clearly keep assumptions separate from facts.\n"
        f"USER INPUT:\n{text}\nREPOSITORY MAP:\n{serialize_map(repository_map)}"
        f"BOUNDED PRIOR SESSION CONTEXT:\n{prior_context or '(none)'}\n"
        f"RELEVANT CONTEXT:\n{serialize_package(package)}"
    )
    invocation = make_provider_invocation(provider_id=provider, requested_capability=capability, repository_root=root, prompt=prompt, output_schema=_schema(mode))
    response = (gateway or default_provider_gateway()).invoke(invocation)
    result = _validate_result(mode, response["proposal"], root)
    after = capture_repository_baseline(root)
    if before != after:
        raise RepositoryIntelligenceError("Repository changed during read-only provider operation.")
    return result, repository_map


def _render_result(mode: str, provider: str, text: str, result: dict[str, Any], repository_map: dict[str, Any]) -> str:
    lines = [f"Linux AI Workbench repository {mode}", f"Provider: {provider}", f"Input: {text}", f"Map digest: {repository_map['map_digest']}"]
    if mode == "ask":
        lines.extend(["", "Answer:", result["answer"], "", "Repository evidence:"])
        lines.extend(f"- {item['path']}" + (f":{item['symbol']}" if item["symbol"] else "") + f" — {item['explanation']}" for item in result["evidence"])
        if result["inferences"]:
            lines.extend(["", "Model inferences:", *[f"- {item}" for item in result["inferences"]]])
    else:
        lines.extend(["", "Plan summary:", result["summary"]])
        for title, field in (("Target files", "target_files"), ("Affected tests", "affected_tests"), ("Ordered steps", "steps"), ("Acceptance commands", "acceptance_commands"), ("Unresolved assumptions", "assumptions")):
            lines.extend(["", f"{title}:", *[f"- {item}" for item in result[field]]])
    lines.append("\nRead-only: no files were changed and no workflow was executed.")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("map", "ask", "plan"))
    parser.add_argument("text", nargs="?", default="")
    parser.add_argument("--provider", default=DEFAULT_PROVIDER_ID)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_intermixed_args(argv)
    root = Path.cwd()
    try:
        text = sys.stdin.read().strip() if args.text == "-" else args.text
        if args.mode == "map":
            value = build_repository_map(root, text)
            print(serialize_map(value), end="") if args.json else print(render_map(value))
        else:
            result, repository_map = run_read_only(args.mode, text, root, args.provider)
            print(_render_result(args.mode, args.provider, text, result, repository_map))
        return 0
    except (RepositoryIntelligenceError, ProviderGatewayError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
