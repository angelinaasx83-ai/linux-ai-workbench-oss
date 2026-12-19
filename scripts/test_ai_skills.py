#!/usr/bin/env python3
"""Focused P8.1 checked-in repository skill tests."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import tempfile
from pathlib import Path
from unittest import mock

import ai_skills as skills


def command(root: Path, *argv: str) -> str:
    result = subprocess.run(argv, cwd=root, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def repository(parent: Path) -> Path:
    root = parent / "repo"
    root.mkdir()
    command(root, "git", "init", "-q", "-b", "main")
    command(root, "git", "config", "user.name", "Skill Test")
    command(root, "git", "config", "user.email", "skill@example.invalid")
    (root / "app.conf").write_text("version=1.0\n", encoding="utf-8")
    (root / "package.conf").write_text("version=1.0\n", encoding="utf-8")
    (root / "test_versions.py").write_text("assert True\n", encoding="utf-8")
    (root / ".gitignore").write_text(".workbench/\n", encoding="utf-8")
    command(root, "git", "add", ".")
    command(root, "git", "commit", "-qm", "fixture")
    return root


def definition(skill_id: str, mode: str = "ask") -> dict:
    capability = {"ask": "repository_answer", "plan": "repository_plan", "agent": "bounded_workflow_proposal"}.get(mode)
    return {
        "schema_version": 1, "record_type": "repository_skill", "skill_id": skill_id,
        "title": skill_id.title(), "description": "Useful fixture skill.", "mode": mode,
        "parameters": [], "required_tracked_files": ["app.conf"], "action": "Explain app.conf.",
        "provider_capability": capability,
        "verification_commands": [["python3", "-c", "print('ok')"]] if mode == "verify" else [],
        "stop_on_failure": True, "confirmation_required": mode == "agent",
        "allows_instruction": True, "expected_output": "Factual result.", "tags": ["test"],
        "example": f"./ai skill run {skill_id}",
    }


def write_skill(root: Path, value: dict, directory_id: str | None = None) -> Path:
    directory = root / ".ai/skills" / (directory_id or value["skill_id"])
    directory.mkdir(parents=True)
    path = directory / "skill.json"
    path.write_text(json.dumps(value), encoding="utf-8")
    command(root, "git", "add", str(path.relative_to(root)))
    return path


class Gateway:
    def __init__(self) -> None:
        self.calls = 0

    def invoke(self, invocation):
        self.calls += 1
        proposal = (
            {"answer": "app.conf stores the version.", "evidence": [{"path": "app.conf", "symbol": None, "explanation": "Tracked configuration."}], "inferences": []}
            if invocation["requested_capability"] == "repository_answer"
            else {"summary": "Inspect version.", "target_files": ["app.conf"], "affected_tests": ["test_versions.py"], "steps": ["Inspect."], "acceptance_commands": ["python3 test_versions.py"], "assumptions": []}
        )
        return {"schema_version": 1, "record_type": "provider_response", "provider_id": invocation["provider_id"], "requested_capability": invocation["requested_capability"], "proposal": proposal}


def test_discovery_order_show_and_json() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        write_skill(root, definition("zeta"))
        write_skill(root, definition("alpha", "plan"))
        found = skills.discover_skills(root)
        assert [item["skill_id"] for item in found] == ["alpha", "zeta"]
        assert "Provider invoked: yes" in skills.render_show(found[0])
        assert json.loads(skills._canonical(found))[0]["skill_id"] == "alpha"
        assert "required=" in skills.render_list(found)


def test_parameters_substitution_and_rejections() -> None:
    skill = definition("parameterized")
    skill["parameters"] = [{"name": "target", "required": True, "description": "Target.", "example": "app.conf"}]
    skill["action"] = "Explain ${target}."
    skill["required_tracked_files"] = ["${target}"]
    skills.validate_skill(skill)
    resolved = skills.resolve_skill(skill, {"target": "app.conf"}, "More detail.")
    assert resolved["action"] == "Explain app.conf. More detail."
    for values, message in (({}, "Missing"), ({"target": "app.conf", "extra": "x"}, "Unknown")):
        try:
            skills.resolve_skill(skill, values)
        except skills.SkillError as exc:
            assert message in str(exc)
        else:
            raise AssertionError("parameter rejection expected")
    try:
        skills.parse_settings(["target=a", "target=b"])
    except skills.SkillError as exc:
        assert "Duplicate" in str(exc)
    else:
        raise AssertionError("duplicate setting must fail")


def test_malformed_version_duplicate_and_unresolved_rejected() -> None:
    malformed = definition("bad")
    malformed["schema_version"] = True
    for value in (malformed, {**definition("bad"), "action": "Use ${missing}."}):
        try:
            skills.validate_skill(value)
        except skills.SkillError:
            pass
        else:
            raise AssertionError("invalid schema must fail")
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        first = definition("same")
        write_skill(root, first)
        second = definition("same")
        path = root / ".ai/skills/other/skill.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(second), encoding="utf-8")
        command(root, "git", "add", str(path.relative_to(root)))
        try:
            skills.discover_skills(root)
        except skills.SkillError:
            pass
        else:
            raise AssertionError("duplicate/path mismatch must fail")


def test_ask_and_plan_dispatch_once_read_only() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        write_skill(root, definition("ask-it"))
        write_skill(root, definition("plan-it", "plan"))
        before = command(root, "git", "status", "--short")
        for skill_id in ("ask-it", "plan-it"):
            gateway = Gateway()
            output = io.StringIO()
            result, code = skills.run_skill(root, skill_id, {}, "", "codex", output, lambda: "no", gateway)
            assert code == 0 and gateway.calls == 1 and result["execution_performed"] is False
            assert "Read-only" in output.getvalue()
        assert command(root, "git", "status", "--short") == before
        assert not (root / ".workbench/tasks").exists()


def test_verify_bounded_argv_pass_fail_and_no_shell_evaluation() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        passing = definition("verify-pass", "verify")
        failing = definition("verify-fail", "verify")
        failing["verification_commands"] = [["python3", "-c", "import sys;sys.exit(3)"], ["python3", "-c", "print('later')"]]
        write_skill(root, passing)
        write_skill(root, failing)
        output = io.StringIO()
        _, code = skills.run_skill(root, "verify-pass", {}, "", "codex", output, lambda: "no")
        assert code == 0 and "Verification result: PASS" in output.getvalue()
        output = io.StringIO()
        result, code = skills.run_skill(root, "verify-fail", {}, "", "codex", output, lambda: "no")
        assert code == 1 and len(result["commands"]) == 1
        injection = definition("no-shell", "verify")
        injection["verification_commands"] = [["printf", "$(touch pwned)"]]
        write_skill(root, injection)
        skills.run_skill(root, "no-shell", {}, "", "codex", io.StringIO(), lambda: "no")
        assert not (root / "pwned").exists()


def test_agent_dispatch_preview_rejection_success_proof_and_override() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        agent = definition("update", "agent")
        write_skill(root, agent)
        calls = []
        rejected = {"success": False, "confirmation_granted": False, "acceptance_result": "NOT_RUN", "files_changed": [], "final_outcome": "USER_REJECTED"}
        successful = {"success": True, "confirmation_granted": True, "acceptance_result": "DONE_SUCCESS", "files_changed": ["app.conf"], "final_outcome": "DONE_SUCCESS"}
        def fake(goal, **kwargs):
            calls.append((goal, kwargs["provider"]))
            print("== Guided workflow preview ==", file=kwargs["output"])
            base = successful if len(calls) == 2 else rejected
            result = {**base, "provider_used": kwargs["provider"], "interpreted_goal": goal, "workflow_id": "wf", "run_reference": ".workbench/agent-runs/wf.json" if base["success"] else None, "preserved_prior_files": [], "steps": [{"step": 1, "task_id": "task", "target_file": "app.conf", "changed": base["success"], "acceptance": "PASS" if base["success"] else "NOT_RUN", "capsule_dir": ".workbench/tasks/task" if base["success"] else None, "stop_reason": None}], "failure_reason": None if base["success"] else "rejected"}
            return result, 0 if base["success"] else 1
        with mock.patch.object(skills, "run_goal", side_effect=fake):
            out = io.StringIO()
            _, code = skills.run_skill(root, "update", {}, "", "codex", out, lambda: "no")
            assert code == 1 and "Guided workflow preview" in out.getvalue()
            out = io.StringIO()
            result, code = skills.run_skill(root, "update", {}, "", "claude", out, lambda: "yes")
            assert code == 0
            assert result["result"]["steps"][0]["acceptance"] == "PASS"
            assert result["result"]["steps"][0]["capsule_dir"] == ".workbench/tasks/task"
        assert calls == [("Explain app.conf.", "codex"), ("Explain app.conf.", "claude")]


def test_cli_stdin_unknown_skill_and_missing_file_fail_locally() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        value = definition("stdin-skill")
        write_skill(root, value)
        current = Path.cwd()
        try:
            os.chdir(root)
            with mock.patch.object(skills, "run_skill", return_value=({}, 0)) as called, mock.patch.object(skills.sys, "stdin", io.StringIO("extra input\n")):
                assert skills.main(["run", "stdin-skill", "-"]) == 0
                assert called.call_args.args[3] == "extra input"
            assert skills.main(["show", "unknown"]) == 2
        finally:
            os.chdir(current)
        value["required_tracked_files"] = ["missing.txt"]
        (root / ".ai/skills/stdin-skill/skill.json").write_text(json.dumps(value), encoding="utf-8")
        try:
            skills.run_skill(root, "stdin-skill", {}, "", "codex", io.StringIO(), lambda: "no", Gateway())
        except skills.SkillError as exc:
            assert "missing" in str(exc)
        else:
            raise AssertionError("missing tracked file must fail before provider")


def main() -> int:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} repository skill tests passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
