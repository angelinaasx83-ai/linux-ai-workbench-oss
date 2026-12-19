#!/usr/bin/env python3
"""Focused deterministic offline tests for P17.2 blocker recovery."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

import ai_blocker_recovery
from ai_blocker_recovery import (
    RECOVERY_AUTHORITY,
    RecoveryInputError,
    build_plan,
    classify_blocker,
    load_recovery,
    resume_recovery,
    select_candidate,
    start_recovery,
    status_record,
    validate_candidate_result,
    validate_plan,
)
from ai_goal_controller import build_plan as build_goal_plan
from ai_goal_controller import start_controller
from ai_sessions import _digest
from test_ai_goal_controller import _environment, _repository, _request, _routing


REPO_ROOT = Path(__file__).resolve().parents[1]
RECOVERY_STOPS = {
    "canonical_repository_changed": True,
    "approval_mismatch": True,
    "authority_expansion": True,
    "candidate_isolation_failure": True,
    "candidate_evidence_invalid": True,
    "candidate_budget_exhausted": True,
}


def _git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", "-C", str(root), *args], text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _one_milestone_request() -> dict:
    request = _request(automatic=0)
    request["milestones"] = request["milestones"][:1]
    request["limits"] = {"max_milestones": 1, "max_automatic_continuations": 0}
    return request


def _bad_codex(base: Path) -> dict[str, str]:
    environment = _environment(base)
    executable = base / "bin" / "codex"
    executable.write_text(
        "#!/usr/bin/env python3\n"
        "import json, pathlib, sys\n"
        "args = sys.argv[1:]\n"
        "if args == ['--version']:\n"
        "    print('codex-cli recovery-offline')\n"
        "elif args == ['login', 'status']:\n"
        "    raise SystemExit(0)\n"
        "elif args and args[0] == 'exec':\n"
        "    output = pathlib.Path(args[args.index('--output-last-message') + 1])\n"
        "    output.write_text(json.dumps({'steps': []}), encoding='utf-8')\n"
        "else:\n"
        "    raise SystemExit(2)\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    return environment


def _blocked_provider_output(root: Path, base: Path) -> tuple[dict, dict[str, str]]:
    goal_plan = build_goal_plan(root, _one_milestone_request())
    environment = _bad_codex(base)
    with patch.dict(os.environ, environment, clear=True):
        progress, code = start_controller(root, goal_plan, goal_plan["approval_digest"])
    assert code == 3
    assert progress["state"] == "BLOCKED"
    source, blocker = classify_blocker(root, progress["controller_id"])
    assert blocker["category"] == "PROVIDER_OUTPUT"
    assert blocker["code"] == "INVALID_PROVIDER_RESULT"
    assert source["fusion_progress_digest"] is not None
    return progress, environment


def _recovery_request(controller_id: str, *, recovery_id: str = "recovery-0123456789abcdef") -> dict:
    return {
        "schema_version": 1,
        "record_type": "blocker_recovery_request",
        "recovery_id": recovery_id,
        "controller_id": controller_id,
        "candidates": [{"candidate_id": "candidate-a", "routing_decision": _routing("codex")}],
        "limits": {"max_candidates": 1},
        "stop_conditions": dict(RECOVERY_STOPS),
    }


def test_plan_is_grounded_bounded_and_preserves_authority() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        root = base / "repo"
        _repository(root)
        blocked, _ = _blocked_provider_output(root, base)
        plan = build_plan(root, _recovery_request(blocked["controller_id"]))
        assert validate_plan(plan) == plan
        assert plan["blocker"]["category"] == "PROVIDER_OUTPUT"
        assert plan["recovery_decision"]["outcome"] == "ISOLATED_CANDIDATES"
        assert plan["limits"] == {"max_candidates": 1}
        assert plan["authority"] == RECOVERY_AUTHORITY
        assert plan["authority"]["canonical_branch_mutation_authorized"] is False
        assert plan["authority"]["selection_application_authorized"] is False
        ownership = plan["candidates"][0]["ownership"]
        assert ownership["branch"] == "operations/recovery-0123456789abcdef/candidate-a"
        assert ownership["base_head"] == _git(root, "rev-parse", "HEAD")
        malformed = _recovery_request(blocked["controller_id"], recovery_id="recovery-fedcba9876543210")
        malformed["candidates"][0]["routing_decision"]["quality_score"] = 9
        try:
            build_plan(root, malformed)
        except RecoveryInputError as exc:
            assert "Forbidden invented field" in str(exc)
        else:
            raise AssertionError("invented quality score was accepted")


def test_wrong_digest_creates_no_recovery_or_isolation() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        root = base / "repo"
        _repository(root)
        blocked, _ = _blocked_provider_output(root, base)
        plan = build_plan(root, _recovery_request(blocked["controller_id"]))
        try:
            start_recovery(root, plan, "0" * 64)
        except RecoveryInputError:
            pass
        else:
            raise AssertionError("wrong recovery approval digest was accepted")
        assert not (root / ".workbench" / "recoveries").exists()
        assert "operations/recovery-0123456789abcdef/candidate-a" not in _git(root, "branch", "--format=%(refname:short)")


def test_offline_cli_candidate_vertical_slice_preserves_canonical_checkout() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        root = base / "repo"
        _repository(root)
        blocked, _ = _blocked_provider_output(root, base)
        environment = _environment(base / "good")
        before = {
            "head": _git(root, "rev-parse", "HEAD"),
            "branch": _git(root, "branch", "--show-current"),
            "status": _git(root, "status", "--short"),
            "app": (root / "app.txt").read_text(encoding="utf-8"),
        }
        request_path = base / "recovery-request.json"
        plan_path = base / "recovery-plan.json"
        request_path.write_text(json.dumps(_recovery_request(blocked["controller_id"])), encoding="utf-8")
        preview = subprocess.run(
            [str(REPO_ROOT / "ai"), "develop", "recovery", "plan", str(request_path)],
            cwd=root, env=environment, text=True, capture_output=True, check=False, timeout=30,
        )
        assert preview.returncode == 0, preview.stderr
        plan = json.loads(preview.stdout)
        plan_path.write_text(json.dumps(plan), encoding="utf-8")
        completed = subprocess.run(
            [str(REPO_ROOT / "ai"), "develop", "recovery", "run", str(plan_path), plan["approval_digest"]],
            cwd=root, env=environment, text=True, capture_output=True, check=False, timeout=90,
        )
        assert completed.returncode == 0, completed.stderr
        status = json.loads(completed.stdout)
        assert status["state"] == "SELECTED"
        assert status["selection"] == {
            "outcome": "SELECTED",
            "selected_candidate_id": "candidate-a",
            "reason": "ONLY_FACTUALLY_ACCEPTED_CANDIDATE",
        }
        assert status["results"][0]["acceptance"]["all_passed"] is True
        assert status["results"][0]["proof"]["verdict"] == "PASS"
        assert status["authority"]["selection_application_authorized"] is False
        assert before == {
            "head": _git(root, "rev-parse", "HEAD"),
            "branch": _git(root, "branch", "--show-current"),
            "status": _git(root, "status", "--short"),
            "app": (root / "app.txt").read_text(encoding="utf-8"),
        }
        worktree = Path(plan["candidates"][0]["ownership"]["worktree_path"])
        assert worktree.exists()
        assert (worktree / "app.txt").read_text(encoding="utf-8") == "beta\n"
        assert _git(worktree, "branch", "--show-current") == plan["candidates"][0]["ownership"]["branch"]
        status_cli = subprocess.run(
            [str(REPO_ROOT / "ai"), "develop", "recovery", "status", status["recovery_id"]],
            cwd=root, env=environment, text=True, capture_output=True, check=False,
        )
        assert status_cli.returncode == 0, status_cli.stderr
        assert json.loads(status_cli.stdout) == status


def test_distinct_accepted_changes_require_explicit_no_selection() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        root = base / "repo"
        _repository(root)
        blocked, _ = _blocked_provider_output(root, base)
        plan = build_plan(root, _recovery_request(blocked["controller_id"]))
        with patch.dict(os.environ, _environment(base / "good"), clear=True):
            progress, code = start_recovery(root, plan, plan["approval_digest"])
        assert code == 0 and progress["state"] == "SELECTED"
        directory, _, _ = load_recovery(root, plan["recovery_id"])
        first = validate_candidate_result(
            json.loads((directory / "candidates" / "candidate-a.json").read_text(encoding="utf-8"))
        )
        second = json.loads(json.dumps(first))
        second["candidate_id"] = "candidate-b"
        second["provider_id"] = "claude"
        second["diff"]["change_digest"] = hashlib.sha256(b"distinct factual change").hexdigest()
        second["artifact_digest"] = _digest(second)
        assert select_candidate([first, validate_candidate_result(second)]) == {
            "outcome": "NO_SELECTION",
            "selected_candidate_id": None,
            "reason": "HUMAN_DECISION_REQUIRED_FOR_DISTINCT_ACCEPTED_CHANGES",
        }
        second["diff"]["change_digest"] = first["diff"]["change_digest"]
        second["artifact_digest"] = _digest(second)
        assert select_candidate([validate_candidate_result(second), first])["selected_candidate_id"] == "candidate-a"


def test_interrupted_worktree_checkpoint_resumes_without_duplicate_candidate() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        root = base / "repo"
        _repository(root)
        blocked, _ = _blocked_provider_output(root, base)
        plan = build_plan(
            root,
            _recovery_request(blocked["controller_id"], recovery_id="recovery-1111111111111111"),
        )
        real_save = ai_blocker_recovery._save_progress
        interrupted = False

        def save_then_interrupt(directory: Path, progress: dict) -> None:
            nonlocal interrupted
            real_save(directory, progress)
            if not interrupted and progress["candidates"][0]["status"] == "WORKTREE_READY":
                interrupted = True
                raise KeyboardInterrupt("simulated recovery interruption")

        environment = _environment(base / "good")
        with patch.dict(os.environ, environment, clear=True), patch(
            "ai_blocker_recovery._save_progress", side_effect=save_then_interrupt
        ):
            try:
                start_recovery(root, plan, plan["approval_digest"])
            except KeyboardInterrupt:
                pass
            else:
                raise AssertionError("candidate checkpoint interruption was not simulated")
        _, _, checkpoint = load_recovery(root, plan["recovery_id"])
        assert checkpoint["candidates"][0]["status"] == "WORKTREE_READY"
        assert checkpoint["counters"] == {"candidates_started": 1, "candidates_completed": 0}
        with patch.dict(os.environ, environment, clear=True):
            recovered, code = resume_recovery(root, plan["recovery_id"])
        assert code == 0
        assert recovered["state"] == "SELECTED"
        assert recovered["counters"] == {"candidates_started": 1, "candidates_completed": 1}
        branch = plan["candidates"][0]["ownership"]["branch"]
        assert _git(root, "branch", "--format=%(refname:short)").splitlines().count(branch) == 1


def test_policy_blocker_escalates_without_candidate_or_silent_fallback() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        root = base / "repo"
        _repository(root)
        goal_plan = build_goal_plan(root, _one_milestone_request())
        with patch.dict(os.environ, _environment(base, outside=True), clear=True):
            blocked, code = start_controller(root, goal_plan, goal_plan["approval_digest"])
        assert code == 3 and blocked["state"] == "BLOCKED"
        source, blocker = classify_blocker(root, blocked["controller_id"])
        assert source["fusion_progress_digest"] is not None
        assert blocker["category"] == "POLICY_SCOPE"
        request = _recovery_request(
            blocked["controller_id"], recovery_id="recovery-2222222222222222"
        )
        request["candidates"] = []
        request["limits"] = {"max_candidates": 0}
        plan = build_plan(root, request)
        progress, recovery_code = start_recovery(root, plan, plan["approval_digest"])
        assert recovery_code == 3
        assert progress["state"] == "NO_SELECTION"
        assert progress["selection"]["reason"] == "BLOCKER_REQUIRES_HUMAN_ESCALATION"
        assert not (root.parent / f".{root.name}-worktrees" / plan["recovery_id"]).exists()


def test_dirty_canonical_base_forces_explicit_no_recovery_decision() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        root = base / "repo"
        _repository(root)
        blocked, _ = _blocked_provider_output(root, base)
        (root / "app.txt").write_text("external change\n", encoding="utf-8")
        request = _recovery_request(
            blocked["controller_id"], recovery_id="recovery-4444444444444444"
        )
        request["candidates"] = []
        request["limits"] = {"max_candidates": 0}
        plan = build_plan(root, request)
        assert plan["blocker"]["category"] == "PROVIDER_OUTPUT"
        assert plan["recovery_decision"] == {
            "outcome": "ESCALATE_NO_RECOVERY",
            "reason": "Canonical worktree changes prevent reconstruction of an exact isolated candidate base.",
            "candidate_evaluation_authorized": False,
        }
        progress, code = start_recovery(root, plan, plan["approval_digest"])
        assert code == 3
        assert progress["state"] == "NO_SELECTION"
        assert progress["selection"]["reason"] == "BLOCKER_REQUIRES_HUMAN_ESCALATION"


def test_failed_candidate_is_recorded_without_unplanned_fallback() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        root = base / "repo"
        _repository(root)
        blocked, environment = _blocked_provider_output(root, base)
        plan = build_plan(
            root,
            _recovery_request(blocked["controller_id"], recovery_id="recovery-3333333333333333"),
        )
        with patch.dict(os.environ, environment, clear=True):
            progress, code = start_recovery(root, plan, plan["approval_digest"])
        assert code == 3
        assert progress["state"] == "NO_SELECTION"
        assert progress["counters"] == {"candidates_started": 1, "candidates_completed": 1}
        status = status_record(root, plan["recovery_id"])
        assert status["results"][0]["state"] == "BLOCKED"
        assert status["selection"]["reason"] == "NO_FACTUALLY_ACCEPTED_CANDIDATE"
        assert len(status["candidates"]) == 1


def main() -> None:
    tests = [
        test_plan_is_grounded_bounded_and_preserves_authority,
        test_wrong_digest_creates_no_recovery_or_isolation,
        test_offline_cli_candidate_vertical_slice_preserves_canonical_checkout,
        test_distinct_accepted_changes_require_explicit_no_selection,
        test_interrupted_worktree_checkpoint_resumes_without_duplicate_candidate,
        test_policy_blocker_escalates_without_candidate_or_silent_fallback,
        test_dirty_canonical_base_forces_explicit_no_recovery_decision,
        test_failed_candidate_is_recorded_without_unplanned_fallback,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} blocker recovery tests passed.")


if __name__ == "__main__":
    main()
