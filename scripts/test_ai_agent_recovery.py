#!/usr/bin/env python3
"""Focused tests for one evidence-bound guided agent continuation."""

from __future__ import annotations

import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_agent_loop import run_goal
from ai_agent_recovery import RecoveryEvidenceError, _read_correction, continue_run, load_recovery_evidence


class FakeGateway:
    def __init__(self, proposal):
        self.proposal = proposal
        self.invocations = []

    def invoke(self, invocation):
        self.invocations.append(invocation)
        return {"provider_id": invocation["provider_id"], "proposal": self.proposal}


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, text=True, capture_output=True, check=True).stdout.strip()


def proposal(targets, old="version=1.0", new="version=1.1"):
    return {"steps": [{
        "task_id": f"TASK-{index}-{target.replace('.', '-')}",
        "target_file": target,
        "edit": {"type": "exact_text_replace", "old_text": old if index == 1 else "version=1.0", "new_text": new, "content": ""},
        "acceptance_argv": [
            "python3", "-c",
            f"from pathlib import Path; assert Path('{target}').read_text().strip() == '{new}'",
        ],
        "verify_proof": True,
    } for index, target in enumerate(targets, 1)]}


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        git(self.root, "init", "-q")
        git(self.root, "config", "user.name", "Test")
        git(self.root, "config", "user.email", "test@example.invalid")
        for name in ("app.conf", "package.conf", "release.conf"):
            (self.root / name).write_text("version=1.0\n", encoding="utf-8")
        git(self.root, "add", ".")
        git(self.root, "commit", "-qm", "fixture")

    def tearDown(self):
        self.temp.cleanup()

    def failed_run(self, single=False):
        targets = ("app.conf",) if single else ("app.conf", "package.conf", "release.conf")
        def runner(workflow):
            (self.root / "app.conf").write_text("version=1.1\n", encoding="utf-8")
            changed = ["app.conf"]
            steps = [{"task_success": False, "terminal_outcome": "STEP_FAILED", "capsule_dir": "/tmp/failed"}]
            stopped = 1
            if not single:
                (self.root / "package.conf").write_text("version=1.1\n", encoding="utf-8")
                changed = ["app.conf", "package.conf"]
                steps = [
                    {"task_success": True, "terminal_outcome": "DONE_SUCCESS", "capsule_dir": "/tmp/pass"},
                    {"task_success": False, "terminal_outcome": "STEP_FAILED", "capsule_dir": "/tmp/fail"},
                ]
                stopped = 2
            return ({"terminal_outcome": "STEP_FAILED", "workflow_success": False,
                     "changed_files": changed, "stopped_at_step": stopped, "steps": steps}, 1)
        result, _ = run_goal(
            "Update " + " ".join(targets), repository=self.root, provider="codex",
            confirmation_reader=lambda: "yes", output=io.StringIO(),
            gateway=FakeGateway(proposal(targets)), workflow_runner=runner,
        )
        return result["run_reference"]

    def test_failed_single_step_can_be_continued_and_linked(self):
        reference = self.failed_run(single=True)
        gateway = FakeGateway(proposal(("app.conf",), old="version=1.1", new="version=1.2"))
        output = io.StringIO()
        result, code = continue_run(
            reference, "Correct app.conf to version 1.2", repository=self.root,
            confirmation_reader=lambda: "yes", output=output, gateway=gateway,
        )
        self.assertEqual(code, 0)
        self.assertTrue(result["success"])
        self.assertEqual(len(gateway.invocations), 1)
        self.assertIn("Original failed run", output.getvalue())
        followup = __import__("json").loads(Path(result["run_reference"]).read_text())
        self.assertEqual(followup["lineage"]["original_run_reference"], reference)

    def test_second_step_failure_preserves_pass_and_includes_not_run(self):
        reference = self.failed_run()
        evidence = load_recovery_evidence(reference, self.root)
        self.assertEqual([step["target_file"] for step in evidence["completed_steps"]], ["app.conf"])
        self.assertEqual(
            [step["target_file"] for step in evidence["recovery_steps"]],
            ["package.conf", "release.conf"],
        )
        gateway = FakeGateway({"steps": [
            proposal(("package.conf",), old="version=1.1", new="version=1.2")["steps"][0],
            proposal(("release.conf",), new="version=1.1")["steps"][0] | {"task_id": "FOLLOW-RELEASE"},
        ]})
        result, code = continue_run(
            reference, "Correct package.conf and complete release.conf", repository=self.root,
            confirmation_reader=lambda: "yes", output=io.StringIO(), gateway=gateway,
        )
        self.assertEqual(code, 0)
        self.assertEqual((self.root / "app.conf").read_text(), "version=1.1\n")
        self.assertEqual([step["target_file"] for step in result["steps"]], ["package.conf", "release.conf"])

    def test_rejection_does_not_execute_followup(self):
        reference = self.failed_run(single=True)
        before = (self.root / "app.conf").read_text()
        result, code = continue_run(
            reference, "Correct app.conf", repository=self.root,
            confirmation_reader=lambda: "no", output=io.StringIO(),
            gateway=FakeGateway(proposal(("app.conf",), old="version=1.1", new="version=1.2")),
        )
        self.assertEqual((code, result["final_outcome"]), (1, "USER_REJECTED"))
        self.assertEqual((self.root / "app.conf").read_text(), before)

    def test_failed_followup_stops_without_recursion(self):
        reference = self.failed_run(single=True)
        calls = []
        def runner(workflow, **kwargs):
            calls.append(workflow)
            return ({"terminal_outcome": "STEP_FAILED", "workflow_success": False,
                     "changed_files": ["app.conf"], "stopped_at_step": 1,
                     "steps": [{"task_success": False, "terminal_outcome": "STEP_FAILED", "capsule_dir": "/tmp/fail2"}]}, 1)
        result, code = continue_run(
            reference, "Try one correction", repository=self.root,
            confirmation_reader=lambda: "yes", output=io.StringIO(),
            gateway=FakeGateway(proposal(("app.conf",), old="version=1.1", new="version=1.2")), workflow_runner=runner,
        )
        self.assertEqual((code, len(calls), result["success"]), (1, 1, False))

    def test_local_invalid_evidence_and_input_failures(self):
        with self.assertRaisesRegex(RecoveryEvidenceError, "RUN_REFERENCE_NOT_FOUND"):
            load_recovery_evidence(str(self.root / "missing.json"), self.root)
        reference = self.failed_run(single=True)
        malformed = self.root / ".workbench" / "bad.json"
        malformed.write_text("{}", encoding="utf-8")
        with self.assertRaisesRegex(RecoveryEvidenceError, "MALFORMED_RUN_EVIDENCE"):
            load_recovery_evidence(str(malformed), self.root)
        with self.assertRaisesRegex(RecoveryEvidenceError, "EMPTY_CORRECTION"):
            continue_run(reference, "", repository=self.root, confirmation_reader=lambda: "yes", output=io.StringIO())
        evidence_path = Path(reference)
        text = evidence_path.read_text(encoding="utf-8")
        evidence_path.write_text(text.replace('"provider_used":"codex"', '"provider_used":"tampered"'), encoding="utf-8")
        with self.assertRaisesRegex(RecoveryEvidenceError, "artifact digest mismatch"):
            load_recovery_evidence(reference, self.root)

    def test_completed_run_and_repository_mismatch_fail_locally(self):
        def success_runner(workflow):
            return ({"terminal_outcome": "DONE_SUCCESS", "workflow_success": True,
                     "changed_files": [], "stopped_at_step": None,
                     "steps": [{"task_success": True, "capsule_dir": "/tmp/pass"}]}, 0)
        result, _ = run_goal(
            "Update app.conf", repository=self.root, provider="codex",
            confirmation_reader=lambda: "yes", output=io.StringIO(),
            gateway=FakeGateway(proposal(("app.conf",))), workflow_runner=success_runner,
        )
        with self.assertRaisesRegex(RecoveryEvidenceError, "NOTHING_TO_RECOVER"):
            load_recovery_evidence(result["run_reference"], self.root)
        other = Path(tempfile.mkdtemp())
        git(other, "init", "-q")
        with self.assertRaisesRegex(RecoveryEvidenceError, "REPOSITORY_MISMATCH"):
            load_recovery_evidence(result["run_reference"], other.resolve())

    def test_stdin_correction(self):
        with patch("sys.stdin", io.StringIO("Correct package.conf\n")):
            self.assertEqual(_read_correction("-"), "Correct package.conf")


if __name__ == "__main__":
    unittest.main(verbosity=2)
