#!/usr/bin/env python3
"""Focused deterministic tests for isolated parallel workflow execution."""

from __future__ import annotations

import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from ai_parallel_runner import ParallelContractError, _execute_parallel, run_parallel, validate_request
from ai_workflow_runner import build_bounded_workflow


def git(root: Path, *args: str) -> str:
    result = subprocess.run(["git", *args], cwd=root, text=True, capture_output=True, check=True)
    return result.stdout.strip()


class ParallelRunnerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "repo"
        self.root.mkdir()
        git(self.root, "init", "-q", "-b", "main")
        git(self.root, "config", "user.name", "Test")
        git(self.root, "config", "user.email", "test@example.invalid")
        (self.root / "value.txt").write_text("old\n", encoding="utf-8")
        (self.root / ".gitignore").write_text(".workbench/\n", encoding="utf-8")
        (self.root / "sync.py").write_text(
            "import pathlib,sys,time\n"
            "root=pathlib.Path(sys.argv[1]); mine=root/sys.argv[2]; other=root/sys.argv[3]\n"
            "mine.parent.mkdir(parents=True,exist_ok=True); mine.write_text('started')\n"
            "for _ in range(200):\n"
            " if other.exists(): raise SystemExit(0)\n"
            " time.sleep(.01)\n"
            "raise SystemExit(9)\n", encoding="utf-8")
        git(self.root, "add", ".gitignore", "value.txt", "sync.py")
        git(self.root, "commit", "-qm", "fixture")
        self.head = git(self.root, "rev-parse", "HEAD")
        self.request = {"schema_version": 1, "record_type": "isolated_parallel_run_request",
                        "run_id": "RUN-1", "tasks": [
                            {"task_id": "one", "provider": "codex", "goal": "Update value.txt"},
                            {"task_id": "two", "provider": "claude", "goal": "Update value.txt"},
                        ]}

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def planner(self, mapping: dict, run_id: str, *, acceptance: list[str] | None = None):
        return build_bounded_workflow({
            "schema_version": 1, "record_type": "bounded_workflow_goal",
            "workflow_id": f"{run_id}-{mapping['task_id']}", "goal": mapping["goal"],
            "repository_root": mapping["worktree_path"], "steps": [{
                "task_id": f"EDIT-{mapping['task_id']}", "target_file": "value.txt",
                "edit": {"type": "exact_text_replace", "old_text": "old", "new_text": mapping["task_id"]},
                "acceptance_argv": acceptance or ["python3", "-c", "from pathlib import Path; assert Path('value.txt').read_text() != 'old\\n'"],
                "verify_proof": True,
            }],
        })

    def test_malformed_and_duplicate_ids_fail_before_creation(self) -> None:
        malformed = dict(self.request)
        malformed["tasks"] = [dict(self.request["tasks"][0]), dict(self.request["tasks"][0])]
        with self.assertRaisesRegex(ParallelContractError, "unique"):
            run_parallel(malformed, repository=self.root, confirmation_reader=lambda: "no",
                         output=io.StringIO(), planner=self.planner)
        self.assertFalse((self.root.parent / ".repo-worktrees").exists())

    def test_two_named_isolated_worktrees_share_exact_head_and_rejection_executes_zero(self) -> None:
        calls = []
        result, code = run_parallel(
            self.request, repository=self.root, confirmation_reader=lambda: "no", output=io.StringIO(),
            planner=self.planner, executor=lambda plans, run_dir: calls.append(plans) or [])
        self.assertEqual((code, calls, result["confirmation_status"]), (1, [], "rejected"))
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), self.head)
        self.assertEqual(git(self.root, "status", "--short"), "")
        self.assertEqual([item["mapping"]["base_head"] for item in result["tasks"]], [self.head, self.head])
        for task in self.request["tasks"]:
            path = self.root.parent / ".repo-worktrees" / "RUN-1" / task["task_id"]
            self.assertEqual(git(path, "branch", "--show-current"), f"parallel/RUN-1/{task['task_id']}")
            self.assertEqual(git(path, "rev-parse", "HEAD"), self.head)

    def test_default_executor_processes_overlap_and_results_remain_ordered(self) -> None:
        sync_root = self.root.parent / "synchronization"
        def synchronized(mapping: dict, run_id: str):
            other = "two" if mapping["task_id"] == "one" else "one"
            return self.planner(mapping, run_id, acceptance=[
                "python3", "sync.py", str(sync_root), mapping["task_id"], other])
        result, code = run_parallel(self.request, repository=self.root,
                                    confirmation_reader=lambda: "yes", output=io.StringIO(),
                                    planner=synchronized, executor=_execute_parallel)
        self.assertEqual(code, 0)
        self.assertEqual([item["task_id"] for item in result["results"]], ["one", "two"])
        self.assertTrue((sync_root / "one").exists() and (sync_root / "two").exists())

    def test_completion_order_does_not_change_aggregate_order(self) -> None:
        def reverse_completion(plans, run_dir):
            return [{"task_id": plan["mapping"]["task_id"], "exit_code": 0, "stdout": "", "stderr": "",
                     "workflow_result": {}, "proof_locations": []} for plan in plans]
        result, code = run_parallel(self.request, repository=self.root,
                                    confirmation_reader=lambda: "yes", output=io.StringIO(),
                                    planner=self.planner, executor=reverse_completion)
        self.assertEqual(code, 0)
        self.assertEqual(result["task_order"], ["one", "two"])
        self.assertEqual([item["task_id"] for item in result["results"]], ["one", "two"])

    def test_one_failure_isolated_and_aggregate_fails_without_main_mutation(self) -> None:
        def isolated_failure(plans, run_dir):
            results = []
            for index, plan in enumerate(plans):
                path = Path(plan["mapping"]["worktree_path"]) / "local.txt"
                path.write_text(plan["mapping"]["task_id"], encoding="utf-8")
                results.append({"task_id": plan["mapping"]["task_id"], "exit_code": index,
                                "stdout": "", "stderr": "failed" if index else "",
                                "workflow_result": None, "proof_locations": []})
            return results
        result, code = run_parallel(self.request, repository=self.root,
                                    confirmation_reader=lambda: "yes", output=io.StringIO(),
                                    planner=self.planner, executor=isolated_failure)
        self.assertEqual((code, result["aggregate_outcome"]), (1, "TASK_FAILED"))
        self.assertFalse((self.root / "local.txt").exists())
        self.assertEqual(git(self.root, "status", "--short"), "")
        self.assertEqual(git(self.root, "log", "-1", "--format=%s"), "fixture")

    def test_preview_contains_required_identity_digests_and_exact_prompt(self) -> None:
        output = io.StringIO()
        result, _ = run_parallel(self.request, repository=self.root,
                                 confirmation_reader=lambda: "later", output=output,
                                 planner=self.planner)
        text = output.getvalue()
        for expected in ("run_id=RUN-1", f"base_head={self.head}", "task[1].branch=parallel/RUN-1/one",
                         "task[2].provider=claude", "workflow_digest=", "preview_digest=",
                         "proposal does not equal approval or execution",
                         "Execute these exact isolated workflows? Type yes to continue: "):
            self.assertIn(expected, text)
        self.assertTrue(Path(result["run_reference"]).is_file())

    def test_three_allowed_four_rejected_locally(self) -> None:
        three = json.loads(json.dumps(self.request))
        three["tasks"].append({"task_id": "three", "provider": "codex", "goal": "Update value.txt"})
        self.assertEqual(len(validate_request(three)["tasks"]), 3)
        four = json.loads(json.dumps(three))
        four["tasks"].append({"task_id": "four", "provider": "codex", "goal": "Update value.txt"})
        with self.assertRaisesRegex(ParallelContractError, "exactly 2 or 3"):
            validate_request(four)
        self.assertFalse((self.root.parent / ".repo-worktrees").exists())


if __name__ == "__main__":
    unittest.main()
