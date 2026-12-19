#!/usr/bin/env python3
"""Focused tests for the unified goal-to-result agent loop."""

from __future__ import annotations

import io
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ai_agent_loop import AgentProposalError, _read_goal, _render_error, _render_result, run_goal
from ai_provider_gateway import ProviderInvocationError


class FakeGateway:
    def __init__(self, proposal=None, failure: Exception | None = None):
        self.proposal = proposal
        self.failure = failure
        self.invocations = []

    def invoke(self, invocation):
        self.invocations.append(invocation)
        if self.failure:
            raise self.failure
        return {"provider_id": invocation["provider_id"], "proposal": self.proposal}


def git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=root, text=True, capture_output=True, check=True)
    return result.stdout.strip()


class UnifiedAgentLoopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        git(self.root, "init", "-q")
        git(self.root, "config", "user.name", "Test")
        git(self.root, "config", "user.email", "test@example.invalid")
        (self.root / "demo.txt").write_text("Hello old\n", encoding="utf-8")
        (self.root / "test_demo.py").write_text(
            "from pathlib import Path\nassert Path('demo.txt').read_text() == 'Hello new\\n'\n",
            encoding="utf-8",
        )
        for name in ("app.conf", "package.conf", "third.conf", "fourth.conf"):
            (self.root / name).write_text("version=1.0\n", encoding="utf-8")
        git(self.root, "add", "demo.txt", "test_demo.py", "app.conf", "package.conf", "third.conf", "fourth.conf")
        git(self.root, "commit", "-qm", "fixture")
        self.proposal = {"steps": [{
            "task_id": "AGENT-DEMO-1", "target_file": "demo.txt",
            "edit": {"type": "exact_text_replace", "old_text": "Hello old", "new_text": "Hello new", "content": ""},
            "acceptance_argv": ["python3", "test_demo.py"],
            "verify_proof": True,
        }]}

    def multi_proposal(self, targets=("app.conf", "package.conf")):
        return {"steps": [{
            "task_id": f"UPDATE-{index}",
            "target_file": target,
            "edit": {"type": "exact_text_replace", "old_text": "version=1.0", "new_text": "version=1.1", "content": ""},
            "acceptance_argv": [
                "python3", "-c",
                f"from pathlib import Path; assert Path('{target}').read_text() == 'version=1.1\\n'",
            ],
            "verify_proof": True,
        } for index, target in enumerate(targets, 1)]}

    def tearDown(self):
        self.temp.cleanup()

    def test_argv_goal_invokes_gateway_and_rejection_does_not_execute(self):
        gateway = FakeGateway(self.proposal)
        output = io.StringIO()
        result, code = run_goal(
            "Update demo.txt", repository=self.root, provider="codex",
            confirmation_reader=lambda: "no\n", output=output, gateway=gateway,
        )
        self.assertEqual(code, 1)
        self.assertEqual(result["final_outcome"], "USER_REJECTED")
        self.assertEqual((self.root / "demo.txt").read_text(), "Hello old\n")
        self.assertFalse((self.root / ".workbench").exists())
        self.assertEqual(len(gateway.invocations), 1)
        self.assertIn("Bounded proposal preview", output.getvalue())

    def test_stdin_goal_is_accepted(self):
        with patch("sys.stdin", io.StringIO("Update demo.txt\n")):
            self.assertEqual(_read_goal("-"), "Update demo.txt")

    def test_confirmation_executes_canonical_workflow_and_returns_proof(self):
        output = io.StringIO()
        result, code = run_goal(
            "Update demo.txt and verify it", repository=self.root, provider="codex",
            confirmation_reader=lambda: "yes\n", output=output,
            gateway=FakeGateway(self.proposal),
        )
        self.assertEqual(code, 0)
        self.assertTrue(result["success"])
        self.assertEqual(result["acceptance_result"], "DONE_SUCCESS")
        self.assertEqual(result["files_changed"], ["demo.txt"])
        self.assertEqual(len(result["proof_locations"]), 1)
        self.assertTrue(Path(result["proof_locations"][0]).is_dir())
        self.assertEqual((self.root / "demo.txt").read_text(), "Hello new\n")

    def test_provider_failure_is_factual(self):
        with self.assertRaisesRegex(ProviderInvocationError, "provider unavailable"):
            run_goal(
                "Update demo.txt", repository=self.root, provider="codex",
                confirmation_reader=lambda: "yes", output=io.StringIO(),
                gateway=FakeGateway(failure=ProviderInvocationError("provider unavailable")),
            )

    def test_malformed_provider_output_fails_before_execution(self):
        with self.assertRaisesRegex(AgentProposalError, "steps field"):
            run_goal(
                "Update demo.txt", repository=self.root, provider="codex",
                confirmation_reader=lambda: "yes", output=io.StringIO(),
                gateway=FakeGateway({"unexpected": []}),
            )
        self.assertFalse((self.root / ".workbench").exists())
        self.assertEqual((self.root / "demo.txt").read_text(), "Hello old\n")

    def test_existing_context_is_supplied_to_provider(self):
        gateway = FakeGateway(self.proposal)
        run_goal(
            "Update demo.txt", repository=self.root, provider="codex",
            confirmation_reader=lambda: "no", output=io.StringIO(), gateway=gateway,
        )
        prompt = gateway.invocations[0]["prompt"]
        self.assertIn("relevant_context_package", prompt)
        self.assertIn("Hello old", prompt)

    def test_goal_without_tracked_target_fails_before_provider(self):
        gateway = FakeGateway(self.proposal)
        with self.assertRaisesRegex(Exception, "GOAL_TARGET_REQUIRED"):
            run_goal(
                "Improve the greeting", repository=self.root, provider="codex",
                confirmation_reader=lambda: "yes", output=io.StringIO(), gateway=gateway,
            )
        self.assertEqual(gateway.invocations, [])

    def test_execution_uses_injected_single_runner_boundary(self):
        calls = []
        def runner(workflow):
            calls.append(workflow)
            return ({"terminal_outcome": "DONE_SUCCESS", "workflow_success": True,
                     "changed_files": [], "steps": []}, 0)
        result, code = run_goal(
            "Update demo.txt", repository=self.root, provider="codex",
            confirmation_reader=lambda: "yes", output=io.StringIO(),
            gateway=FakeGateway(self.proposal), workflow_runner=runner,
        )
        self.assertEqual((code, result["final_outcome"], len(calls)), (0, "DONE_SUCCESS", 1))

    def test_success_result_is_compact_and_human_readable(self):
        result, _ = run_goal(
            "Update demo.txt", repository=self.root, provider="codex",
            confirmation_reader=lambda: "yes", output=io.StringIO(),
            gateway=FakeGateway(self.proposal),
            workflow_runner=lambda workflow: ({
                "terminal_outcome": "DONE_SUCCESS", "workflow_success": True,
                "changed_files": ["demo.txt"], "steps": [{"capsule_dir": "/tmp/proof"}],
            }, 0),
        )
        rendered = _render_result(result)
        self.assertIn("provider=codex", rendered)
        self.assertIn("confirmation=accepted", rendered)
        self.assertIn("files_changed=demo.txt", rendered)
        self.assertIn("acceptance=PASS (DONE_SUCCESS)", rendered)
        self.assertIn("proof=/tmp/proof", rendered)
        self.assertIn("outcome=DONE_SUCCESS", rendered)
        self.assertFalse(rendered.startswith("{"))

    def test_error_output_is_actionable_and_proposal_specific(self):
        rendered = _render_error(
            "proposal_error", "Provider proposal is malformed.", "codex"
        )
        self.assertIn("category=proposal_error", rendered)
        self.assertIn("provider=codex", rendered)
        self.assertIn("next_action=", rendered)
        self.assertIn("outcome=FAILED", rendered)
        self.assertNotIn("Traceback", rendered)

    def test_rejection_next_action_does_not_claim_failure_evidence(self):
        result, _ = run_goal(
            "Update app.conf and package.conf", repository=self.root, provider="codex",
            confirmation_reader=lambda: "no", output=io.StringIO(),
            gateway=FakeGateway(self.multi_proposal()),
        )
        rendered = _render_result(result)
        self.assertIn("Run the command again when you are ready", rendered)
        self.assertNotIn("Review the failed step evidence", rendered)

    def test_two_targets_preserve_goal_order_and_share_one_context_invocation(self):
        gateway = FakeGateway(self.multi_proposal(("package.conf", "app.conf")))
        output = io.StringIO()
        result, code = run_goal(
            "Update package.conf then app.conf", repository=self.root, provider="codex",
            confirmation_reader=lambda: "no", output=output, gateway=gateway,
        )
        self.assertEqual(code, 1)
        self.assertEqual([step["target_file"] for step in result["steps"]], ["package.conf", "app.conf"])
        self.assertEqual(len(gateway.invocations), 1)
        prompt = gateway.invocations[0]["prompt"]
        self.assertIn(
            "Return exactly 2 ordered steps for these targets: package.conf, app.conf.",
            prompt,
        )
        self.assertIn('\\"path\\":\\"package.conf\\"', prompt)
        self.assertIn('\\"path\\":\\"app.conf\\"', prompt)
        self.assertIn("ordered_steps=2", output.getvalue())
        self.assertIn("step[1].target=package.conf", output.getvalue())
        self.assertIn("step[2].acceptance=", output.getvalue())
        self.assertFalse((self.root / ".workbench").exists())

    def test_acceptance_script_is_context_not_edit_target(self):
        gateway = FakeGateway(self.multi_proposal())
        output = io.StringIO()
        result, _ = run_goal(
            "Update app.conf and package.conf with python3 test_demo.py",
            repository=self.root, provider="codex", confirmation_reader=lambda: "no",
            output=output, gateway=gateway,
        )
        self.assertEqual([step["target_file"] for step in result["steps"]], ["app.conf", "package.conf"])
        prompt = gateway.invocations[0]["prompt"]
        self.assertIn('\\"path\\":\\"test_demo.py\\"', prompt)
        self.assertNotIn("step[3].target=test_demo.py", output.getvalue())

    def test_stdin_two_target_goal_is_accepted(self):
        goal = "Update app.conf and package.conf"
        with patch("sys.stdin", io.StringIO(goal + "\n")):
            self.assertEqual(_read_goal("-"), goal)
        result, _ = run_goal(
            goal, repository=self.root, provider="codex",
            confirmation_reader=lambda: "no", output=io.StringIO(),
            gateway=FakeGateway(self.multi_proposal()),
        )
        self.assertEqual(len(result["steps"]), 2)

    def test_three_target_workflow_executes_all_steps_in_order(self):
        targets = ("app.conf", "package.conf", "third.conf")
        result, code = run_goal(
            "Update app.conf, package.conf, then third.conf", repository=self.root,
            provider="codex", confirmation_reader=lambda: "yes", output=io.StringIO(),
            gateway=FakeGateway(self.multi_proposal(targets)),
        )
        self.assertEqual(code, 0)
        self.assertEqual([step["target_file"] for step in result["steps"]], list(targets))
        self.assertTrue(all(step["acceptance"] == "PASS" for step in result["steps"]))
        self.assertTrue(all(step["capsule_dir"] for step in result["steps"]))
        self.assertEqual(result["files_changed"], sorted(targets))

    def test_more_than_three_targets_rejected_before_provider(self):
        gateway = FakeGateway(self.multi_proposal())
        with self.assertRaisesRegex(Exception, "TOO_MANY_TARGETS"):
            run_goal(
                "Update app.conf package.conf third.conf fourth.conf",
                repository=self.root, provider="codex", confirmation_reader=lambda: "yes",
                output=io.StringIO(), gateway=gateway,
            )
        self.assertEqual(gateway.invocations, [])

    def test_provider_must_cover_exact_named_targets(self):
        gateway = FakeGateway(self.multi_proposal(("app.conf",)))
        with self.assertRaisesRegex(AgentProposalError, "PROPOSAL_TARGET_MISMATCH"):
            run_goal(
                "Update app.conf and package.conf", repository=self.root, provider="codex",
                confirmation_reader=lambda: "yes", output=io.StringIO(), gateway=gateway,
            )
        self.assertEqual(len(gateway.invocations), 1)
        self.assertFalse((self.root / ".workbench").exists())

    def test_second_step_failure_marks_later_step_not_run(self):
        targets = ("app.conf", "package.conf", "third.conf")
        def failed_runner(workflow):
            return ({
                "terminal_outcome": "STEP_FAILED", "workflow_success": False,
                "changed_files": ["app.conf", "package.conf"], "stopped_at_step": 2,
                "steps": [
                    {"task_success": True, "capsule_dir": "/tmp/step1"},
                    {"task_success": False, "capsule_dir": "/tmp/step2", "terminal_outcome": "STEP_FAILED"},
                ],
            }, 1)
        result, code = run_goal(
            "Update app.conf package.conf third.conf", repository=self.root,
            provider="codex", confirmation_reader=lambda: "yes", output=io.StringIO(),
            gateway=FakeGateway(self.multi_proposal(targets)), workflow_runner=failed_runner,
        )
        self.assertEqual(code, 1)
        self.assertEqual([step["acceptance"] for step in result["steps"]], ["PASS", "FAIL", "NOT_RUN"])
        rendered = _render_result(result)
        self.assertIn(
            "step[2].stop_reason=Workflow stopped because step 2 returned STEP_FAILED.",
            rendered,
        )
        self.assertIn("step[3].stop_reason=Stopped after step 2.", rendered)
        self.assertIn("next_action=", rendered)


if __name__ == "__main__":
    unittest.main(verbosity=2)
