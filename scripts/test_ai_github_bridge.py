#!/usr/bin/env python3
"""Focused deterministic tests for P9.2 GitHub issue/PR bridge."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import ai_external_tool as tool
import ai_github_bridge as bridge
from ai_external_tool import ToolResult
from ai_task_verify import REQUIRED_SYSTEM_CRITERION_IDS


ROOT = Path(__file__).resolve().parents[1]

# This environment blocks ~/.gitconfig; force isolated Git config for all tests
# and for bridge-internal git subprocesses in-process.
os.environ["GIT_CONFIG_GLOBAL"] = "/dev/null"
os.environ["GIT_CONFIG_SYSTEM"] = "/dev/null"


def _git_env(cwd: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_SYSTEM"] = "/dev/null"
    env["HOME"] = str(cwd)
    return env


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=True,
        shell=False,
        env=_git_env(cwd),
    )
    return result.stdout.strip()


def make_repo(parent: Path, name: str = "repo") -> Path:
    root = parent / name
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "Test")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "config", "receive.denyCurrentBranch", "ignore")
    (root / "value.txt").write_text("base\n", encoding="utf-8")
    (root / ".gitignore").write_text(".workbench/\n", encoding="utf-8")
    git(root, "add", "value.txt", ".gitignore")
    git(root, "commit", "-qm", "base")
    return root


def _criterion(criterion_id: str, *, passed: bool) -> dict:
    return {
        "criterion_id": criterion_id,
        "description": f"criterion {criterion_id}",
        "passed": passed,
        "factual_status": "passed" if passed else "failed",
        "evidence": [],
    }


def write_proof(
    root: Path,
    *,
    outcome: str = "DONE_SUCCESS",
    name: str = "capsule",
    task_success: bool | None = None,
) -> Path:
    """Write a full TaskSpec proof capsule accepted by the canonical verifier."""
    capsule = root / ".workbench" / "tasks" / name
    capsule.mkdir(parents=True)
    if task_success is None:
        task_success = outcome == "DONE_SUCCESS"
    task_id = f"TASK-{name}"
    final_event_id = "evt-000008"
    task_criteria = [_criterion("TASK-AC-001", passed=task_success)]
    system_criteria = [
        _criterion(criterion_id, passed=True)
        for criterion_id in sorted(REQUIRED_SYSTEM_CRITERION_IDS)
    ]
    state = {
        "schema_version": 1,
        "task_id": task_id,
        "state": outcome,
        "last_journal_event_id": final_event_id,
    }
    report = {
        "schema_version": 1,
        "task_id": task_id,
        "task_success": task_success,
        "terminal_outcome": outcome,
        "state": {
            "current_state": outcome,
            "last_journal_event_id": final_event_id,
        },
        "criteria": {
            "task_criteria": task_criteria,
            "system_criteria": system_criteria,
            "all_task_criteria_passed": task_success,
            "all_system_criteria_passed": True,
        },
        "evidence_references": {
            "acceptance": "evidence/acceptance-AC-001.json",
            "digest": "digest.md",
            "journal": "journal.jsonl",
            "state": "state.json",
            "stderr": "evidence/acceptance-AC-001.stderr.txt",
            "stdout": "evidence/acceptance-AC-001.stdout.txt",
            "task_spec": "task.json",
        },
        "evidence_coverage": {
            "criteria_total": 6,
            "criteria_with_factual_status": 6,
            "complete": True,
            "acceptance_evidence_reference_present": True,
            "journal_reference_present": True,
            "stdout_evidence_reference_present": True,
            "stderr_evidence_reference_present": True,
        },
    }
    journal_states = [
        "RECEIVED",
        "VALIDATING",
        "PREPARING",
        "EXECUTING",
        "CAPTURING",
        "CHECKING",
        "FINALIZING",
        outcome,
    ]
    journal_lines = []
    for index, state_name in enumerate(journal_states, start=1):
        journal_lines.append(
            json.dumps(
                {
                    "schema_version": 1,
                    "task_id": task_id,
                    "state": state_name,
                    "event_id": f"evt-{index:06d}",
                },
                sort_keys=True,
            )
            + "\n"
        )
    (capsule / "report.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (capsule / "state.json").write_text(
        json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (capsule / "journal.jsonl").write_text("".join(journal_lines), encoding="utf-8")
    (capsule / "digest.md").write_text(
        "\n".join(
            [
                "# Task proof digest",
                "",
                f"Task: {task_id}",
                f"Terminal outcome: {outcome}",
                "Proof-carrying report: report.json",
                "",
            ]
        ),
        encoding="utf-8",
    )
    return capsule


def fake_result(argv: list[str], stdout: str = "", stderr: str = "", exit_code: int = 0) -> ToolResult:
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


class ExternalToolTests(unittest.TestCase):
    def test_missing_executable_classified(self) -> None:
        with self.assertRaises(tool.ToolMissingError) as raised:
            tool.run_external_tool("definitely-not-a-real-tool-xyz", ["--help"], timeout_seconds=1)
        self.assertEqual(raised.exception.classification, tool.CLASS_MISSING_EXECUTABLE)

    def test_nonzero_and_timeout_and_bounds(self) -> None:
        with self.assertRaises(tool.ToolNonzeroExitError) as nonzero:
            tool.run_external_tool("python3", ["-c", "import sys; sys.exit(7)"], timeout_seconds=5)
        self.assertEqual(nonzero.exception.classification, tool.CLASS_NONZERO_EXIT)
        with self.assertRaises(tool.ToolTimeoutError) as timed:
            tool.run_external_tool(
                "python3",
                ["-c", "import time; time.sleep(2)"],
                timeout_seconds=0.2,
            )
        self.assertEqual(timed.exception.classification, tool.CLASS_TIMEOUT)
        with self.assertRaises(tool.ToolOutputError) as overflow:
            tool.run_external_tool(
                "python3",
                ["-c", "print('x' * 1000)"],
                timeout_seconds=5,
                max_stdout_bytes=32,
            )
        self.assertEqual(overflow.exception.classification, tool.CLASS_OUTPUT_OVERFLOW)


class IssueIntakeTests(unittest.TestCase):
    def test_parse_issue_references(self) -> None:
        self.assertEqual(bridge.parse_issue_reference("#42")["issue_number"], 42)
        self.assertEqual(bridge.parse_issue_reference("7")["issue_number"], 7)
        repo_ref = bridge.parse_issue_reference("acme/demo#9")
        self.assertEqual(repo_ref["repository"], "acme/demo")
        url_ref = bridge.parse_issue_reference("https://github.com/acme/demo/issues/9")
        self.assertEqual((url_ref["repository"], url_ref["issue_number"]), ("acme/demo", 9))
        with self.assertRaisesRegex(bridge.GitHubBridgeError, "Unsupported issue reference"):
            bridge.parse_issue_reference("not-an-issue")
        with self.assertRaisesRegex(bridge.GitHubBridgeError, "Unsupported issue reference"):
            bridge.parse_issue_reference("https://github.com/acme/demo/pull/9")

    def test_valid_issue_normalization(self) -> None:
        payload = {
            "number": 12,
            "title": "Fix parser",
            "body": "Steps to reproduce",
            "state": "OPEN",
            "labels": [{"name": "bug"}, {"name": "p1"}],
            "url": "https://github.com/acme/demo/issues/12",
        }
        record = bridge.normalize_issue_payload(
            payload, repository="acme/demo", issue_number=12, reference="acme/demo#12"
        )
        self.assertEqual(record["record_type"], bridge.ISSUE_RECORD_TYPE)
        self.assertEqual(record["labels"], ["bug", "p1"])
        self.assertEqual(len(record["source_digest"]), 64)
        self.assertEqual(record["title"], "Fix parser")

    def test_malformed_and_oversized_json(self) -> None:
        with self.assertRaisesRegex(bridge.GitHubBridgeError, "missing required fields"):
            bridge.normalize_issue_payload(
                {"number": 1}, repository="acme/demo", issue_number=1, reference="#1"
            )
        oversized = {
            "number": 1,
            "title": "t",
            "body": "x" * (bridge.MAX_ISSUE_BODY_BYTES + 1),
            "state": "OPEN",
            "labels": [],
            "url": "https://github.com/acme/demo/issues/1",
        }
        with self.assertRaisesRegex(bridge.GitHubBridgeError, "issue body exceeds"):
            bridge.normalize_issue_payload(
                oversized, repository="acme/demo", issue_number=1, reference="#1"
            )

    def test_fetch_issue_uses_fixed_gh_argv_and_no_mutation(self) -> None:
        calls: list[list[str]] = []

        def runner(executable, argv, **kwargs):
            self.assertEqual(executable, "gh")
            self.assertFalse(kwargs.get("shell", False))
            calls.append(list(argv))
            if argv[:2] == ["repo", "view"]:
                return fake_result(argv, stdout=json.dumps({"nameWithOwner": "acme/demo"}))
            self.assertEqual(argv[0:2], ["issue", "view"])
            self.assertIn("--json", argv)
            self.assertEqual(argv[argv.index("--json") + 1], bridge.ISSUE_JSON_FIELDS)
            self.assertNotIn("create", argv)
            self.assertNotIn("edit", argv)
            self.assertNotIn("close", argv)
            return fake_result(
                argv,
                stdout=json.dumps(
                    {
                        "number": 3,
                        "title": "Title",
                        "body": "Body",
                        "state": "open",
                        "labels": [{"name": "docs"}],
                        "url": "https://github.com/acme/demo/issues/3",
                    }
                ),
            )

        with tempfile.TemporaryDirectory() as temporary:
            root = make_repo(Path(temporary))
            record = bridge.fetch_issue("#3", repository=root, runner=runner)
        self.assertEqual(record["issue_number"], 3)
        self.assertEqual(record["repository"], "acme/demo")
        self.assertEqual(record["state"], "OPEN")
        self.assertTrue(any(call[:2] == ["issue", "view"] for call in calls))
        self.assertFalse(any("pr" in call for call in calls))

    def test_issue_reference_repository_mismatch(self) -> None:
        mutation_calls: list[list[str]] = []

        def runner(executable, argv, **kwargs):
            if argv[:2] == ["repo", "view"]:
                return fake_result(argv, stdout=json.dumps({"nameWithOwner": "acme/demo"}))
            mutation_calls.append(list(argv))
            raise AssertionError(f"unexpected gh argv after mismatch: {argv}")

        with tempfile.TemporaryDirectory() as temporary:
            root = make_repo(Path(temporary))
            with self.assertRaisesRegex(bridge.GitHubBridgeError, "Repository mismatch"):
                bridge.fetch_issue("other/repo#9", repository=root, runner=runner)
        self.assertEqual(mutation_calls, [])

    def test_explicit_repository_mismatch(self) -> None:
        mutation_calls: list[list[str]] = []

        def runner(executable, argv, **kwargs):
            if argv[:2] == ["repo", "view"]:
                return fake_result(argv, stdout=json.dumps({"nameWithOwner": "acme/demo"}))
            mutation_calls.append(list(argv))
            raise AssertionError(f"unexpected gh argv after mismatch: {argv}")

        with tempfile.TemporaryDirectory() as temporary:
            root = make_repo(Path(temporary))
            with self.assertRaisesRegex(bridge.GitHubBridgeError, "Repository mismatch"):
                bridge.fetch_issue(
                    "#3",
                    repository=root,
                    expected_repository="other/repo",
                    runner=runner,
                )
            with self.assertRaisesRegex(bridge.GitHubBridgeError, "Repository mismatch"):
                bridge.fetch_issue(
                    "acme/demo#3",
                    repository=root,
                    expected_repository="other/repo",
                    runner=runner,
                )
        self.assertEqual(mutation_calls, [])

    def test_missing_gh_and_unauthenticated(self) -> None:
        def missing(executable, argv, **kwargs):
            raise tool.ToolMissingError(
                "missing",
                classification=tool.CLASS_MISSING_EXECUTABLE,
                result=fake_result(argv, exit_code=None),
            )

        def unauthorized(executable, argv, **kwargs):
            raise tool.ToolNonzeroExitError(
                "auth",
                classification=tool.CLASS_NONZERO_EXIT,
                result=fake_result(argv, stderr="To re-authenticate, run: gh auth login", exit_code=1),
            )

        with tempfile.TemporaryDirectory() as temporary:
            root = make_repo(Path(temporary))
            with self.assertRaisesRegex(bridge.GitHubInfrastructureError, "not installed"):
                bridge.fetch_issue("#1", repository=root, expected_repository="acme/demo", runner=missing)
            with self.assertRaisesRegex(bridge.GitHubInfrastructureError, "unauthenticated"):
                bridge.fetch_issue("#1", repository=root, expected_repository="acme/demo", runner=unauthorized)

    def test_malformed_gh_json(self) -> None:
        def runner(executable, argv, **kwargs):
            if argv[:2] == ["repo", "view"]:
                return fake_result(argv, stdout=json.dumps({"nameWithOwner": "acme/demo"}))
            return fake_result(argv, stdout="{not-json")

        with tempfile.TemporaryDirectory() as temporary:
            root = make_repo(Path(temporary))
            with self.assertRaisesRegex(bridge.GitHubBridgeError, "malformed JSON"):
                bridge.fetch_issue("acme/demo#1", repository=root, runner=runner)


class PrPublishTests(unittest.TestCase):
    def _prepare_branch(self, root: Path) -> dict[str, str]:
        bare = root.parent / "origin.git"
        subprocess.run(
            ["git", "init", "--bare", "-q", str(bare)],
            check=True,
            env=_git_env(root.parent),
        )
        git(root, "remote", "add", "origin", str(bare))
        git(root, "push", "-u", "origin", "main")
        git(root, "checkout", "-qb", "feature/demo")
        (root / "value.txt").write_text("feature\n", encoding="utf-8")
        git(root, "add", "value.txt")
        git(root, "commit", "-qm", "feature change")
        git(root, "push", "-u", "origin", "feature/demo")
        head = git(root, "rev-parse", "HEAD")
        proof = write_proof(root)
        return {"head": head, "proof": str(proof), "bare": str(bare)}

    def _request(self, root: Path, prepared: dict[str, str], **overrides):
        request = {
            "schema_version": 1,
            "record_type": bridge.PR_REQUEST_TYPE,
            "repository": "acme/demo",
            "base_branch": "main",
            "head_branch": "feature/demo",
            "title": "Implement demo fix",
            "body": "Summary of the change.",
            "issue_number": 12,
            "issue_url": "https://github.com/acme/demo/issues/12",
            "draft": True,
            "proof_reference": prepared["proof"],
            "expected_head_commit": prepared["head"],
            "publish_id": "PRTEST1",
        }
        request.update(overrides)
        return request

    def _repo_runner(self, create_stdout: str | None = None, create_calls: list | None = None):
        def runner(executable, argv, **kwargs):
            self.assertEqual(executable, "gh")
            if argv[:2] == ["repo", "view"]:
                return fake_result(argv, stdout=json.dumps({"nameWithOwner": "acme/demo"}))
            if argv[:2] == ["pr", "create"]:
                if create_calls is not None:
                    create_calls.append(list(argv))
                self.assertIn("--draft", argv)
                self.assertNotIn("--merge", argv)
                self.assertNotIn("--auto", argv)
                self.assertNotIn("--web", argv)
                if create_stdout is None:
                    raise AssertionError("pr create should not be called")
                return fake_result(argv, stdout=create_stdout)
            raise AssertionError(f"unexpected gh argv: {argv}")

        return runner

    def test_preview_without_mutation_and_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = make_repo(Path(temporary))
            prepared = self._prepare_branch(root)
            calls: list[list[str]] = []
            output = io.StringIO()
            result, code = bridge.publish_pr(
                self._request(root, prepared),
                repository=root,
                confirmation_reader=lambda: "no",
                output=output,
                runner=self._repo_runner(create_calls=calls),
            )
            self.assertEqual(code, bridge.EXIT_TASK_FAILED)
            self.assertEqual(result["confirmation_status"], "rejected")
            self.assertFalse(result["mutation_performed"])
            self.assertEqual(calls, [])
            text = output.getvalue()
            self.assertIn("== GitHub draft PR publish preview ==", text)
            self.assertIn("repository=acme/demo", text)
            self.assertIn("base_branch=main", text)
            self.assertIn("head_branch=feature/demo", text)
            self.assertIn("issue_linkage=#12", text)
            self.assertIn("proof_reference=", text)
            self.assertIn("no GitHub mutation has occurred", text)
            self.assertIn("Publish this exact draft pull request? Type yes to continue: ", text)
            self.assertTrue(Path(result["run_reference"]).is_file())

    def test_confirmation_eof_cancels(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = make_repo(Path(temporary))
            prepared = self._prepare_branch(root)
            calls: list[list[str]] = []

            def eof_reader() -> str:
                raise EOFError

            result, code = bridge.publish_pr(
                self._request(root, prepared, publish_id="EOF1"),
                repository=root,
                confirmation_reader=eof_reader,
                output=io.StringIO(),
                runner=self._repo_runner(create_calls=calls),
            )
            self.assertEqual((code, result["outcome"], calls), (1, "USER_REJECTED", []))

    def test_proof_and_branch_prerequisites(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = make_repo(Path(temporary))
            prepared = self._prepare_branch(root)
            failed_proof = write_proof(
                root,
                outcome="ACCEPTANCE_FAILED",
                name="failed",
                task_success=False,
            )
            with self.assertRaisesRegex(bridge.GitHubPolicyError, "DONE_SUCCESS"):
                bridge.build_pr_preview(
                    self._request(root, prepared, proof_reference=str(failed_proof), publish_id="BADPROOF"),
                    repository=root,
                    runner=self._repo_runner(),
                )
            # Remove remote head to force fail-closed no implicit push.
            git(root, "push", "origin", "--delete", "feature/demo")
            with self.assertRaisesRegex(bridge.GitHubPolicyError, "Remote branch"):
                bridge.build_pr_preview(
                    self._request(root, prepared, publish_id="NOPUSH"),
                    repository=root,
                    runner=self._repo_runner(),
                )

    def test_forged_done_success_proof_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = make_repo(Path(temporary))
            prepared = self._prepare_branch(root)
            forged = root / ".workbench" / "tasks" / "forged"
            forged.mkdir(parents=True)
            (forged / "report.json").write_text(
                json.dumps(
                    {
                        "terminal_outcome": "DONE_SUCCESS",
                        "task_success": True,
                        "task_id": "FORGED",
                    }
                ),
                encoding="utf-8",
            )
            calls: list[list[str]] = []
            with self.assertRaisesRegex(bridge.GitHubPolicyError, "Proof|missing|STOP|verification"):
                bridge.build_pr_preview(
                    self._request(root, prepared, proof_reference=str(forged), publish_id="FORGE1"),
                    repository=root,
                    runner=self._repo_runner(create_calls=calls),
                )
            self.assertEqual(calls, [])

    def test_missing_and_malformed_proof_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = make_repo(Path(temporary))
            prepared = self._prepare_branch(root)
            calls: list[list[str]] = []
            missing = root / ".workbench" / "tasks" / "absent"
            with self.assertRaisesRegex(bridge.GitHubPolicyError, "does not exist|missing"):
                bridge.build_pr_preview(
                    self._request(root, prepared, proof_reference=str(missing), publish_id="MISS1"),
                    repository=root,
                    runner=self._repo_runner(create_calls=calls),
                )
            malformed = root / ".workbench" / "tasks" / "malformed"
            malformed.mkdir(parents=True)
            (malformed / "report.json").write_text("{not-json", encoding="utf-8")
            (malformed / "state.json").write_text("{}", encoding="utf-8")
            (malformed / "journal.jsonl").write_text("{}\n", encoding="utf-8")
            (malformed / "digest.md").write_text("x\n", encoding="utf-8")
            with self.assertRaisesRegex(bridge.GitHubPolicyError, "Proof|STOP|verification|invalid"):
                bridge.build_pr_preview(
                    self._request(root, prepared, proof_reference=str(malformed), publish_id="MAL1"),
                    repository=root,
                    runner=self._repo_runner(create_calls=calls),
                )
            self.assertEqual(calls, [])

    def test_dirty_repository_rejected_before_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = make_repo(Path(temporary))
            prepared = self._prepare_branch(root)
            (root / "value.txt").write_text("dirty\n", encoding="utf-8")
            calls: list[list[str]] = []
            with self.assertRaisesRegex(bridge.GitHubPolicyError, "DIRTY_REPOSITORY_BASELINE"):
                bridge.build_pr_preview(
                    self._request(root, prepared, publish_id="DIRTY1"),
                    repository=root,
                    runner=self._repo_runner(create_calls=calls),
                )
            self.assertEqual(calls, [])

    def test_unrelated_worktree_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            parent = Path(temporary)
            root = make_repo(parent, "repo")
            other = make_repo(parent, "other")
            prepared = self._prepare_branch(root)
            calls: list[list[str]] = []
            with self.assertRaisesRegex(
                bridge.GitHubPolicyError,
                "worktree_path is not a worktree of the publication repository",
            ):
                bridge.build_pr_preview(
                    self._request(
                        root,
                        prepared,
                        worktree_path=str(other),
                        publish_id="WT1",
                    ),
                    repository=root,
                    runner=self._repo_runner(create_calls=calls),
                )
            self.assertEqual(calls, [])

    def test_successful_publication_through_fake_gh(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = make_repo(Path(temporary))
            prepared = self._prepare_branch(root)
            calls: list[list[str]] = []
            pr_json = json.dumps(
                {"number": 77, "url": "https://github.com/acme/demo/pull/77"}
            )
            result, code = bridge.publish_pr(
                self._request(root, prepared, publish_id="OK1"),
                repository=root,
                confirmation_reader=lambda: "yes",
                output=io.StringIO(),
                runner=self._repo_runner(create_stdout=pr_json, create_calls=calls),
            )
            self.assertEqual(code, 0)
            self.assertEqual(result["outcome"], "DONE_SUCCESS")
            self.assertTrue(result["mutation_performed"])
            self.assertEqual(result["pull_request"]["number"], 77)
            self.assertEqual(result["pull_request"]["url"], "https://github.com/acme/demo/pull/77")
            self.assertEqual(len(calls), 1)
            self.assertIn("--draft", calls[0])
            self.assertNotIn("--merge", calls[0])
            self.assertEqual(calls[0][0:2], ["pr", "create"])

    def test_pr_url_other_repository_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = make_repo(Path(temporary))
            prepared = self._prepare_branch(root)
            calls: list[list[str]] = []
            pr_json = json.dumps(
                {"number": 77, "url": "https://github.com/evil/other/pull/77"}
            )
            with self.assertRaisesRegex(
                bridge.GitHubInfrastructureError,
                "does not match expected|repository",
            ):
                bridge.publish_pr(
                    self._request(root, prepared, publish_id="BADREPO"),
                    repository=root,
                    confirmation_reader=lambda: "yes",
                    output=io.StringIO(),
                    runner=self._repo_runner(create_stdout=pr_json, create_calls=calls),
                )
            self.assertEqual(len(calls), 1)

    def test_pr_url_number_contradiction_and_malformed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = make_repo(Path(temporary))
            prepared = self._prepare_branch(root)
            # Contradiction between number field and URL path.
            with self.assertRaisesRegex(bridge.GitHubInfrastructureError, "contradicts|valid"):
                bridge.publish_pr(
                    self._request(root, prepared, publish_id="BADNUM"),
                    repository=root,
                    confirmation_reader=lambda: "yes",
                    output=io.StringIO(),
                    runner=self._repo_runner(
                        create_stdout=json.dumps(
                            {"number": 10, "url": "https://github.com/acme/demo/pull/11"}
                        ),
                        create_calls=[],
                    ),
                )
            # Lookalike / malformed PR URL (substring-only github.com is not enough).
            with self.assertRaisesRegex(bridge.GitHubInfrastructureError, "URL|url|malformed"):
                bridge.publish_pr(
                    self._request(root, prepared, publish_id="BADURL"),
                    repository=root,
                    confirmation_reader=lambda: "yes",
                    output=io.StringIO(),
                    runner=self._repo_runner(
                        create_stdout=json.dumps(
                            {
                                "number": 1,
                                "url": "https://github.com.evil.example/acme/demo/pull/1",
                            }
                        ),
                        create_calls=[],
                    ),
                )
            # Extra unsupported success shape.
            with self.assertRaisesRegex(bridge.GitHubInfrastructureError, "exactly url and number|valid"):
                bridge.publish_pr(
                    self._request(root, prepared, publish_id="BADEXTRA"),
                    repository=root,
                    confirmation_reader=lambda: "yes",
                    output=io.StringIO(),
                    runner=self._repo_runner(
                        create_stdout=json.dumps(
                            {
                                "number": 1,
                                "url": "https://github.com/acme/demo/pull/1",
                                "state": "OPEN",
                            }
                        ),
                        create_calls=[],
                    ),
                )

    def test_malformed_pr_result(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = make_repo(Path(temporary))
            prepared = self._prepare_branch(root)
            with self.assertRaisesRegex(bridge.GitHubInfrastructureError, "malformed JSON"):
                bridge.publish_pr(
                    self._request(root, prepared, publish_id="BADJSON"),
                    repository=root,
                    confirmation_reader=lambda: "yes",
                    output=io.StringIO(),
                    runner=self._repo_runner(create_stdout="{bad", create_calls=[]),
                )
            # Invalid object shape after successful process exit also fails closed.
            with self.assertRaisesRegex(bridge.GitHubInfrastructureError, "valid number|valid url|malformed|exactly"):
                bridge.publish_pr(
                    self._request(root, prepared, publish_id="BADSHAPE"),
                    repository=root,
                    confirmation_reader=lambda: "yes",
                    output=io.StringIO(),
                    runner=self._repo_runner(
                        create_stdout=json.dumps({"number": "x", "url": "nope"}),
                        create_calls=[],
                    ),
                )

    def test_no_mutation_before_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = make_repo(Path(temporary))
            prepared = self._prepare_branch(root)
            sequence: list[str] = []

            def reader() -> str:
                sequence.append("confirm")
                return "later"

            def runner(executable, argv, **kwargs):
                if argv[:2] == ["pr", "create"]:
                    sequence.append("mutate")
                if argv[:2] == ["repo", "view"]:
                    sequence.append("repo")
                    return fake_result(argv, stdout=json.dumps({"nameWithOwner": "acme/demo"}))
                raise AssertionError(argv)

            bridge.publish_pr(
                self._request(root, prepared, publish_id="ORDER1"),
                repository=root,
                confirmation_reader=reader,
                output=io.StringIO(),
                runner=runner,
            )
            self.assertEqual(sequence, ["repo", "confirm"])
            self.assertNotIn("mutate", sequence)

    def test_state_change_after_confirmation_prevents_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = make_repo(Path(temporary))
            prepared = self._prepare_branch(root)
            calls: list[list[str]] = []
            mutated = {"done": False}

            def reader() -> str:
                # Change HEAD while confirmation is pending.
                (root / "value.txt").write_text("changed-after-preview\n", encoding="utf-8")
                git(root, "add", "value.txt")
                git(root, "commit", "-qm", "post-preview change")
                mutated["done"] = True
                return "yes"

            with self.assertRaisesRegex(
                bridge.GitHubPolicyError,
                "changed after confirmation|DIRTY|expected_head|Remote branch|mismatch",
            ):
                bridge.publish_pr(
                    self._request(root, prepared, publish_id="RACE1"),
                    repository=root,
                    confirmation_reader=reader,
                    output=io.StringIO(),
                    runner=self._repo_runner(create_stdout=None, create_calls=calls),
                )
            self.assertTrue(mutated["done"])
            self.assertEqual(calls, [])

    def test_draft_only_contract(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = make_repo(Path(temporary))
            prepared = self._prepare_branch(root)
            with self.assertRaisesRegex(bridge.GitHubBridgeError, "draft PRs only"):
                bridge.validate_pr_request(
                    self._request(root, prepared, draft=False)
                )

    def test_normalize_pr_result_unit(self) -> None:
        ok = bridge._normalize_pr_result(
            {"number": 5, "url": "https://github.com/acme/demo/pull/5"},
            repository="acme/demo",
        )
        self.assertEqual(ok, {"number": 5, "url": "https://github.com/acme/demo/pull/5"})
        with self.assertRaisesRegex(bridge.GitHubBridgeError, "does not match expected"):
            bridge._normalize_pr_result(
                {"number": 5, "url": "https://github.com/acme/other/pull/5"},
                repository="acme/demo",
            )
        with self.assertRaisesRegex(bridge.GitHubBridgeError, "contradicts"):
            bridge._normalize_pr_result(
                {"number": 5, "url": "https://github.com/acme/demo/pull/6"},
                repository="acme/demo",
            )
        with self.assertRaisesRegex(bridge.GitHubBridgeError, "URL must be"):
            bridge._normalize_pr_result(
                {"number": 5, "url": "http://github.com/acme/demo/pull/5"},
                repository="acme/demo",
            )
        with self.assertRaisesRegex(bridge.GitHubBridgeError, "exactly url and number"):
            bridge._normalize_pr_result(
                {"number": 5, "url": "https://github.com/acme/demo/pull/5", "extra": 1},
                repository="acme/demo",
            )


class CliProjectionTests(unittest.TestCase):
    def test_help_and_capabilities_project_github_commands(self) -> None:
        help_result = subprocess.run(
            [str(ROOT / "ai"), "help"],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("./ai github issue <issue-ref>", help_result.stdout)
        self.assertIn("./ai github pr-publish <request.json|->", help_result.stdout)
        self.assertIn("github", help_result.stdout)

        caps = subprocess.run(
            [str(ROOT / "ai"), "capabilities"],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(caps.returncode, 0, caps.stderr)
        self.assertIn("Read-only GitHub issue intake via system gh", caps.stdout)
        self.assertIn("Confirmed draft GitHub PR publication via system gh", caps.stdout)
        self.assertIn("Minimal deterministic external-tool bridge", caps.stdout)

    def test_github_usage_errors(self) -> None:
        result = subprocess.run(
            [str(ROOT / "ai"), "github"],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("github requires issue", result.stderr)


if __name__ == "__main__":
    unittest.main()
