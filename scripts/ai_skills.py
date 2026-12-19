#!/usr/bin/env python3
"""Strict checked-in skill resolver over canonical Workbench components."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, TextIO

from ai_agent_loop import _render_result as render_agent_result
from ai_agent_loop import run_goal
from ai_provider_gateway import DEFAULT_PROVIDER_ID, ProviderGateway, ProviderGatewayError
from ai_repository_intelligence import RepositoryIntelligenceError, _render_result, run_read_only


SCHEMA_VERSION = 1
SKILL_ID = re.compile(r"^[a-z][a-z0-9-]*$")
PARAMETER = re.compile(r"^[a-z][a-z0-9_]*$")
SUBSTITUTION = re.compile(r"\$\{([a-z][a-z0-9_]*)\}")
MODES = {"ask", "plan", "verify", "agent"}
CAPABILITIES = {"ask": "repository_answer", "plan": "repository_plan", "agent": "bounded_workflow_proposal"}
FIELDS = {
    "schema_version", "record_type", "skill_id", "title", "description", "mode",
    "parameters", "required_tracked_files", "action", "provider_capability",
    "verification_commands", "stop_on_failure", "confirmation_required",
    "allows_instruction", "expected_output", "tags", "example",
}
PARAMETER_FIELDS = {"name", "required", "description", "example"}


class SkillError(ValueError):
    """A skill definition or invocation failed closed."""


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _tracked(root: Path) -> set[str]:
    result = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], text=True, capture_output=True, check=False)
    if result.returncode != 0:
        raise SkillError("Skill commands require a Git repository.")
    return {item for item in result.stdout.split("\0") if item}


def validate_skill(value: Any, source: str = "skill") -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != FIELDS:
        raise SkillError(f"Malformed {source}: expected the exact skill schema.")
    if type(value["schema_version"]) is not int or value["schema_version"] != SCHEMA_VERSION:
        raise SkillError(f"Unsupported {source} schema version.")
    if value["record_type"] != "repository_skill":
        raise SkillError(f"Unsupported {source} record type.")
    if not isinstance(value["skill_id"], str) or SKILL_ID.fullmatch(value["skill_id"]) is None:
        raise SkillError(f"Malformed {source} skill_id.")
    for field in ("title", "description", "action", "expected_output", "example"):
        if not isinstance(value[field], str) or not value[field].strip():
            raise SkillError(f"Malformed {source} {field}.")
    mode = value["mode"]
    if mode not in MODES:
        raise SkillError(f"Unsupported {source} mode.")
    if type(value["stop_on_failure"]) is not bool or type(value["confirmation_required"]) is not bool or type(value["allows_instruction"]) is not bool:
        raise SkillError(f"Malformed {source} boolean field.")
    if value["confirmation_required"] is not (mode == "agent"):
        raise SkillError(f"{source} confirmation requirement conflicts with its mode.")
    expected_capability = CAPABILITIES.get(mode)
    if value["provider_capability"] != expected_capability:
        raise SkillError(f"Unsupported {source} provider capability.")
    parameters = value["parameters"]
    if not isinstance(parameters, list):
        raise SkillError(f"Malformed {source} parameters.")
    names: list[str] = []
    for parameter in parameters:
        if not isinstance(parameter, dict) or set(parameter) != PARAMETER_FIELDS:
            raise SkillError(f"Malformed {source} parameter.")
        name = parameter["name"]
        if not isinstance(name, str) or PARAMETER.fullmatch(name) is None or name in names:
            raise SkillError(f"Malformed or duplicate {source} parameter name.")
        if type(parameter["required"]) is not bool or not all(isinstance(parameter[item], str) for item in ("description", "example")):
            raise SkillError(f"Malformed {source} parameter fields.")
        names.append(name)
    for field in ("required_tracked_files", "tags"):
        if not isinstance(value[field], list) or any(not isinstance(item, str) or not item for item in value[field]):
            raise SkillError(f"Malformed {source} {field}.")
    commands = value["verification_commands"]
    if not isinstance(commands, list) or any(not isinstance(command, list) or not command or any(not isinstance(item, str) or not item for item in command) for command in commands):
        raise SkillError(f"Malformed {source} verification argv.")
    if mode == "verify" and not commands or mode != "verify" and commands:
        raise SkillError(f"{source} verification argv conflicts with its mode.")
    used = set(SUBSTITUTION.findall(_canonical(value)))
    if not used.issubset(names):
        raise SkillError(f"Unresolved or undeclared substitution in {source}.")
    return value


def discover_skills(root: Path) -> list[dict[str, Any]]:
    root = root.resolve()
    tracked = _tracked(root)
    prefix = ".ai/skills/"
    paths = sorted(path for path in tracked if path.startswith(prefix) and path.endswith("/skill.json"))
    skills: list[dict[str, Any]] = []
    ids: set[str] = set()
    for path in paths:
        try:
            value = json.loads((root / path).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise SkillError(f"Unable to load checked-in skill {path}.") from exc
        skill = validate_skill(value, path)
        if skill["skill_id"] in ids:
            raise SkillError(f"Duplicate skill ID: {skill['skill_id']}.")
        if path != f".ai/skills/{skill['skill_id']}/skill.json":
            raise SkillError(f"Skill ID and checked-in path disagree: {path}.")
        ids.add(skill["skill_id"])
        skills.append(skill)
    return sorted(skills, key=lambda item: item["skill_id"])


def lookup_skill(root: Path, skill_id: str) -> dict[str, Any]:
    for skill in discover_skills(root):
        if skill["skill_id"] == skill_id:
            return skill
    raise SkillError(f"Unknown skill ID: {skill_id}.")


def parse_settings(items: list[str]) -> dict[str, str]:
    values: dict[str, str] = {}
    for item in items:
        if "=" not in item:
            raise SkillError("Skill parameters must use key=value.")
        key, value = item.split("=", 1)
        if PARAMETER.fullmatch(key) is None or not value:
            raise SkillError("Skill parameters require a valid name and non-empty string value.")
        if key in values:
            raise SkillError(f"Duplicate skill parameter: {key}.")
        values[key] = value
    return values


def resolve_skill(skill: dict[str, Any], settings: dict[str, str], instruction: str = "") -> dict[str, Any]:
    declared = {item["name"]: item for item in skill["parameters"]}
    unknown = sorted(set(settings) - set(declared))
    if unknown:
        raise SkillError("Unknown skill parameter: " + ", ".join(unknown) + ".")
    missing = sorted(name for name, item in declared.items() if item["required"] and name not in settings)
    if missing:
        raise SkillError("Missing required skill parameter: " + ", ".join(missing) + ".")
    if instruction and not skill["allows_instruction"]:
        raise SkillError("This skill does not accept an additional instruction.")
    def substitute(value: Any) -> Any:
        if isinstance(value, str):
            result = SUBSTITUTION.sub(lambda match: settings.get(match.group(1), match.group(0)), value)
            if SUBSTITUTION.search(result):
                raise SkillError("Unresolved skill parameter substitution.")
            return result
        if isinstance(value, list):
            return [substitute(item) for item in value]
        if isinstance(value, dict):
            return {key: substitute(item) for key, item in value.items()}
        return value
    resolved = substitute(skill)
    if instruction:
        resolved["action"] = resolved["action"].rstrip() + " " + instruction.strip()
    return resolved


def _validate_required_files(root: Path, skill: dict[str, Any]) -> None:
    tracked = _tracked(root)
    missing = [path for path in skill["required_tracked_files"] if path not in tracked]
    if missing:
        raise SkillError("Required tracked file is missing: " + ", ".join(missing) + ".")


def render_list(skills: list[dict[str, Any]]) -> str:
    lines = ["Linux AI Workbench repository skills"]
    for skill in skills:
        required = [item["name"] for item in skill["parameters"] if item["required"]]
        lines.append(f"- {skill['skill_id']} | {skill['mode']} | {skill['title']} | required={','.join(required) or '-'} | {skill['description']}")
    return "\n".join(lines)


def render_show(skill: dict[str, Any]) -> str:
    required = [item["name"] for item in skill["parameters"] if item["required"]]
    files = ", ".join(skill["required_tracked_files"]) or "resolved from repository context"
    commands = [" ".join(command) for command in skill["verification_commands"]] or ["none"]
    return "\n".join([
        "Repository skill", f"ID: {skill['skill_id']}", f"Title: {skill['title']}",
        f"Mode: {skill['mode']}", f"Description: {skill['description']}",
        f"Required parameters: {', '.join(required) or 'none'}", f"Files/context: {files}",
        f"Action: {skill['action']}", f"Provider invoked: {'yes' if skill['provider_capability'] else 'no'}",
        f"Repository mutation possible: {'yes' if skill['mode'] == 'agent' else 'no'}",
        f"Confirmation required: {'yes' if skill['confirmation_required'] else 'no'}",
        "Acceptance/verification commands: " + "; ".join(commands), f"Expected output: {skill['expected_output']}",
        f"Example: {skill['example']}",
    ])


def run_skill(
    root: Path, skill_id: str, settings: dict[str, str], instruction: str,
    provider: str, output: TextIO, confirmation_reader: Callable[[], str],
    gateway: ProviderGateway | None = None,
) -> tuple[dict[str, Any], int]:
    resolved = resolve_skill(lookup_skill(root, skill_id), settings, instruction)
    _validate_required_files(root, resolved)
    print("== Resolved skill ==", file=output)
    print(render_show(resolved), file=output)
    mode = resolved["mode"]
    if mode in {"ask", "plan"}:
        result, repository_map = run_read_only(mode, resolved["action"], root, provider, gateway)
        print(_render_result(mode, provider, resolved["action"], result, repository_map), file=output)
        return {"mode": mode, "provider": provider, "result": result, "execution_performed": False}, 0
    if mode == "verify":
        records = []
        overall = True
        for argv in resolved["verification_commands"]:
            completed = subprocess.run(argv, cwd=root, text=True, capture_output=True, check=False, shell=False)
            record = {"argv": argv, "exit_code": completed.returncode, "stdout": completed.stdout, "stderr": completed.stderr}
            records.append(record)
            print(f"VERIFY {'PASS' if completed.returncode == 0 else 'FAIL'}: {' '.join(argv)} (exit={completed.returncode})", file=output)
            if completed.stdout.strip():
                print(completed.stdout.rstrip(), file=output)
            if completed.stderr.strip():
                print(completed.stderr.rstrip(), file=output)
            overall = overall and completed.returncode == 0
            if completed.returncode != 0 and resolved["stop_on_failure"]:
                break
        print(f"Verification result: {'PASS' if overall else 'FAIL'}", file=output)
        return {"mode": mode, "commands": records, "success": overall, "execution_performed": True}, 0 if overall else 1
    result, exit_code = run_goal(
        resolved["action"], repository=root, provider=provider,
        confirmation_reader=confirmation_reader, output=output, gateway=gateway,
    )
    print(render_agent_result(result), file=output)
    return {"mode": mode, "provider": provider, "result": result, "execution_performed": result["confirmation_granted"]}, exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=("list", "show", "run"))
    parser.add_argument("skill_id", nargs="?")
    parser.add_argument("instruction", nargs="?")
    parser.add_argument("--set", dest="settings", action="append", default=[])
    parser.add_argument("--provider", default=DEFAULT_PROVIDER_ID)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_intermixed_args(argv)
    root = Path.cwd().resolve()
    try:
        if args.command == "list":
            if args.skill_id is not None or args.instruction is not None:
                raise SkillError("skill list accepts no positional arguments.")
            skills = discover_skills(root)
            print(_canonical(skills) if args.json else render_list(skills))
        elif args.command == "show":
            if args.skill_id is None or args.instruction is not None:
                raise SkillError("skill show requires one skill ID.")
            skill = lookup_skill(root, args.skill_id)
            print(_canonical(skill) if args.json else render_show(skill))
        else:
            if args.skill_id is None:
                raise SkillError("skill run requires one skill ID.")
            instruction = sys.stdin.read().strip() if args.instruction == "-" else (args.instruction or "")
            _, exit_code = run_skill(root, args.skill_id, parse_settings(args.settings), instruction, args.provider, sys.stdout, sys.stdin.readline)
            return exit_code
        return 0
    except (SkillError, RepositoryIntelligenceError, ProviderGatewayError, ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
