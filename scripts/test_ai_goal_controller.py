#!/usr/bin/env python3
"""Focused deterministic offline tests for P17.1 goal milestone delivery."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

import ai_goal_controller
from ai_coding_agent_runtime import RUNTIME_CONFIGURATION
from ai_fusion_session import build_acceptance_contract
from ai_goal_controller import (
    AUTHORITY,
    GoalControllerInputError,
    _create,
    _ensure_handoff,
    _reserve_milestone,
    build_plan,
    load_controller,
    resume_controller,
    start_controller,
    validate_plan,
)
from ai_provider_routing import _make_capability_decision
from ai_sessions import create_session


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
CONTROLLER_STOPS = {
    "repository_drift": True,
    "authority_expansion": True,
    "routing_failure": True,
    "handoff_failure": True,
    "milestone_failure": True,
    "continuation_budget_exhausted": True,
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
    (root / "second.txt").write_text("one\n", encoding="utf-8")
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Goal Controller Test")
    _git(root, "config", "user.email", "controller@example.invalid")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "fixture")
    _git(root, "remote", "add", "origin", "https://example.invalid/controller.git")
    _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")


def _identity(provider_id: str) -> dict:
    return {
        "provider_id": provider_id,
        "display_name": provider_id,
        "runtime_kind": RUNTIME_CONFIGURATION[provider_id]["runtime_kind"],
        "runtime_version": "offline-version",
        "model_id": None,
    }


def _routing(selected: str, *, identities: list[str] | None = None) -> dict:
    provider_ids = identities or [selected]
    request = {
        "routing_intent": "milestone_implementation",
        "required_capabilities": ["planning"],
    }
    return _make_capability_decision(
        request,
        outcome="SELECTED",
        selected=selected,
        eligible=[selected],
        rejected=[],
        identities=[_identity(provider_id) for provider_id in provider_ids],
        evidence_digest="1" * 64,
        trace=["offline:observed_capability_evidence"],
    )


def _criterion(path: str, expected: str) -> list[str]:
    return [
        "python3",
        "-c",
        f"from pathlib import Path; raise SystemExit(0 if Path({path!r}).read_text() == {expected!r} else 1)",
    ]


def _acceptance(path: str, old: str, new: str, criterion_id: str) -> dict:
    return {
        "schema_version": 1,
        "record_type": "fusion_acceptance_request",
        "goal": f"Replace {old.strip()} with {new.strip()} in {path}",
        "allowed_scope": [path],
        "permitted_classes": {"edit_types": ["exact_text_replace"], "workflow_max_steps": 1},
        "required_criteria": [
            {"criterion_id": criterion_id, "argv": _criterion(path, new), "expected_exit_code": 0}
        ],
        "aggregate_limits": {
            "max_provider_calls_total": 2,
            "max_automatic_continuations": 0,
            "max_correction_attempts": 1,
            "max_taskspec_executions": 2,
            "max_workflow_steps_total": 2,
            "max_acceptance_commands": 2,
        },
        "proof_requirements": {
            "verify_proof": True,
            "required_verdict": "PASS",
            "required_system_criteria": SYSTEM_IDS,
        },
        "stop_conditions": dict(STOP_FIELDS),
        "test_only": False,
    }


def _request(*, automatic: int = 1, providers: tuple[str, str] = ("codex", "codex")) -> dict:
    first_route = _routing(providers[0])
    second_identities = list(dict.fromkeys((providers[0], providers[1])))
    second_route = _routing(providers[1], identities=second_identities)
    return {
        "schema_version": 1,
        "record_type": "goal_milestone_request",
        "goal": "Complete two exact accepted repository milestones",
        "milestones": [
            {
                "milestone_id": "MILESTONE-001",
                "title": "Update the first file",
                "acceptance_request": _acceptance("app.txt", "alpha\n", "beta\n", "CRIT-001"),
                "routing_decision": first_route,
            },
            {
                "milestone_id": "MILESTONE-002",
                "title": "Update the second file",
                "acceptance_request": _acceptance("second.txt", "one\n", "two\n", "CRIT-002"),
                "routing_decision": second_route,
            },
        ],
        "limits": {"max_milestones": 2, "max_automatic_continuations": automatic},
        "stop_conditions": dict(CONTROLLER_STOPS),
    }


def _fake_codex(path: Path, *, outside: bool = False) -> None:
    first_target = "outside.txt" if outside else "app.txt"
    path.parent.mkdir(parents=True)
    path.write_text(
        "#!/usr/bin/env python3\n"
        "import json, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "if args == ['--version']:\n"
        "    print('codex-cli controller-offline')\n"
        "elif args == ['login', 'status']:\n"
        "    raise SystemExit(0)\n"
        "elif args and args[0] == 'exec':\n"
        "    prompt = sys.stdin.read()\n"
        "    output = pathlib.Path(args[args.index('--output-last-message') + 1])\n"
        "    if 'Replace one with two in second.txt' in prompt:\n"
        "        target, old, new, criterion = 'second.txt', 'one\\n', 'two\\n', 'CRIT-002'\n"
        "    else:\n"
        f"        target, old, new, criterion = {first_target!r}, 'alpha\\n', 'beta\\n', 'CRIT-001'\n"
        "    command = ['python3', '-c', f\"from pathlib import Path; raise SystemExit(0 if Path({target!r}).read_text() == {new!r} else 1)\"]\n"
        "    proposal = {'steps': [{'task_id': criterion, 'target_file': target, 'edit': {'type': 'exact_text_replace', 'old_text': old, 'new_text': new, 'content': ''}, 'acceptance_argv': command, 'verify_proof': True}]}\n"
        "    output.write_text(json.dumps(proposal), encoding='utf-8')\n"
        "else:\n"
        "    raise SystemExit(2)\n",
        encoding="utf-8",
    )
    path.chmod(0o755)


def _environment(base: Path, *, outside: bool = False) -> dict[str, str]:
    fake = base / "bin" / "codex"
    _fake_codex(fake, outside=outside)
    environment = dict(os.environ)
    environment["PATH"] = str(fake.parent) + os.pathsep + environment.get("PATH", "")
    return environment


def test_plan_is_deterministic_grounded_and_authority_bound() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary) / "repo"
        _repository(root)
        first = build_plan(root, _request())
        second = build_plan(root, _request())
        assert first == second
        assert first["repository"]["head"] == _git(root, "rev-parse", "HEAD")
        assert first["authority"] == AUTHORITY
        assert first["authority"]["approval_expansion_authorized"] is False
        assert first["authority"]["provider_fallback_authorized"] is False
        assert validate_plan(first) == first
        malformed = _request()
        malformed["milestones"][0]["routing_decision"]["risk_score"] = 7
        try:
            build_plan(root, malformed)
        except GoalControllerInputError as exc:
            assert "Forbidden invented field" in str(exc)
        else:
            raise AssertionError("invented risk score was accepted")


def test_wrong_approval_digest_creates_no_controller() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary) / "repo"
        _repository(root)
        try:
            start_controller(root, _request(), "0" * 64)
        except GoalControllerInputError:
            pass
        else:
            raise AssertionError("wrong goal-plan approval digest was accepted")
        assert not (root / ".workbench").exists()


def test_two_milestone_offline_cli_vertical_slice() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        root = base / "repo"
        _repository(root)
        request_path = base / "request.json"
        plan_path = base / "plan.json"
        request_path.write_text(json.dumps(_request()), encoding="utf-8")
        environment = _environment(base)
        preview = subprocess.run(
            [str(REPO_ROOT / "ai"), "develop", "plan", str(request_path)],
            cwd=root, env=environment, text=True, capture_output=True, check=False, timeout=30,
        )
        assert preview.returncode == 0, preview.stderr
        plan = json.loads(preview.stdout)
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        completed = subprocess.run(
            [str(REPO_ROOT / "ai"), "develop", "run", str(plan_path), plan["approval_digest"]],
            cwd=root, env=environment, text=True, capture_output=True, check=False, timeout=90,
        )
        assert completed.returncode == 0, completed.stderr
        assert completed.stderr == ""
        status = json.loads(completed.stdout)
        assert status["state"] == "ACCEPTED"
        assert status["terminal_outcome"] == "GOAL_ACCEPTED"
        assert status["counters"] == {"milestones_started": 2, "milestones_accepted": 2, "automatic_continuations": 1}
        assert (root / "app.txt").read_text(encoding="utf-8") == "beta\n"
        assert (root / "second.txt").read_text(encoding="utf-8") == "two\n"
        assert len(list((root / ".workbench" / "fusion").iterdir())) == 2
        status_cli = subprocess.run(
            [str(REPO_ROOT / "ai"), "develop", "status", status["controller_id"]],
            cwd=root, env=environment, text=True, capture_output=True, check=False,
        )
        assert status_cli.returncode == 0, status_cli.stderr
        assert json.loads(status_cli.stdout) == status


def test_continuation_limit_pauses_then_manual_resume_completes() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        root = base / "repo"
        _repository(root)
        plan = build_plan(root, _request(automatic=0))
        with patch.dict(os.environ, _environment(base), clear=True):
            progress, code = start_controller(root, plan, plan["approval_digest"])
            assert code == 0
            assert progress["state"] == "PAUSED"
            assert progress["pause_reason"] == "AUTOMATIC_CONTINUATION_LIMIT_REACHED"
            progress, code = resume_controller(root, progress["controller_id"])
        assert code == 0
        assert progress["state"] == "ACCEPTED"
        assert progress["counters"]["automatic_continuations"] == 0


def test_reserved_child_recovers_without_duplicate_session() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        root = base / "repo"
        _repository(root)
        raw = _request(automatic=0)
        raw["milestones"] = raw["milestones"][:1]
        raw["limits"] = {"max_milestones": 1, "max_automatic_continuations": 0}
        plan = build_plan(root, raw)
        directory, progress = _create(root, plan)
        _reserve_milestone(root, directory, plan, progress)
        reserved = progress["active_fusion_session_id"]
        assert reserved is not None
        assert not (root / ".workbench" / "fusion" / reserved).exists()
        with patch.dict(os.environ, _environment(base), clear=True):
            recovered, code = resume_controller(root, progress["controller_id"])
        assert code == 0
        assert recovered["state"] == "ACCEPTED"
        assert recovered["milestones"][0]["fusion_session_id"] == reserved
        assert len(list((root / ".workbench" / "fusion").iterdir())) == 1


def test_existing_reserved_repository_session_recovers_projection() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        root = base / "repo"
        _repository(root)
        raw = _request(automatic=0)
        raw["milestones"] = raw["milestones"][:1]
        raw["limits"] = {"max_milestones": 1, "max_automatic_continuations": 0}
        plan = build_plan(root, raw)
        directory, progress = _create(root, plan)
        _reserve_milestone(root, directory, plan, progress)
        reserved = progress["active_fusion_session_id"]
        acceptance = raw["milestones"][0]["acceptance_request"]
        contract = build_acceptance_contract(root, acceptance)
        create_session(
            root,
            title=contract["goal"],
            provider="codex",
            session_id=reserved,
        )
        assert not (root / ".workbench" / "fusion" / reserved).exists()
        with patch.dict(os.environ, _environment(base), clear=True):
            recovered, code = resume_controller(root, progress["controller_id"])
        assert code == 0
        assert recovered["state"] == "ACCEPTED"
        assert recovered["milestones"][0]["fusion_session_id"] == reserved


def test_accepted_checkpoint_resume_does_not_double_count() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        root = base / "repo"
        _repository(root)
        raw = _request(automatic=0)
        raw["milestones"] = raw["milestones"][:1]
        raw["limits"] = {"max_milestones": 1, "max_automatic_continuations": 0}
        plan = build_plan(root, raw)
        real_save = ai_goal_controller._save
        interrupted = False

        def save_then_interrupt(directory: Path, progress: dict) -> None:
            nonlocal interrupted
            real_save(directory, progress)
            if (
                not interrupted
                and progress["state"] == "MILESTONE_ACTIVE"
                and progress["milestones"][0]["status"] == "ACCEPTED"
            ):
                interrupted = True
                raise KeyboardInterrupt("simulated accepted-checkpoint interruption")

        with patch.dict(os.environ, _environment(base), clear=True), patch(
            "ai_goal_controller._save", side_effect=save_then_interrupt
        ):
            try:
                start_controller(root, plan, plan["approval_digest"])
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError("accepted checkpoint interruption was not simulated")
        controller_id = next((root / ".workbench" / "goal-controllers").iterdir()).name
        _, _, checkpoint = load_controller(root, controller_id)
        assert checkpoint["milestones"][0]["status"] == "ACCEPTED"
        assert checkpoint["counters"]["milestones_accepted"] == 1
        recovered, code = resume_controller(root, controller_id)
        assert code == 0
        assert recovered["state"] == "ACCEPTED"
        assert recovered["counters"]["milestones_accepted"] == 1


def test_cross_provider_transition_persists_grounded_handoff() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        root = base / "repo"
        _repository(root)
        plan = build_plan(root, _request(automatic=0, providers=("codex", "claude")))
        with patch.dict(os.environ, _environment(base), clear=True):
            progress, code = start_controller(root, plan, plan["approval_digest"])
        assert code == 0 and progress["state"] == "PAUSED"
        directory, loaded_plan, loaded = load_controller(root, progress["controller_id"])
        _ensure_handoff(root, directory, loaded_plan, loaded, 1)
        packets = list((directory / "handoffs").glob("*.json"))
        assert len(packets) == 1
        packet = json.loads(packets[0].read_text(encoding="utf-8"))
        assert packet["source_provider"]["provider_id"] == "codex"
        assert packet["target_provider"]["provider_id"] == "claude"
        assert packet["authority"]["provider_invocation_authorized"] is False
        assert packet["feedback_references"]


def test_paused_repository_drift_blocks_before_next_milestone() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        root = base / "repo"
        _repository(root)
        plan = build_plan(root, _request(automatic=0))
        with patch.dict(os.environ, _environment(base), clear=True):
            progress, code = start_controller(root, plan, plan["approval_digest"])
        assert code == 0 and progress["state"] == "PAUSED"
        (root / "second.txt").write_text("external\n", encoding="utf-8")
        progress, code = resume_controller(root, progress["controller_id"])
        assert code == 3
        assert progress["state"] == "BLOCKED"
        assert progress["failure_reason"] == "REPOSITORY_DRIFT"
        assert progress["counters"]["milestones_started"] == 1
        assert len(list((root / ".workbench" / "fusion").iterdir())) == 1


def test_terminal_controller_rejects_resume_without_mutation() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        root = base / "repo"
        _repository(root)
        raw = _request(automatic=0)
        raw["milestones"] = raw["milestones"][:1]
        raw["limits"] = {"max_milestones": 1, "max_automatic_continuations": 0}
        plan = build_plan(root, raw)
        with patch.dict(os.environ, _environment(base), clear=True):
            progress, code = start_controller(root, plan, plan["approval_digest"])
        assert code == 0 and progress["state"] == "ACCEPTED"
        controller = root / ".workbench" / "goal-controllers" / progress["controller_id"]
        before = {path.relative_to(controller): path.read_bytes() for path in controller.rglob("*") if path.is_file()}
        try:
            resume_controller(root, progress["controller_id"])
        except GoalControllerInputError:
            pass
        else:
            raise AssertionError("terminal controller resumed")
        after = {path.relative_to(controller): path.read_bytes() for path in controller.rglob("*") if path.is_file()}
        assert after == before


def test_child_policy_stop_is_explicit_terminal_block() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        root = base / "repo"
        _repository(root)
        raw = _request(automatic=0)
        raw["milestones"] = raw["milestones"][:1]
        raw["limits"] = {"max_milestones": 1, "max_automatic_continuations": 0}
        plan = build_plan(root, raw)
        with patch.dict(os.environ, _environment(base, outside=True), clear=True):
            progress, code = start_controller(root, plan, plan["approval_digest"])
        assert code == 3
        assert progress["state"] == "BLOCKED"
        assert progress["terminal_outcome"] == "GOAL_BLOCKED"
        assert progress["failure_reason"] == "MILESTONE_BLOCKED"
        assert "ENVELOPE_SCOPE_VIOLATION" in progress["milestones"][0]["failure_reason"]
        assert not (root / "outside.txt").exists()


def main() -> None:
    tests = [
        test_plan_is_deterministic_grounded_and_authority_bound,
        test_wrong_approval_digest_creates_no_controller,
        test_two_milestone_offline_cli_vertical_slice,
        test_continuation_limit_pauses_then_manual_resume_completes,
        test_reserved_child_recovers_without_duplicate_session,
        test_existing_reserved_repository_session_recovers_projection,
        test_accepted_checkpoint_resume_does_not_double_count,
        test_cross_provider_transition_persists_grounded_handoff,
        test_paused_repository_drift_blocks_before_next_milestone,
        test_terminal_controller_rejects_resume_without_mutation,
        test_child_policy_stop_is_explicit_terminal_block,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} goal controller tests passed.")


if __name__ == "__main__":
    main()
