#!/usr/bin/env python3
"""Focused P7.2 persistent repository session tests."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest import mock

import ai_sessions as sessions
from ai_provider_gateway import ProviderInvocationError


def command(root: Path, *argv: str) -> str:
    result = subprocess.run(argv, cwd=root, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def repository(parent: Path, name: str = "repo") -> Path:
    root = parent / name
    root.mkdir()
    command(root, "git", "init", "-q", "-b", "main")
    command(root, "git", "config", "user.name", "Session Test")
    command(root, "git", "config", "user.email", "session@example.invalid")
    (root / "provider.py").write_text("def route():\n    return 'codex'\n", encoding="utf-8")
    (root / "test_provider.py").write_text("from provider import route\nassert route()\n", encoding="utf-8")
    (root / ".gitignore").write_text(".workbench/\n", encoding="utf-8")
    command(root, "git", "add", ".")
    command(root, "git", "commit", "-qm", "fixture")
    return root


class Gateway:
    def __init__(self, failure: bool = False) -> None:
        self.calls = 0
        self.failure = failure
        self.prompts: list[str] = []

    def invoke(self, invocation):
        self.calls += 1
        self.prompts.append(invocation["prompt"])
        if self.failure:
            raise ProviderInvocationError("test provider failed")
        mode = invocation["requested_capability"]
        proposal = (
            {"answer": "Routing uses route.", "evidence": [{"path": "provider.py", "symbol": "route", "explanation": "Defines routing."}], "inferences": []}
            if mode == "repository_answer"
            else {"summary": "Improve routing.", "target_files": ["provider.py"], "affected_tests": ["test_provider.py"], "steps": ["Measure routing."], "acceptance_commands": ["python3 test_provider.py"], "assumptions": []}
        )
        return {"schema_version": 1, "record_type": "provider_response", "provider_id": invocation["provider_id"], "requested_capability": mode, "proposal": proposal}


def test_create_unique_list_show_and_json() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        first = sessions.create_session(root, "Improve routing", "codex")
        second = sessions.create_session(root, "Improve routing", "codex")
        assert first["session_id"] != second["session_id"]
        assert (root / ".workbench/sessions" / first["session_id"] / "session.json").exists()
        assert set(path.name for path in (root / ".workbench/sessions" / first["session_id"]).iterdir()) == {"session.json", "turns.jsonl", "summary.json"}
        rows = sessions.list_sessions(root)
        assert len(rows) == 2 and all(row["turn_count"] == 0 for row in rows)
        loaded, turns = sessions.load_session(root, first["session_id"])
        assert turns == [] and first["creation_map_digest"] == loaded["creation_map_digest"]
        assert "Next: ./ai session ask" in sessions.render_create(first)
        assert "Resume:" in sessions.render_show(loaded, turns)
        assert json.loads(sessions._canonical(rows))[0]["session_id"] in {first["session_id"], second["session_id"]}


def test_ask_plan_resume_lineage_provider_and_bounded_context() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        session = sessions.create_session(root, "Improve routing", "stored")
        gateway = Gateway()
        ask, _ = sessions.add_turn(root, session["session_id"], "ask", "Where?", None, gateway)
        plan, _ = sessions.add_turn(root, session["session_id"], "plan", "Plan it", "override", gateway)
        resumed, readable = sessions.add_turn(root, session["session_id"], "resume", "Summarize", None, gateway)
        assert gateway.calls == 3
        assert [ask["provider_used"], plan["provider_used"], resumed["provider_used"]] == ["stored", "override", "stored"]
        assert [ask["parent_turn_id"], plan["parent_turn_id"], resumed["parent_turn_id"]] == [None, "turn-000001", "turn-000002"]
        assert resumed["mode"] == "ask" and resumed["execution_performed"] is False
        assert "Routing uses route" in gateway.prompts[-1] and len(gateway.prompts[-1]) < 100000
        assert "Repository evidence:" in readable and not readable.lstrip().startswith("{")
        loaded, turns = sessions.load_session(root, session["session_id"])
        assert loaded["last_successful_turn"] == "turn-000003" and len(turns) == 3
        assert turns[-1]["artifact_digest"] == sessions._digest(turns[-1])


def test_argv_stdin_and_process_restart_persistence() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        session = sessions.create_session(root, "Routing")
        current = Path.cwd()
        try:
            os.chdir(root)
            gateway = Gateway()
            original_add_turn = sessions.add_turn
            with mock.patch.object(sessions, "add_turn", side_effect=lambda root, sid, mode, text, provider: original_add_turn(root, sid, mode, text, provider, gateway)), mock.patch.object(sessions.sys, "stdin", io.StringIO("stdin question\n")):
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    assert sessions.main(["ask", session["session_id"], "-"]) == 0
                assert "Turn: turn-000001" in stdout.getvalue()
            gateway2 = Gateway()
            turn, _ = sessions.add_turn(root, session["session_id"], "plan", "argv plan", None, gateway2)
            assert turn["turn_id"] == "turn-000002"
        finally:
            os.chdir(current)


def test_head_change_refreshes_context_and_preserves_history() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        session = sessions.create_session(root, "Routing")
        first, _ = sessions.add_turn(root, session["session_id"], "ask", "Where?", None, Gateway())
        (root / "provider.py").write_text("def route():\n    return 'claude'\n", encoding="utf-8")
        command(root, "git", "add", "provider.py")
        command(root, "git", "commit", "-qm", "advance")
        second, _ = sessions.add_turn(root, session["session_id"], "resume", "What changed?", None, Gateway())
        assert first["context_state"] == "reused"
        assert second["context_state"] == "refreshed"
        assert second["repository_head"] != first["repository_head"]
        _, turns = sessions.load_session(root, session["session_id"])
        assert len(turns) == 2


def test_tamper_malformed_history_and_identity_mismatch_fail() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        parent = Path(temporary)
        root = repository(parent, "one")
        session = sessions.create_session(root, "Routing")
        directory = root / ".workbench/sessions" / session["session_id"]
        value = json.loads((directory / "session.json").read_text())
        value["title"] = "tampered"
        (directory / "session.json").write_text(json.dumps(value), encoding="utf-8")
        try:
            sessions.load_session(root, session["session_id"])
        except sessions.SessionError:
            pass
        else:
            raise AssertionError("tampered session must fail")
        value["title"] = "Routing"
        value["artifact_digest"] = sessions._digest(value)
        (directory / "session.json").write_text(json.dumps(value), encoding="utf-8")
        (directory / "turns.jsonl").write_text("not-json\n", encoding="utf-8")
        try:
            sessions.load_session(root, session["session_id"])
        except sessions.SessionError:
            pass
        else:
            raise AssertionError("malformed history must fail")
        other = repository(parent, "two")
        target = other / ".workbench/sessions" / session["session_id"]
        target.parent.mkdir(parents=True)
        target.mkdir()
        (target / "session.json").write_text(json.dumps(value), encoding="utf-8")
        (target / "turns.jsonl").write_text("", encoding="utf-8")
        try:
            sessions.load_session(other, session["session_id"])
        except sessions.SessionError:
            pass
        else:
            raise AssertionError("identity mismatch must fail")


def test_provider_failure_preserves_prior_history() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        session = sessions.create_session(root, "Routing")
        sessions.add_turn(root, session["session_id"], "ask", "Where?", None, Gateway())
        before = (root / ".workbench/sessions" / session["session_id"] / "turns.jsonl").read_bytes()
        try:
            sessions.add_turn(root, session["session_id"], "ask", "Fail", None, Gateway(failure=True))
        except ProviderInvocationError:
            pass
        else:
            raise AssertionError("provider failure expected")
        after = (root / ".workbench/sessions" / session["session_id"] / "turns.jsonl").read_bytes()
        loaded, turns = sessions.load_session(root, session["session_id"])
        assert before == after and len(turns) == 1 and loaded["last_successful_turn"] == "turn-000001"


def test_no_tracked_mutation_or_execution_capsule() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        before_head = command(root, "git", "rev-parse", "HEAD")
        session = sessions.create_session(root, "Routing")
        sessions.add_turn(root, session["session_id"], "ask", "Where?", None, Gateway())
        assert command(root, "git", "rev-parse", "HEAD") == before_head
        assert command(root, "git", "status", "--short") == ""
        assert not (root / ".workbench/tasks").exists()
        assert not (root / ".workbench/agent-runs").exists()


def main() -> int:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} repository session tests passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
