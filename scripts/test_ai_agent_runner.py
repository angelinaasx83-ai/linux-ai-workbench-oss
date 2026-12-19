#!/usr/bin/env python3
"""Focused tests for provider-gateway-backed bounded workflow planning."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
REPOSITORY_ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

from ai_agent_runner import (  # noqa: E402
    WorkflowContractError,
    _controlled_retry_evidence,
    _normalize_provider_edit,
    _proposal_schema,
    _provider_edit_schema,
    _validate_proposal,
    load_agent_request,
)
from ai_provider_codex import codex_exec_argv  # noqa: E402


def command(argv: list[str], cwd: Path) -> str:
    return subprocess.run(argv, cwd=cwd, text=True, capture_output=True, check=True).stdout.strip()


def create_repository(root: Path) -> Path:
    repository = root / "repository"
    repository.mkdir()
    command(["git", "init", "-q"], repository)
    command(["git", "config", "user.name", "Agent Test"], repository)
    command(["git", "config", "user.email", "agent@example.invalid"], repository)
    (repository / "value.txt").write_text("old\n", encoding="utf-8")
    (repository / "test_value.py").write_text(
        "from pathlib import Path\n"
        "assert Path('value.txt').read_text(encoding='utf-8') == 'new\\n'\n",
        encoding="utf-8",
    )
    (repository / ".gitignore").write_text(".workbench/\n", encoding="utf-8")
    command(["git", "add", "value.txt", "test_value.py", ".gitignore"], repository)
    command(["git", "commit", "-qm", "baseline"], repository)
    return repository


def proposal(
    *,
    task_id: str = "AGENT-STEP-1",
    target_file: str = "value.txt",
    old_text: str = "old\n",
    new_text: str = "new\n",
    content: str = "",
    edit_type: str = "exact_text_replace",
    acceptance_argv: list[str] | None = None,
    extra: bool = False,
) -> dict:
    value = {"steps": [{
        "task_id": task_id,
        "target_file": target_file,
        "edit": {
            "type": edit_type,
            "old_text": old_text,
            "new_text": new_text,
            "content": content,
        },
        "acceptance_argv": acceptance_argv or ["python3", "test_value.py"],
        "verify_proof": True,
    }]}
    if extra:
        value["unsafe"] = True
    return value


def fake_codex(root: Path) -> Path:
    binary_dir = root / "bin"
    binary_dir.mkdir()
    executable = binary_dir / "codex"
    executable.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "if args == ['--version']:\n"
        "    print('codex-cli test-version')\n"
        "    raise SystemExit(0)\n"
        "if args == ['login', 'status']:\n"
        "    raise SystemExit(int(os.environ.get('FAKE_CODEX_AUTH_EXIT', '0')))\n"
        "prompt = sys.stdin.read()\n"
        "prompt_path = os.environ.get('FAKE_CODEX_PROMPT_FILE')\n"
        "if prompt_path:\n"
        "    pathlib.Path(prompt_path).write_text(prompt)\n"
        "count_path = pathlib.Path(os.environ['FAKE_CODEX_COUNT_FILE'])\n"
        "count = int(count_path.read_text() if count_path.exists() else '0')\n"
        "proposals = json.loads(os.environ['FAKE_CODEX_PROPOSALS'])\n"
        "if count >= len(proposals):\n"
        "    print('unexpected extra Codex call', file=sys.stderr)\n"
        "    raise SystemExit(97)\n"
        "pathlib.Path(args[args.index('--output-last-message') + 1]).write_text(json.dumps(proposals[count]))\n"
        "mutate_file = os.environ.get('FAKE_CODEX_MUTATE_FILE')\n"
        "if mutate_file:\n"
        "    pathlib.Path(mutate_file).write_text('drift\\n')\n"
        "count_path.write_text(str(count + 1))\n"
        "raise SystemExit(int(os.environ.get('FAKE_CODEX_EXIT', '0')))\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    return binary_dir


def fake_claude(root: Path) -> Path:
    binary_dir = root / "bin"
    binary_dir.mkdir(exist_ok=True)
    executable = binary_dir / "claude"
    executable.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "if args == ['--version']:\n"
        "    print('2.1.0 (Claude Code)')\n"
        "    raise SystemExit(0)\n"
        "if args == ['auth', 'status']:\n"
        "    raise SystemExit(int(os.environ.get('FAKE_CLAUDE_AUTH_EXIT', '0')))\n"
        "prompt = sys.stdin.read()\n"
        "prompt_path = os.environ.get('FAKE_CLAUDE_PROMPT_FILE')\n"
        "if prompt_path:\n"
        "    pathlib.Path(prompt_path).write_text(prompt)\n"
        "count_path = pathlib.Path(os.environ['FAKE_CLAUDE_COUNT_FILE'])\n"
        "count = int(count_path.read_text() if count_path.exists() else '0')\n"
        "proposals = json.loads(os.environ['FAKE_CLAUDE_PROPOSALS'])\n"
        "if count >= len(proposals):\n"
        "    print('unexpected extra Claude call', file=sys.stderr)\n"
        "    raise SystemExit(97)\n"
        "print(json.dumps({'type': 'result', 'subtype': 'success', "
        "'is_error': False, 'structured_output': proposals[count]}))\n"
        "count_path.write_text(str(count + 1))\n"
        "raise SystemExit(int(os.environ.get('FAKE_CLAUDE_EXIT', '0')))\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    return binary_dir


def codex_call_count(binary_dir: Path) -> int:
    count_path = binary_dir.parent / "codex-count.txt"
    return int(count_path.read_text(encoding="utf-8")) if count_path.exists() else 0


def claude_call_count(binary_dir: Path) -> int:
    count_path = binary_dir.parent / "claude-count.txt"
    return int(count_path.read_text(encoding="utf-8")) if count_path.exists() else 0


def run_agent(
    repository: Path,
    binary_dir: Path,
    action: str,
    value: dict,
    proposal_value: dict | list[dict],
    *,
    mutate_file: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    proposals = proposal_value if isinstance(proposal_value, list) else [proposal_value]
    environment = os.environ.copy()
    environment["PATH"] = f"{binary_dir}:{environment['PATH']}"
    environment["FAKE_CODEX_PROPOSALS"] = json.dumps(proposals)
    environment["FAKE_CODEX_COUNT_FILE"] = str(binary_dir.parent / "codex-count.txt")
    environment["FAKE_CODEX_PROMPT_FILE"] = str(binary_dir.parent / "codex-prompt.txt")
    environment["FAKE_CLAUDE_PROPOSALS"] = json.dumps(proposals)
    environment["FAKE_CLAUDE_COUNT_FILE"] = str(binary_dir.parent / "claude-count.txt")
    environment["FAKE_CLAUDE_PROMPT_FILE"] = str(binary_dir.parent / "claude-prompt.txt")
    if mutate_file is not None:
        environment["FAKE_CODEX_MUTATE_FILE"] = str(mutate_file)
    return subprocess.run(
        [str(REPOSITORY_ROOT / "ai"), "agent", action, "-"], cwd=REPOSITORY_ROOT,
        input=json.dumps(value), text=True, capture_output=True, check=False, env=environment,
    )


def retry_contract(
    repository: Path,
    *,
    error_type: str = "PatchApplicationError",
) -> tuple[dict, dict, dict]:
    head = command(["git", "rev-parse", "HEAD"], repository)
    request = {"objective": "Update the value.", "repository": str(repository), "constraints": []}
    workflow = {
        "workflow_id": "AGENT-TEST",
        "steps": [{
            "task_spec": {
                "repository": {
                    "created_from_head": head,
                },
            },
        }],
    }
    result = {
        "terminal_outcome": "POLICY_STOP",
        "stopped_at_step": 1,
        "steps": [{
            "step": 1,
            "task_id": "AGENT-FAILED",
            "terminal_outcome": "POLICY_STOP",
            "error_type": error_type,
            "message": "failure",
            "capsule_dir": None,
        }],
    }
    return request, workflow, result


def test_codex_exec_argv_uses_supported_noninteractive_flags() -> None:
    repository = Path("/tmp/repository")
    schema_path = Path("/tmp/schema.json")
    output_path = Path("/tmp/output.json")

    argv = codex_exec_argv("codex", repository, schema_path, output_path)

    assert argv[:2] == ["codex", "exec"]
    assert "--ephemeral" in argv
    assert argv[argv.index("--sandbox") + 1] == "read-only"
    assert "--ask-for-approval" not in argv
    assert argv[argv.index("--cd") + 1] == str(repository)
    assert argv[argv.index("--output-schema") + 1] == str(schema_path)
    assert argv[argv.index("--output-last-message") + 1] == str(output_path)
    assert argv[-1] == "-"


def test_plan_invokes_codex_once_and_returns_canonical_workflow() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        binary_dir = fake_codex(root)
        result = run_agent(
            repository,
            binary_dir,
            "plan",
            {"objective": "Update the value.", "repository": str(repository)},
            proposal(),
        )
        assert result.returncode == 0, result.stderr
        workflow = json.loads(result.stdout)
        assert workflow["record_type"] == "bounded_workflow"
        task_spec = workflow["steps"][0]["task_spec"]
        assert task_spec["repository"]["root"] == str(repository)
        assert task_spec["acceptance_criteria"][0]["argv"] == [
            "python3",
            "test_value.py",
        ]
        assert (repository / "value.txt").read_text(encoding="utf-8") == "old\n"
        prompt_text = (root / "codex-prompt.txt").read_text(encoding="utf-8")
        assert (
            "Each step must target a distinct file; never propose two steps "
            "for the same target_file."
            in prompt_text
        )
        assert "passes immediately after that step" in prompt_text
        step_schema = _proposal_schema()["properties"]["steps"]["items"]
        assert "acceptance_argv" in step_schema["properties"]
        assert "acceptance_argv" in step_schema["required"]
        assert codex_call_count(binary_dir) == 1


def test_execute_reuses_workflow_runner_and_preserves_verified_proof() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        result = run_agent(
            repository,
            fake_codex(root),
            "execute",
            {"objective": "Update the value.", "repository": str(repository), "constraints": ["One file only."]},
            proposal(),
        )
        assert result.returncode == 0, result.stderr
        record = json.loads(result.stdout)
        assert record["workflow_success"] is True
        assert record["steps"][0]["proof_verification"]["verdict"] == "PASS"
        assert Path(record["steps"][0]["capsule_dir"]).is_dir()


def test_duplicate_proposal_targets_fail_closed() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        binary_dir = fake_codex(root)
        duplicate = proposal()
        duplicate["steps"].append({
            **duplicate["steps"][0],
            "task_id": "AGENT-STEP-2",
        })
        result = run_agent(
            repository,
            binary_dir,
            "plan",
            {"objective": "Update one distinct file per step.", "repository": str(repository)},
            duplicate,
        )
        assert result.returncode == 2
        error = json.loads(result.stderr)
        assert error["error_category"] == "invalid_input"
        assert "target_file values must be unique" in error["message"]
        assert (repository / "value.txt").read_text(encoding="utf-8") == "old\n"
        assert codex_call_count(binary_dir) == 1


def test_extra_request_field_is_rejected_before_codex() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "request.json"
        path.write_text(json.dumps({"objective": "x", "repository": "/tmp", "execute_anything": True}), encoding="utf-8")
        try:
            load_agent_request(str(path))
        except WorkflowContractError as exc:
            assert "must contain required fields" in str(exc)
        else:
            raise AssertionError("Expected extra request field rejection.")


def test_auto_routing_policy_request_contract_fails_closed() -> None:
    valid = {
        "objective": "x",
        "repository": "/tmp",
        "provider": "auto",
        "routing_policy": {
            "privacy": "local_only",
            "cost": "free_only",
            "quota": "unmetered_only",
        },
    }
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "request.json"
        path.write_text(json.dumps(valid), encoding="utf-8")
        assert load_agent_request(str(path))["routing_policy"] == valid["routing_policy"]

        invalid_values = [
            {key: value for key, value in valid.items() if key != "routing_policy"},
            {**valid, "routing_policy": None},
            {**valid, "routing_policy": {**valid["routing_policy"], "extra": True}},
            {**valid, "routing_policy": {**valid["routing_policy"], "cost": "cheap"}},
            {**valid, "provider": "codex"},
        ]
        for index, value in enumerate(invalid_values):
            invalid_path = Path(temporary) / f"invalid-{index}.json"
            invalid_path.write_text(json.dumps(value), encoding="utf-8")
            try:
                load_agent_request(str(invalid_path))
            except WorkflowContractError:
                pass
            else:
                raise AssertionError("Expected invalid routing request rejection.")

        duplicate_path = Path(temporary) / "duplicate.json"
        duplicate_path.write_text(
            '{"objective":"x","repository":"/tmp","provider":"auto",'
            '"routing_policy":{"privacy":"local_only","privacy":"cloud_allowed",'
            '"cost":"free_only","quota":"unmetered_only"}}',
            encoding="utf-8",
        )
        try:
            load_agent_request(str(duplicate_path))
        except WorkflowContractError as exc:
            assert "Duplicate JSON field" in str(exc)
        else:
            raise AssertionError("Expected duplicate policy field rejection.")


def test_unknown_provider_is_rejected_before_adapter_invocation() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        binary_dir = fake_codex(root)
        result = run_agent(
            repository,
            binary_dir,
            "plan",
            {
                "objective": "Update the value.",
                "repository": str(repository),
                "provider": "unknown-provider",
            },
            proposal(),
        )
        assert result.returncode == 2
        error = json.loads(result.stderr)
        assert error["exception_type"] == "UnknownProviderError"
        assert codex_call_count(binary_dir) == 0


def test_request_provider_explicitly_selects_claude_instead_of_codex() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        binary_dir = fake_codex(root)
        fake_claude(root)
        result = run_agent(
            repository,
            binary_dir,
            "plan",
            {
                "objective": "Update the value.",
                "repository": str(repository),
                "provider": "claude",
            },
            proposal(),
        )

        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout)["record_type"] == "bounded_workflow"
        assert claude_call_count(binary_dir) == 1
        assert codex_call_count(binary_dir) == 0


def test_malformed_codex_proposal_fails_closed() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        result = run_agent(
            repository,
            fake_codex(root),
            "execute",
            {"objective": "Update the value.", "repository": str(repository)},
            proposal(extra=True),
        )
        assert result.returncode == 2
        assert json.loads(result.stderr)["error_category"] == "invalid_input"
        assert (repository / "value.txt").read_text(encoding="utf-8") == "old\n"


def test_exact_replacement_preflight_failures() -> None:
    cases = [
        ("missing", "not-present\n", "new\n"),
        ("unchanged", "old\n", "old\n"),
        (
            "over-budget",
            "old\n",
            "".join(f"line-{index}\n" for index in range(41)),
        ),
    ]

    for name, old_text, new_text in cases:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            repository = create_repository(root)
            binary_dir = fake_codex(root)
            result = run_agent(
                repository,
                binary_dir,
                "plan",
                {"objective": name, "repository": str(repository)},
                proposal(old_text=old_text, new_text=new_text),
            )

            assert result.returncode == 2, (name, result.stderr)
            assert json.loads(result.stderr)["error_category"] == "invalid_input"
            assert (repository / "value.txt").read_text(encoding="utf-8") == "old\n"
            assert codex_call_count(binary_dir) == 1


def test_ambiguous_exact_replacement_fails_before_plan_return() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        (repository / "value.txt").write_text("old\nold\n", encoding="utf-8")
        command(["git", "add", "value.txt"], repository)
        command(["git", "commit", "-qm", "ambiguous fixture"], repository)
        binary_dir = fake_codex(root)

        result = run_agent(
            repository,
            binary_dir,
            "plan",
            {"objective": "Replace one value.", "repository": str(repository)},
            proposal(),
        )

        assert result.returncode == 2
        assert json.loads(result.stderr)["error_category"] == "invalid_input"
        assert (repository / "value.txt").read_text(encoding="utf-8") == "old\nold\n"


def test_provider_acceptance_command_is_canonicalized() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        binary_dir = fake_codex(root)

        result = run_agent(
            repository,
            binary_dir,
            "plan",
            {"objective": "Update the value.", "repository": str(repository)},
            proposal(acceptance_argv=["python3", "-c", "print('accepted')"]),
        )

        assert result.returncode == 0, result.stderr
        workflow = json.loads(result.stdout)
        assert workflow["steps"][0]["task_spec"]["acceptance_criteria"][0]["argv"] == [
            "python3", "-c", "print('accepted')"
        ]


def test_repository_drift_during_provider_call_is_policy_stop() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        binary_dir = fake_codex(root)

        result = run_agent(
            repository,
            binary_dir,
            "plan",
            {"objective": "Update the value.", "repository": str(repository)},
            proposal(),
            mutate_file=repository / "value.txt",
        )

        assert result.returncode == 3
        error = json.loads(result.stderr)
        assert error["error_category"] == "policy_stop"
        assert "REPOSITORY_DRIFT_DURING_PLANNING" in error["message"]
        assert codex_call_count(binary_dir) == 1


def test_execute_retry_corrects_one_patch_application_failure() -> None:
    import ai_agent_runner as agent_runner

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        head = command(
            ["git", "rev-parse", "HEAD"],
            repository,
        )
        request = {
            "objective": "Update the value.",
            "repository": str(repository),
        }

        def workflow(
            workflow_id: str,
            task_id: str,
        ) -> dict:
            return {
                "schema_version": 1,
                "record_type": "bounded_workflow",
                "workflow_id": workflow_id,
                "goal": request["objective"],
                "steps": [
                    {
                        "task_spec": {
                            "task_id": task_id,
                            "repository": {
                                "root": str(repository),
                                "created_from_head": head,
                            },
                        },
                        "verify_proof": True,
                    }
                ],
            }

        first_workflow = workflow(
            "AGENT-FIRST",
            "AGENT-FAILED-FIRST",
        )
        corrected_workflow = workflow(
            "AGENT-CORRECTED",
            "AGENT-CORRECTED-SECOND",
        )

        first_result = {
            "schema_version": 1,
            "record_type": "bounded_workflow_result",
            "workflow_id": "AGENT-FIRST",
            "goal": request["objective"],
            "terminal_outcome": "POLICY_STOP",
            "workflow_success": False,
            "steps_total": 1,
            "steps_completed": 1,
            "stopped_at_step": 1,
            "steps": [
                {
                    "step": 1,
                    "task_id": "AGENT-FAILED-FIRST",
                    "terminal_outcome": "POLICY_STOP",
                    "task_success": False,
                    "capsule_dir": None,
                    "proof_verification": None,
                    "error_type": "PatchApplicationError",
                    "message": (
                        "PATCH_APPLY_FAILED: validated patch "
                        "could not be applied."
                    ),
                }
            ],
        }
        corrected_result = {
            "schema_version": 1,
            "record_type": "bounded_workflow_result",
            "workflow_id": "AGENT-CORRECTED",
            "goal": request["objective"],
            "terminal_outcome": "DONE_SUCCESS",
            "workflow_success": True,
            "steps_total": 1,
            "steps_completed": 1,
            "stopped_at_step": None,
            "steps": [
                {
                    "step": 1,
                    "task_id": "AGENT-CORRECTED-SECOND",
                    "terminal_outcome": "DONE_SUCCESS",
                    "task_success": True,
                    "capsule_dir": "/tmp/fake-corrected-capsule",
                    "proof_verification": {
                        "verdict": "PASS",
                        "checks_total": 11,
                        "checks_passed": 11,
                    },
                }
            ],
        }

        planning_evidence: list[dict | None] = []
        execution_calls: list[str] = []

        def fake_plan(
            request_value: dict,
            failure_evidence: dict | None = None,
        ) -> dict:
            assert request_value == request
            planning_evidence.append(failure_evidence)

            if len(planning_evidence) == 1:
                return first_workflow
            if len(planning_evidence) == 2:
                return corrected_workflow

            raise AssertionError(
                "Controlled retry made more than two planning calls."
            )

        def fake_run(workflow_value: dict) -> tuple[dict, int]:
            workflow_id = workflow_value["workflow_id"]
            execution_calls.append(workflow_id)

            if workflow_id == "AGENT-FIRST":
                return first_result, 3
            if workflow_id == "AGENT-CORRECTED":
                return corrected_result, 0

            raise AssertionError(
                f"Unexpected workflow execution: {workflow_id}"
            )

        original_plan = agent_runner.plan_agent_request
        original_run = agent_runner.run_workflow

        try:
            agent_runner.plan_agent_request = fake_plan
            agent_runner.run_workflow = fake_run

            record, exit_code = (
                agent_runner.execute_agent_request_with_retry(
                    request
                )
            )
        finally:
            agent_runner.plan_agent_request = original_plan
            agent_runner.run_workflow = original_run

        assert exit_code == 0
        assert record["record_type"] == (
            "agent_controlled_retry_result"
        )
        assert record["retry_limit"] == 1
        assert record["retry_performed"] is True
        assert record["attempts_total"] == 2
        assert record["workflow_success"] is True
        assert record["terminal_outcome"] == "DONE_SUCCESS"

        assert record["attempts"][0]["exit_code"] == 3
        assert (
            record["attempts"][0]["result"]["steps"][0][
                "error_type"
            ]
            == "PatchApplicationError"
        )
        assert record["attempts"][1]["exit_code"] == 0
        assert (
            record["attempts"][1]["result"]["workflow_success"]
            is True
        )

        assert len(planning_evidence) == 2
        assert planning_evidence[0] is None

        failure_evidence = planning_evidence[1]
        assert failure_evidence is not None
        assert failure_evidence["retry_limit"] == 1
        assert failure_evidence["exit_code"] == 3
        assert (
            failure_evidence["terminal_outcome"]
            == "POLICY_STOP"
        )
        assert failure_evidence["stopped_at_step"] == 1
        assert (
            failure_evidence["failed_step"]["error_type"]
            == "PatchApplicationError"
        )
        assert failure_evidence["repository"]["head"] == head
        assert (
            failure_evidence["repository"]["worktree_clean"]
            is True
        )

        assert execution_calls == [
            "AGENT-FIRST",
            "AGENT-CORRECTED",
        ]
        assert (
            command(
                ["git", "status", "--short"],
                repository,
            )
            == ""
        )




def test_execute_retry_does_not_retry_non_policy_failure() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        binary_dir = fake_codex(root)
        failed_acceptance = proposal(
            new_text="wrong\n",
        )

        result = run_agent(
            repository,
            binary_dir,
            "execute-retry",
            {"objective": "Update the value.", "repository": str(repository)},
            failed_acceptance,
        )

        assert result.returncode == 1
        record = json.loads(result.stdout)
        assert record["retry_performed"] is False
        assert record["attempts_total"] == 1
        assert record["attempts"][0]["result"]["terminal_outcome"] == "STEP_FAILED"
        assert codex_call_count(binary_dir) == 1


def test_retry_evidence_rejects_other_policy_error_type() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        request, workflow, result = retry_contract(
            repository,
            error_type="PatchValidationError",
        )

        evidence = _controlled_retry_evidence(
            request,
            workflow,
            result,
            3,
        )

        assert evidence is None


def test_retry_evidence_requires_unchanged_clean_repository() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        request, workflow, result = retry_contract(repository)
        (repository / "value.txt").write_text("dirty\n", encoding="utf-8")

        evidence = _controlled_retry_evidence(
            request,
            workflow,
            result,
            3,
        )

        assert evidence is None


def _schema_contains_forbidden_constructs(node: object) -> list[str]:
    forbidden = ("oneOf", "anyOf", "allOf", "if", "then", "else")
    found: list[str] = []

    def walk(value: object) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                if key in forbidden:
                    found.append(key)
                walk(child)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk(node)
    return found


def test_provider_facing_edit_schema_is_flat_and_strict() -> None:
    edit_schema = _provider_edit_schema()
    assert edit_schema["type"] == "object"
    assert edit_schema["additionalProperties"] is False
    assert set(edit_schema["required"]) == {
        "type",
        "old_text",
        "new_text",
        "content",
    }
    assert set(edit_schema["properties"]) == {
        "type",
        "old_text",
        "new_text",
        "content",
    }
    assert edit_schema["properties"]["type"]["enum"] == [
        "exact_text_replace",
        "create_text_file",
    ]
    for field in ("old_text", "new_text", "content"):
        assert edit_schema["properties"][field] == {"type": "string"}
    for construct in ("oneOf", "anyOf", "allOf", "if", "then", "else"):
        assert construct not in edit_schema
    proposal_schema = _proposal_schema()
    assert _schema_contains_forbidden_constructs(proposal_schema) == []
    proposal_edit = proposal_schema["properties"]["steps"]["items"]["properties"]["edit"]
    assert set(proposal_edit["required"]) == {
        "type",
        "old_text",
        "new_text",
        "content",
    }


def test_exact_text_replace_provider_form_normalizes_to_canonical() -> None:
    steps = _validate_proposal(
        proposal(old_text="old\n", new_text="new\n", content="")
    )
    assert steps[0]["edit"] == {
        "type": "exact_text_replace",
        "old_text": "old\n",
        "new_text": "new\n",
    }
    assert set(steps[0]["edit"]) == {"type", "old_text", "new_text"}
    assert "content" not in steps[0]["edit"]


def test_create_text_file_provider_form_normalizes_to_canonical() -> None:
    steps = _validate_proposal(
        proposal(
            task_id="AGENT-CREATE-1",
            target_file="new.py",
            edit_type="create_text_file",
            old_text="",
            new_text="",
            content="print(1)\n",
            acceptance_argv=["true"],
        )
    )
    assert steps[0]["edit"] == {
        "type": "create_text_file",
        "content": "print(1)\n",
    }
    assert set(steps[0]["edit"]) == {"type", "content"}
    assert "old_text" not in steps[0]["edit"]
    assert "new_text" not in steps[0]["edit"]


def test_provider_edit_rejections_fail_closed() -> None:
    cases = [
        (
            proposal(
                edit_type="create_text_file",
                old_text="not-empty",
                new_text="",
                content="x\n",
                acceptance_argv=["true"],
            ),
            "old_text",
        ),
        (
            proposal(
                edit_type="create_text_file",
                old_text="",
                new_text="not-empty",
                content="x\n",
                acceptance_argv=["true"],
            ),
            "new_text",
        ),
        (
            proposal(old_text="old\n", new_text="new\n", content="leftover"),
            "content",
        ),
        (
            proposal(old_text="", new_text="new\n", content=""),
            "old_text",
        ),
        (
            proposal(
                edit_type="unknown_edit",
                old_text="",
                new_text="",
                content="",
            ),
            "exact_text_replace or create_text_file",
        ),
        (
            {
                "steps": [
                    {
                        "task_id": "AGENT-STEP-1",
                        "target_file": "value.txt",
                        "edit": {
                            "type": "exact_text_replace",
                            "old_text": "old\n",
                            "new_text": "new\n",
                        },
                        "acceptance_argv": ["true"],
                        "verify_proof": True,
                    }
                ]
            },
            "exactly type, old_text, new_text, and content",
        ),
        (
            {
                "steps": [
                    {
                        "task_id": "AGENT-STEP-1",
                        "target_file": "value.txt",
                        "edit": {
                            "type": "exact_text_replace",
                            "old_text": "old\n",
                            "new_text": "new\n",
                            "content": "",
                            "extra": "nope",
                        },
                        "acceptance_argv": ["true"],
                        "verify_proof": True,
                    }
                ]
            },
            "exactly type, old_text, new_text, and content",
        ),
    ]
    for value, needle in cases:
        try:
            _validate_proposal(value)
        except WorkflowContractError as exc:
            assert needle in str(exc), (needle, str(exc))
        else:
            raise AssertionError(f"Expected rejection containing {needle!r}")


def test_normalized_workflow_and_digest_exclude_compatibility_fields() -> None:
    from ai_workflow_runner import build_bounded_workflow

    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        steps = _validate_proposal(proposal())
        goal = {
            "schema_version": 1,
            "record_type": "bounded_workflow_goal",
            "workflow_id": "AGENT-CANONICAL-EDIT",
            "goal": "Update the value.",
            "repository_root": str(repository),
            "steps": steps,
        }
        workflow = build_bounded_workflow(goal)
        edit = workflow["steps"][0]["task_spec"]["edit"]
        assert edit == {
            "type": "exact_text_replace",
            "old_text": "old\n",
            "new_text": "new\n",
        }
        assert set(edit) == {"type", "old_text", "new_text"}
        # Digest is derived from the normalized workflow only.
        digest_payload = json.dumps(
            workflow, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        assert '"content"' not in digest_payload


def test_existing_exact_text_replace_provider_behavior_unchanged() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        result = run_agent(
            repository,
            fake_codex(root),
            "execute",
            {"objective": "Update the value.", "repository": str(repository)},
            proposal(old_text="old\n", new_text="new\n", content=""),
        )
        assert result.returncode == 0, result.stderr
        record = json.loads(result.stdout)
        assert record["workflow_success"] is True
        assert (repository / "value.txt").read_text(encoding="utf-8") == "new\n"
        assert record["steps"][0]["proof_verification"]["verdict"] == "PASS"


def test_normalize_provider_edit_direct_canonical_keys() -> None:
    canonical = _normalize_provider_edit(
        {
            "type": "exact_text_replace",
            "old_text": "a",
            "new_text": "b",
            "content": "",
        },
        step_index=1,
    )
    assert list(canonical) == ["type", "old_text", "new_text"]
    create = _normalize_provider_edit(
        {
            "type": "create_text_file",
            "old_text": "",
            "new_text": "",
            "content": "body\n",
        },
        step_index=2,
    )
    assert list(create) == ["type", "content"]


def main() -> None:
    tests = [
        test_codex_exec_argv_uses_supported_noninteractive_flags,
        test_plan_invokes_codex_once_and_returns_canonical_workflow,
        test_execute_reuses_workflow_runner_and_preserves_verified_proof,
        test_duplicate_proposal_targets_fail_closed,
        test_extra_request_field_is_rejected_before_codex,
        test_auto_routing_policy_request_contract_fails_closed,
        test_unknown_provider_is_rejected_before_adapter_invocation,
        test_request_provider_explicitly_selects_claude_instead_of_codex,
        test_malformed_codex_proposal_fails_closed,
        test_exact_replacement_preflight_failures,
        test_ambiguous_exact_replacement_fails_before_plan_return,
        test_provider_acceptance_command_is_canonicalized,
        test_repository_drift_during_provider_call_is_policy_stop,
        test_execute_retry_corrects_one_patch_application_failure,
        test_execute_retry_does_not_retry_non_policy_failure,
        test_retry_evidence_rejects_other_policy_error_type,
        test_retry_evidence_requires_unchanged_clean_repository,
        test_provider_facing_edit_schema_is_flat_and_strict,
        test_exact_text_replace_provider_form_normalizes_to_canonical,
        test_create_text_file_provider_form_normalizes_to_canonical,
        test_provider_edit_rejections_fail_closed,
        test_normalized_workflow_and_digest_exclude_compatibility_fields,
        test_existing_exact_text_replace_provider_behavior_unchanged,
        test_normalize_provider_edit_direct_canonical_keys,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} provider-backed agent workflow tests passed.")


if __name__ == "__main__":
    main()
