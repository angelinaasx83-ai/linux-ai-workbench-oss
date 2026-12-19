#!/usr/bin/env python3
"""Deterministic tests for factual P15.2 Fusion feedback packets."""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

from ai_coding_agent_runtime import _digest as runtime_digest
from ai_fusion_feedback import (
    FORBIDDEN_PACKET_KEYS,
    FusionFeedbackError,
    MAX_PACKET_BYTES,
    MAX_STREAM_CHARS,
    SYSTEM_CRITERION_IDS,
    _artifact_digest,
    _packet_fact_digest,
    build_feedback_packet,
    project_feedback_for_provider,
    validate_feedback_packet,
)
from ai_workflow_runner import build_bounded_workflow, run_workflow


def _git(root: Path, *args: str) -> None:
    completed = subprocess.run(
        ["git", "-C", str(root), *args], text=True, capture_output=True, check=False
    )
    assert completed.returncode == 0, completed.stderr


def _command() -> list[str]:
    return [
        "python3",
        "-c",
        "from pathlib import Path; raise SystemExit(0 if Path('app.txt').read_text() == 'beta\\n' else 1)",
    ]


def _execution(root: Path, command: list[str] | None = None) -> tuple[dict, dict, dict, dict]:
    root.mkdir(parents=True, exist_ok=True)
    (root / ".gitignore").write_text(".workbench/\n", encoding="utf-8")
    (root / "app.txt").write_text("alpha\n", encoding="utf-8")
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Feedback Test")
    _git(root, "config", "user.email", "feedback@example.invalid")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "fixture")
    selected_command = command or _command()
    goal = {
        "schema_version": 1,
        "record_type": "bounded_workflow_goal",
        "workflow_id": "FEEDBACK-001",
        "goal": "Replace alpha with beta",
        "repository_root": str(root),
        "steps": [
            {
                "task_id": "FEEDBACK-001",
                "target_file": "app.txt",
                "edit": {"type": "exact_text_replace", "old_text": "alpha\n", "new_text": "beta\n"},
                "acceptance_argv": selected_command,
                "verify_proof": True,
            }
        ],
    }
    workflow = build_bounded_workflow(goal)
    result, code = run_workflow(workflow)
    assert code == 0
    contract = {
        "required_criteria": [
            {"criterion_id": "CRIT-001", "argv": selected_command, "expected_exit_code": 0}
        ]
    }
    manifest = {
        "canonical_digest": "a" * 64,
        "projection_digest": "b" * 64,
    }
    runtime = {
        "output_artifact_digest": "c" * 64,
        "context_digest": "b" * 64,
        "input_artifact_digest": "d" * 64,
    }
    return result, contract, manifest, runtime


def _packet(root: Path) -> dict:
    result, contract, manifest, runtime = _execution(root)
    return build_feedback_packet(
        repository_root=root,
        session_id="session-0123456789abcdef",
        attempt_id="attempt-000001",
        workflow_result=result,
        contract=contract,
        context_manifest=manifest,
        runtime_result=runtime,
    )


def test_packet_copies_canonical_task_and_verifier_facts() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        packet = _packet(Path(temporary))
        assert packet["outcome"]["workflow_success"] is True
        assert packet["changed_files"] == ["app.txt"]
        assert packet["required_criteria"][0]["satisfied"] is True
        assert packet["required_criteria"][0]["actual_exit_code"] == 0
        assert packet["verifier"]["verdict"] == "PASS"
        assert packet["verifier"]["checks_passed"] == packet["verifier"]["checks_total"]
        assert packet["task_reports"][0]["target_file"] == "app.txt"
        assert packet["task_reports"][0]["evidence_complete"] is True
        assert packet["system_criteria"] == [
            {"criterion_id": criterion_id, "passed": True}
            for criterion_id in SYSTEM_CRITERION_IDS
        ]


def test_recursive_forbidden_keys_are_rejected() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        original = _packet(Path(temporary))
        for key in FORBIDDEN_PACKET_KEYS:
            packet = json.loads(json.dumps(original))
            packet["outcome"][key] = 1
            try:
                validate_feedback_packet(packet)
            except FusionFeedbackError as exc:
                assert "Forbidden feedback key" in str(exc)
            else:
                raise AssertionError(f"forbidden key accepted: {key}")


def test_stream_bounds_ordering_size_and_digest_stability() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        packet = _packet(Path(temporary))
        assert len(packet["stdout_excerpt"]) <= MAX_STREAM_CHARS
        assert len(packet["stderr_excerpt"]) <= MAX_STREAM_CHARS
        assert packet["changed_files"] == sorted(
            packet["changed_files"], key=lambda item: item.encode("utf-8")
        )
        assert len(json.dumps(packet, sort_keys=True, separators=(",", ":")).encode()) <= MAX_PACKET_BYTES
        assert validate_feedback_packet(packet) == packet
        duplicate = json.loads(json.dumps(packet))
        duplicate["packet_digest"] = _packet_fact_digest(duplicate)
        duplicate["artifact_digest"] = _artifact_digest(duplicate)
        assert duplicate["packet_digest"] == packet["packet_digest"]


def test_projection_is_derived_from_validated_packet() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        packet = _packet(Path(temporary))
        first = project_feedback_for_provider(packet)
        changed = json.loads(json.dumps(packet))
        changed["risk_signals"] = ["timeout"]
        changed["packet_digest"] = _packet_fact_digest(changed)
        changed["artifact_digest"] = _artifact_digest(changed)
        second = project_feedback_for_provider(changed)
        assert first != second
        assert runtime_digest(first) != runtime_digest(second)


def test_system_order_and_empty_streams_are_stable() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        packet = _packet(Path(temporary))
        assert [item["criterion_id"] for item in packet["system_criteria"]] == SYSTEM_CRITERION_IDS
        assert packet["stdout_excerpt"] == ""
        assert packet["stderr_excerpt"] == ""


def test_prior_canonical_feedback_is_carried_in_contract_order() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        base = Path(temporary)
        prior_root = base / "prior"
        current_root = base / "current"
        prior_command = [
            "python3",
            "-c",
            "from pathlib import Path; print('', end=''); raise SystemExit(0 if Path('app.txt').read_text() == 'beta\\n' else 1)",
        ]
        prior_result, _, manifest, runtime = _execution(prior_root, prior_command)
        prior = build_feedback_packet(
            repository_root=prior_root,
            session_id="session-0123456789abcdef",
            attempt_id="attempt-000001",
            workflow_result=prior_result,
            contract={
                "required_criteria": [
                    {"criterion_id": "CRIT-PRIOR", "argv": prior_command, "expected_exit_code": 0}
                ]
            },
            context_manifest=manifest,
            runtime_result=runtime,
        )
        current_result, _, manifest, runtime = _execution(current_root)
        contract = {
            "required_criteria": [
                {"criterion_id": "CRIT-PRIOR", "argv": prior_command, "expected_exit_code": 0},
                {"criterion_id": "CRIT-CURRENT", "argv": _command(), "expected_exit_code": 0},
            ]
        }
        current = build_feedback_packet(
            repository_root=current_root,
            session_id="session-0123456789abcdef",
            attempt_id="attempt-000002",
            workflow_result=current_result,
            contract=contract,
            context_manifest=manifest,
            runtime_result=runtime,
            prior_packets=[prior],
        )
        assert [item["criterion_id"] for item in current["required_criteria"]] == [
            "CRIT-PRIOR",
            "CRIT-CURRENT",
        ]
        assert all(item["satisfied"] for item in current["required_criteria"])


def main() -> None:
    tests = [
        test_packet_copies_canonical_task_and_verifier_facts,
        test_recursive_forbidden_keys_are_rejected,
        test_stream_bounds_ordering_size_and_digest_stability,
        test_projection_is_derived_from_validated_packet,
        test_system_order_and_empty_streams_are_stable,
        test_prior_canonical_feedback_is_carried_in_contract_order,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} Fusion feedback tests passed.")


if __name__ == "__main__":
    main()
