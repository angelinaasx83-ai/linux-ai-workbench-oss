#!/usr/bin/env python3
"""Focused deterministic tests for P12.2 bounded tool calling.

Uses fake/injected issue readers and gh runners only. No real GitHub network
call and no real credential use.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

import ai_external_tool as tool  # noqa: E402
import ai_github_bridge as bridge  # noqa: E402
import ai_tool_call as tc  # noqa: E402
from ai_external_tool import ToolResult  # noqa: E402


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def base_request(**overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "schema_version": 1,
        "record_type": "workbench_tool_call",
        "call_id": "p122-example-001",
        "tool_name": "github.issue.read",
        "arguments": {
            "repository": "acme/demo",
            "issue_number": 12,
        },
    }
    value.update(overrides)
    return value


def fake_issue_record(
    *,
    repository: str = "acme/demo",
    issue_number: int = 12,
) -> dict[str, Any]:
    return bridge.normalize_issue_payload(
        {
            "number": issue_number,
            "title": "Fix parser",
            "body": "Steps to reproduce",
            "state": "OPEN",
            "labels": [{"name": "bug"}],
            "url": f"https://github.com/{repository}/issues/{issue_number}",
        },
        repository=repository,
        issue_number=issue_number,
        reference=f"{repository}#{issue_number}",
    )


def fake_result(
    argv: list[str],
    stdout: str = "",
    stderr: str = "",
    exit_code: int = 0,
) -> ToolResult:
    return ToolResult(
        executable="/usr/bin/gh",
        argv=list(argv),
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        timed_out=False,
        classification="success" if exit_code == 0 else "nonzero_exit",
        stdout_truncated=False,
        stderr_truncated=False,
    )


def tracking_reader(calls: list[dict[str, Any]], record: dict[str, Any] | None = None):
    def reader(
        *,
        repository_name: str,
        issue_number: int,
        cwd: Path | None = None,
        runner: Any = None,
    ) -> dict[str, Any]:
        calls.append(
            {
                "repository_name": repository_name,
                "issue_number": issue_number,
                "cwd": str(cwd) if cwd is not None else None,
                "runner_is_none": runner is None,
            }
        )
        if record is not None:
            return record
        return fake_issue_record(
            repository=repository_name,
            issue_number=issue_number,
        )

    return reader


class ValidationTests(unittest.TestCase):
    def test_valid_request_shape(self) -> None:
        validated = tc.validate_tool_call_request(base_request())
        self.assertEqual(validated["tool_name"], "github.issue.read")
        self.assertEqual(validated["arguments"]["issue_number"], 12)
        self.assertEqual(validated["record_type"], tc.REQUEST_RECORD_TYPE)

    def test_unknown_tool_rejected(self) -> None:
        with self.assertRaisesRegex(tc.ToolCallError, "Unknown tool_name"):
            tc.validate_tool_call_request(
                base_request(tool_name="shell.exec")
            )

    def test_unknown_top_level_key_rejected(self) -> None:
        raw = base_request()
        raw["extra_field"] = "nope"
        with self.assertRaisesRegex(tc.ToolCallError, "unknown keys"):
            tc.validate_tool_call_request(raw)

    def test_unknown_argument_key_rejected(self) -> None:
        raw = base_request(
            arguments={
                "repository": "acme/demo",
                "issue_number": 1,
                "state": "open",
            }
        )
        with self.assertRaisesRegex(tc.ToolCallError, "unknown keys"):
            tc.validate_tool_call_request(raw)

    def test_invalid_repository_forms_rejected(self) -> None:
        bad_repos = [
            "",
            "noslash",
            "/leading",
            "trailing/",
            "acme/demo/extra",
            "../evil/repo",
            "acme/demo#1",
            "https://github.com/acme/demo",
            "owner/name with space",
            "a" * 200 + "/b",  # exceeds MAX_REPOSITORY_CHARS
            "-bad/owner",
            "owner/-bad",
        ]
        for repo in bad_repos:
            with self.subTest(repo=repo):
                with self.assertRaises(tc.ToolCallError):
                    tc.validate_tool_call_request(
                        base_request(
                            arguments={"repository": repo, "issue_number": 1}
                        )
                    )
        # Repository-native REPO_NAME allows dots; demo.git is a valid name shape.
        ok = tc.validate_tool_call_request(
            base_request(
                arguments={"repository": "acme/demo.git", "issue_number": 1}
            )
        )
        self.assertEqual(ok["arguments"]["repository"], "acme/demo.git")

    def test_invalid_issue_numbers_rejected(self) -> None:
        for value in (0, -1, "12", True, False, 1.5, None, [1]):
            with self.subTest(value=value):
                with self.assertRaisesRegex(tc.ToolCallError, "issue_number"):
                    tc.validate_tool_call_request(
                        base_request(
                            arguments={
                                "repository": "acme/demo",
                                "issue_number": value,
                            }
                        )
                    )

    def test_array_and_multiple_calls_rejected(self) -> None:
        with self.assertRaisesRegex(tc.ToolCallError, "single JSON object"):
            tc.validate_tool_call_request([base_request(), base_request(call_id="x2")])
        with self.assertRaisesRegex(tc.ToolCallError, "JSON object"):
            tc.validate_tool_call_request("not-an-object")

    def test_forbidden_authority_keys_rejected(self) -> None:
        forbidden_top = [
            "url",
            "token",
            "headers",
            "command",
            "argv",
            "executable",
            "host",
            "credential",
            "api_key",
            "GH_TOKEN",
        ]
        for key in forbidden_top:
            with self.subTest(level="top", key=key):
                raw = base_request()
                raw[key] = "evil"
                with self.assertRaisesRegex(tc.ToolCallError, "forbidden authority"):
                    tc.validate_tool_call_request(raw)
        for key in ("url", "token", "headers", "command", "argv", "executable"):
            with self.subTest(level="args", key=key):
                raw = base_request(
                    arguments={
                        "repository": "acme/demo",
                        "issue_number": 1,
                        key: "evil",
                    }
                )
                with self.assertRaisesRegex(tc.ToolCallError, "forbidden authority"):
                    tc.validate_tool_call_request(raw)

    def test_exact_github_issue_read_allowlist(self) -> None:
        self.assertEqual(list(tc.TOOL_REGISTRY.keys()), ["github.issue.read"])
        entry = tc.TOOL_REGISTRY["github.issue.read"]
        self.assertEqual(entry.risk_class, "low")
        self.assertIs(entry.mutation, False)
        self.assertIs(entry.approval_required, False)
        self.assertEqual(entry.maximum_calls, 1)
        self.assertEqual(entry.handler_id, tc.HANDLER_GITHUB_ISSUE_READ)
        self.assertEqual(entry.argument_keys, frozenset({"repository", "issue_number"}))

    def test_safe_call_id_pattern(self) -> None:
        for bad in ("", "-leading", "has space", "a/b", "../x", "x" * 65):
            with self.subTest(call_id=bad):
                with self.assertRaisesRegex(tc.ToolCallError, "call_id"):
                    tc.validate_tool_call_request(base_request(call_id=bad))


class ExecutionAndEvidenceTests(unittest.TestCase):
    def test_valid_request_from_file_succeeds(self) -> None:
        calls: list[dict[str, Any]] = []
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            request_path = root / "request.json"
            request_path.write_text(
                json.dumps(base_request()) + "\n",
                encoding="utf-8",
            )
            raw = tc.load_json_strict(str(request_path))
            result, code = tc.execute_tool_call(
                raw,
                workbench_root=root,
                issue_reader=tracking_reader(calls),
            )
            self.assertEqual(code, tc.EXIT_SUCCESS)
            self.assertEqual(result["status"], "success")
            self.assertEqual(result["tool_name"], "github.issue.read")
            self.assertEqual(result["risk_class"], "low")
            self.assertIs(result["mutation"], False)
            self.assertIs(result["approval_required"], False)
            self.assertEqual(result["bridge_result"]["issue_number"], 12)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["repository_name"], "acme/demo")
            self.assertEqual(calls[0]["issue_number"], 12)

    def test_valid_request_from_stdin_succeeds(self) -> None:
        calls: list[dict[str, Any]] = []
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            payload = json.dumps(base_request(call_id="p122-stdin-001"))
            # Simulate stdin via temporary redirect through load path tested
            # separately; execute_tool_call accepts the decoded object.
            result, code = tc.execute_tool_call(
                json.loads(payload),
                workbench_root=root,
                issue_reader=tracking_reader(calls),
            )
            self.assertEqual(code, tc.EXIT_SUCCESS)
            self.assertEqual(result["call_id"], "p122-stdin-001")
            self.assertEqual(len(calls), 1)

    def test_risk_mutation_approval_projection_factual(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            result, code = tc.execute_tool_call(
                base_request(call_id="p122-policy-001"),
                workbench_root=root,
                issue_reader=tracking_reader([]),
            )
            self.assertEqual(code, 0)
            preview = result["preview"]
            self.assertEqual(preview["risk_class"], "low")
            self.assertIs(preview["mutation"], False)
            self.assertIs(preview["approval_required"], False)
            self.assertIs(preview["human_confirmation_required"], False)
            self.assertIs(preview["execution_authorized"], True)
            self.assertEqual(preview["policy"]["handler_id"], "github_issue_read")
            self.assertEqual(result["risk_class"], "low")
            self.assertIs(result["mutation"], False)
            self.assertIs(result["approval_required"], False)

    def test_deterministic_request_digest(self) -> None:
        request = tc.validate_tool_call_request(base_request(call_id="p122-digest-001"))
        expected = _digest(request)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            result, code = tc.execute_tool_call(
                request,
                workbench_root=root,
                issue_reader=tracking_reader([]),
            )
            self.assertEqual(code, 0)
            self.assertEqual(result["request_digest"], expected)
            self.assertEqual(result["preview"]["request_digest"], expected)
            preview_path = root / ".workbench" / "tool-calls" / "p122-digest-001" / "preview.json"
            stored_preview = json.loads(preview_path.read_text(encoding="utf-8"))
            self.assertEqual(stored_preview["request_digest"], expected)
            stored_result = json.loads(
                (root / ".workbench" / "tool-calls" / "p122-digest-001" / "result.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(stored_result["request_digest"], expected)

    def test_underlying_bridge_receives_exactly_one_bounded_invocation(self) -> None:
        calls: list[dict[str, Any]] = []
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            result, code = tc.execute_tool_call(
                base_request(call_id="p122-once-001"),
                workbench_root=root,
                issue_reader=tracking_reader(calls),
            )
            self.assertEqual(code, 0)
            self.assertEqual(len(calls), 1)
            self.assertIsNotNone(result["bridge_result"])

    def test_underlying_failure_classified_factually(self) -> None:
        def failing_reader(**kwargs: Any) -> dict[str, Any]:
            raise bridge.GitHubInfrastructureError(
                "GitHub CLI (gh) is not installed or not executable."
            )

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            result, code = tc.execute_tool_call(
                base_request(call_id="p122-fail-001"),
                workbench_root=root,
                issue_reader=failing_reader,
            )
            self.assertEqual(code, tc.EXIT_INFRASTRUCTURE)
            self.assertEqual(result["status"], "failed")
            self.assertIsNone(result["bridge_result"])
            self.assertEqual(result["failure"]["failure_class"], "gh_missing")
            self.assertEqual(result["failure"]["error_category"], "infrastructure")
            # Evidence still written and linked by digest.
            run_dir = root / ".workbench" / "tool-calls" / "p122-fail-001"
            self.assertTrue((run_dir / "request.json").is_file())
            self.assertTrue((run_dir / "preview.json").is_file())
            self.assertTrue((run_dir / "result.json").is_file())

    def test_duplicate_call_id_does_not_overwrite_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first, code1 = tc.execute_tool_call(
                base_request(call_id="p122-dup-001"),
                workbench_root=root,
                issue_reader=tracking_reader([]),
            )
            self.assertEqual(code1, 0)
            run_dir = Path(first["evidence_directory"])
            original = (run_dir / "result.json").read_bytes()

            with self.assertRaisesRegex(tc.ToolCallError, "Duplicate call_id"):
                tc.execute_tool_call(
                    base_request(call_id="p122-dup-001"),
                    workbench_root=root,
                    issue_reader=tracking_reader([]),
                )
            self.assertEqual((run_dir / "result.json").read_bytes(), original)

    def test_evidence_files_bounded_and_linked_by_digest(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            result, code = tc.execute_tool_call(
                base_request(call_id="p122-ev-001"),
                workbench_root=root,
                issue_reader=tracking_reader([]),
            )
            self.assertEqual(code, 0)
            run_dir = root / ".workbench" / "tool-calls" / "p122-ev-001"
            request_doc = json.loads((run_dir / "request.json").read_text(encoding="utf-8"))
            preview_doc = json.loads((run_dir / "preview.json").read_text(encoding="utf-8"))
            result_doc = json.loads((run_dir / "result.json").read_text(encoding="utf-8"))
            expected = _digest(request_doc)
            self.assertEqual(preview_doc["request_digest"], expected)
            self.assertEqual(result_doc["request_digest"], expected)
            self.assertEqual(result["request_digest"], expected)
            for name in ("request.json", "preview.json", "result.json"):
                size = (run_dir / name).stat().st_size
                self.assertLessEqual(size, tc.MAX_ARTIFACT_BYTES)
            # Evidence is under ignored .workbench path; no project files mutated.
            tracked_like = [p for p in root.rglob("*") if p.is_file() and ".workbench" not in p.parts]
            self.assertEqual(tracked_like, [])

    def test_bridge_runner_injection_single_gh_issue_view(self) -> None:
        """Prefer path through real read_github_issue with injected runner."""
        gh_calls: list[list[str]] = []

        def runner(executable: str, argv: list[str], **kwargs: Any) -> ToolResult:
            self.assertEqual(executable, "gh")
            self.assertFalse(kwargs.get("shell", False))
            gh_calls.append(list(argv))
            self.assertEqual(argv[0:2], ["issue", "view"])
            self.assertIn("--repo", argv)
            self.assertEqual(argv[argv.index("--repo") + 1], "acme/demo")
            self.assertEqual(argv[2], "42")
            self.assertNotIn("create", argv)
            self.assertNotIn("edit", argv)
            return fake_result(
                argv,
                stdout=json.dumps(
                    {
                        "number": 42,
                        "title": "Title",
                        "body": "Body",
                        "state": "open",
                        "labels": [],
                        "url": "https://github.com/acme/demo/issues/42",
                    }
                ),
            )

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            result, code = tc.execute_tool_call(
                base_request(
                    call_id="p122-gh-001",
                    arguments={"repository": "acme/demo", "issue_number": 42},
                ),
                workbench_root=root,
                runner=runner,
            )
            self.assertEqual(code, 0)
            self.assertEqual(len(gh_calls), 1)
            self.assertEqual(result["bridge_result"]["issue_number"], 42)
            self.assertEqual(result["bridge_result"]["repository"], "acme/demo")

    def test_mutating_tool_would_fail_closed(self) -> None:
        """Structural gate: a hypothetical mutating registry entry is refused."""
        mutating = tc.ToolRegistryEntry(
            tool_name="hypothetical.mutate",
            risk_class="high",
            mutation=True,
            approval_required=True,
            maximum_calls=1,
            argument_keys=frozenset(),
            handler_id="none",
            description="test-only",
        )
        # Temporarily inject into a local copy path via authorize_tool_call
        # by patching TOOL_REGISTRY is avoided; call authorize with a fake
        # request after monkeypatching the mapping entry briefly.
        original = dict(tc.TOOL_REGISTRY)
        try:
            # Mapping is typed as Mapping; underlying dict supports assignment.
            registry = tc.TOOL_REGISTRY  # type: ignore[assignment]
            if not isinstance(registry, dict):
                self.skipTest("TOOL_REGISTRY is not a mutable dict")
            registry["hypothetical.mutate"] = mutating
            with self.assertRaisesRegex(tc.ToolCallPolicyError, "approval"):
                tc.authorize_tool_call(
                    {
                        "tool_name": "hypothetical.mutate",
                        "call_id": "x",
                        "arguments": {},
                    }
                )
        finally:
            if isinstance(tc.TOOL_REGISTRY, dict):
                tc.TOOL_REGISTRY.clear()
                tc.TOOL_REGISTRY.update(original)


class CliAndProjectionTests(unittest.TestCase):
    def test_cli_exit_codes_success_and_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            good = root / "good.json"
            good.write_text(
                json.dumps(base_request(call_id="p122-cli-ok")) + "\n",
                encoding="utf-8",
            )
            bad = root / "bad.json"
            bad.write_text(
                json.dumps(base_request(tool_name="not.a.tool", call_id="p122-cli-bad"))
                + "\n",
                encoding="utf-8",
            )

            # Run module main with injected execution via cwd + monkeypatched reader
            # by invoking python -c that uses execute path; for real CLI subprocess
            # we inject through a small wrapper is hard. Use main() with temp cwd
            # and issue_reader by calling run_tool_call_cli directly for success,
            # and main for invalid input path.
            calls: list[dict[str, Any]] = []
            result, code = tc.run_tool_call_cli(
                str(good),
                workbench_root=root,
                issue_reader=tracking_reader(calls),
            )
            self.assertEqual(code, 0)
            self.assertEqual(result["status"], "success")

            # Invalid tool via main (no evidence for failed validation)
            code_bad = tc.main(["call", str(bad)])
            self.assertEqual(code_bad, tc.EXIT_INVALID_INPUT)

            # Missing arg → argparse SystemExit or usage
            with self.assertRaises(SystemExit) as raised:
                tc.main([])
            self.assertNotEqual(raised.exception.code, 0)

    def test_cli_stdin_via_load_json(self) -> None:
        payload = json.dumps(base_request(call_id="p122-stdin-load"))
        with tempfile.TemporaryDirectory() as temporary:
            # Use a real stdin by temporarily replacing sys.stdin
            import io

            old = sys.stdin
            try:
                sys.stdin = io.StringIO(payload)
                loaded = tc.load_json_strict("-")
            finally:
                sys.stdin = old
            self.assertEqual(loaded["call_id"], "p122-stdin-load")
            root = Path(temporary)
            result, code = tc.execute_tool_call(
                loaded,
                workbench_root=root,
                issue_reader=tracking_reader([]),
            )
            self.assertEqual(code, 0)

    def test_help_projection(self) -> None:
        help_result = subprocess.run(
            [str(ROOT / "ai"), "help"],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
            shell=False,
        )
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("./ai tool call <request.json|->", help_result.stdout)
        self.assertIn("tool", help_result.stdout)
        self.assertIn("github.issue.read", help_result.stdout)

    def test_capabilities_projection(self) -> None:
        caps = subprocess.run(
            [str(ROOT / "ai"), "capabilities"],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
            shell=False,
        )
        self.assertEqual(caps.returncode, 0, caps.stderr)
        self.assertIn("./ai tool call <request.json|->", caps.stdout)
        self.assertIn("github.issue.read", caps.stdout)
        self.assertIn("Bounded tool calling", caps.stdout)

    def test_cli_tool_usage_error_exit_2(self) -> None:
        result = subprocess.run(
            [str(ROOT / "ai"), "tool"],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
            shell=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("tool requires call", result.stderr)

    def test_cli_end_to_end_with_injected_runner_via_python(self) -> None:
        """End-to-end through ai_tool_call.main path with real read_github_issue."""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            request_path = root / "req.json"
            request_path.write_text(
                json.dumps(
                    base_request(
                        call_id="p122-e2e-001",
                        arguments={"repository": "acme/demo", "issue_number": 7},
                    )
                )
                + "\n",
                encoding="utf-8",
            )

            # Patch default reader path by temporarily wrapping execute.
            calls: list[list[str]] = []

            def runner(executable: str, argv: list[str], **kwargs: Any) -> ToolResult:
                calls.append(list(argv))
                return fake_result(
                    argv,
                    stdout=json.dumps(
                        {
                            "number": 7,
                            "title": "T",
                            "body": "B",
                            "state": "OPEN",
                            "labels": [],
                            "url": "https://github.com/acme/demo/issues/7",
                        }
                    ),
                )

            result, code = tc.run_tool_call_cli(
                str(request_path),
                workbench_root=root,
                runner=runner,
            )
            self.assertEqual(code, 0)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0][0:2], ["issue", "view"])
            self.assertEqual(result["bridge_result"]["issue_number"], 7)

    def test_no_real_network_access_in_module_surface(self) -> None:
        source = (SCRIPT_DIR / "ai_tool_call.py").read_text(encoding="utf-8")
        for forbidden in (
            "urllib",
            "requests",
            "http.client",
            "socket.create_connection",
            "shell=True",
            "subprocess.run",
            "subprocess.Popen",
            "os.system",
        ):
            self.assertNotIn(forbidden, source)
        self.assertIn("github.issue.read", source)
        self.assertNotIn("google.workspace", source)
        # Explicit constant registry only — no dynamic plugin discovery.
        self.assertIn("Explicit constant allowlist", source)
        self.assertNotIn("entry_points", source)
        self.assertNotIn("importlib", source)


class ReadGithubIssueReuseTests(unittest.TestCase):
    def test_read_github_issue_is_reusable_and_read_only(self) -> None:
        calls: list[list[str]] = []

        def runner(executable: str, argv: list[str], **kwargs: Any) -> ToolResult:
            calls.append(list(argv))
            return fake_result(
                argv,
                stdout=json.dumps(
                    {
                        "number": 9,
                        "title": "T",
                        "body": "",
                        "state": "open",
                        "labels": [],
                        "url": "https://github.com/acme/demo/issues/9",
                    }
                ),
            )

        record = bridge.read_github_issue(
            repository_name="acme/demo",
            issue_number=9,
            runner=runner,
        )
        self.assertEqual(record["issue_number"], 9)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0:2], ["issue", "view"])
        self.assertNotIn("create", calls[0])
        self.assertNotIn("edit", calls[0])
        self.assertNotIn("close", calls[0])

    def test_fetch_issue_still_uses_read_github_issue(self) -> None:
        calls: list[list[str]] = []

        def runner(executable: str, argv: list[str], **kwargs: Any) -> ToolResult:
            calls.append(list(argv))
            if argv[:2] == ["repo", "view"]:
                return fake_result(
                    argv,
                    stdout=json.dumps({"nameWithOwner": "acme/demo"}),
                )
            return fake_result(
                argv,
                stdout=json.dumps(
                    {
                        "number": 3,
                        "title": "Title",
                        "body": "Body",
                        "state": "open",
                        "labels": [],
                        "url": "https://github.com/acme/demo/issues/3",
                    }
                ),
            )

        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            # Minimal git repo not required for injected runner path of
            # resolve_repository / read_github_issue.
            (root / ".git").mkdir()
            record = bridge.fetch_issue(
                "acme/demo#3",
                repository=root,
                runner=runner,
            )
        self.assertEqual(record["issue_number"], 3)
        self.assertTrue(any(c[:2] == ["issue", "view"] for c in calls))
        self.assertTrue(any(c[:2] == ["repo", "view"] for c in calls))


class SecretAndNetworkGuards(unittest.TestCase):
    def test_no_credential_in_evidence(self) -> None:
        secret = "ghp_THIS_IS_NOT_A_REAL_TOKEN_ABCDEF0123456789"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            # Ensure environment secret is not copied into evidence.
            old = os.environ.get("GH_TOKEN")
            os.environ["GH_TOKEN"] = secret
            try:
                result, code = tc.execute_tool_call(
                    base_request(call_id="p122-secret-001"),
                    workbench_root=root,
                    issue_reader=tracking_reader([]),
                )
            finally:
                if old is None:
                    os.environ.pop("GH_TOKEN", None)
                else:
                    os.environ["GH_TOKEN"] = old
            self.assertEqual(code, 0)
            run_dir = Path(result["evidence_directory"])
            for path in run_dir.iterdir():
                text = path.read_text(encoding="utf-8")
                self.assertNotIn(secret, text)
                self.assertNotIn("GH_TOKEN", text)


if __name__ == "__main__":
    unittest.main()
