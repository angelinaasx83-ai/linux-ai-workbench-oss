#!/usr/bin/env python3
"""Targeted deterministic P20.1 mission and Model Access Kit tests."""

from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ai_mission as mission


WORKBENCH = Path(__file__).resolve().parent.parent
AGENTS = """# Dogfood project

## Product
Isolated mission target.

## Handoff essentials
- Use bounded proof.
"""
ROADMAP = """# Roadmap

| ID | Capability | Weight | Status | Evidence |
|---|---|---:|---|---|
| P1.1 | MVP | 100 | DONE | Git |
"""
STATE = """---
schema_version: 2
project: Mission Dogfood
current_phase: PROJECT_COMPLETE
current_milestone: PROJECT_COMPLETE
milestone_status: COMPLETE
weighted_progress: 100
last_verified_product_checkpoint: 0000000000000000000000000000000000000000
current_work_item: PROJECT_COMPLETE
work_item_status: COMPLETE
updated_at: 2026-07-21
---

# State

## Product position
Small isolated test repository.

## Verified product state
Baseline committed and clean.

## Current work item
Project complete before mission mutation.

## Active product milestone contract
No active milestone.

## Stop conditions
Stop on drift.

## Exact next action
Run one bounded mission.
"""


def _run(root: Path, *argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(argv), cwd=root, text=True, capture_output=True, check=False)


def _init_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "scripts").mkdir()
    (root / "AGENTS.md").write_text(AGENTS, encoding="utf-8")
    (root / "ROADMAP.md").write_text(ROADMAP, encoding="utf-8")
    (root / "STATE.md").write_text(STATE, encoding="utf-8")
    (root / "scripts" / "context.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (root / "scripts" / "handoff.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    (root / ".gitignore").write_text(".workbench/\n__pycache__/\n", encoding="utf-8")
    (root / "demo.txt").write_text("Hello old\n", encoding="utf-8")
    (root / "test_demo.py").write_text(
        "from pathlib import Path\nassert Path('demo.txt').read_text() == 'Hello new\\n'\n",
        encoding="utf-8",
    )
    assert _run(root, "git", "init", "-q", "-b", "main").returncode == 0
    assert _run(root, "git", "config", "user.email", "dogfood@example.invalid").returncode == 0
    assert _run(root, "git", "config", "user.name", "Mission Dogfood").returncode == 0
    assert _run(root, "git", "add", ".").returncode == 0
    committed = _run(root, "git", "commit", "-qm", "Create isolated mission fixture")
    assert committed.returncode == 0, committed.stderr
    assert _run(root, "git", "remote", "add", "origin", str(root)).returncode == 0
    assert _run(root, "git", "update-ref", "refs/remotes/origin/main", "HEAD").returncode == 0
    return root


@contextmanager
def isolated_repo() -> Iterator[Path]:
    with tempfile.TemporaryDirectory(prefix="workbench-mission-test-") as temporary:
        yield _init_repo(Path(temporary))


def _start(root: Path, *, mission_id: str = "mission-0000000000000001", provider: str = "manual", model: str | None = None) -> dict:
    return mission.start_mission(
        root, "Replace the isolated greeting", provider=provider, model=model,
        allowed_paths=["demo.txt"], acceptance=["python3 test_demo.py"], mission_id=mission_id,
    )


def _response(record: dict, pack: dict, **changes: object) -> dict:
    value = {
        "schema_version": 1, "record_type": mission.RESPONSE_TYPE,
        "mission_id": record["mission_id"], "provider_id": pack["provider_id"],
        "model_id": pack["model_id"], "role": pack["assigned_role"],
        "status": "proposal_ready", "repository_head": record["current_git_head"],
        "context_digest": pack["canonical_digests"]["context_digest"],
        "handoff_digest": pack["canonical_digests"]["handoff_digest"],
        "proposal": {"steps": [{
            "task_id": "MISSION-DEMO-001", "target_file": "demo.txt",
            "edit": {"type": "exact_text_replace", "old_text": "Hello old\n", "new_text": "Hello new\n", "content": ""},
            "acceptance_argv": ["python3", "test_demo.py"], "verify_proof": True,
        }]},
        "affected_paths": ["demo.txt"],
        "acceptance_mapping": {"demo.txt": ["python3", "test_demo.py"]},
        "assumptions": [], "uncertainty": None, "blocker": None,
        "evidence_references": [], "requested_next_action": "ingest_proposal",
        "mutation_authorized": False, "execution_authorized": False,
        "commit_authorized": False, "push_authorized": False, "merge_authorized": False,
        "result_digest": "",
    }
    value.update(changes)
    value["result_digest"] = mission._digest(value, "result_digest")
    return value


def _write_response(root: Path, value: dict, name: str = "response.json") -> Path:
    path = root / ".workbench" / "model-inputs" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(mission._canonical(value) + "\n", encoding="utf-8")
    return path


def _expect_error(callback, text: str) -> None:
    try:
        callback()
    except (mission.MissionError, mission.MissionPolicyStop) as exc:
        assert text.lower() in str(exc).lower(), (text, str(exc))
        return
    raise AssertionError(f"Expected rejection containing {text!r}")


def test_natural_text_start_and_persisted_identity() -> None:
    with isolated_repo() as root:
        record = mission.start_mission(root, "  Plain   natural goal  ", provider="custom", mission_id="mission-1000000000000001")
        assert record["mission_state"] == "APPROVAL_REQUIRED"
        assert record["normalized_goal"] == "Plain natural goal"
        loaded = mission.load_mission(root, record["mission_id"])
        assert loaded["mission_id"] == record["mission_id"]
        assert loaded["canonical_digest"] == record["canonical_digest"]
        approved = mission.approve_mission(
            root, record["mission_id"], allowed_paths=["demo.txt"], acceptance=["python3 test_demo.py"]
        )
        assert approved["mission_state"] == "AWAITING_MODEL"
        assert approved["context_references"]


def test_generated_id_contract_is_stable_after_creation() -> None:
    with isolated_repo() as root:
        record = mission.start_mission(root, "Generated identity")
        assert mission.MISSION_PATTERN.fullmatch(record["mission_id"])
        assert mission.load_mission(root, None)["mission_id"] == record["mission_id"]


def test_generic_and_provider_instruction_overlays() -> None:
    generic = mission.model_instructions("local-model")
    assert "proposal-only reasoning client" in generic
    assert "manual prompt/file mode" in generic
    assert "Codex CLI structured/headless" in mission._provider_overlay("codex")
    assert "Claude Code print/headless" in mission._provider_overlay("claude")
    assert "Gemini CLI headless" in mission._provider_overlay("gemini")
    assert "Grok Build headless" in mission._provider_overlay("grok")


def test_portable_pack_is_stable_secret_safe_and_machine_metadata_separated() -> None:
    with isolated_repo() as root:
        record = _start(root)
        os.environ["MISSION_TEST_SECRET"] = "SUPERSECRET-MISSION-VALUE"
        first, _ = mission.build_model_pack(root, record["mission_id"])
        second, _ = mission.build_model_pack(root, record["mission_id"])
        assert first["pack_digest"] == second["pack_digest"]
        assert "SUPERSECRET-MISSION-VALUE" not in mission._canonical(first)
        assert first["portable_metadata"]["credentials_included"] is False
        assert first["machine_metadata"] == {"repository_root": str(root), "required_for_grounding": True}
        assert first["assigned_role"] == "builder"


def test_manual_and_native_provider_modes_are_explicit() -> None:
    with isolated_repo() as root:
        record = _start(root)
        manual, _ = mission.build_model_pack(root, record["mission_id"], provider="unknown-model")
        assert manual["portable_metadata"]["manual_mode_available"] is True
        assert manual["portable_metadata"]["native_mode_available"] is False
        assert manual["portable_metadata"]["provider_readiness"] == "MANUAL_ONLY"
    with isolated_repo() as root:
        record = _start(root, mission_id="mission-0000000000000002", provider="codex")
        native, _ = mission.build_model_pack(root, record["mission_id"])
        assert native["portable_metadata"]["native_mode_available"] is True
        assert native["portable_metadata"]["provider_readiness"] in {"PASS", "WARNING", "NOT_READY", "POLICY_STOP"}
        assert native["portable_metadata"]["manual_mode_available"] is True


def test_valid_response_ingest_is_validation_only() -> None:
    with isolated_repo() as root:
        record = _start(root)
        pack, record = mission.build_model_pack(root, record["mission_id"])
        before = (root / "demo.txt").read_text(encoding="utf-8")
        ingested = mission.ingest_response(root, record["mission_id"], str(_write_response(root, _response(record, pack))))
        assert ingested["mission_state"] == "PROPOSAL_READY"
        assert (root / "demo.txt").read_text(encoding="utf-8") == before
        assert pack["authority_envelope"] == mission.AUTHORITY


def test_malformed_response_and_missing_digest_rejected() -> None:
    with isolated_repo() as root:
        record = _start(root)
        pack, record = mission.build_model_pack(root, record["mission_id"])
        prose = root / ".workbench" / "model-inputs" / "prose.txt"
        prose.parent.mkdir(parents=True, exist_ok=True)
        prose.write_text("I changed the file successfully", encoding="utf-8")
        _expect_error(lambda: mission.ingest_response(root, record["mission_id"], str(prose)), "load model response")
        invalid = _response(record, pack)
        invalid["result_digest"] = ""
        _expect_error(lambda: mission.validate_model_response(invalid, record, pack), "digest")


def test_provider_model_mission_and_head_mismatch_rejected() -> None:
    with isolated_repo() as root:
        record = _start(root, model="model-a")
        pack, record = mission.build_model_pack(root, record["mission_id"])
        for field, value, message in (
            ("provider_id", "other", "provider/model"), ("model_id", "model-b", "provider/model"),
            ("mission_id", "mission-ffffffffffffffff", "mission ID"),
            ("repository_head", "0" * 40, "HEAD"),
        ):
            altered = _response(record, pack, **{field: value})
            _expect_error(lambda altered=altered: mission.validate_model_response(altered, record, pack), message)


def test_context_and_handoff_digest_mismatch_rejected() -> None:
    with isolated_repo() as root:
        record = _start(root)
        pack, record = mission.build_model_pack(root, record["mission_id"])
        for field, message in (("context_digest", "context"), ("handoff_digest", "handoff")):
            altered = _response(record, pack, **{field: "f" * 64})
            _expect_error(lambda altered=altered: mission.validate_model_response(altered, record, pack), message)


def test_authority_expansion_and_undeclared_path_rejected() -> None:
    with isolated_repo() as root:
        record = _start(root)
        pack, record = mission.build_model_pack(root, record["mission_id"])
        expanded = _response(record, pack, execution_authorized=True)
        _expect_error(lambda: mission.validate_model_response(expanded, record, pack), "authority expansion")
        undeclared = _response(record, pack, affected_paths=["other.txt"])
        _expect_error(lambda: mission.validate_model_response(undeclared, record, pack), "undeclared path")


def test_acceptance_change_and_invented_evidence_rejected() -> None:
    with isolated_repo() as root:
        record = _start(root)
        pack, record = mission.build_model_pack(root, record["mission_id"])
        mapping = _response(record, pack, acceptance_mapping={"demo.txt": ["true"]})
        _expect_error(lambda: mission.validate_model_response(mapping, record, pack), "acceptance")
        evidence = _response(record, pack, evidence_references=[{"path": "fake"}])
        _expect_error(lambda: mission.validate_model_response(evidence, record, pack), "invents evidence")


def test_malformed_edit_rejected_before_execution() -> None:
    with isolated_repo() as root:
        record = _start(root)
        pack, record = mission.build_model_pack(root, record["mission_id"])
        altered = _response(record, pack)
        altered["proposal"]["steps"][0]["edit"]["old_text"] = "text that does not exist"
        altered["result_digest"] = mission._digest(altered, "result_digest")
        path = _write_response(root, altered)
        _expect_error(lambda: mission.ingest_response(root, record["mission_id"], str(path)), "preflight")
        assert (root / "demo.txt").read_text(encoding="utf-8") == "Hello old\n"


def test_pause_and_interruption_safe_resume() -> None:
    with isolated_repo() as root:
        record = _start(root)
        pack, record = mission.build_model_pack(root, record["mission_id"])
        record = mission.ingest_response(root, record["mission_id"], str(_write_response(root, _response(record, pack))))
        paused = mission.pause_mission(root, record["mission_id"])
        assert paused["mission_state"] == "PAUSED"
        restored, code = mission.resume_mission(root, record["mission_id"])
        assert code == 0 and restored["mission_state"] == "PROPOSAL_READY"
        restored["mission_state"] = "EXECUTING"
        restored["recovery_state"] = {"interrupted": True, "last_safe_state": "PROPOSAL_READY", "blocker": None}
        mission._save_mission(root, restored)
        completed, code = mission.resume_mission(root, record["mission_id"])
        assert code == 0 and completed["mission_state"] == "COMPLETED"


def test_completed_milestone_is_not_repeated() -> None:
    with isolated_repo() as root:
        completed = _complete(root)
        references = list(completed["acceptance_references"])
        resumed, code = mission.resume_mission(root, completed["mission_id"])
        assert code == 0
        assert resumed["continuation_counters"]["completed_milestones"] == 1
        assert resumed["acceptance_references"] == references


def test_corrupt_mission_and_repository_head_drift_fail_closed() -> None:
    with isolated_repo() as root:
        record = _start(root)
        path = root / ".workbench" / "missions" / record["mission_id"] / "mission.json"
        value = json.loads(path.read_text(encoding="utf-8"))
        value["original_goal"] = "tampered"
        path.write_text(json.dumps(value), encoding="utf-8")
        _expect_error(lambda: mission.load_mission(root, record["mission_id"]), "digest")
    with isolated_repo() as root:
        record = _start(root)
        (root / "unrelated.txt").write_text("drift\n", encoding="utf-8")
        assert _run(root, "git", "add", "unrelated.txt").returncode == 0
        assert _run(root, "git", "commit", "-qm", "Create drift").returncode == 0
        _expect_error(lambda: mission.load_mission(root, record["mission_id"]), "HEAD")
        stopped = _run(root, "python3", str(WORKBENCH / "scripts" / "ai_mission.py"), "status", record["mission_id"])
        assert stopped.returncode == mission.EXIT_POLICY
        persisted = mission.load_mission(root, record["mission_id"], verify_live=False)
        assert persisted["mission_state"] == "POLICY_STOP"
        assert persisted["final_outcome"] == "REPOSITORY_DRIFT_POLICY_STOP"


def test_factual_status_and_report_use_unavailable_metrics() -> None:
    with isolated_repo() as root:
        completed = _complete(root)
        status = mission.mission_status(completed)
        assert status["state"] == "COMPLETED" and status["proof_status"] == "PASS"
        report = mission.build_report(root, completed["mission_id"])
        assert report["terminal_outcome"] == "DONE_SUCCESS"
        assert report["metrics"] == {"provider_cost": "unavailable", "provider_tokens": "not_measured", "latency": "not_measured"}
        assert report["repository_start_head"] == report["repository_end_head"]


def _complete(root: Path, *, mission_id: str = "mission-0000000000000003") -> dict:
    record = _start(root, mission_id=mission_id)
    pack, record = mission.build_model_pack(root, record["mission_id"])
    record = mission.ingest_response(root, record["mission_id"], str(_write_response(root, _response(record, pack))))
    completed, code = mission.resume_mission(root, record["mission_id"])
    assert code == 0
    return completed


def run_retained_dogfood(root: Path) -> dict:
    _init_repo(root)
    initial_head = _run(root, "git", "rev-parse", "HEAD").stdout.strip()
    completed = _complete(root, mission_id="mission-d09f00d000000001")
    report = mission.build_report(root, completed["mission_id"])
    final_head = _run(root, "git", "rev-parse", "HEAD").stdout.strip()
    branch = _run(root, "git", "branch", "--show-current").stdout.strip()
    assert initial_head == final_head
    assert branch in {"main", "master"}
    assert report["terminal_outcome"] == "DONE_SUCCESS"
    assert (root / "demo.txt").read_text(encoding="utf-8") == "Hello new\n"
    mission_dir = root / ".workbench" / "missions" / completed["mission_id"]
    for name in ("mission.json", "context.json", "model-response.json", "proposal.json", "workflow-result.json", "feedback.json", "report.json"):
        assert (mission_dir / name).is_file(), name
    return {
        "dogfood": "PASS", "repository": str(root), "mission_id": completed["mission_id"],
        "head_unchanged": True, "canonical_main_mutated": False, "commit_push_merge_performed": False,
        "evidence_count": len(completed["evidence_references"]), "proof_count": len(completed["proof_references"]),
        "report": str(mission_dir / "report.json"),
    }


def test_complete_bounded_dogfood_without_commit_push_merge_or_cleanup() -> None:
    with isolated_repo() as root:
        initial_head = _run(root, "git", "rev-parse", "HEAD").stdout.strip()
        completed = _complete(root)
        assert completed["mission_state"] == "COMPLETED"
        assert completed["evidence_references"] and completed["proof_references"]
        assert _run(root, "git", "rev-parse", "HEAD").stdout.strip() == initial_head
        assert _run(root, "git", "status", "--short").stdout.strip() == "M demo.txt"
        assert (root / ".workbench" / "missions" / completed["mission_id"]).is_dir()


def test_cli_instructions_and_help_surface() -> None:
    help_result = _run(WORKBENCH, str(WORKBENCH / "ai"), "help")
    assert help_result.returncode == 0 and "./ai mission model-pack" in help_result.stdout
    instructions = _run(WORKBENCH, str(WORKBENCH / "ai"), "mission", "instructions", "local-model")
    assert instructions.returncode == 0 and "manual prompt/file mode" in instructions.stdout


def main(argv: list[str] | None = None) -> int:
    argv = list(argv or sys.argv[1:])
    if argv:
        if len(argv) != 2 or argv[0] != "--dogfood-root":
            print("Usage: test_ai_mission.py [--dogfood-root <new-directory>]", file=sys.stderr)
            return 2
        root = Path(argv[1]).resolve()
        if root.exists():
            print("Dogfood root must not already exist.", file=sys.stderr)
            return 2
        print(mission._canonical(run_retained_dogfood(root)))
        return 0
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
        print(f"PASS: {test.__name__}")
    print(f"\n{len(tests)}/{len(tests)} P20.1 mission/model-access tests passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
