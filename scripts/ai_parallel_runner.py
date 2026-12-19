#!/usr/bin/env python3
"""Plan and concurrently execute 2-3 canonical workflows in linked worktrees."""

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
from typing import Any, Callable, TextIO

from ai_agent_runner import plan_agent_request
from ai_agent_loop import _command_referenced_paths, _context_package, _tracked_seed_paths
from ai_proposal_approval import build_preview
from ai_provider_gateway import ProviderContractError, ProviderGatewayError
from ai_relevant_context import serialize_package
from ai_task_runner import RepositoryBaselineError, TaskSpecContractError, capture_repository_baseline
from ai_workflow_runner import WorkflowContractError


EXIT_SUCCESS = 0
EXIT_TASK_FAILED = 1
EXIT_INVALID_INPUT = 2
EXIT_POLICY_STOP = 3
EXIT_INFRASTRUCTURE = 4
RECORD_TYPE = "isolated_parallel_run_request"
RESULT_TYPE = "isolated_parallel_run_record"
SAFE_ID = re.compile(r"\A[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")


class ParallelContractError(ValueError):
    """The parallel request does not satisfy its strict contract."""


class ParallelInfrastructureError(RuntimeError):
    """Git worktree or child-process infrastructure failed."""


def _canonical_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical_bytes(value)).hexdigest()


def _atomic_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_bytes(_canonical_bytes(value) + b"\n")
    os.replace(temporary, path)


def _atomic_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(value, encoding="utf-8")
    os.replace(temporary, path)


def _exact_keys(value: dict[str, Any], allowed: set[str], required: set[str], context: str) -> None:
    if not required <= set(value) or not set(value) <= allowed:
        raise ParallelContractError(
            f"{context} must contain required fields {sorted(required)} and only optional fields {sorted(allowed - required)}."
        )


def validate_request(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ParallelContractError("Parallel request JSON top level must be an object.")
    value = dict(value)
    _exact_keys(value, {"schema_version", "record_type", "run_id", "tasks"},
                {"schema_version", "record_type", "tasks"}, "Parallel request")
    if value["schema_version"] != 1 or type(value["schema_version"]) is not int:
        raise ParallelContractError("Unsupported parallel request schema_version.")
    if value["record_type"] != RECORD_TYPE:
        raise ParallelContractError("Unsupported parallel request record_type.")
    run_id = value.get("run_id")
    if run_id is not None and (
        not isinstance(run_id, str) or not SAFE_ID.fullmatch(run_id) or run_id in {".", ".."}
    ):
        raise ParallelContractError("run_id must be safe for branch and path use.")
    tasks = value["tasks"]
    if not isinstance(tasks, list) or not 2 <= len(tasks) <= 3:
        raise ParallelContractError("Parallel request must contain exactly 2 or 3 tasks.")
    identifiers: set[str] = set()
    normalized = []
    for index, task in enumerate(tasks, 1):
        if not isinstance(task, dict):
            raise ParallelContractError(f"Task {index} must be an object.")
        _exact_keys(task, {"task_id", "provider", "goal"},
                    {"task_id", "provider", "goal"}, f"Task {index}")
        task_id = task["task_id"]
        if not isinstance(task_id, str) or not SAFE_ID.fullmatch(task_id):
            raise ParallelContractError(f"Task {index} task_id must be safe for branch and path use.")
        if task_id in identifiers:
            raise ParallelContractError("Parallel task_id values must be unique.")
        for field in ("provider", "goal"):
            if not isinstance(task[field], str) or not task[field].strip():
                raise ParallelContractError(f"Task {index} {field} must be a non-empty string.")
        identifiers.add(task_id)
        normalized.append(dict(task))
    value["tasks"] = normalized
    return value


def load_request(path_value: str) -> dict[str, Any]:
    def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, item in pairs:
            if key in result:
                raise ParallelContractError(f"Duplicate JSON field is not allowed: {key}.")
            result[key] = item
        return result
    if path_value == "-":
        text = sys.stdin.read()
        if not text.strip():
            raise ParallelContractError("Parallel request stdin input must not be empty.")
        return validate_request(json.loads(text, object_pairs_hook=reject_duplicates))
    with Path(path_value).expanduser().resolve().open(encoding="utf-8") as source:
        return validate_request(json.load(source, object_pairs_hook=reject_duplicates))


def _confirmation_reader(request_from_stdin: bool) -> Callable[[], str]:
    if request_from_stdin and not sys.stdin.isatty():
        try:
            terminal = open("/dev/tty", "r", encoding="utf-8")
        except OSError:
            return sys.stdin.readline
        return terminal.readline
    return sys.stdin.readline


def _git(repository: Path, *arguments: str) -> str:
    result = subprocess.run(["git", *arguments], cwd=repository, text=True,
                            capture_output=True, check=False)
    if result.returncode:
        raise ParallelInfrastructureError(result.stderr.strip() or f"git {' '.join(arguments)} failed")
    return result.stdout.strip()


def _named_branch(repository: Path) -> str:
    result = subprocess.run(["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
                            cwd=repository, text=True, capture_output=True, check=False)
    if result.returncode or not result.stdout.strip():
        raise RepositoryBaselineError("Current repository branch must be named.")
    return result.stdout.strip()


def _generated_run_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"parallel-{stamp}-{secrets.token_hex(4)}"


def _prepare_layout(repository: Path, request: dict[str, Any], base_head: str) -> tuple[str, Path, list[dict[str, Any]]]:
    run_id = request.get("run_id") or _generated_run_id()
    root = repository.parent / f".{repository.name}-worktrees" / run_id
    mappings = []
    for task in request["tasks"]:
        branch = f"parallel/{run_id}/{task['task_id']}"
        path = root / task["task_id"]
        branch_exists = subprocess.run(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
                                       cwd=repository, check=False).returncode == 0
        if branch_exists or path.exists():
            raise ParallelContractError(f"Branch or worktree target already exists for task {task['task_id']}.")
        mappings.append({"task_id": task["task_id"], "provider": task["provider"],
                         "goal": task["goal"], "branch": branch, "worktree_path": str(path),
                         "base_head": base_head})
    return run_id, root, mappings


def _create_worktrees(repository: Path, root: Path, mappings: list[dict[str, Any]], base_head: str) -> None:
    root.mkdir(parents=True, exist_ok=False)
    for mapping in mappings:
        _git(repository, "worktree", "add", "-b", mapping["branch"], mapping["worktree_path"], base_head)


def _default_planner(mapping: dict[str, Any], run_id: str) -> dict[str, Any]:
    repository = Path(mapping["worktree_path"])
    targets = _tracked_seed_paths(repository, mapping["goal"])
    support = _command_referenced_paths(repository, mapping["goal"])
    package = _context_package(repository, targets + [path for path in support if path not in targets])
    request = {"objective": mapping["goal"], "repository": mapping["worktree_path"],
               "provider": mapping["provider"], "constraints": [
                   "Plan only this independent isolated-worktree task.",
                   "Do not commit, push, merge, rebase, cherry-pick, or modify another worktree.",
                   serialize_package(package).strip(),
               ]}
    return plan_agent_request(request, workflow_id=f"{run_id}-{mapping['task_id']}")


def _render_preview(run_id: str, base_head: str, plans: list[dict[str, Any]]) -> str:
    lines = ["== Combined isolated workflow preview ==", f"run_id={run_id}", f"base_head={base_head}"]
    for index, plan in enumerate(plans, 1):
        mapping, workflow, preview = plan["mapping"], plan["workflow"], plan["preview"]
        lines.extend([
            f"task[{index}].task_id={mapping['task_id']}", f"task[{index}].provider={mapping['provider']}",
            f"task[{index}].branch={mapping['branch']}", f"task[{index}].worktree={mapping['worktree_path']}",
            f"task[{index}].workflow_id={workflow['workflow_id']}",
            f"task[{index}].targets={','.join(item['target_path'] for item in preview['ordered_scope'])}",
            f"task[{index}].risk={preview['risk']['level']}",
            f"task[{index}].workflow_digest={preview['workflow_digest']}",
            f"task[{index}].preview_digest={preview['artifact_digest']}",
        ])
    lines.extend(["proposal does not equal approval or execution", "no workflow has executed"])
    return "\n".join(lines)


def _execute_parallel(plans: list[dict[str, Any]], run_dir: Path) -> list[dict[str, Any]]:
    workflow_paths = []
    for plan in plans:
        task_id = plan["mapping"]["task_id"]
        workflow_path = run_dir / "workflows" / f"{task_id}.json"
        _atomic_json(workflow_path, plan["workflow"])
        workflow_paths.append((plan, workflow_path))
    processes = []
    try:
        for plan, workflow_path in workflow_paths:
            process = subprocess.Popen(
                [sys.executable, str(Path(__file__).with_name("ai_workflow_runner.py")), "run", str(workflow_path)],
                cwd=plan["mapping"]["worktree_path"], text=True, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            processes.append((plan, process))
    except OSError as exc:
        for _, process in processes:
            process.communicate()
        raise ParallelInfrastructureError(f"Unable to start every isolated workflow: {exc}") from exc
    results = []
    for plan, process in processes:
        stdout, stderr = process.communicate()
        parsed = None
        if stdout.strip():
            try:
                parsed = json.loads(stdout)
            except json.JSONDecodeError:
                parsed = None
        results.append({"task_id": plan["mapping"]["task_id"], "exit_code": process.returncode,
                        "stdout": stdout, "stderr": stderr, "workflow_result": parsed,
                        "proof_locations": [step["capsule_dir"] for step in (parsed or {}).get("steps", [])
                                            if step.get("capsule_dir")]})
    return results


def _record(request: dict[str, Any], run_id: str, base_head: str, base_branch: str,
            plans: list[dict[str, Any]], confirmation: str, results: list[dict[str, Any]],
            outcome: str, exit_code: int) -> dict[str, Any]:
    record = {"schema_version": 1, "record_type": RESULT_TYPE, "run_id": run_id,
              "request": request, "base_head": base_head, "base_branch": base_branch,
              "task_order": [task["task_id"] for task in request["tasks"]],
              "tasks": [{"mapping": plan["mapping"], "workflow_id": plan["workflow"]["workflow_id"],
                         "workflow_digest": plan["preview"]["workflow_digest"],
                         "preview_digest": plan["preview"]["artifact_digest"]} for plan in plans],
              "confirmation_status": confirmation, "results": results,
              "aggregate_outcome": outcome, "exit_code": exit_code, "artifact_digest": ""}
    record["artifact_digest"] = _digest({key: value for key, value in record.items() if key != "artifact_digest"})
    return record


def run_parallel(request: dict[str, Any], *, repository: Path, confirmation_reader: Callable[[], str],
                 output: TextIO, planner: Callable[[dict[str, Any], str], dict[str, Any]] = _default_planner,
                 executor: Callable[[list[dict[str, Any]], Path], list[dict[str, Any]]] = _execute_parallel) -> tuple[dict[str, Any], int]:
    request = validate_request(request)
    repository = repository.resolve()
    baseline = capture_repository_baseline(repository)
    if baseline["status_short"]:
        raise RepositoryBaselineError("DIRTY_REPOSITORY_BASELINE: parallel run requires a clean main worktree.")
    base_branch = _named_branch(repository)
    base_head = baseline["head"]
    run_id, worktree_root, mappings = _prepare_layout(repository, request, base_head)
    run_dir = repository / ".workbench" / "parallel-runs" / run_id
    _create_worktrees(repository, worktree_root, mappings, base_head)
    plans = []
    for mapping in mappings:
        workflow = planner(mapping, run_id)
        preview = build_preview(workflow)
        plans.append({"mapping": mapping, "workflow": workflow, "preview": preview})
    print(_render_preview(run_id, base_head, plans), file=output)
    print("Execute these exact isolated workflows? Type yes to continue: ", end="", file=output)
    output.flush()
    if confirmation_reader().strip().casefold() != "yes":
        record = _record(request, run_id, base_head, base_branch, plans, "rejected", [],
                         "USER_REJECTED", EXIT_TASK_FAILED)
        path = run_dir / "record.json"
        _atomic_json(path, record)
        record["run_reference"] = str(path)
        return record, EXIT_TASK_FAILED
    pre_execution = _record(request, run_id, base_head, base_branch, plans, "approved", [],
                            "EXECUTION_PENDING", EXIT_INFRASTRUCTURE)
    _atomic_json(run_dir / "record.json", pre_execution)
    results = executor(plans, run_dir)
    if len(results) != len(plans) or [item.get("task_id") for item in results] != [
        plan["mapping"]["task_id"] for plan in plans
    ]:
        raise ParallelInfrastructureError("Parallel executor returned malformed or unordered results.")
    for item in results:
        task_id = item["task_id"]
        stdout_path = run_dir / "logs" / f"{task_id}.stdout"
        stderr_path = run_dir / "logs" / f"{task_id}.stderr"
        _atomic_text(stdout_path, item["stdout"])
        _atomic_text(stderr_path, item["stderr"])
        item["stdout_log"] = str(stdout_path)
        item["stderr_log"] = str(stderr_path)
        item["stdout_digest"] = hashlib.sha256(item["stdout"].encode()).hexdigest()
        item["stderr_digest"] = hashlib.sha256(item["stderr"].encode()).hexdigest()
    child_codes = [item["exit_code"] for item in results]
    if all(code == 0 for code in child_codes):
        exit_code, outcome = EXIT_SUCCESS, "DONE_SUCCESS"
    elif EXIT_INFRASTRUCTURE in child_codes:
        exit_code, outcome = EXIT_INFRASTRUCTURE, "INFRASTRUCTURE_FAILED"
    elif EXIT_POLICY_STOP in child_codes:
        exit_code, outcome = EXIT_POLICY_STOP, "POLICY_STOP"
    else:
        exit_code, outcome = EXIT_TASK_FAILED, "TASK_FAILED"
    record = _record(request, run_id, base_head, base_branch, plans, "approved", results, outcome, exit_code)
    path = run_dir / "record.json"
    _atomic_json(path, record)
    record["run_reference"] = str(path)
    return record, exit_code


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("request")
    args = parser.parse_args(argv)
    try:
        request = load_request(args.request)
        result, exit_code = run_parallel(request, repository=Path.cwd(),
                                         confirmation_reader=_confirmation_reader(args.request == "-"),
                                         output=sys.stdout)
    except (OSError, UnicodeError, json.JSONDecodeError, ParallelContractError,
            WorkflowContractError, TaskSpecContractError) as exc:
        print(json.dumps({"error_category": "invalid_input", "message": str(exc)}, sort_keys=True), file=sys.stderr)
        return EXIT_INVALID_INPUT
    except RepositoryBaselineError as exc:
        print(json.dumps({"error_category": "policy_stop", "message": str(exc)}, sort_keys=True), file=sys.stderr)
        return EXIT_POLICY_STOP
    except (ProviderGatewayError, ProviderContractError, ParallelInfrastructureError) as exc:
        print(json.dumps({"error_category": "infrastructure", "message": str(exc)}, sort_keys=True), file=sys.stderr)
        return EXIT_INFRASTRUCTURE
    print(json.dumps(result, sort_keys=True, separators=(",", ":")))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
