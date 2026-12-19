#!/usr/bin/env python3
"""Focused deterministic tests for P11.1 Product Factory bootstrap."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path
from typing import Any, Callable

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import ai_product_factory as factory
from ai_external_tool import (
    CLASS_MISSING_EXECUTABLE,
    CLASS_NONZERO_EXIT,
    CLASS_SUCCESS,
    CLASS_TIMEOUT,
    ToolMissingError,
    ToolNonzeroExitError,
    ToolResult,
    ToolTimeoutError,
)

os.environ["GIT_CONFIG_GLOBAL"] = "/dev/null"
os.environ["GIT_CONFIG_SYSTEM"] = "/dev/null"


def _git_env(cwd: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_SYSTEM"] = "/dev/null"
    env["HOME"] = str(cwd)
    env["GIT_TERMINAL_PROMPT"] = "0"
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


def tool_ok(executable: str, argv: list[str], stdout: str = "", stderr: str = "") -> ToolResult:
    return ToolResult(
        executable=executable,
        argv=list(argv),
        exit_code=0,
        stdout=stdout,
        stderr=stderr,
        timed_out=False,
        classification=CLASS_SUCCESS,
        stdout_truncated=False,
        stderr_truncated=False,
    )


def tool_fail(
    executable: str,
    argv: list[str],
    *,
    exit_code: int = 1,
    stdout: str = "",
    stderr: str = "failed",
) -> ToolResult:
    return ToolResult(
        executable=executable,
        argv=list(argv),
        exit_code=exit_code,
        stdout=stdout,
        stderr=stderr,
        timed_out=False,
        classification=CLASS_NONZERO_EXIT,
        stdout_truncated=False,
        stderr_truncated=False,
    )


def base_brief(local_parent: Path, *, bootstrap_id: str = "factory-test-001") -> dict:
    return {
        "schema_version": 1,
        "record_type": "product_factory_brief",
        "product_name": "Demo Product",
        "repository": "acme/demo-product",
        "visibility": "private",
        "local_parent": str(local_parent),
        "description": "Demo product for factory tests.",
        "mvp_objective": "Ship one accepted demo capability.",
        "non_goals": ["Portfolio database", "Billing automation"],
        "acceptance": [
            "Memory files exist",
            "Product brief and architecture exist",
        ],
        "first_work_item": {
            "id": "MVP-001",
            "summary": "Build the first demo slice.",
            "status": "READY",
        },
        "source_of_truth": [
            "AGENTS.md",
            "ROADMAP.md",
            "STATE.md",
            "docs/PRODUCT_BRIEF.md",
            "docs/ARCHITECTURE.md",
        ],
        "product_brief": "# Brief\n\nDemo brief body.\n",
        "architecture": "# Architecture\n\nDemo architecture body.\n",
        "bootstrap_id": bootstrap_id,
    }


def _assert_secret_absent(test: unittest.TestCase, secret: str, *values: object) -> None:
    for value in values:
        text = value if isinstance(value, str) else json.dumps(value, default=str)
        test.assertNotIn(secret, text)


def _secret_token(prefix: str = "ghp_", length: int = 36) -> str:
    return prefix + ("a" * length)


class ProductFactoryTests(unittest.TestCase):
    def test_validate_brief_rejects_missing_and_extra_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            brief = base_brief(parent)
            del brief["mvp_objective"]
            with self.assertRaises(factory.FactoryError) as ctx:
                factory.validate_brief(brief)
            self.assertIn("missing required fields", str(ctx.exception))

            brief = base_brief(parent)
            brief["unexpected"] = "x"
            with self.assertRaises(factory.FactoryError) as ctx:
                factory.validate_brief(brief)
            self.assertIn("unsupported fields", str(ctx.exception))

    def test_validate_brief_rejects_bad_repository_and_visibility(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            brief = base_brief(parent)
            brief["repository"] = "not-a-repo"
            with self.assertRaises(factory.FactoryError):
                factory.validate_brief(brief)

            brief = base_brief(parent)
            brief["visibility"] = "secret"
            with self.assertRaises(factory.FactoryError):
                factory.validate_brief(brief)

            brief = base_brief(parent)
            brief["non_goals"] = []
            with self.assertRaises(factory.FactoryError):
                factory.validate_brief(brief)

            brief = base_brief(parent)
            brief["source_of_truth"] = ["AGENTS.md", "ROADMAP.md"]
            with self.assertRaises(factory.FactoryError) as ctx:
                factory.validate_brief(brief)
            self.assertIn("source_of_truth must include", str(ctx.exception))

    def test_path_traversal_and_unsafe_paths_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            brief = base_brief(parent)
            brief["source_of_truth"] = list(brief["source_of_truth"]) + ["../etc/passwd"]
            # Required entries still present but path is unsafe.
            with self.assertRaises(factory.FactoryError) as ctx:
                factory.validate_brief(brief)
            self.assertTrue(
                ".." in str(ctx.exception) or "safe relative path" in str(ctx.exception)
            )

            brief = base_brief(parent)
            brief["repository"] = "acme/../demo"
            with self.assertRaises(factory.FactoryError):
                factory.validate_brief(brief)

            brief = base_brief(parent)
            brief["local_parent"] = str(parent / "missing-parent-dir")
            with self.assertRaises(factory.FactoryPolicyError):
                factory.validate_brief(brief)

    def test_preview_is_deterministic_for_fixed_brief(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            brief = base_brief(parent, bootstrap_id="factory-fixed-id")
            first = factory.build_bootstrap_preview(brief)
            second = factory.build_bootstrap_preview(brief)
            self.assertEqual(first["artifact_digest"], second["artifact_digest"])
            self.assertEqual(
                first["confirmation_fingerprint"],
                second["confirmation_fingerprint"],
            )
            self.assertEqual(first["repository"], "acme/demo-product")
            self.assertEqual(
                first["external_mutations"][0]["argv"],
                [
                    "repo",
                    "create",
                    "acme/demo-product",
                    "--private",
                    "--description",
                    "Demo product for factory tests.",
                    "--confirm",
                ],
            )
            paths = [item["path"] for item in first["planned_files"]]
            self.assertEqual(
                paths,
                [
                    "AGENTS.md",
                    "ROADMAP.md",
                    "STATE.md",
                    "docs/PRODUCT_BRIEF.md",
                    "docs/ARCHITECTURE.md",
                    "README.md",
                    ".gitignore",
                ],
            )

    def test_render_lists_mutations_and_no_mutation_claim(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            preview = factory.build_bootstrap_preview(base_brief(parent))
            text = factory.render_bootstrap_preview(preview)
            self.assertIn("external_mutations:", text)
            self.assertIn("create_github_repository", text)
            self.assertIn("planned_files:", text)
            self.assertIn("no GitHub mutation has occurred", text)
            self.assertIn("no filesystem project checkout has been created", text)
            self.assertIn(preview["artifact_digest"], text)

    def test_credential_redaction_never_preserves_full_token(self) -> None:
        samples = {
            "ghp_": _secret_token("ghp_", 36),
            "gho_": _secret_token("gho_", 36),
            "github_pat_": "github_pat_" + "11AAAA_" + "B" * 30,
            "ghu_": _secret_token("ghu_", 36),
            "ghs_": _secret_token("ghs_", 36),
        }
        for prefix, secret in samples.items():
            with self.subTest(prefix=prefix):
                cleaned = factory._sanitize_tool_text(
                    f"stderr boom {secret} token={secret} Authorization: Bearer {secret}"
                )
                self.assertNotIn(secret, cleaned)
                self.assertIn(f"{prefix}[redacted]", cleaned)
                self.assertIn("token=[redacted]", cleaned)
                self.assertIn("Bearer [redacted]", cleaned)

    def test_run_gh_redacts_secrets_in_exceptions(self) -> None:
        secret = _secret_token("ghp_", 40)

        def runner(executable: str, argv: list[str], **kwargs: object) -> ToolResult:
            result = tool_fail(
                executable,
                list(argv),
                stderr=f"HTTP 500 permission denied token-blob {secret}",
            )
            raise ToolNonzeroExitError(
                f"gh failed with secret {secret}",
                classification=CLASS_NONZERO_EXIT,
                result=result,
            )

        with self.assertRaises(factory.FactoryInfrastructureError) as ctx:
            factory.run_gh(["repo", "view", "acme/demo"], runner=runner)
        message = str(ctx.exception)
        self.assertNotIn(secret, message)
        self.assertIn("ghp_[redacted]", message)

    def test_reject_confirmation_writes_record_without_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "projects"
            parent.mkdir()
            workbench = root / "workbench"
            workbench.mkdir()
            brief = base_brief(parent)
            calls: list[tuple[str, list[str]]] = []

            def gh_runner(executable: str, argv: list[str], **kwargs: object) -> ToolResult:
                calls.append((executable, list(argv)))
                raise AssertionError("gh must not be invoked on rejection")

            output = io.StringIO()
            record, code = factory.bootstrap_project(
                brief,
                workbench_root=workbench,
                confirmation_reader=lambda: "no\n",
                output=output,
                gh_runner=gh_runner,
            )
            self.assertEqual(code, factory.EXIT_TASK_FAILED)
            self.assertEqual(record["outcome"], "USER_REJECTED")
            self.assertFalse(record["mutation_performed"])
            self.assertFalse(record["remote_repository_created"])
            self.assertFalse((parent / "demo-product").exists())
            self.assertEqual(calls, [])
            run_dir = workbench / ".workbench" / "product-factory" / brief["bootstrap_id"]
            self.assertTrue((run_dir / "record.json").is_file())
            self.assertTrue((run_dir / "preview.json").is_file())

    def test_empty_confirmation_and_eof_zero_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "projects"
            parent.mkdir()
            workbench = root / "workbench"
            workbench.mkdir()

            for label, reader in (
                ("empty", lambda: "\n"),
                ("whitespace", lambda: "   \n"),
                ("eof", lambda: (_ for _ in ()).throw(EOFError())),
            ):
                with self.subTest(label=label):
                    brief = base_brief(parent, bootstrap_id=f"factory-{label}-001")
                    gh_calls: list[list[str]] = []

                    def gh_runner(
                        executable: str, argv: list[str], **kwargs: object
                    ) -> ToolResult:
                        gh_calls.append(list(argv))
                        raise AssertionError("gh must not run")

                    record, code = factory.bootstrap_project(
                        brief,
                        workbench_root=workbench,
                        confirmation_reader=reader,
                        output=io.StringIO(),
                        gh_runner=gh_runner,
                        git_runner=lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("git must not run")
                        ),
                    )
                    self.assertEqual(code, factory.EXIT_TASK_FAILED)
                    self.assertEqual(record["outcome"], "USER_REJECTED")
                    self.assertFalse(record["mutation_performed"])
                    self.assertFalse(record["remote_repository_created"])
                    self.assertEqual(gh_calls, [])
                    self.assertFalse((parent / "demo-product").exists())

    def test_existing_checkout_refuses_before_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "projects"
            parent.mkdir()
            (parent / "demo-product").mkdir()
            brief = base_brief(parent)
            with self.assertRaises(factory.FactoryPolicyError) as ctx:
                factory.build_bootstrap_preview(brief)
            self.assertIn("already exists", str(ctx.exception))

    def test_forbidden_gh_flags_refused(self) -> None:
        with self.assertRaises(factory.FactoryError):
            factory.run_gh(
                ["repo", "create", "a/b", "--clone"],
                runner=lambda *a, **k: tool_ok("gh", []),
            )

    def test_mismatched_gh_returned_repository_url(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "projects"
            parent.mkdir()
            workbench = root / "workbench"
            workbench.mkdir()
            brief = base_brief(parent, bootstrap_id="factory-mismatch-url-001")
            gh_calls: list[list[str]] = []

            def gh_runner(executable: str, argv: list[str], **kwargs: object) -> ToolResult:
                gh_calls.append(list(argv))
                return tool_ok(
                    "gh",
                    list(argv),
                    stdout="https://github.com/other/wrong-repo.git\n",
                )

            git_calls: list[list[str]] = []

            def git_runner(executable: str, argv: list[str], **kwargs: object) -> ToolResult:
                git_calls.append(list(argv))
                raise AssertionError("git must not run after URL mismatch")

            record, code = factory.bootstrap_project(
                brief,
                workbench_root=workbench,
                confirmation_reader=lambda: "yes\n",
                output=io.StringIO(),
                gh_runner=gh_runner,
                git_runner=git_runner,
            )
            self.assertEqual(code, factory.EXIT_POLICY_STOP)
            self.assertEqual(record["outcome"], "PARTIAL_MUTATION")
            self.assertTrue(record["mutation_performed"])
            self.assertTrue(record["remote_repository_created"])
            self.assertEqual(record["failed_step"], "resolve_clone_source")
            self.assertEqual(gh_calls, [unittest.mock.ANY])
            self.assertEqual(git_calls, [])
            self.assertFalse((parent / "demo-product").exists())
            saved = json.loads(
                (
                    workbench
                    / ".workbench"
                    / "product-factory"
                    / "factory-mismatch-url-001"
                    / "record.json"
                ).read_text(encoding="utf-8")
            )
            self.assertEqual(saved["outcome"], "PARTIAL_MUTATION")
            self.assertFalse(saved.get("rollback_claimed", False))

    def test_mismatched_cloned_origin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "projects"
            parent.mkdir()
            workbench = root / "workbench"
            workbench.mkdir()
            brief = base_brief(parent, bootstrap_id="factory-origin-mismatch-001")
            checkout = parent / "demo-product"

            def gh_runner(executable: str, argv: list[str], **kwargs: object) -> ToolResult:
                return tool_ok(
                    "gh",
                    list(argv),
                    stdout="https://github.com/acme/demo-product.git\n",
                )

            def git_runner(executable: str, argv: list[str], **kwargs: object) -> ToolResult:
                args = list(argv)
                if args[:1] == ["clone"]:
                    checkout.mkdir()
                    (checkout / ".git").mkdir()
                    return tool_ok("git", args)
                if args[:4] == ["-C", str(checkout), "remote", "get-url"] and args[4:] == [
                    "origin"
                ]:
                    return tool_ok(
                        "git",
                        args,
                        stdout="https://github.com/other/wrong-repo.git\n",
                    )
                raise AssertionError(f"unexpected git argv: {args}")

            record, code = factory.bootstrap_project(
                brief,
                workbench_root=workbench,
                confirmation_reader=lambda: "yes\n",
                output=io.StringIO(),
                gh_runner=gh_runner,
                git_runner=git_runner,
            )
            self.assertEqual(code, factory.EXIT_POLICY_STOP)
            self.assertEqual(record["outcome"], "PARTIAL_MUTATION")
            self.assertTrue(record["remote_repository_created"])
            self.assertEqual(record["failed_step"], "verify_clone_origin")
            self.assertIn("verify_clone_origin", record["completed_steps"] + [record["failed_step"]])
            # Skeleton must not have been written on origin mismatch.
            self.assertFalse((checkout / "AGENTS.md").exists())

    def test_occupied_clone_with_files_refuses_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "projects"
            parent.mkdir()
            workbench = root / "workbench"
            workbench.mkdir()
            brief = base_brief(parent, bootstrap_id="factory-occupied-001")
            checkout = parent / "demo-product"

            def gh_runner(executable: str, argv: list[str], **kwargs: object) -> ToolResult:
                return tool_ok(
                    "gh",
                    list(argv),
                    stdout="https://github.com/acme/demo-product.git\n",
                )

            def git_runner(executable: str, argv: list[str], **kwargs: object) -> ToolResult:
                args = list(argv)
                if args[:1] == ["clone"]:
                    checkout.mkdir()
                    (checkout / ".git").mkdir()
                    (checkout / "README.md").write_text("preexisting\n", encoding="utf-8")
                    return tool_ok("git", args)
                if args[:4] == ["-C", str(checkout), "remote", "get-url"]:
                    return tool_ok(
                        "git",
                        args,
                        stdout="https://github.com/acme/demo-product.git\n",
                    )
                if args[:3] == ["-C", str(checkout), "rev-parse"]:
                    return tool_fail("git", args, exit_code=128, stderr="fatal: needed a single revision")
                if args[:3] == ["-C", str(checkout), "rev-list"]:
                    return tool_ok("git", args, stdout="0\n")
                raise AssertionError(f"unexpected git argv: {args}")

            record, code = factory.bootstrap_project(
                brief,
                workbench_root=workbench,
                confirmation_reader=lambda: "yes\n",
                output=io.StringIO(),
                gh_runner=gh_runner,
                git_runner=git_runner,
            )
            self.assertEqual(code, factory.EXIT_POLICY_STOP)
            self.assertEqual(record["outcome"], "PARTIAL_MUTATION")
            self.assertEqual(record["failed_step"], "verify_empty_clone")
            self.assertEqual((checkout / "README.md").read_text(encoding="utf-8"), "preexisting\n")
            self.assertFalse((checkout / "AGENTS.md").exists())

    def test_clone_with_existing_commit_history_refuses_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "projects"
            parent.mkdir()
            workbench = root / "workbench"
            workbench.mkdir()
            brief = base_brief(parent, bootstrap_id="factory-history-001")
            checkout = parent / "demo-product"
            fake_head = "a" * 40

            def gh_runner(executable: str, argv: list[str], **kwargs: object) -> ToolResult:
                return tool_ok(
                    "gh",
                    list(argv),
                    stdout="https://github.com/acme/demo-product.git\n",
                )

            def git_runner(executable: str, argv: list[str], **kwargs: object) -> ToolResult:
                args = list(argv)
                if args[:1] == ["clone"]:
                    checkout.mkdir()
                    (checkout / ".git").mkdir()
                    return tool_ok("git", args)
                if args[:4] == ["-C", str(checkout), "remote", "get-url"]:
                    return tool_ok(
                        "git",
                        args,
                        stdout="https://github.com/acme/demo-product.git\n",
                    )
                if args[:3] == ["-C", str(checkout), "rev-parse"]:
                    return tool_ok("git", args, stdout=fake_head + "\n")
                if args[:3] == ["-C", str(checkout), "rev-list"]:
                    return tool_ok("git", args, stdout="1\n")
                raise AssertionError(f"unexpected git argv: {args}")

            record, code = factory.bootstrap_project(
                brief,
                workbench_root=workbench,
                confirmation_reader=lambda: "yes\n",
                output=io.StringIO(),
                gh_runner=gh_runner,
                git_runner=git_runner,
            )
            self.assertEqual(code, factory.EXIT_POLICY_STOP)
            self.assertEqual(record["outcome"], "PARTIAL_MUTATION")
            self.assertEqual(record["failed_step"], "verify_empty_clone")
            self.assertFalse((checkout / "AGENTS.md").exists())

    def test_missing_gh_zero_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "projects"
            parent.mkdir()
            workbench = root / "workbench"
            workbench.mkdir()
            brief = base_brief(parent, bootstrap_id="factory-missing-gh-001")

            def gh_runner(executable: str, argv: list[str], **kwargs: object) -> ToolResult:
                raise ToolMissingError(
                    "Executable not found on PATH: gh",
                    classification=CLASS_MISSING_EXECUTABLE,
                )

            record, code = factory.bootstrap_project(
                brief,
                workbench_root=workbench,
                confirmation_reader=lambda: "yes\n",
                output=io.StringIO(),
                gh_runner=gh_runner,
                git_runner=lambda *a, **k: (_ for _ in ()).throw(
                    AssertionError("git must not run")
                ),
            )
            self.assertEqual(code, factory.EXIT_INFRASTRUCTURE)
            self.assertEqual(record["outcome"], "BOOTSTRAP_FAILED")
            self.assertFalse(record["mutation_performed"])
            self.assertFalse(record["remote_repository_created"])
            self.assertEqual(record["failed_step"], "create_github_repository")
            self.assertFalse((parent / "demo-product").exists())

    def test_gh_timeout_zero_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "projects"
            parent.mkdir()
            workbench = root / "workbench"
            workbench.mkdir()
            brief = base_brief(parent, bootstrap_id="factory-timeout-001")

            def gh_runner(executable: str, argv: list[str], **kwargs: object) -> ToolResult:
                raise ToolTimeoutError(
                    "timed out",
                    classification=CLASS_TIMEOUT,
                    result=tool_fail("gh", list(argv), stderr="timeout"),
                )

            record, code = factory.bootstrap_project(
                brief,
                workbench_root=workbench,
                confirmation_reader=lambda: "yes\n",
                output=io.StringIO(),
                gh_runner=gh_runner,
            )
            self.assertEqual(code, factory.EXIT_INFRASTRUCTURE)
            self.assertEqual(record["outcome"], "BOOTSTRAP_FAILED")
            self.assertFalse(record["mutation_performed"])
            self.assertFalse(record["remote_repository_created"])
            self.assertFalse((parent / "demo-product").exists())

    def test_malformed_gh_output_partial_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "projects"
            parent.mkdir()
            workbench = root / "workbench"
            workbench.mkdir()
            brief = base_brief(parent, bootstrap_id="factory-malformed-gh-001")

            def gh_runner(executable: str, argv: list[str], **kwargs: object) -> ToolResult:
                return tool_ok(
                    "gh",
                    list(argv),
                    stdout="https://evil.example/not-github/repo.git\n",
                )

            record, code = factory.bootstrap_project(
                brief,
                workbench_root=workbench,
                confirmation_reader=lambda: "yes\n",
                output=io.StringIO(),
                gh_runner=gh_runner,
                git_runner=lambda *a, **k: (_ for _ in ()).throw(
                    AssertionError("git must not run")
                ),
            )
            self.assertEqual(code, factory.EXIT_POLICY_STOP)
            self.assertEqual(record["outcome"], "PARTIAL_MUTATION")
            self.assertTrue(record["mutation_performed"])
            self.assertTrue(record["remote_repository_created"])
            self.assertEqual(record["failed_step"], "resolve_clone_source")
            self.assertFalse((parent / "demo-product").exists())

    def test_git_commit_failure_partial_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "projects"
            parent.mkdir()
            workbench = root / "workbench"
            workbench.mkdir()
            brief = base_brief(parent, bootstrap_id="factory-commit-fail-001")
            checkout = parent / "demo-product"
            secret = _secret_token("gho_", 36)

            def gh_runner(executable: str, argv: list[str], **kwargs: object) -> ToolResult:
                return tool_ok(
                    "gh",
                    list(argv),
                    stdout="https://github.com/acme/demo-product.git\n",
                )

            def git_runner(executable: str, argv: list[str], **kwargs: object) -> ToolResult:
                args = list(argv)
                if args[:1] == ["clone"]:
                    checkout.mkdir()
                    (checkout / ".git").mkdir()
                    return tool_ok("git", args)
                if args[:4] == ["-C", str(checkout), "remote", "get-url"]:
                    return tool_ok(
                        "git",
                        args,
                        stdout="https://github.com/acme/demo-product.git\n",
                    )
                if args[:3] == ["-C", str(checkout), "rev-parse"]:
                    return tool_fail("git", args, exit_code=128, stderr="fatal: needed a single revision")
                if args[:3] == ["-C", str(checkout), "rev-list"]:
                    return tool_ok("git", args, stdout="0\n")
                if args[:2] == ["config", "user.name"] or args[:2] == ["config", "user.email"]:
                    return tool_ok("git", args)
                if args[:1] == ["add"]:
                    return tool_ok("git", args)
                if args[:1] == ["commit"]:
                    result = tool_fail(
                        "git",
                        args,
                        stderr=f"commit failed with credential {secret}",
                    )
                    raise ToolNonzeroExitError(
                        f"git commit failed {secret}",
                        classification=CLASS_NONZERO_EXIT,
                        result=result,
                    )
                raise AssertionError(f"unexpected git argv: {args}")

            record, code = factory.bootstrap_project(
                brief,
                workbench_root=workbench,
                confirmation_reader=lambda: "yes\n",
                output=io.StringIO(),
                gh_runner=gh_runner,
                git_runner=git_runner,
            )
            self.assertEqual(code, factory.EXIT_INFRASTRUCTURE)
            self.assertEqual(record["outcome"], "PARTIAL_MUTATION")
            self.assertTrue(record["mutation_performed"])
            self.assertEqual(record["failed_step"], "git_commit_initial_skeleton")
            self.assertIn("write_project_skeleton_files", record["completed_steps"])
            _assert_secret_absent(
                self,
                secret,
                record,
                record["error"]["message"],
                (workbench / ".workbench" / "product-factory" / "factory-commit-fail-001" / "record.json").read_text(
                    encoding="utf-8"
                ),
            )
            self.assertFalse(record.get("rollback_claimed", False))
            self.assertFalse(record.get("cleanup_claimed", False))

    def test_git_push_failure_partial_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "projects"
            parent.mkdir()
            workbench = root / "workbench"
            workbench.mkdir()
            brief = base_brief(parent, bootstrap_id="factory-push-fail-001")
            checkout = parent / "demo-product"
            head = "b" * 40

            def gh_runner(executable: str, argv: list[str], **kwargs: object) -> ToolResult:
                return tool_ok(
                    "gh",
                    list(argv),
                    stdout="https://github.com/acme/demo-product.git\n",
                )

            def git_runner(executable: str, argv: list[str], **kwargs: object) -> ToolResult:
                args = list(argv)
                if args[:1] == ["clone"]:
                    checkout.mkdir()
                    (checkout / ".git").mkdir()
                    return tool_ok("git", args)
                if args[:4] == ["-C", str(checkout), "remote", "get-url"]:
                    return tool_ok(
                        "git",
                        args,
                        stdout="https://github.com/acme/demo-product.git\n",
                    )
                if args[:3] == ["-C", str(checkout), "rev-parse"]:
                    return tool_fail("git", args, exit_code=128, stderr="fatal: needed a single revision")
                if args[:3] == ["-C", str(checkout), "rev-list"]:
                    return tool_ok("git", args, stdout="0\n")
                if args[:2] == ["config", "user.name"] or args[:2] == ["config", "user.email"]:
                    return tool_ok("git", args)
                if args[:1] == ["add"]:
                    return tool_ok("git", args)
                if args[:1] == ["commit"]:
                    return tool_ok("git", args)
                if args[:2] == ["rev-parse", "HEAD"]:
                    return tool_ok("git", args, stdout=head + "\n")
                if args[:1] == ["push"]:
                    result = tool_fail("git", args, stderr="remote rejected")
                    raise ToolNonzeroExitError(
                        "push failed",
                        classification=CLASS_NONZERO_EXIT,
                        result=result,
                    )
                raise AssertionError(f"unexpected git argv: {args}")

            record, code = factory.bootstrap_project(
                brief,
                workbench_root=workbench,
                confirmation_reader=lambda: "yes\n",
                output=io.StringIO(),
                gh_runner=gh_runner,
                git_runner=git_runner,
            )
            self.assertEqual(code, factory.EXIT_INFRASTRUCTURE)
            self.assertEqual(record["outcome"], "PARTIAL_MUTATION")
            self.assertTrue(record["remote_repository_created"])
            self.assertEqual(record["failed_step"], "git_push_set_upstream")
            self.assertIn("git_commit_initial_skeleton", record["completed_steps"])
            self.assertTrue((checkout / "AGENTS.md").is_file())

    def test_partial_mutation_record_shape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "projects"
            parent.mkdir()
            workbench = root / "workbench"
            workbench.mkdir()
            brief = base_brief(parent, bootstrap_id="factory-partial-shape-001")

            def gh_runner(executable: str, argv: list[str], **kwargs: object) -> ToolResult:
                return tool_ok(
                    "gh",
                    list(argv),
                    stdout="https://github.com/acme/demo-product.git\n",
                )

            def git_runner(executable: str, argv: list[str], **kwargs: object) -> ToolResult:
                result = tool_fail("git", list(argv), stderr="clone exploded")
                raise ToolNonzeroExitError(
                    "clone failed",
                    classification=CLASS_NONZERO_EXIT,
                    result=result,
                )

            record, code = factory.bootstrap_project(
                brief,
                workbench_root=workbench,
                confirmation_reader=lambda: "yes\n",
                output=io.StringIO(),
                gh_runner=gh_runner,
                git_runner=git_runner,
            )
            self.assertNotEqual(code, factory.EXIT_SUCCESS)
            self.assertEqual(record["outcome"], "PARTIAL_MUTATION")
            self.assertTrue(record["mutation_performed"])
            self.assertTrue(record["remote_repository_created"])
            self.assertEqual(record["completed_steps"], ["create_github_repository", "resolve_clone_source"])
            self.assertEqual(record["failed_step"], "git_clone_empty_repository")
            self.assertIn("message", record["error"])
            self.assertFalse(record["rollback_claimed"])
            self.assertFalse(record["cleanup_claimed"])
            saved = json.loads(
                (
                    workbench
                    / ".workbench"
                    / "product-factory"
                    / "factory-partial-shape-001"
                    / "record.json"
                ).read_text(encoding="utf-8")
            )
            self.assertEqual(saved["outcome"], "PARTIAL_MUTATION")

    def test_successful_bootstrap_with_local_bare_remote(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "projects"
            parent.mkdir()
            workbench = root / "workbench"
            workbench.mkdir()
            bare = root / "remote.git"
            git(root, "init", "--bare", "-q", str(bare))
            brief = base_brief(parent, bootstrap_id="factory-success-001")
            gh_calls: list[list[str]] = []

            def gh_runner(executable: str, argv: list[str], **kwargs: object) -> ToolResult:
                self.assertEqual(executable, "gh")
                gh_calls.append(list(argv))
                self.assertEqual(argv[:3], ["repo", "create", "acme/demo-product"])
                self.assertIn("--private", argv)
                self.assertIn("--confirm", argv)
                self.assertNotIn("--force", argv)
                self.assertNotIn("--clone", argv)
                return tool_ok("gh", list(argv), stdout=str(bare) + "\n")

            output = io.StringIO()
            record, code = factory.bootstrap_project(
                brief,
                workbench_root=workbench,
                confirmation_reader=lambda: "yes\n",
                output=output,
                gh_runner=gh_runner,
                git_runner=None,  # real git against local bare remote
            )
            self.assertEqual(code, factory.EXIT_SUCCESS, msg=output.getvalue())
            self.assertEqual(record["outcome"], "DONE_SUCCESS")
            self.assertTrue(record["mutation_performed"])
            self.assertTrue(record["remote_repository_created"])
            checkout = parent / "demo-product"
            self.assertTrue(checkout.is_dir())
            for relative in (
                "AGENTS.md",
                "ROADMAP.md",
                "STATE.md",
                "docs/PRODUCT_BRIEF.md",
                "docs/ARCHITECTURE.md",
                "README.md",
                ".gitignore",
            ):
                self.assertTrue((checkout / relative).is_file(), relative)
            structure = factory.check_project_structure(checkout)
            self.assertEqual(structure["root"], str(checkout.resolve()))
            head = git(checkout, "rev-parse", "HEAD")
            self.assertEqual(record["initial_commit"], head)
            self.assertEqual(len(gh_calls), 1)
            run_dir = workbench / ".workbench" / "product-factory" / "factory-success-001"
            self.assertTrue((run_dir / "record.json").is_file())
            saved = json.loads((run_dir / "record.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["outcome"], "DONE_SUCCESS")
            self.assertIn("Create this exact new project?", output.getvalue())

    def test_fingerprint_drift_refuses_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "projects"
            parent.mkdir()
            workbench = root / "workbench"
            workbench.mkdir()
            brief = base_brief(parent, bootstrap_id="factory-drift-001")

            original = factory.build_bootstrap_preview
            calls = {"n": 0}

            def flaky_preview(brief_input: object) -> dict:
                calls["n"] += 1
                preview = original(brief_input)
                if calls["n"] >= 2:
                    preview["confirmation_fingerprint"] = "0" * 64
                    preview["artifact_digest"] = "1" * 64
                return preview

            output = io.StringIO()
            with unittest.mock.patch.object(factory, "build_bootstrap_preview", flaky_preview):
                with self.assertRaises(factory.FactoryPolicyError) as ctx:
                    factory.bootstrap_project(
                        brief,
                        workbench_root=workbench,
                        confirmation_reader=lambda: "yes\n",
                        output=output,
                        gh_runner=lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("gh must not run on drift")
                        ),
                    )
            self.assertIn("Mutation-critical state changed", str(ctx.exception))
            self.assertFalse((parent / "demo-product").exists())
            run_dir = workbench / ".workbench" / "product-factory" / "factory-drift-001"
            self.assertFalse(run_dir.exists())

    def test_zero_mutation_for_rejected_policy_cases(self) -> None:
        """Every pre-create rejection path must leave zero external/local mutation."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "projects"
            parent.mkdir()
            workbench = root / "workbench"
            workbench.mkdir()

            cases: list[tuple[str, Callable[[], str], Callable[..., ToolResult] | None]] = [
                ("no", lambda: "no\n", None),
                ("empty", lambda: "", None),
                ("eof", lambda: (_ for _ in ()).throw(EOFError()), None),
            ]
            for label, reader, _ in cases:
                with self.subTest(label=label):
                    brief = base_brief(parent, bootstrap_id=f"factory-zero-{label}")
                    gh_calls: list[Any] = []

                    def gh_runner(
                        executable: str, argv: list[str], **kwargs: object
                    ) -> ToolResult:
                        gh_calls.append(argv)
                        raise AssertionError("no gh")

                    record, _code = factory.bootstrap_project(
                        brief,
                        workbench_root=workbench,
                        confirmation_reader=reader,
                        output=io.StringIO(),
                        gh_runner=gh_runner,
                    )
                    self.assertFalse(record["mutation_performed"])
                    self.assertFalse(record.get("remote_repository_created", False))
                    self.assertEqual(gh_calls, [])
                    self.assertFalse((parent / "demo-product").exists())


if __name__ == "__main__":
    raise SystemExit(unittest.main())
