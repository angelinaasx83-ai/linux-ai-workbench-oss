#!/usr/bin/env python3
"""Deterministic unit and offline vertical-slice tests for P15.2 Fusion."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from ai_fusion_session import (
    FUSION_STATE_TRANSITIONS,
    FusionInputError,
    FusionPolicyStop,
    _fusion_dir,
    build_acceptance_contract,
    compute_approval_digest,
    continue_development,
    create_fusion_session,
    effective_aggregate_limits,
    increment_counter,
    load_fusion_session,
    render_acceptance_digest,
    start_development,
    transition_fusion_state,
    validate_acceptance_contract,
    validate_five_gates,
)
from ai_sessions import _digest, create_session
from ai_task_runner import LOCAL_BUDGET_CEILINGS, build_bounded_task_spec, calculate_effective_budgets
from ai_workflow_runner import EXIT_POLICY_STOP, _result as _workflow_result


SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
SYSTEM_IDS = [f"SYSTEM-AC-{number:03d}" for number in range(1, 6)]
STOP_FIELDS = {
    "envelope_scope_violation": True,
    "envelope_class_violation": True,
    "envelope_budget_exhausted": True,
    "baseline_drift": True,
    "digest_mismatch": True,
    "stale_context": True,
    "invalid_provider_result": True,
    "proof_verification_failed": True,
    "no_progress": True,
}


def _git(root: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", "-C", str(root), *args], text=True, capture_output=True, check=False
    )
    assert completed.returncode == 0, completed.stderr
    return completed.stdout.strip()


def _repository(root: Path) -> None:
    root.mkdir(parents=True)
    for name in ("AGENTS.md", "ROADMAP.md", "STATE.md", ".gitignore"):
        shutil.copy2(REPO_ROOT / name, root / name)
    (root / "app.txt").write_text("alpha\n", encoding="utf-8")
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Fusion Test")
    _git(root, "config", "user.email", "fusion@example.invalid")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "fixture")
    _git(root, "remote", "add", "origin", "https://example.invalid/fusion.git")
    _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")


def _command() -> list[str]:
    return [
        "python3",
        "-c",
        "from pathlib import Path; raise SystemExit(0 if Path('app.txt').read_text() == 'beta\\n' else 1)",
    ]


def _request(*, automatic: int = 1, scope: list[str] | None = None) -> dict:
    return {
        "schema_version": 1,
        "record_type": "fusion_acceptance_request",
        "goal": "Replace alpha with beta in app.txt",
        "allowed_scope": scope or ["app.txt"],
        "permitted_classes": {
            "edit_types": ["exact_text_replace"],
            "workflow_max_steps": 1,
        },
        "required_criteria": [
            {"criterion_id": "CRIT-001", "argv": _command(), "expected_exit_code": 0}
        ],
        "aggregate_limits": {
            "max_provider_calls_total": 3,
            "max_automatic_continuations": automatic,
            "max_correction_attempts": 1,
            "max_taskspec_executions": 6,
            "max_workflow_steps_total": 6,
            "max_acceptance_commands": 6,
        },
        "proof_requirements": {
            "verify_proof": True,
            "required_verdict": "PASS",
            "required_system_criteria": SYSTEM_IDS,
        },
        "stop_conditions": dict(STOP_FIELDS),
        "test_only": False,
    }


def _proposal(target: str = "app.txt") -> dict:
    return {
        "steps": [
            {
                "task_id": "FUSION-001",
                "target_file": target,
                "edit": {
                    "type": "exact_text_replace",
                    "old_text": "alpha\n",
                    "new_text": "beta\n",
                    "content": "",
                },
                "acceptance_argv": _command(),
                "verify_proof": True,
            }
        ]
    }


def _fake_codex(path: Path, proposal: dict) -> None:
    path.parent.mkdir(parents=True)
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import json, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "if args == ['--version']:\n"
        "    print('codex-cli fusion-offline')\n"
        "elif args == ['login', 'status']:\n"
        "    raise SystemExit(0)\n"
        "elif args and args[0] == 'exec':\n"
        "    sys.stdin.read()\n"
        "    output = pathlib.Path(args[args.index('--output-last-message') + 1])\n"
        f"    output.write_text(json.dumps({proposal!r}), encoding='utf-8')\n"
        "else:\n"
        "    raise SystemExit(2)\n",
        encoding="utf-8",
    )
    path.chmod(0o755)


def test_contract_exact_validation_digest_and_clamp() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary) / "repo"
        _repository(root)
        first = build_acceptance_contract(root, _request(automatic=3))
        second = build_acceptance_contract(root, _request(automatic=3))
        assert first == second
        assert compute_approval_digest(first) == first["approval_digest"]
        assert effective_aggregate_limits(first)["max_automatic_continuations"] == 1
        changed = build_acceptance_contract(root, {**_request(automatic=3), "goal": "A different goal"})
        assert changed["approval_digest"] != first["approval_digest"]
        malformed = dict(first)
        malformed["unknown"] = True
        try:
            validate_acceptance_contract(malformed)
        except FusionInputError:
            pass
        else:
            raise AssertionError("unknown contract key accepted")


def test_wrong_approval_digest_creates_no_session_or_fusion_mutation() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary) / "repo"
        _repository(root)
        try:
            start_development(root, _request(), "0" * 64)
        except FusionInputError:
            pass
        else:
            raise AssertionError("wrong approval digest accepted")
        assert not (root / ".workbench").exists()
        assert _git(root, "status", "--short") == ""


def test_envelope_never_raises_taskspec_ceiling_and_gate_order() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary) / "repo"
        _repository(root)
        task = build_bounded_task_spec(
            task_id="BUDGET-001",
            goal="bounded budget",
            repository_root=root,
            target_file="app.txt",
            edit={"type": "exact_text_replace", "old_text": "alpha\n", "new_text": "beta\n"},
            acceptance_argv=_command(),
        )
        task["budgets"] = {key: value * 10 + 1 for key, value in LOCAL_BUDGET_CEILINGS.items()}
        effective = calculate_effective_budgets(task)
        assert effective == LOCAL_BUDGET_CEILINGS

        contract = build_acceptance_contract(root, _request())
        session = create_session(root, title="gate order", provider="codex")
        progress = create_fusion_session(root, session, contract)
        with patch("ai_fusion_session.build_bounded_workflow") as later_gate:
            try:
                validate_five_gates(
                    repository_root=root,
                    session_id=session["session_id"],
                    attempt_id="attempt-000001",
                    proposal=_proposal("outside.txt"),
                    contract=contract,
                    progress=progress,
                )
            except FusionPolicyStop as exc:
                assert exc.reason == "ENVELOPE_SCOPE_VIOLATION"
            else:
                raise AssertionError("out-of-scope proposal passed Gate 1")
            later_gate.assert_not_called()
        assert (root / "app.txt").read_text(encoding="utf-8") == "alpha\n"


def test_six_counters_are_independent_and_provider_total_is_bounded() -> None:
    progress = {
        "counters": {
            "initial_provider_calls": 0,
            "automatic_continuations": 0,
            "correction_attempts": 0,
            "taskspec_executions": 0,
            "workflow_steps": 0,
            "acceptance_command_executions": 0,
        },
        "effective_limits": {
            "max_provider_calls_total": 3,
            "max_automatic_continuations": 1,
            "max_correction_attempts": 1,
            "max_taskspec_executions": 6,
            "max_workflow_steps_total": 6,
            "max_acceptance_commands": 6,
        },
    }
    for name in tuple(progress["counters"]):
        before = dict(progress["counters"])
        increment_counter(progress, name)
        changed = [key for key in before if before[key] != progress["counters"][key]]
        assert changed == [name]
    assert progress["counters"]["initial_provider_calls"] == 1
    assert progress["counters"]["automatic_continuations"] == 1
    assert progress["counters"]["correction_attempts"] == 1
    try:
        increment_counter(progress, "correction_attempts")
    except FusionPolicyStop as exc:
        assert exc.reason == "ENVELOPE_BUDGET_EXHAUSTED"
    else:
        raise AssertionError("provider aggregate budget widened")


def test_state_transitions_restart_identity_and_digest() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary) / "repo"
        _repository(root)
        contract = build_acceptance_contract(root, _request())
        session = create_session(root, title="state test", provider="codex")
        progress = create_fusion_session(root, session, contract)
        directory = _fusion_dir(root, session["session_id"])
        transition_fusion_state(
            directory,
            contract,
            progress,
            "GROUNDED",
            event_type="test_grounded",
            reason="deterministic test",
        )
        try:
            transition_fusion_state(
                directory,
                contract,
                progress,
                "ACCEPTED",
                event_type="illegal",
                reason="illegal test",
            )
        except FusionInputError:
            pass
        else:
            raise AssertionError("illegal state transition accepted")
        _, loaded_contract, _, loaded_progress = load_fusion_session(root, session["session_id"])
        assert loaded_progress["state"] == "GROUNDED"
        digest = render_acceptance_digest(loaded_contract, loaded_progress)
        assert len(digest.splitlines()) == 13
        assert digest == (directory / "digest.md").read_text(encoding="utf-8")
        session_dir = root / ".workbench" / "sessions" / session["session_id"]
        moved = root / ".workbench" / "sessions" / "missing-session"
        session_dir.rename(moved)
        try:
            load_fusion_session(root, session["session_id"])
        except FusionInputError:
            pass
        else:
            raise AssertionError("Fusion loaded without underlying repository session")


def test_baseline_drift_blocks_continue_before_activity() -> None:
    from ai_fusion_session import continue_development

    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary) / "repo"
        _repository(root)
        contract = build_acceptance_contract(root, _request())
        session = create_session(root, title="drift test", provider="codex")
        create_fusion_session(root, session, contract)
        (root / "app.txt").write_text("external\n", encoding="utf-8")
        progress, code = continue_development(root, session["session_id"])
        assert code == 3
        assert progress["state"] == "BLOCKED"
        assert progress["stop_reason"] == "BASELINE_DRIFT"
        assert progress["counters"]["initial_provider_calls"] == 0


def _run_vertical(proposal: dict) -> tuple[Path, subprocess.CompletedProcess[str], str]:
    temporary = tempfile.TemporaryDirectory()
    base = Path(temporary.name)
    root = base / "repo"
    _repository(root)
    contract_path = base / "contract.json"
    contract_path.write_text(json.dumps(_request()), encoding="utf-8")
    fake = base / "bin" / "codex"
    _fake_codex(fake, proposal)
    environment = dict(os.environ)
    environment["PATH"] = str(fake.parent) + os.pathsep + environment.get("PATH", "")
    preview = subprocess.run(
        [str(REPO_ROOT / "ai"), "develop", "goal", str(contract_path)],
        cwd=root,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
        timeout=30,
    )
    assert preview.returncode == 0, preview.stderr
    assert not (root / ".workbench").exists()
    approval = json.loads(preview.stdout)["approval_digest"]
    completed = subprocess.run(
        [str(REPO_ROOT / "ai"), "develop", "start", str(contract_path), approval],
        cwd=root,
        env=environment,
        text=True,
        capture_output=True,
        check=False,
        timeout=60,
    )
    # Keep the TemporaryDirectory alive until the caller's assertions finish.
    completed._fusion_temporary = temporary  # type: ignore[attr-defined]
    return root, completed, approval


def _assert_invalid_status(root: Path, session_id: str) -> None:
    completed = subprocess.run(
        [str(REPO_ROOT / "ai"), "develop", "status", session_id],
        cwd=root,
        text=True,
        capture_output=True,
        check=False,
    )
    assert completed.returncode == 2
    assert completed.stdout == ""
    assert "ERROR" in completed.stderr
    assert "Traceback" not in completed.stderr


def test_offline_successful_develop_start_vertical_slice() -> None:
    root, completed, _ = _run_vertical(_proposal())
    assert completed.returncode == 0, completed.stderr
    assert completed.stderr == ""
    assert len(completed.stdout.splitlines()) == 13
    assert "State: ACCEPTED (-)" in completed.stdout
    assert (root / "app.txt").read_text(encoding="utf-8") == "beta\n"
    fusion_dirs = list((root / ".workbench" / "fusion").iterdir())
    assert len(fusion_dirs) == 1
    directory = fusion_dirs[0]
    assert {item.name for item in directory.iterdir()} == {
        "goal.json",
        "baseline.json",
        "context",
        "events.jsonl",
        "progress.json",
        "results",
        "digest.md",
    }
    request_record = json.loads(next((directory / "results").glob("*-request.json")).read_text())
    authority = request_record["request"]["authority"]
    assert authority == {
        "mode": "proposal_only",
        "allowed_paths": ["app.txt"],
        "mutation_authorized": False,
        "execution_authorized": False,
    }
    assert list((root / ".workbench" / "tasks").glob("*/report.json"))
    status = subprocess.run(
        [str(REPO_ROOT / "ai"), "develop", "status", directory.name],
        cwd=root,
        text=True,
        capture_output=True,
        check=False,
    )
    assert status.returncode == 0, status.stderr
    assert status.stdout == completed.stdout
    json_status = subprocess.run(
        [str(REPO_ROOT / "ai"), "develop", "status", directory.name, "--json"],
        cwd=root,
        text=True,
        capture_output=True,
        check=False,
    )
    assert json_status.returncode == 0, json_status.stderr
    status_record = json.loads(json_status.stdout)
    assert status_record["state"] == "ACCEPTED"
    assert status_record["digest"] == completed.stdout


def test_corrupt_context_manifest_is_invalid_cli_input() -> None:
    root, completed, _ = _run_vertical(_proposal())
    assert completed.returncode == 0, completed.stderr
    directory = next((root / ".workbench" / "fusion").iterdir())
    manifest_path = next((directory / "context").glob("*.json"))
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["canonical_digest"] = "0" * 64
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    _assert_invalid_status(root, directory.name)


def test_schema_invalid_runtime_wrapper_is_invalid_cli_input() -> None:
    root, completed, _ = _run_vertical(_proposal())
    assert completed.returncode == 0, completed.stderr
    directory = next((root / ".workbench" / "fusion").iterdir())
    runtime_path = next((directory / "results").glob("*-runtime.json"))
    wrapper = json.loads(runtime_path.read_text(encoding="utf-8"))
    del wrapper["result"]["status"]
    wrapper["artifact_digest"] = _digest(wrapper)
    runtime_path.write_text(json.dumps(wrapper), encoding="utf-8")
    _assert_invalid_status(root, directory.name)


def test_feedback_ready_recovery_uses_persisted_policy_exit() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        root = base / "repo"
        _repository(root)
        contract = build_acceptance_contract(root, _request())
        fake = base / "bin" / "codex"
        _fake_codex(fake, _proposal())
        environment = {
            "PATH": str(fake.parent) + os.pathsep + os.environ.get("PATH", ""),
        }

        def policy_stop(workflow: dict, **_: object) -> tuple[dict, int]:
            step = workflow["steps"][0]["task_spec"]
            result = _workflow_result(
                workflow,
                outcome="POLICY_STOP",
                success=False,
                steps=[
                    {
                        "step": 1,
                        "task_id": step["task_id"],
                        "terminal_outcome": "POLICY_STOP",
                        "task_success": False,
                        "capsule_dir": None,
                        "proof_verification": None,
                        "error_type": "TargetFilePolicyError",
                        "message": "deterministic policy stop",
                    }
                ],
                stopped_at_step=1,
                changed_files=[],
            )
            return result, EXIT_POLICY_STOP

        with (
            patch.dict(os.environ, environment),
            patch("ai_fusion_session.run_workflow", side_effect=policy_stop),
            patch("ai_fusion_session._decide", side_effect=KeyboardInterrupt),
        ):
            try:
                start_development(root, _request(), contract["approval_digest"])
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError("FEEDBACK_READY interruption was not simulated")

        directory = next((root / ".workbench" / "fusion").iterdir())
        persisted = json.loads((directory / "progress.json").read_text(encoding="utf-8"))
        assert persisted["state"] == "FEEDBACK_READY"
        with patch(
            "ai_fusion_session.CodexCodingAgentRuntimeAdapter.start",
            side_effect=AssertionError("provider must not be called during policy-stop recovery"),
        ) as provider_call:
            progress, code = continue_development(root, directory.name)
        provider_call.assert_not_called()
        assert code == 3
        assert progress["state"] == "BLOCKED"
        assert progress["stop_reason"] == "INVALID_PROVIDER_RESULT"
        assert progress["counters"]["correction_attempts"] == 0
        assert progress["counters"]["automatic_continuations"] == 0


def _artifact_snapshot(root: Path) -> dict[str, bytes]:
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def test_terminal_sessions_reject_continue_without_mutation() -> None:
    paths = {
        "ACCEPTED": [
            "GROUNDED", "MODEL_ACTIVE", "PREVIEW_READY", "APPROVED",
            "EXECUTING", "FEEDBACK_READY", "ACCEPTED",
        ],
        "BLOCKED": ["BLOCKED"],
        "CANCELLED": ["CANCELLED"],
    }
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary) / "repo"
        _repository(root)
        contract = build_acceptance_contract(root, _request())
        for terminal_state, transitions in paths.items():
            session = create_session(root, title=terminal_state, provider="codex")
            progress = create_fusion_session(root, session, contract)
            directory = _fusion_dir(root, session["session_id"])
            for state in transitions:
                transition_fusion_state(
                    directory,
                    contract,
                    progress,
                    state,
                    event_type="terminal_test",
                    reason=f"deterministic transition to {state}",
                )
            counters = dict(progress["counters"])
            before = _artifact_snapshot(root / ".workbench")
            completed = subprocess.run(
                [str(REPO_ROOT / "ai"), "develop", "continue", session["session_id"]],
                cwd=root,
                text=True,
                capture_output=True,
                check=False,
            )
            after = _artifact_snapshot(root / ".workbench")
            assert completed.returncode == 2
            assert "ERROR" in completed.stderr
            assert "Traceback" not in completed.stderr
            assert before == after
            loaded = json.loads((directory / "progress.json").read_text(encoding="utf-8"))
            assert loaded["state"] == terminal_state
            assert loaded["counters"] == counters


def test_offline_out_of_scope_proposal_stops_without_target_mutation() -> None:
    root, completed, _ = _run_vertical(_proposal("outside.txt"))
    assert completed.returncode == 3, completed.stderr
    assert "ENVELOPE_SCOPE_VIOLATION" in completed.stdout
    assert (root / "app.txt").read_text(encoding="utf-8") == "alpha\n"
    assert not (root / "outside.txt").exists()
    assert _git(root, "status", "--short") == ""
    progress = json.loads(next((root / ".workbench" / "fusion").glob("*/progress.json")).read_text())
    assert progress["counters"]["taskspec_executions"] == 0
    assert progress["counters"]["acceptance_command_executions"] == 0


def test_state_set_is_exact() -> None:
    assert set(FUSION_STATE_TRANSITIONS) == {
        "CREATED", "GROUNDED", "MODEL_ACTIVE", "PREVIEW_READY", "APPROVED",
        "EXECUTING", "FEEDBACK_READY", "CONTINUING", "ACCEPTED", "BLOCKED", "CANCELLED",
    }
    assert sum(bool(targets) for state, targets in FUSION_STATE_TRANSITIONS.items() if state not in {"ACCEPTED", "BLOCKED", "CANCELLED"}) == 8


def main() -> None:
    tests = [
        test_contract_exact_validation_digest_and_clamp,
        test_wrong_approval_digest_creates_no_session_or_fusion_mutation,
        test_envelope_never_raises_taskspec_ceiling_and_gate_order,
        test_six_counters_are_independent_and_provider_total_is_bounded,
        test_state_transitions_restart_identity_and_digest,
        test_baseline_drift_blocks_continue_before_activity,
        test_offline_successful_develop_start_vertical_slice,
        test_corrupt_context_manifest_is_invalid_cli_input,
        test_schema_invalid_runtime_wrapper_is_invalid_cli_input,
        test_feedback_ready_recovery_uses_persisted_policy_exit,
        test_terminal_sessions_reject_continue_without_mutation,
        test_offline_out_of_scope_proposal_stops_without_target_mutation,
        test_state_set_is_exact,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} Fusion session tests passed.")


if __name__ == "__main__":
    main()
