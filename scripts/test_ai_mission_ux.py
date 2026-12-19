#!/usr/bin/env python3
"""Focused P20.2/P21.1/P21.2 operator projection and live-path contract tests."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ai_mission as mission
from test_ai_mission import _expect_error, _response, _start, _write_response, isolated_repo


def _discovery(outcome: str):
    def build(_root: Path, provider: str) -> dict:
        return {
            "providers": [{
                "provider_id": provider, "outcome": outcome,
                "runtime_identity": {
                    "provider_id": provider, "display_name": provider.title(),
                    "runtime_kind": provider + "_cli", "runtime_version": None,
                    "model_id": None,
                },
            }],
        }
    return build


def test_latest_mission_resolution_and_stable_json() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="custom")
        first = mission.build_next_action(root, discovery_builder=_discovery("NOT_READY"))
        second = mission.build_next_action(root, discovery_builder=_discovery("NOT_READY"))
        assert first == second
        assert first["mission_id"] == record["mission_id"]
        assert json.loads(mission._canonical(first)) == first
        assert first["result_digest"] == mission._digest(first, "result_digest")


def test_explicit_state_next_action_projection() -> None:
    with isolated_repo() as root:
        pending = mission.start_mission(
            root, "Need a human envelope", provider="custom",
            mission_id="mission-1000000000000002",
        )
        value = mission.build_next_action(root, pending["mission_id"])
        assert value["message"].startswith("APPROVAL_REQUIRED:")
        assert "mission approve" in value["next_command"]
        assert value["mode"] == "manual"
    with isolated_repo() as root:
        record = _start(root, mission_id="mission-1000000000000003", provider="custom")
        for state, label in (
            ("AWAITING_MODEL", "AWAITING_MODEL:"),
            ("ACCEPTANCE_FAILED", "ACCEPTANCE_FAILED:"),
            ("POLICY_STOP", "POLICY_STOP:"),
            ("COMPLETED", "DONE_SUCCESS:"),
        ):
            changed = mission.load_mission(root, record["mission_id"], verify_live=False)
            changed["mission_state"] = state
            changed["final_outcome"] = "DONE_SUCCESS" if state == "COMPLETED" else None
            mission._save_mission(root, changed)
            projected = mission.build_next_action(root, record["mission_id"])
            assert projected["message"].startswith(label)


def test_native_codex_command_is_explicit_and_proposal_only() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="codex")
        head = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
        refs = subprocess.check_output(["git", "-C", str(root), "show-ref"], text=True)
        value = mission.build_provider_command(
            root, record["mission_id"], discovery_builder=_discovery("PASS")
        )
        command = value["provider_command"]
        assert value["mode"] == "native"
        assert "codex exec --ephemeral --sandbox read-only" in command
        assert "--output-schema" not in command
        assert value["automatic_fallback"] is False
        assert value["authority_restrictions"]["execution_authorized"] is False
        assert Path(value["model_pack_path"]).is_file()
        assert "mission ingest" in value["next_workbench_command"]
        assert subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip() == head
        assert subprocess.check_output(["git", "-C", str(root), "status", "--short"], text=True) == ""
        assert subprocess.check_output(["git", "-C", str(root), "show-ref"], text=True) == refs


def test_native_grok_command_projects_managed_invoke() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="grok")
        value = mission.build_provider_command(
            root, record["mission_id"], discovery_builder=_discovery("PASS")
        )
        assert value["mode"] == "native"
        assert value["selected_provider"] == "grok"
        assert "mission invoke" in value["provider_command"]
        assert value["automatic_fallback"] is False
        assert value["authority_restrictions"]["mutation_authorized"] is False
        assert value["authority_restrictions"]["execution_authorized"] is False
        next_action = mission.build_next_action(
            root, record["mission_id"], discovery_builder=_discovery("PASS")
        )
        assert next_action["mode"] == "native"
        assert "mission invoke" in str(next_action["next_command"])


def test_native_claude_command_is_explicit_read_only_and_digest_exact() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="claude")
        head = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
        refs = subprocess.check_output(["git", "-C", str(root), "show-ref"], text=True)
        value = mission.build_provider_command(
            root, record["mission_id"], discovery_builder=_discovery("PASS")
        )
        command = value["provider_command"]
        assert value["mode"] == "native"
        assert "claude --print" in command
        assert "--permission-mode bypassPermissions" in command
        assert "--tools Read,Glob,Grep" in command
        assert "--strict-mcp-config" in command
        assert "--json-schema" not in command
        assert "--max-turns" not in command
        assert "python3 -c" in command
        assert value["automatic_fallback"] is False
        assert value["authority_restrictions"]["execution_authorized"] is False
        assert Path(value["model_pack_path"]).is_file()
        assert "mission ingest" in value["next_workbench_command"]
        assert subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip() == head
        assert subprocess.check_output(["git", "-C", str(root), "status", "--short"], text=True) == ""
        assert subprocess.check_output(["git", "-C", str(root), "show-ref"], text=True) == refs
        pack, _ = mission.build_model_pack(root, record["mission_id"], discovery_builder=_discovery("PASS"))
        response = _response(record, pack)
        patched = subprocess.run(
            ["python3", "-c", mission.CLAUDE_DIGEST_PATCH_SCRIPT],
            input=json.dumps({**response, "result_digest": "0" * 64}),
            capture_output=True, text=True, check=True,
        )
        assert json.loads(patched.stdout)["result_digest"] == response["result_digest"]


def test_unset_pack_model_accepts_factual_self_reported_identity() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="claude")
        pack, record = mission.build_model_pack(root, record["mission_id"], discovery_builder=_discovery("PASS"))
        assert pack["model_id"] is None
        response = _response(record, pack, model_id="claude-sonnet-5")
        validated, steps = mission.validate_model_response(response, record, pack)
        assert validated["model_id"] == "claude-sonnet-5"
        assert steps is not None
        ingested = mission.ingest_response(
            root, record["mission_id"], str(_write_response(root, response, "self-identified.json"))
        )
        assert ingested["selected_model"] == "claude-sonnet-5"
        oversized = _response(record, pack, model_id="x" * 201)
        _expect_error(lambda: mission.validate_model_response(oversized, record, pack), "provider/model")


def test_pinned_pack_model_still_rejects_silent_model_switch() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="claude", model="claude-opus-4-8")
        pack, record = mission.build_model_pack(root, record["mission_id"], discovery_builder=_discovery("PASS"))
        assert pack["model_id"] == "claude-opus-4-8"
        switched = _response(record, pack, model_id="claude-sonnet-5")
        _expect_error(lambda: mission.validate_model_response(switched, record, pack), "provider/model")


def test_not_ready_provider_uses_explicit_manual_mode_without_fallback() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="grok")
        value = mission.build_provider_command(
            root, record["mission_id"], discovery_builder=_discovery("NOT_READY")
        )
        assert value["selected_provider"] == "grok"
        assert value["provider_readiness"] == "NOT_READY"
        assert value["mode"] == "manual"
        assert "No provider fallback occurred" in value["message"]
        assert "codex" not in value["provider_command"]


def test_manual_custom_provider_and_secret_safe_output() -> None:
    with isolated_repo() as root:
        os.environ["P20_2_TEST_SECRET"] = "SHOULD-NOT-APPEAR-7c74f4"
        record = _start(root, provider="local-model")
        value = mission.build_provider_command(root, record["mission_id"])
        serialized = mission._canonical(value)
        assert value["provider_readiness"] == "MANUAL_ONLY"
        assert value["mode"] == "manual"
        assert value["selected_provider"] == "local-model"
        assert "SHOULD-NOT-APPEAR-7c74f4" not in serialized


def test_single_nested_acceptance_mapping_is_exact_not_expanded() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="custom")
        pack, record = mission.build_model_pack(root, record["mission_id"])
        response = _response(
            record, pack,
            acceptance_mapping={"demo.txt": [["python3", "test_demo.py"]]},
        )
        ingested = mission.ingest_response(
            root, record["mission_id"], str(_write_response(root, response, "nested.json"))
        )
        assert ingested["mission_state"] == "PROPOSAL_READY"
        expanded = _response(
            record, pack,
            acceptance_mapping={"demo.txt": [["python3", "test_demo.py"], ["true"]]},
        )
        try:
            mission.validate_model_response(expanded, record, pack)
        except mission.MissionError as exc:
            assert "acceptance contract" in str(exc)
        else:
            raise AssertionError("expanded acceptance mapping was accepted")


def test_task_id_acceptance_mapping_crosswalk_preserves_exact_authority() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="custom")
        pack, record = mission.build_model_pack(root, record["mission_id"])
        response = _response(
            record, pack,
            acceptance_mapping={"MISSION-DEMO-001": ["python3", "test_demo.py"]},
        )
        validated, steps = mission.validate_model_response(response, record, pack)
        assert validated["result_digest"] == response["result_digest"]
        assert steps is not None and steps[0]["target_file"] == "demo.txt"


def test_repository_drift_projects_policy_stop_and_never_runs_provider() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="codex")
        (root / "unexpected.txt").write_text("drift\n", encoding="utf-8")
        try:
            mission.build_next_action(root, record["mission_id"], discovery_builder=_discovery("PASS"))
        except mission.MissionRepositoryDrift:
            pass
        else:
            raise AssertionError("repository drift did not stop projection")


def test_cli_latest_next_json_and_drift_policy_stop() -> None:
    script = str(Path(mission.__file__).resolve())
    with isolated_repo() as root:
        record = _start(root, provider="custom")
        projected = subprocess.run(
            ["python3", script, "next", "--json"], cwd=root,
            text=True, capture_output=True, check=False,
        )
        assert projected.returncode == 0, projected.stderr
        value = json.loads(projected.stdout)
        assert value["mission_id"] == record["mission_id"]
        assert value["record_type"] == mission.NEXT_TYPE
        (root / "unexpected.txt").write_text("drift\n", encoding="utf-8")
        stopped = subprocess.run(
            ["python3", script, "next", "--json"], cwd=root,
            text=True, capture_output=True, check=False,
        )
        assert stopped.returncode == mission.EXIT_POLICY
        assert stopped.stdout == ""
        assert "POLICY_STOP" in stopped.stderr
        persisted = mission.load_mission(root, record["mission_id"], verify_live=False)
        assert persisted["mission_state"] == "POLICY_STOP"


def main() -> None:
    tests = [
        test_latest_mission_resolution_and_stable_json,
        test_explicit_state_next_action_projection,
        test_native_codex_command_is_explicit_and_proposal_only,
        test_native_claude_command_is_explicit_read_only_and_digest_exact,
        test_native_grok_command_projects_managed_invoke,
        test_unset_pack_model_accepts_factual_self_reported_identity,
        test_pinned_pack_model_still_rejects_silent_model_switch,
        test_not_ready_provider_uses_explicit_manual_mode_without_fallback,
        test_manual_custom_provider_and_secret_safe_output,
        test_single_nested_acceptance_mapping_is_exact_not_expanded,
        test_task_id_acceptance_mapping_crosswalk_preserves_exact_authority,
        test_repository_drift_projects_policy_stop_and_never_runs_provider,
        test_cli_latest_next_json_and_drift_policy_stop,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} P20.2/P21.1/P21.2 mission UX tests passed.")


if __name__ == "__main__":
    main()
