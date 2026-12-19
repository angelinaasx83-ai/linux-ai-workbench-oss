#!/usr/bin/env python3
"""Focused P7.1 repository intelligence and read-only ask/plan tests."""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
from pathlib import Path
from unittest import mock

import ai_repository_intelligence as intelligence
from ai_provider_gateway import ProviderInvocationError


def command(root: Path, *argv: str) -> str:
    result = subprocess.run(argv, cwd=root, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    return result.stdout


def repository(parent: Path) -> Path:
    root = parent / "repo"
    root.mkdir()
    command(root, "git", "init", "-q", "-b", "main")
    command(root, "git", "config", "user.name", "P71 Test")
    command(root, "git", "config", "user.email", "p71@example.invalid")
    files = {
        "src/provider.py": "import json\nclass Gateway:\n    def select_provider(self):\n        return 'codex'\n",
        "src/helper.py": "from provider import Gateway\ndef route():\n    return Gateway().select_provider()\n",
        "scripts/tool.sh": "#!/bin/sh\nsource scripts/lib.sh\nrun_tool() {\n  true\n}\n",
        "scripts/lib.sh": "#!/bin/sh\nhelper() {\n  true\n}\n",
        "docs/guide.md": "# Guide\n## Provider routing\nText.\n",
        "docs/archive/old.md": "# Provider routing legacy\n",
        "tests/test_provider.py": "from src.provider import Gateway\ndef test_provider():\n    assert Gateway\n",
    }
    for relative, value in files.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, encoding="utf-8")
    command(root, "git", "add", ".")
    command(root, "git", "commit", "-qm", "fixture")
    return root


class FakeGateway:
    def __init__(self, proposal: object | None = None, failure: bool = False) -> None:
        self.proposal = proposal
        self.failure = failure
        self.calls = 0
        self.invocation = None

    def invoke(self, invocation):
        self.calls += 1
        self.invocation = invocation
        if self.failure:
            raise ProviderInvocationError("deterministic provider failure")
        return {
            "schema_version": 1,
            "record_type": "provider_response",
            "provider_id": invocation["provider_id"],
            "requested_capability": invocation["requested_capability"],
            "proposal": self.proposal,
        }


def answer() -> dict[str, object]:
    return {
        "answer": "Provider selection is implemented by Gateway.select_provider.",
        "evidence": [{"path": "src/provider.py", "symbol": "Gateway.select_provider", "explanation": "Defines selection."}],
        "inferences": ["Routing could grow here."],
    }


def plan() -> dict[str, object]:
    return {
        "summary": "Add a read-only report beside provider routing.",
        "target_files": ["src/provider.py"],
        "affected_tests": ["tests/test_provider.py"],
        "steps": ["Add report function.", "Add focused test."],
        "acceptance_commands": ["python3 tests/test_provider.py"],
        "assumptions": ["No execution behavior changes."],
    }


def test_map_is_deterministic_and_extracts_supported_symbols() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        first = intelligence.build_repository_map(root, "provider routing")
        second = intelligence.build_repository_map(root, "provider routing")
        assert intelligence.serialize_map(first) == intelligence.serialize_map(second)
        by_path = {item["path"]: item for item in first["files"]}
        assert {item["name"] for item in by_path["src/provider.py"]["symbols"]} == {"Gateway", "Gateway.select_provider"}
        assert "provider" in by_path["src/helper.py"]["imports"]
        assert "src/provider.py" in by_path["tests/test_provider.py"]["relationships"]
        assert {item["kind"] for item in by_path["scripts/tool.sh"]["symbols"]} == {"shell_function"}
        assert {item["name"] for item in by_path["docs/guide.md"]["symbols"]} == {"Guide", "Provider routing"}
        assert "docs/archive/old.md" not in by_path
        assert first["files"][0]["relevance_score"] >= first["files"][-1]["relevance_score"]
        assert first["budgets"] == {"max_files": 80, "max_symbols": 400, "max_context_files": 8}


def test_json_and_readable_map_output() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        value = intelligence.build_repository_map(root, "Gateway")
        assert json.loads(intelligence.serialize_map(value))["map_digest"] == value["map_digest"]
        rendered = intelligence.render_map(value)
        assert "repository map" in rendered and "src/provider.py" in rendered and "Map digest:" in rendered


def test_ask_and_plan_invoke_provider_once_and_preserve_repository() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        before_head = command(root, "git", "rev-parse", "HEAD")
        before_status = command(root, "git", "status", "--short")
        ask_gateway = FakeGateway(answer())
        ask_result, ask_map = intelligence.run_read_only("ask", "Where is provider selection?", root, "fake", ask_gateway)
        assert ask_result == answer() and ask_gateway.calls == 1
        assert ask_gateway.invocation["requested_capability"] == "repository_answer"
        assert "REPOSITORY MAP" in ask_gateway.invocation["prompt"]
        plan_gateway = FakeGateway(plan())
        plan_result, _ = intelligence.run_read_only("plan", "Add a read-only report", root, "fake", plan_gateway)
        assert plan_result == plan() and plan_gateway.calls == 1
        assert plan_gateway.invocation["requested_capability"] == "repository_plan"
        output = intelligence._render_result("ask", "fake", "question", ask_result, ask_map)
        assert "Repository evidence:" in output and "Model inferences:" in output and not output.lstrip().startswith("{")
        assert command(root, "git", "rev-parse", "HEAD") == before_head
        assert command(root, "git", "status", "--short") == before_status
        assert not (root / ".workbench").exists()


def test_argv_and_stdin_modes() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        current = Path.cwd()
        try:
            import os
            os.chdir(root)
            with mock.patch.object(intelligence, "default_provider_gateway", return_value=FakeGateway(answer())):
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    assert intelligence.main(["ask", "Where is provider selection?"]) == 0
                assert "Provider: codex" in stdout.getvalue()
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    assert intelligence.main(["ask", "--provider", "codex", "Where is provider selection?"]) == 0
                assert "Provider: codex" in stdout.getvalue()
            with mock.patch.object(intelligence, "default_provider_gateway", return_value=FakeGateway(plan())), mock.patch.object(intelligence.sys, "stdin", io.StringIO("Add a report\n")):
                stdout = io.StringIO()
                with contextlib.redirect_stdout(stdout):
                    assert intelligence.main(["plan", "-"]) == 0
                assert "Plan summary:" in stdout.getvalue()
        finally:
            os.chdir(current)


def test_provider_failure_and_malformed_response_are_clear() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        try:
            intelligence.run_read_only("ask", "question", root, "fake", FakeGateway(failure=True))
        except ProviderInvocationError as exc:
            assert "deterministic provider failure" in str(exc)
        else:
            raise AssertionError("provider failure must propagate factually")
        for malformed in ({"answer": "missing fields"}, {**answer(), "evidence": [{"path": "missing.py", "symbol": None, "explanation": "bad"}]}):
            try:
                intelligence.run_read_only("ask", "question", root, "fake", FakeGateway(malformed))
            except intelligence.RepositoryIntelligenceError:
                pass
            else:
                raise AssertionError("malformed provider response must fail")


def main() -> int:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} repository intelligence tests passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
