#!/usr/bin/env python3
"""Focused deterministic tests for bounded multi-workflow operations (P13.2)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from ai_bounded_operations import (
    EXIT_ACCEPTANCE_FAILED,
    EXIT_INVALID,
    EXIT_POLICY,
    EXIT_SUCCESS,
    HARD_CONCURRENCY_CEILING,
    JOB_STATUS_ACCEPTANCE_FAILED,
    JOB_STATUS_NOT_STARTED,
    JOB_STATUS_SUCCEEDED,
    PREVIEW_RECORD_TYPE,
    READINESS_EXEC_FAILURE,
    READINESS_INCONCLUSIVE,
    READINESS_PATH_OVERLAP,
    READINESS_READY,
    REQUEST_RECORD_TYPE,
    BoundedOperationError,
    BoundedOperationPolicyError,
    build_operation_plan_and_preview,
    derive_job_ownership,
    digest_value,
    evaluate_timing_gate,
    format_utc,
    load_json_strict,
    revalidate_operation_preview,
    run_bounded_operation,
    run_cli,
    validate_operation_request,
    validate_timing,
)
from ai_proposal_approval import build_approval, build_preview
from ai_workflow_runner import build_bounded_workflow


SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
AI_CLI = REPO_ROOT / "ai"


def git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=root, text=True, capture_output=True, check=True
    )
    return result.stdout.strip()


def create_repository(parent: Path, *, files: dict[str, str] | None = None) -> tuple[Path, str]:
    root = parent / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    git(root, "config", "user.name", "Ops Test")
    git(root, "config", "user.email", "ops@example.invalid")
    (root / ".gitignore").write_text(".workbench/\n", encoding="utf-8")
    content = files or {"a.txt": "A\n", "b.txt": "B\n", "c.txt": "C\n"}
    for name, text in content.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-qm", "fixture")
    return root, git(root, "rev-parse", "HEAD")


def make_workflow(
    repository: Path,
    head: str,
    *,
    workflow_id: str,
    task_id: str,
    target: str,
    old: str,
    new: str,
    accept_ok: bool = True,
) -> dict:
    if accept_ok:
        acceptance = [
            "python3",
            "-c",
            f"from pathlib import Path; assert Path({target!r}).read_text() == {new!r}",
        ]
    else:
        acceptance = ["python3", "-c", "raise SystemExit(1)"]
    return build_bounded_workflow(
        {
            "schema_version": 1,
            "record_type": "bounded_workflow_goal",
            "workflow_id": workflow_id,
            "goal": f"Update {target}",
            "repository_root": str(repository),
            "steps": [
                {
                    "task_id": task_id,
                    "target_file": target,
                    "edit": {
                        "type": "exact_text_replace",
                        "old_text": old,
                        "new_text": new,
                    },
                    "acceptance_argv": acceptance,
                    "verify_proof": True,
                }
            ],
        }
    )


def make_request(
    repository: Path,
    head: str,
    *,
    operation_id: str = "op-001",
    max_concurrency: int = 2,
    timing: dict | None = None,
    jobs: list[dict] | None = None,
    n_jobs: int = 2,
) -> dict:
    if jobs is None:
        specs = [
            ("job-a", "WF-A", "TASK-A", "a.txt", "A\n", "AA\n"),
            ("job-b", "WF-B", "TASK-B", "b.txt", "B\n", "BB\n"),
            ("job-c", "WF-C", "TASK-C", "c.txt", "C\n", "CC\n"),
        ][:n_jobs]
        jobs = []
        for job_id, wf_id, task_id, target, old, new in specs:
            jobs.append(
                {
                    "job_id": job_id,
                    "workflow": make_workflow(
                        repository,
                        head,
                        workflow_id=wf_id,
                        task_id=task_id,
                        target=target,
                        old=old,
                        new=new,
                    ),
                }
            )
    return {
        "schema_version": 1,
        "record_type": REQUEST_RECORD_TYPE,
        "operation_id": operation_id,
        "repository_root": str(repository.resolve()),
        "max_concurrency": max_concurrency,
        "timing": timing or {"mode": "immediate"},
        "jobs": jobs,
    }


def fake_runner_success(workflow, **_kwargs):
    root = Path(workflow["steps"][0]["task_spec"]["repository"]["root"])
    for step in workflow["steps"]:
        target = root / step["task_spec"]["target_file"]
        edit = step["task_spec"]["edit"]
        text = target.read_text(encoding="utf-8")
        target.write_text(
            text.replace(edit["old_text"], edit["new_text"], 1), encoding="utf-8"
        )
    result = {
        "schema_version": 1,
        "record_type": "bounded_workflow_result",
        "workflow_id": workflow["workflow_id"],
        "goal": workflow["goal"],
        "terminal_outcome": "DONE_SUCCESS",
        "workflow_success": True,
        "steps_total": len(workflow["steps"]),
        "steps_completed": len(workflow["steps"]),
        "stopped_at_step": None,
        "changed_files": [s["task_spec"]["target_file"] for s in workflow["steps"]],
        "changed_files_count": len(workflow["steps"]),
        "proof_summary": {"verdict": "PASS"},
        "steps": [
            {
                "step": i,
                "task_id": s["task_spec"]["task_id"],
                "terminal_outcome": "DONE_SUCCESS",
                "task_success": True,
                "capsule_dir": str(
                    root / ".workbench" / "tasks" / s["task_spec"]["task_id"]
                ),
                "proof_verification": {"verdict": "PASS"},
            }
            for i, s in enumerate(workflow["steps"], 1)
        ],
    }
    return result, 0


def fake_runner_acceptance_fail(workflow, **_kwargs):
    result = {
        "schema_version": 1,
        "record_type": "bounded_workflow_result",
        "workflow_id": workflow["workflow_id"],
        "goal": workflow["goal"],
        "terminal_outcome": "STEP_FAILED",
        "workflow_success": False,
        "steps_total": 1,
        "steps_completed": 1,
        "stopped_at_step": 1,
        "changed_files": [],
        "changed_files_count": 0,
        "proof_summary": {"verdict": "FAIL"},
        "steps": [],
    }
    return result, 1


def fake_runner_infra(workflow, **_kwargs):
    raise RuntimeError("injected infrastructure failure")


def tracking_creator(created: list):
    def create(repository: Path, branch: str, worktree_path: str, base_head: str) -> None:
        path = Path(worktree_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            raise AssertionError(f"worktree path already exists: {worktree_path}")
        subprocess.run(
            ["git", "worktree", "add", "-b", branch, worktree_path, base_head],
            cwd=repository,
            check=True,
            capture_output=True,
            text=True,
        )
        created.append(
            {
                "branch": branch,
                "worktree_path": worktree_path,
                "base_head": base_head,
                "repository": str(repository),
            }
        )

    return create


class BoundedOperationsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.parent = Path(self.temporary.name)
        self.root, self.head = create_repository(self.parent)
        self.created_worktrees: list[dict] = []
        self.creator = tracking_creator(self.created_worktrees)
        self.runner_calls: list[dict] = []

        def counting_runner(workflow, **kwargs):
            self.runner_calls.append(workflow)
            return fake_runner_success(workflow, **kwargs)

        self.counting_runner = counting_runner

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def preview(self, request: dict | None = None, **kwargs):
        req = request if request is not None else make_request(self.root, self.head)
        return build_operation_plan_and_preview(req, **kwargs)

    def approve(self, preview: dict):
        return build_approval(preview, preview["artifact_digest"])

    def run_op(self, preview: dict, approval: dict | None = None, **kwargs):
        if approval is None:
            approval = self.approve(preview)
        defaults = {
            "workflow_runner": self.counting_runner,
            "worktree_creator": self.creator,
        }
        defaults.update(kwargs)
        return run_bounded_operation(preview, approval, **defaults)

    # --- Request validation ---

    def test_valid_preview_two_and_three_jobs(self) -> None:
        for n in (2, 3):
            with self.subTest(n=n):
                self.temporary.cleanup()
                self.setUp()
                req = make_request(
                    self.root, self.head, operation_id=f"op-n{n}", n_jobs=n
                )
                preview, plan, code = self.preview(req)
                self.assertEqual(code, 0)
                self.assertEqual(preview["record_type"], PREVIEW_RECORD_TYPE)
                self.assertEqual(len(plan["jobs"]), n)
                self.assertFalse(preview["declared_path_overlap"])
                self.assertNotIn("merge_safe", preview)

    def test_preview_from_file_and_stdin(self) -> None:
        req = make_request(self.root, self.head, operation_id="op-file")
        path = self.parent / "req.json"
        path.write_text(
            json.dumps(req, sort_keys=True, separators=(",", ":")), encoding="utf-8"
        )
        loaded = load_json_strict(str(path))
        preview, _, code = build_operation_plan_and_preview(loaded)
        self.assertEqual(code, 0)
        self.assertEqual(preview["operation_id"], "op-file")

        req2 = make_request(self.root, self.head, operation_id="op-stdin")
        text = json.dumps(req2, sort_keys=True, separators=(",", ":"))
        with patch("sys.stdin", io.StringIO(text)):
            loaded2 = load_json_strict("-")
        preview2, _, code2 = build_operation_plan_and_preview(loaded2)
        self.assertEqual(code2, 0)
        self.assertEqual(preview2["operation_id"], "op-stdin")

    def test_job_count_bounds(self) -> None:
        one = make_request(self.root, self.head, n_jobs=2)
        one["jobs"] = one["jobs"][:1]
        with self.assertRaisesRegex(BoundedOperationError, "exactly 2 or 3"):
            validate_operation_request(one)
        four = make_request(self.root, self.head, n_jobs=3, operation_id="op-four")
        four["jobs"].append(
            {
                "job_id": "job-d",
                "workflow": make_workflow(
                    self.root,
                    self.head,
                    workflow_id="WF-D",
                    task_id="TASK-D",
                    target="a.txt",
                    old="A\n",
                    new="X\n",
                ),
            }
        )
        with self.assertRaisesRegex(BoundedOperationError, "exactly 2 or 3"):
            validate_operation_request(four)

    def test_duplicate_ids_rejected(self) -> None:
        req = make_request(self.root, self.head)
        req["jobs"][1]["job_id"] = req["jobs"][0]["job_id"]
        with self.assertRaisesRegex(BoundedOperationError, "job_id"):
            validate_operation_request(req)

        req = make_request(self.root, self.head, operation_id="op-dwf")
        req["jobs"][1]["workflow"]["workflow_id"] = req["jobs"][0]["workflow"][
            "workflow_id"
        ]
        with self.assertRaisesRegex(BoundedOperationError, "workflow_id"):
            validate_operation_request(req)

        req = make_request(self.root, self.head, operation_id="op-dtask")
        req["jobs"][1]["workflow"]["steps"][0]["task_spec"]["task_id"] = req["jobs"][0][
            "workflow"
        ]["steps"][0]["task_spec"]["task_id"]
        with self.assertRaisesRegex(BoundedOperationError, "task_id"):
            validate_operation_request(req)

    def test_unknown_top_level_and_invalid_ids(self) -> None:
        req = make_request(self.root, self.head)
        req["extra"] = True
        with self.assertRaisesRegex(BoundedOperationError, "unknown keys"):
            validate_operation_request(req)
        req = make_request(self.root, self.head)
        req["operation_id"] = "../evil"
        with self.assertRaisesRegex(BoundedOperationError, "operation_id"):
            validate_operation_request(req)

    def test_relative_and_nongit_repository_rejected(self) -> None:
        req = make_request(self.root, self.head)
        req["repository_root"] = "relative/path"
        with self.assertRaisesRegex(BoundedOperationError, "absolute"):
            validate_operation_request(req)
        bare = self.parent / "not-git"
        bare.mkdir()
        req = make_request(self.root, self.head, operation_id="op-nongit")
        req["repository_root"] = str(bare)
        with self.assertRaisesRegex(BoundedOperationError, "Git repository"):
            validate_operation_request(req)

    def test_repository_mismatch_inside_workflow(self) -> None:
        (self.parent / "other").mkdir(parents=True, exist_ok=True)
        other, other_head = create_repository(self.parent / "other")
        req = make_request(self.root, self.head, operation_id="op-mismatch")
        req["jobs"][0]["workflow"] = make_workflow(
            other,
            other_head,
            workflow_id="WF-OTHER",
            task_id="TASK-O",
            target="a.txt",
            old="A\n",
            new="Z\n",
        )
        with self.assertRaisesRegex(BoundedOperationError, "repository root"):
            validate_operation_request(req)

    def test_max_concurrency_rules(self) -> None:
        for bad, msg in (
            (True, "integer"),
            (0, "at least 1"),
            (3, "hard ceiling"),
        ):
            req = make_request(self.root, self.head, operation_id=f"op-mc-{bad}")
            req["max_concurrency"] = bad
            with self.assertRaisesRegex(BoundedOperationError, msg):
                validate_operation_request(req)
        req = make_request(self.root, self.head, n_jobs=2, max_concurrency=2)
        # 2 is ok for 2 jobs
        validate_operation_request(req)
        req = make_request(self.root, self.head, n_jobs=2, max_concurrency=2)
        # cannot exceed job count: with 2 jobs max 2 is ok; force invalid by patching
        req["jobs"] = req["jobs"][:2]
        req["max_concurrency"] = 2
        validate_operation_request(req)
        # Explicit greater-than-jobs: use max 2 with... can't with only 1 allowed max
        # Create scenario: max_concurrency 2 with... only 2 jobs max is 2.
        # For greater than jobs: n_jobs=2 max=2 is equal. Need to temporarily
        # bypass HARD by setting max=2 and jobs that validate then mutate.
        # Direct unit check:
        from ai_bounded_operations import HARD_CONCURRENCY_CEILING as ceiling

        self.assertEqual(ceiling, 2)
        req = make_request(self.root, self.head, n_jobs=2, max_concurrency=1)
        ok = validate_operation_request(req)
        self.assertEqual(ok["max_concurrency"], 1)

    def test_max_concurrency_greater_than_job_count(self) -> None:
        # max_concurrency is capped at 2, so use 2 jobs with... wait 2<=2.
        # The only way is max_concurrency 2 with... we need custom validation path.
        # Actually with 2 jobs max 2 is equal. With the hard ceiling at 2, jobs must
        # be 2 or 3, so max>jobs only when jobs=2 is impossible if max<=2.
        # When jobs=2, max=2 is ok. When would max > jobs? Only if max=2 and jobs=1
        # but jobs=1 is already rejected. So the check is for defensive completeness
        # if limits change. Simulate via direct field after constructing minimal object.
        req = make_request(self.root, self.head, n_jobs=2, max_concurrency=2)
        # Monkeypatch: temporarily allow by calling internal logic - set jobs to 2
        # and max to 2 is fine. Force the comparison:
        with patch("ai_bounded_operations.MIN_JOBS", 2):
            # Build a request that has 2 jobs but claim max 2 - not greater.
            pass
        # Directly invoke the comparison by crafting after validation of parts:
        # Use max_concurrency 2 and remove one job in a way that hits the check
        # before job count check... Order in code: job count first, then max>jobs.
        # So max>jobs only if MIN_JOBS were 1. Still test the error message path:
        from ai_bounded_operations import validate_operation_request as vor

        # Patch MIN_JOBS temporarily to 1 to reach the max>jobs branch with 1 job.
        with patch("ai_bounded_operations.MIN_JOBS", 1):
            req = make_request(self.root, self.head, n_jobs=2, max_concurrency=2)
            req["jobs"] = req["jobs"][:1]
            req["max_concurrency"] = 2
            with self.assertRaisesRegex(BoundedOperationError, "cannot exceed"):
                vor(req)

    def test_caller_branch_worktree_command_credential_scheduler_merge_rejected(
        self,
    ) -> None:
        cases = [
            ({"branch": "evil"}, "forbidden"),
            ({"worktree_path": "/tmp/x"}, "forbidden"),
            ({"command": "rm"}, "forbidden"),
            ({"argv": ["x"]}, "forbidden"),
            ({"executable": "/bin/sh"}, "forbidden"),
            ({"token": "secret"}, "forbidden"),
            ({"url": "https://example.com"}, "forbidden"),
            ({"cron": "* * * * *"}, "forbidden"),
            ({"recurrence": "daily"}, "forbidden"),
            ({"scheduler": {}}, "forbidden"),
            ({"merge": True}, "forbidden"),
            ({"cleanup": True}, "forbidden"),
            ({"force": True}, "forbidden"),
        ]
        for extra, msg in cases:
            req = make_request(self.root, self.head, operation_id=f"op-{next(iter(extra))}")
            req.update(extra)
            with self.subTest(extra=extra):
                with self.assertRaisesRegex(BoundedOperationError, msg):
                    validate_operation_request(req)

    # --- Timing ---

    def test_timing_immediate_and_window(self) -> None:
        self.assertEqual(validate_timing({"mode": "immediate"}), {"mode": "immediate"})
        now = datetime(2026, 7, 18, 18, 0, 0, tzinfo=timezone.utc)
        window = {
            "mode": "window",
            "not_before": format_utc(now),
            "expires_at": format_utc(now + timedelta(hours=2)),
        }
        validated = validate_timing(window)
        self.assertEqual(validated["mode"], "window")
        req = make_request(self.root, self.head, timing=window, operation_id="op-win")
        preview, _, code = self.preview(req)
        self.assertEqual(code, 0)
        self.assertEqual(preview["timing"]["mode"], "window")

    def test_timing_rejections(self) -> None:
        with self.assertRaisesRegex(BoundedOperationError, "UTC"):
            validate_timing(
                {
                    "mode": "window",
                    "not_before": "2026-07-18T18:00:00",
                    "expires_at": "2026-07-18T20:00:00Z",
                }
            )
        with self.assertRaisesRegex(BoundedOperationError, "UTC"):
            validate_timing(
                {
                    "mode": "window",
                    "not_before": "2026-07-18T18:00:00+02:00",
                    "expires_at": "2026-07-18T20:00:00Z",
                }
            )
        with self.assertRaisesRegex(BoundedOperationError, "strictly earlier"):
            validate_timing(
                {
                    "mode": "window",
                    "not_before": "2026-07-18T20:00:00Z",
                    "expires_at": "2026-07-18T18:00:00Z",
                }
            )
        with self.assertRaisesRegex(BoundedOperationError, "24 hours"):
            validate_timing(
                {
                    "mode": "window",
                    "not_before": "2026-07-18T00:00:00Z",
                    "expires_at": "2026-07-20T00:00:01Z",
                }
            )

    def test_timing_gate_before_inside_after(self) -> None:
        start = datetime(2026, 7, 18, 18, 0, 0, tzinfo=timezone.utc)
        end = start + timedelta(hours=2)
        timing = {
            "mode": "window",
            "not_before": format_utc(start),
            "expires_at": format_utc(end),
        }
        ok, _ = evaluate_timing_gate(timing, now=start - timedelta(seconds=1))
        self.assertFalse(ok)
        ok, _ = evaluate_timing_gate(timing, now=start + timedelta(minutes=30))
        self.assertTrue(ok)
        ok, _ = evaluate_timing_gate(timing, now=end + timedelta(seconds=1))
        self.assertFalse(ok)

    # --- Preview mutation-free + digests ---

    def test_preview_no_mutation_and_deterministic_digests(self) -> None:
        req = make_request(self.root, self.head, operation_id="op-det")
        p1, plan1, _ = self.preview(req)
        # Second preview needs new operation_id due to exclusive evidence dir
        req2 = make_request(self.root, self.head, operation_id="op-det2")
        p2, plan2, _ = self.preview(req2)
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), self.head)
        self.assertEqual(git(self.root, "status", "--short"), "")
        for plan in (plan1, plan2):
            for job in plan["jobs"]:
                self.assertFalse(Path(job["ownership"]["worktree_path"]).exists())
                self.assertFalse(
                    subprocess.run(
                        [
                            "git",
                            "show-ref",
                            "--verify",
                            "--quiet",
                            f"refs/heads/{job['ownership']['branch']}",
                        ],
                        cwd=self.root,
                    ).returncode
                    == 0
                )
        # Same request body (normalized) digests match across independent builds
        self.assertEqual(p1["request_digest"], digest_value(p1["request"]))
        self.assertEqual(
            derive_job_ownership(
                operation_id="op-det",
                job_id="job-a",
                base_head=self.head,
                repository_root=self.root,
            )["branch"],
            f"operations/op-det/job-a",
        )
        self.assertEqual(plan1["jobs"][0]["ownership"]["base_head"], self.head)
        self.assertEqual(plan2["jobs"][0]["ownership"]["base_head"], self.head)

    def test_declared_overlap_stops_preview(self) -> None:
        req = make_request(self.root, self.head, operation_id="op-overlap")
        # Force both jobs to target a.txt
        req["jobs"][1]["workflow"] = make_workflow(
            self.root,
            self.head,
            workflow_id="WF-B2",
            task_id="TASK-B2",
            target="a.txt",
            old="A\n",
            new="XX\n",
        )
        with self.assertRaisesRegex(BoundedOperationPolicyError, "overlap"):
            validate_operation_request(req)

    def test_preview_approvable_by_existing_proposal_approval(self) -> None:
        preview, _, _ = self.preview(
            make_request(self.root, self.head, operation_id="op-approve")
        )
        approval = build_approval(preview, preview["artifact_digest"])
        self.assertEqual(approval["record_type"], "bounded_proposal_approval")
        self.assertEqual(approval["preview_digest"], preview["artifact_digest"])
        self.assertEqual(approval["workflow_id"], preview["operation_id"])
        self.assertEqual(
            approval["workflow_digest"], preview["operation_plan_digest"]
        )
        with self.assertRaisesRegex(Exception, "does not match"):
            build_approval(preview, "0" * 64)

    def test_duplicate_operation_id_no_overwrite(self) -> None:
        req = make_request(self.root, self.head, operation_id="op-dup")
        self.preview(req)
        with self.assertRaisesRegex(BoundedOperationError, "Duplicate operation_id"):
            self.preview(req)

    # --- Run gates ---

    def test_missing_and_wrong_approval_stop_before_isolation(self) -> None:
        preview, _, _ = self.preview(
            make_request(self.root, self.head, operation_id="op-noappr")
        )
        with self.assertRaisesRegex(BoundedOperationPolicyError, "Approval is required"):
            run_bounded_operation(
                preview,
                None,
                workflow_runner=self.counting_runner,
                worktree_creator=self.creator,
            )
        self.assertEqual(self.created_worktrees, [])
        self.assertEqual(self.runner_calls, [])

        bad = self.approve(preview)
        bad = dict(bad)
        bad["preview_digest"] = "0" * 64
        # artifact_digest no longer matches
        with self.assertRaises(BoundedOperationPolicyError):
            run_bounded_operation(
                preview,
                bad,
                workflow_runner=self.counting_runner,
                worktree_creator=self.creator,
            )
        self.assertEqual(self.created_worktrees, [])

    def test_changed_base_head_stops_before_isolation(self) -> None:
        preview, _, _ = self.preview(
            make_request(self.root, self.head, operation_id="op-drift")
        )
        approval = self.approve(preview)
        (self.root / "a.txt").write_text("mutated\n", encoding="utf-8")
        git(self.root, "add", "a.txt")
        git(self.root, "commit", "-qm", "drift")
        with self.assertRaisesRegex(BoundedOperationPolicyError, "HEAD changed"):
            self.run_op(preview, approval)
        self.assertEqual(self.created_worktrees, [])

    def test_timing_window_run_gates_with_injected_clock(self) -> None:
        start = datetime(2026, 7, 18, 18, 0, 0, tzinfo=timezone.utc)
        end = start + timedelta(hours=2)
        timing = {
            "mode": "window",
            "not_before": format_utc(start),
            "expires_at": format_utc(end),
        }
        preview, _, _ = self.preview(
            make_request(
                self.root, self.head, operation_id="op-timing", timing=timing
            )
        )
        approval = self.approve(preview)

        with self.assertRaisesRegex(BoundedOperationPolicyError, "TIMING_GATE"):
            self.run_op(
                preview, approval, clock=lambda: start - timedelta(minutes=1)
            )
        self.assertEqual(self.created_worktrees, [])

        with self.assertRaisesRegex(BoundedOperationPolicyError, "TIMING_GATE"):
            self.run_op(
                preview, approval, clock=lambda: end + timedelta(minutes=1)
            )
        self.assertEqual(self.created_worktrees, [])

        result, code = self.run_op(
            preview, approval, clock=lambda: start + timedelta(minutes=30)
        )
        self.assertEqual(code, EXIT_SUCCESS)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(len(self.runner_calls), 2)

    # --- Execution / isolation / concurrency ---

    def test_successful_run_isolation_and_no_main_mutation(self) -> None:
        preview, _, _ = self.preview(
            make_request(self.root, self.head, operation_id="op-ok")
        )
        result, code = self.run_op(preview)
        self.assertEqual(code, EXIT_SUCCESS)
        self.assertEqual(result["jobs_total"], 2)
        self.assertEqual(result["jobs_started"], 2)
        self.assertEqual(result["jobs_succeeded"], 2)
        self.assertEqual(result["jobs_failed"], 0)
        self.assertEqual(result["jobs_not_started"], 0)
        self.assertLessEqual(result["maximum_observed_concurrency"], 2)
        self.assertLessEqual(
            result["maximum_observed_concurrency"], HARD_CONCURRENCY_CEILING
        )
        self.assertEqual(result["automatic_merge"], False)
        self.assertEqual(result["automatic_cleanup"], False)
        self.assertEqual(result["merge_safe_claimed"], False)
        self.assertEqual(
            result["integration_readiness"], READINESS_READY
        )
        self.assertEqual(result["actual_path_overlap"], False)
        self.assertEqual(git(self.root, "rev-parse", "HEAD"), self.head)
        self.assertEqual(git(self.root, "status", "--short"), "")
        self.assertFalse(result["main_checkout_mutated"])
        # Separate ownership per job; main not used
        branches = {j["ownership"]["branch"] for j in result["jobs"]}
        self.assertEqual(len(branches), 2)
        for job in result["jobs"]:
            self.assertFalse(job["main_checkout_used"])
            self.assertTrue(Path(job["ownership"]["worktree_path"]).is_dir())
            self.assertFalse(job.get("automatic_branch_deletion", False))
            self.assertFalse(job.get("automatic_worktree_deletion", False))
        # Exactly one workflow runner call per started job
        self.assertEqual(len(self.runner_calls), 2)
        for wf in self.runner_calls:
            root = Path(wf["steps"][0]["task_spec"]["repository"]["root"])
            self.assertNotEqual(root.resolve(), self.root.resolve())

    def test_concurrency_never_exceeds_limit(self) -> None:
        active = {"n": 0, "max": 0}
        lock = threading.Lock()

        def slow_runner(workflow, **kwargs):
            with lock:
                active["n"] += 1
                active["max"] = max(active["max"], active["n"])
            time.sleep(0.05)
            try:
                return fake_runner_success(workflow, **kwargs)
            finally:
                with lock:
                    active["n"] -= 1

        preview, _, _ = self.preview(
            make_request(
                self.root,
                self.head,
                operation_id="op-conc",
                n_jobs=3,
                max_concurrency=2,
            )
        )
        result, code = self.run_op(preview, workflow_runner=slow_runner)
        self.assertEqual(code, EXIT_SUCCESS)
        self.assertLessEqual(active["max"], 2)
        self.assertLessEqual(result["maximum_observed_concurrency"], 2)
        self.assertEqual(result["jobs_started"], 3)

    def test_prior_failure_blocks_queued_jobs(self) -> None:
        call_order: list[str] = []
        lock = threading.Lock()

        def selective_runner(workflow, **kwargs):
            wf_id = workflow["workflow_id"]
            with lock:
                call_order.append(wf_id)
            if wf_id == "WF-A":
                time.sleep(0.02)
                return fake_runner_acceptance_fail(workflow, **kwargs)
            time.sleep(0.05)
            return fake_runner_success(workflow, **kwargs)

        # max_concurrency=1 ensures job-b is queued behind failing job-a
        preview, _, _ = self.preview(
            make_request(
                self.root,
                self.head,
                operation_id="op-failq",
                max_concurrency=1,
                n_jobs=3,
            )
        )
        result, code = self.run_op(preview, workflow_runner=selective_runner)
        self.assertEqual(code, EXIT_ACCEPTANCE_FAILED)
        statuses = {j["job_id"]: j["status"] for j in result["jobs"]}
        self.assertEqual(statuses["job-a"], JOB_STATUS_ACCEPTANCE_FAILED)
        self.assertEqual(statuses["job-b"], JOB_STATUS_NOT_STARTED)
        self.assertEqual(statuses["job-c"], JOB_STATUS_NOT_STARTED)
        self.assertEqual(result["jobs_not_started"], 2)
        self.assertEqual(result["jobs_started"], 1)
        self.assertEqual(len(self.created_worktrees), 1)
        self.assertEqual(
            result["integration_readiness"], READINESS_EXEC_FAILURE
        )

    def test_already_running_may_finish_after_peer_failure(self) -> None:
        barrier = threading.Barrier(2)

        def racing_runner(workflow, **kwargs):
            barrier.wait(timeout=2)
            if workflow["workflow_id"] == "WF-A":
                return fake_runner_acceptance_fail(workflow, **kwargs)
            return fake_runner_success(workflow, **kwargs)

        preview, _, _ = self.preview(
            make_request(
                self.root,
                self.head,
                operation_id="op-race",
                max_concurrency=2,
                n_jobs=2,
            )
        )
        result, code = self.run_op(preview, workflow_runner=racing_runner)
        self.assertEqual(code, EXIT_ACCEPTANCE_FAILED)
        self.assertEqual(result["jobs_started"], 2)
        statuses = {j["job_id"]: j["status"] for j in result["jobs"]}
        self.assertEqual(statuses["job-a"], JOB_STATUS_ACCEPTANCE_FAILED)
        self.assertEqual(statuses["job-b"], JOB_STATUS_SUCCEEDED)
        # Successful job not rolled back: worktree retained
        success = next(j for j in result["jobs"] if j["job_id"] == "job-b")
        self.assertTrue(Path(success["ownership"]["worktree_path"]).is_dir())
        self.assertFalse(success.get("automatic_branch_deletion", False))

    def test_infrastructure_failure_factual(self) -> None:
        preview, _, _ = self.preview(
            make_request(self.root, self.head, operation_id="op-infra")
        )
        result, code = self.run_op(preview, workflow_runner=fake_runner_infra)
        self.assertEqual(code, 4)
        self.assertEqual(result["status"], "infrastructure_failed")

    def test_actual_path_overlap_and_no_merge_safe_label(self) -> None:
        def overlapping_runner(workflow, **kwargs):
            result, code = fake_runner_success(workflow, **kwargs)
            # Force both jobs to report same changed path regardless of edit.
            result = deepcopy(result)
            return result, code

        # Inject changed_paths after run by wrapping creator+runner path:
        preview, _, _ = self.preview(
            make_request(self.root, self.head, operation_id="op-paths")
        )
        # Patch capture to force overlap
        with patch(
            "ai_bounded_operations.capture_worktree_changed_paths",
            return_value=["shared.txt"],
        ):
            result, code = self.run_op(preview)
        self.assertEqual(code, EXIT_SUCCESS)
        self.assertEqual(result["status"], "succeeded")
        self.assertEqual(
            result["integration_readiness"], READINESS_PATH_OVERLAP
        )
        self.assertTrue(result["actual_path_overlap"])
        self.assertFalse(result["merge_safe_claimed"])
        self.assertIsNone(result["conflict_readiness"].get("merge_safe"))
        # Ensure JSON does not claim merge_safe true
        blob = json.dumps(result)
        self.assertNotIn('"merge_safe": true', blob)
        self.assertNotIn('"merge_safe":true', blob)

    def test_missing_analysis_facts_inconclusive(self) -> None:
        preview, _, _ = self.preview(
            make_request(self.root, self.head, operation_id="op-incon")
        )

        def runner_ok(workflow, **kwargs):
            return fake_runner_success(workflow, **kwargs)

        def capture_fail(_root):
            raise RuntimeError("changed-path capture failed")

        def git_rev_fail(repository, *arguments):
            # Allow worktree creation/status paths used outside post-run capture.
            if arguments[:1] == ("rev-parse",):
                raise RuntimeError("rev-parse failed")
            # Fall back to real git for any unexpected use.
            return git(repository, *arguments)

        with patch(
            "ai_bounded_operations.capture_worktree_changed_paths",
            side_effect=capture_fail,
        ), patch(
            "ai_bounded_operations._git",
            side_effect=git_rev_fail,
        ):
            result, code = self.run_op(
                preview,
                workflow_runner=runner_ok,
                worktree_creator=self.creator,
            )
        self.assertEqual(code, EXIT_SUCCESS)
        self.assertEqual(
            result["integration_readiness"], READINESS_INCONCLUSIVE
        )

    def test_workflow_failure_not_integration_ready(self) -> None:
        preview, _, _ = self.preview(
            make_request(self.root, self.head, operation_id="op-notready")
        )
        result, code = self.run_op(
            preview, workflow_runner=fake_runner_acceptance_fail
        )
        self.assertEqual(code, EXIT_ACCEPTANCE_FAILED)
        self.assertEqual(
            result["integration_readiness"], READINESS_EXEC_FAILURE
        )

    def test_evidence_digest_linkage_and_journal(self) -> None:
        preview, _, _ = self.preview(
            make_request(self.root, self.head, operation_id="op-ev")
        )
        result, code = self.run_op(preview)
        self.assertEqual(code, 0)
        evidence = Path(result["evidence_dir"])
        for name in (
            "request.json",
            "plan.json",
            "preview.json",
            "approval.json",
            "state.json",
            "journal.jsonl",
            "result.json",
            "digest.md",
        ):
            self.assertTrue((evidence / name).is_file(), name)
        self.assertEqual(result["request_digest"], preview["request_digest"])
        self.assertEqual(
            result["operation_plan_digest"], preview["operation_plan_digest"]
        )
        self.assertEqual(result["preview_digest"], preview["artifact_digest"])
        journal = (evidence / "journal.jsonl").read_text(encoding="utf-8").strip()
        events = [json.loads(line)["event"] for line in journal.splitlines()]
        self.assertIn("preview_ready", events)
        self.assertIn("approval_validated", events)
        self.assertIn("finalized", events)
        state = json.loads((evidence / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["state"], "DONE_SUCCESS")

    def test_cli_help_and_exit_codes(self) -> None:
        # help via argparse
        with self.assertRaises(SystemExit) as ctx:
            run_cli(["--help"])
        self.assertEqual(ctx.exception.code, 0)

        # invalid input
        code = run_cli(["preview", str(self.parent / "missing.json")])
        self.assertEqual(code, EXIT_INVALID)

        # capabilities projection
        caps = subprocess.run(
            ["bash", str(REPO_ROOT / "scripts" / "capabilities.sh")],
            cwd=REPO_ROOT,
            text=True,
            capture_output=True,
            check=True,
        ).stdout
        self.assertIn("operations preview", caps)
        self.assertIn("operations run", caps)

        # CLI help projection
        help_text = subprocess.run(
            [str(AI_CLI), "help"],
            cwd=REPO_ROOT,
            text=True,
            capture_output=True,
            check=True,
        ).stdout
        self.assertIn("./ai operations preview", help_text)
        self.assertIn("./ai operations run", help_text)

    def test_cli_preview_run_end_to_end_subprocess(self) -> None:
        req = make_request(self.root, self.head, operation_id="op-cli")
        req_path = self.parent / "cli-req.json"
        req_path.write_text(
            json.dumps(req, sort_keys=True, separators=(",", ":")), encoding="utf-8"
        )
        env = {**os.environ, "PYTHONPATH": str(SCRIPT_DIR)}
        preview_proc = subprocess.run(
            [sys.executable, str(SCRIPT_DIR / "ai_bounded_operations.py"), "preview", str(req_path)],
            cwd=REPO_ROOT,
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(preview_proc.returncode, 0, preview_proc.stderr)
        preview = json.loads(preview_proc.stdout)
        approval = build_approval(preview, preview["artifact_digest"])
        appr_path = self.parent / "cli-appr.json"
        prev_path = self.parent / "cli-prev.json"
        prev_path.write_text(
            json.dumps(preview, sort_keys=True, separators=(",", ":")), encoding="utf-8"
        )
        appr_path.write_text(
            json.dumps(approval, sort_keys=True, separators=(",", ":")), encoding="utf-8"
        )

        # Run with injected fakes is harder via CLI; validate approve CLI path.
        approve_proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT_DIR / "ai_proposal_approval.py"),
                "approve",
                str(prev_path),
                preview["artifact_digest"],
            ],
            cwd=REPO_ROOT,
            text=True,
            capture_output=True,
            env=env,
        )
        self.assertEqual(approve_proc.returncode, 0, approve_proc.stderr)
        approved = json.loads(approve_proc.stdout)
        self.assertEqual(approved["preview_digest"], preview["artifact_digest"])

    def test_existing_workflow_approval_unchanged(self) -> None:
        workflow = make_workflow(
            self.root,
            self.head,
            workflow_id="WF-CLASSIC",
            task_id="TASK-CLASSIC",
            target="a.txt",
            old="A\n",
            new="ZZ\n",
        )
        classic = build_preview(workflow)
        approval = build_approval(classic, classic["artifact_digest"])
        self.assertEqual(approval["workflow_id"], "WF-CLASSIC")
        self.assertEqual(approval["workflow_digest"], classic["workflow_digest"])

    def test_no_network_or_credentials_in_artifacts(self) -> None:
        preview, _, _ = self.preview(
            make_request(self.root, self.head, operation_id="op-sec")
        )
        result, _ = self.run_op(preview)
        blob = json.dumps(result) + json.dumps(preview)
        for token in (
            "api_key",
            "Authorization",
            "Bearer ",
            "GITHUB_TOKEN",
            "https://",
            "http://",
        ):
            self.assertNotIn(token, blob)

    def test_orchestrator_never_executes_taskspec_directly(self) -> None:
        """Ensure run_bounded_task_execution_flow is not imported/called by orchestrator."""
        source = (SCRIPT_DIR / "ai_bounded_operations.py").read_text(encoding="utf-8")
        self.assertNotIn("run_bounded_task_execution_flow", source)
        self.assertNotIn("shell=True", source)
        self.assertIn("run_workflow", source)

    def test_policy_exit_code_for_overlap_via_cli_mapping(self) -> None:
        req = make_request(self.root, self.head, operation_id="op-pol")
        req["jobs"][1]["workflow"] = make_workflow(
            self.root,
            self.head,
            workflow_id="WF-B3",
            task_id="TASK-B3",
            target="a.txt",
            old="A\n",
            new="YY\n",
        )
        path = self.parent / "overlap.json"
        path.write_text(
            json.dumps(req, sort_keys=True, separators=(",", ":")), encoding="utf-8"
        )
        code = run_cli(["preview", str(path)])
        self.assertEqual(code, EXIT_POLICY)

    def test_revalidate_preview_rejects_tamper(self) -> None:
        preview, _, _ = self.preview(
            make_request(self.root, self.head, operation_id="op-tamp")
        )
        tampered = deepcopy(preview)
        tampered["operation_id"] = "other"
        with self.assertRaises(BoundedOperationError):
            revalidate_operation_preview(tampered, check_live=False)

    def test_retained_branches_worktrees_no_auto_delete(self) -> None:
        preview, _, _ = self.preview(
            make_request(self.root, self.head, operation_id="op-retain")
        )
        result, _ = self.run_op(preview)
        for item in result["retained_isolation"]:
            self.assertTrue(item["retained"])
            self.assertFalse(item["automatic_deletion"])
            self.assertTrue(Path(item["worktree_path"]).exists())
            # Branch still exists
            self.assertEqual(
                subprocess.run(
                    [
                        "git",
                        "show-ref",
                        "--verify",
                        "--quiet",
                        f"refs/heads/{item['branch']}",
                    ],
                    cwd=self.root,
                ).returncode,
                0,
            )


if __name__ == "__main__":
    unittest.main()
