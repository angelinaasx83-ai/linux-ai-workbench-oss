#!/usr/bin/env python3
"""Focused tests for one evidence-driven automatic test-fix repair."""

from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from ai_agent_loop import run_goal
from ai_agent_repair import (
    MAX_FAILURE_STREAM_CHARS,
    RepairEvidenceError,
    build_repair_correction,
    repair_run,
)


class FakeGateway:
    def __init__(self, proposal):
        self.proposal = proposal
        self.invocations = []

    def invoke(self, invocation):
        self.invocations.append(invocation)
        return {
            "provider_id": invocation["provider_id"],
            "proposal": self.proposal,
        }


def git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=root,
        text=True,
        capture_output=True,
        check=True,
    ).stdout.strip()


def proposal() -> dict:
    return {
        "steps": [{
            "task_id": "TASK-APP-REPAIR",
            "target_file": "app.conf",
            "edit": {
                "type": "exact_text_replace",
                "old_text": "version=1.0",
                "new_text": "version=broken",
                "content": "",
            },
            "acceptance_argv": ["python3", "test_app.py"],
            "verify_proof": True,
        }]
    }


class RepairTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        git(self.root, "init", "-q")
        git(self.root, "config", "user.name", "Test")
        git(self.root, "config", "user.email", "test@example.invalid")
        (self.root / ".gitignore").write_text(".workbench/\n", encoding="utf-8")
        (self.root / "app.conf").write_text("version=1.0\n", encoding="utf-8")
        (self.root / "test_app.py").write_text(
            "from pathlib import Path\n"
            "assert Path('app.conf').read_text() == 'version=1.1\\n'\n",
            encoding="utf-8",
        )
        git(self.root, "add", ".")
        git(self.root, "commit", "-qm", "fixture")

    def tearDown(self):
        self.temp.cleanup()

    def failed_run(
        self,
        *,
        with_evidence: bool = True,
        only_not_run: bool = False,
        stderr: str = "AssertionError: expected version=1.1",
    ) -> str:
        def runner(workflow):
            if only_not_run:
                return ({
                    "terminal_outcome": "STEP_FAILED",
                    "workflow_success": False,
                    "changed_files": [],
                    "stopped_at_step": 1,
                    "steps": [],
                }, 1)

            (self.root / "app.conf").write_text(
                "version=broken\n",
                encoding="utf-8",
            )
            capsule = (
                self.root
                / ".workbench"
                / "tasks"
                / "TASK-APP-REPAIR"
            )
            capsule.mkdir(parents=True, exist_ok=True)
            if with_evidence:
                evidence_dir = capsule / "evidence"
                evidence_dir.mkdir(parents=True, exist_ok=True)
                (evidence_dir / "acceptance-check.json").write_text(
                    json.dumps({
                        "criterion_id": "check",
                        "argv": ["python3", "test_app.py"],
                        "expected_exit_code": 0,
                        "exit_code": 1,
                        "execution_status": "command_failed",
                    }, sort_keys=True),
                    encoding="utf-8",
                )
                (evidence_dir / "acceptance-check.stdout.txt").write_text(
                    "test_app.py failed\n",
                    encoding="utf-8",
                )
                (evidence_dir / "acceptance-check.stderr.txt").write_text(
                    stderr,
                    encoding="utf-8",
                )
            return ({
                "terminal_outcome": "STEP_FAILED",
                "workflow_success": False,
                "changed_files": ["app.conf"],
                "stopped_at_step": 1,
                "steps": [{
                    "step": 1,
                    "task_id": "TASK-APP-REPAIR",
                    "terminal_outcome": "STEP_FAILED",
                    "task_success": False,
                    "capsule_dir": str(capsule),
                    "message": "Acceptance command failed.",
                }],
            }, 1)

        result, code = run_goal(
            "Update app.conf from version=1.0 to version=1.1 "
            "and verify with python3 test_app.py",
            repository=self.root,
            provider="codex",
            confirmation_reader=lambda: "yes",
            output=io.StringIO(),
            gateway=FakeGateway(proposal()),
            workflow_runner=runner,
        )
        self.assertEqual(code, 1)
        return result["run_reference"]

    def test_correction_contains_factual_acceptance_evidence(self):
        reference = self.failed_run()
        correction = build_repair_correction(reference, self.root)
        self.assertIn("Original goal:", correction)
        self.assertIn("app.conf", correction)
        self.assertIn("python3", correction)
        self.assertIn("test_app.py", correction)
        self.assertIn("exit_code", correction)
        self.assertIn("AssertionError", correction)

    def test_long_stream_is_bounded_and_keeps_tail(self):
        marker = "FINAL-ASSERTION"
        reference = self.failed_run(
            stderr=("x" * (MAX_FAILURE_STREAM_CHARS + 2_000)) + marker
        )
        correction = build_repair_correction(reference, self.root)
        self.assertIn("truncated by Linux AI Workbench", correction)
        self.assertIn(marker, correction)

    def test_repair_run_invokes_one_guided_continuation(self):
        reference = self.failed_run()
        calls = []

        def fake_continue(reference_value, correction, **kwargs):
            calls.append((reference_value, correction, kwargs))
            return ({
                "schema_version": 1,
                "record_type": "agent_goal_result",
                "provider_used": "codex",
                "interpreted_goal": correction,
                "workflow_id": "FOLLOWUP",
                "task_ids": ["FOLLOWUP-1"],
                "files_changed": ["app.conf"],
                "acceptance_result": "DONE_SUCCESS",
                "confirmation_granted": True,
                "proof_locations": ["/tmp/proof"],
                "steps": [],
                "final_outcome": "DONE_SUCCESS",
                "success": True,
                "failure_reason": None,
                "run_reference": "/tmp/followup.json",
                "preserved_prior_files": [],
            }, 0)

        output = io.StringIO()
        result, code = repair_run(
            reference,
            repository=self.root,
            confirmation_reader=lambda: "yes",
            output=output,
            continuation_runner=fake_continue,
        )
        self.assertEqual((code, result["success"], len(calls)), (0, True, 1))
        self.assertIn("Automatic test-fix repair", output.getvalue())
        self.assertIn("repair_limit=1", output.getvalue())
        self.assertEqual(calls[0][0], reference)
        self.assertIn("Factual acceptance evidence", calls[0][1])

    def test_missing_acceptance_artifacts_fail_locally(self):
        reference = self.failed_run(with_evidence=False)
        with self.assertRaisesRegex(
            RepairEvidenceError,
            "NO_ACCEPTANCE_FAILURE_EVIDENCE",
        ):
            build_repair_correction(reference, self.root)

    def test_not_run_only_scope_is_not_automatic_test_fix(self):
        reference = self.failed_run(only_not_run=True)
        with self.assertRaisesRegex(
            RepairEvidenceError,
            "no failed acceptance step",
        ):
            build_repair_correction(reference, self.root)


if __name__ == "__main__":
    unittest.main(verbosity=2)
