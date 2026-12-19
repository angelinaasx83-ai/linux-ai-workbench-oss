#!/usr/bin/env python3
"""Deterministic acceptance tests for bounded background planning."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import ai_background as background


NOW = datetime(2026, 7, 17, 12, 0, tzinfo=timezone.utc)


def spec(repository: Path, job_id: str = "daily-plan", **changes):
    value = {
        "schema_version": 1,
        "job_id": job_id,
        "objective": "Plan one bounded source improvement",
        "repository": str(repository.resolve()),
        "provider": "codex",
        "schedule": {"interval_seconds": 300, "max_runs": 3},
        "limits": {"timeout_seconds": 120, "max_consecutive_failures": 2},
        "notification_policy": {
            "on_success_change": True,
            "on_failure_change": True,
            "on_exhausted": True,
        },
    }
    value.update(changes)
    return value


def workflow(marker: str = "one"):
    task = {
        "schema_version": 1, "record_type": "workbench_task", "task_id": f"TASK-{marker}",
        "goal": "Update one bounded file.",
        "repository": {"root": "/tmp", "created_from_head": "0" * 40},
        "target_file": "one.txt",
        "edit": {"type": "exact_text_replace", "old_text": "one\n", "new_text": f"{marker}\n"},
        "acceptance_criteria": [{"criterion_id": "AC-001", "type": "command_exit", "argv": ["true"], "expected_exit_code": 0}],
        "budgets": {"max_files_changed": 1, "max_lines_changed": 20, "max_commands": 1, "max_retries": 0, "timeout_seconds": 30},
    }
    return {"schema_version": 1, "record_type": "bounded_workflow", "workflow_id": marker, "goal": "Update one bounded file.", "steps": [{"task_spec": task, "verify_proof": False}]}


class BackgroundTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.repository = Path(self.temporary.name).resolve()
        self.store = background.BackgroundStore(self.repository)

    def tearDown(self):
        self.temporary.cleanup()

    def due(self, job_id="daily-plan", **changes):
        record = background.create_job(spec(self.repository, job_id, **changes), now=NOW)
        return NOW + timedelta(seconds=record["spec"]["schedule"]["interval_seconds"])

    def successful_records(self):
        due = self.due()
        background.tick(self.store, now=due, planner=lambda request: workflow())
        return self.store.records("runs")[0], self.store.records("notifications")[0]

    def assert_persisted_corruption(self, kind, value):
        self.store.ensure(create=True)
        path = self.store.root / kind / "bad.json"
        before = background.canonical_bytes(value)
        path.write_bytes(before)
        with self.assertRaises(background.BackgroundContractError):
            self.store.records(kind)
        self.assertTrue(path.exists())
        self.assertEqual(path.read_bytes(), before)
        path.unlink()

    def test_create_is_canonical_active_and_provider_free(self):
        record = background.create_job(spec(self.repository), now=NOW)
        self.assertEqual(record["state"], "active")
        self.assertEqual(record["run_count"], 0)
        self.assertEqual(record["consecutive_failures"], 0)
        path = self.repository / ".workbench/background/jobs/daily-plan.json"
        self.assertEqual(path.read_bytes(), background.canonical_bytes(record))
        self.assertEqual(list((self.repository / ".workbench/background/runs").iterdir()), [])

    def test_duplicate_job_never_overwrites(self):
        first = background.create_job(spec(self.repository), now=NOW)
        with self.assertRaises(background.BackgroundContractError):
            background.create_job(spec(self.repository), now=NOW)
        self.assertEqual(background.show_job(self.store, "daily-plan"), first)

    def test_maximum_length_job_id_maps_only_to_fixed_paths(self):
        job_id = "a" * 64
        due = self.due(job_id)
        background.tick(self.store, now=due, planner=lambda request: workflow())
        self.assertEqual(self.store.records("runs")[0]["job_id"], job_id)

    def test_contract_rejects_unknown_wrong_and_ambiguous_values(self):
        invalid = []
        extra = spec(self.repository); extra["extra"] = 1; invalid.append(extra)
        invalid.append(spec(self.repository, job_id="../escape"))
        invalid.append(spec(self.repository, schedule={"interval_seconds": 299, "max_runs": 3}))
        invalid.append(spec(self.repository, limits={"timeout_seconds": True, "max_consecutive_failures": 2}))
        invalid.append(spec(self.repository, notification_policy={"on_success_change": 1, "on_failure_change": True, "on_exhausted": True}))
        invalid.append(spec(self.repository, routing_policy={"privacy": "local_only", "cost": "free_only", "quota": "unmetered_only"}))
        invalid.append(spec(self.repository, provider="auto"))
        invalid.append(spec(self.repository, objective=None))
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(background.BackgroundContractError): background.validate_job_spec(value)

    def test_duplicate_json_keys_and_malformed_json_fail(self):
        for text in ('{"schema_version":1,"schema_version":1}', '{'):
            path = self.repository / "input.json"; path.write_text(text)
            with self.assertRaises((background.BackgroundContractError, json.JSONDecodeError)):
                background.load_json(str(path))

    def test_symlink_storage_escape_fails(self):
        outside = self.repository / "outside"; outside.mkdir()
        (self.repository / ".workbench").symlink_to(outside, target_is_directory=True)
        with self.assertRaises(background.BackgroundPolicyError):
            background.create_job(spec(self.repository), now=NOW)
        self.assertEqual(list(outside.iterdir()), [])

    def test_list_and_show_are_sorted_and_deterministic(self):
        background.create_job(spec(self.repository, "z-job"), now=NOW)
        background.create_job(spec(self.repository, "a-job"), now=NOW)
        jobs = background._jobs(self.store)
        self.assertEqual([job["spec"]["job_id"] for job in jobs], ["a-job", "z-job"])
        self.assertEqual(background.show_job(self.store, "a-job"), jobs[0])

    def test_empty_and_not_due_ticks_do_not_plan_or_notify(self):
        calls = []
        summary, code = background.tick(self.store, now=NOW, planner=lambda request: calls.append(request))
        self.assertEqual((code, summary["attempted_jobs"]), (0, 0))
        background.create_job(spec(self.repository), now=NOW)
        summary, code = background.tick(self.store, now=NOW, planner=lambda request: calls.append(request))
        self.assertEqual((code, summary["due_jobs"], summary["attempted_jobs"]), (0, 0, 0))
        self.assertEqual(calls, [])
        self.assertEqual(self.store.records("notifications"), [])

    def test_due_success_plans_once_persists_and_never_executes(self):
        due = self.due(); calls = []
        summary, code = background.tick(self.store, now=due, planner=lambda request: calls.append(request) or workflow())
        job = background.show_job(self.store, "daily-plan")
        self.assertEqual((code, len(calls), summary["succeeded"]), (0, 1, 1))
        self.assertEqual((job["run_count"], job["consecutive_failures"]), (1, 0))
        self.assertEqual(job["next_due_at"], background.timestamp(due + timedelta(seconds=300)))
        runs = self.store.records("runs"); self.assertEqual(len(runs), 1); self.assertEqual(runs[0]["proposal"], workflow())
        self.assertEqual([item["event_type"] for item in self.store.records("notifications")], ["first_success"])

    def test_identical_success_suppressed_and_changed_success_notified(self):
        due = self.due()
        background.tick(self.store, now=due, planner=lambda request: workflow("one"))
        background.tick(self.store, now=due + timedelta(seconds=300), planner=lambda request: workflow("one"))
        self.assertEqual(len(self.store.records("notifications")), 1)
        background.tick(self.store, now=due + timedelta(seconds=600), planner=lambda request: workflow("two"))
        self.assertEqual([n["event_type"] for n in self.store.records("notifications")], ["first_success", "success_changed", "exhausted"])

    def test_changed_success_disabled(self):
        policy = {"on_success_change": False, "on_failure_change": True, "on_exhausted": False}
        due = self.due(notification_policy=policy)
        background.tick(self.store, now=due, planner=lambda request: workflow("one"))
        background.tick(self.store, now=due + timedelta(seconds=300), planner=lambda request: workflow("two"))
        self.assertEqual([n["event_type"] for n in self.store.records("notifications")], ["first_success"])

    def test_failure_classification_counter_suppression_and_block(self):
        due = self.due()
        def fail(_request): raise RuntimeError("secret raw stderr")
        summary, code = background.tick(self.store, now=due, planner=fail)
        self.assertEqual((code, summary["failed"]), (background.EXIT_EXECUTION_ERROR, 1))
        background.tick(self.store, now=due + timedelta(seconds=300), planner=fail)
        job = background.show_job(self.store, "daily-plan")
        self.assertEqual((job["state"], job["consecutive_failures"]), ("blocked", 2))
        notifications = self.store.records("notifications")
        self.assertEqual([n["event_type"] for n in notifications], ["first_failure", "blocked"])
        self.assertNotIn("secret", json.dumps(self.store.records("runs")))

    def test_changed_failure_classification_notified(self):
        due = self.due(limits={"timeout_seconds": 120, "max_consecutive_failures": 3})
        background.tick(self.store, now=due, planner=lambda request: (_ for _ in ()).throw(RuntimeError()))
        background.tick(self.store, now=due + timedelta(seconds=300), planner=lambda request: (_ for _ in ()).throw(background._TimedOut()))
        self.assertEqual([n["event_type"] for n in self.store.records("notifications")], ["first_failure", "failure_changed"])

    def test_exhaustion_prevents_future_runs(self):
        due = self.due(schedule={"interval_seconds": 300, "max_runs": 1}); calls = []
        background.tick(self.store, now=due, planner=lambda request: calls.append(1) or workflow())
        later, code = background.tick(self.store, now=due + timedelta(days=1), planner=lambda request: calls.append(1))
        self.assertEqual((background.show_job(self.store, "daily-plan")["state"], len(calls), code, later["attempted_jobs"]), ("exhausted", 1, 0, 0))

    def test_cancel_active_and_blocked_preserves_history(self):
        due = self.due()
        background.tick(self.store, now=due, planner=lambda request: workflow())
        result = background.cancel_job(self.store, "daily-plan", now=due)
        again = background.cancel_job(self.store, "daily-plan", now=due)
        self.assertTrue(result["changed"]); self.assertFalse(again["changed"])
        self.assertEqual(len(self.store.records("runs")), 1)
        self.assertEqual([n["event_type"] for n in self.store.records("notifications")], ["first_success", "cancelled"])

    def test_ordering_and_max_jobs(self):
        for job_id in ("c", "a", "b"): self.due(job_id)
        calls = []
        summary, _ = background.tick(self.store, max_jobs=2, now=NOW + timedelta(seconds=300), planner=lambda request: calls.append(request["objective"] + request["provider"]) or workflow(str(len(calls))))
        attempted = [run["job_id"] for run in self.store.records("runs")]
        self.assertEqual((summary["due_jobs"], summary["attempted_jobs"], attempted), (3, 2, ["a", "b"]))

    def test_lock_contention_fails_closed(self):
        due = self.due(); lock = self.store.path("locks", "daily-plan"); lock.write_text("")
        with self.assertRaises(background.BackgroundPolicyError):
            background.tick(self.store, now=due, planner=lambda request: self.fail("planner called"))
        self.assertEqual(self.store.records("runs"), [])

    def test_auto_policy_reaches_canonical_plan_request_unchanged(self):
        policy = {"privacy": "local_only", "cost": "free_only", "quota": "unmetered_only"}
        due = self.due(provider="auto", routing_policy=policy); seen = []
        background.tick(self.store, now=due, planner=lambda request: seen.append(dict(request)) or workflow())
        self.assertEqual(seen[0]["provider"], "auto"); self.assertEqual(seen[0]["routing_policy"], policy)

    def test_corrupted_record_is_not_silently_skipped(self):
        self.store.ensure(create=True)
        (self.store.root / "jobs/bad.json").write_text("{")
        with self.assertRaises(background.BackgroundContractError): background._jobs(self.store)

    def test_empty_structural_run_and_notification_corruption_fails_closed(self):
        for kind in ("runs", "notifications"):
            with self.subTest(kind=kind):
                self.assert_persisted_corruption(kind, {})

    def test_missing_unknown_and_wrong_typed_persisted_fields_fail_closed(self):
        run, notification = self.successful_records()
        cases = []
        missing = deepcopy(notification); del missing["timestamp"]; cases.append(("notifications", missing))
        unknown = deepcopy(notification); unknown["unknown"] = 1; cases.append(("notifications", unknown))
        wrong_type = deepcopy(notification); wrong_type["schema_version"] = True; cases.append(("notifications", wrong_type))
        missing = deepcopy(run); del missing["attempted_at"]; cases.append(("runs", missing))
        unknown = deepcopy(run); unknown["unknown"] = 1; cases.append(("runs", unknown))
        wrong_type = deepcopy(run); wrong_type["provider_selected"] = 1; cases.append(("runs", wrong_type))
        for kind, value in cases:
            with self.subTest(kind=kind, value=value):
                self.assert_persisted_corruption(kind, value)

    def test_invalid_notification_event_state_and_metadata_fail_closed(self):
        _, notification = self.successful_records()
        cases = []
        for field, invalid in (("event_type", "unknown"), ("state", "running"), ("result_digest", "bad"), ("notification_id", "../bad")):
            value = deepcopy(notification); value[field] = invalid; cases.append(value)
        for value in cases:
            with self.subTest(value=value):
                self.assert_persisted_corruption("notifications", value)

    def test_invalid_run_outcome_classification_and_proposal_metadata_fail_closed(self):
        run, _ = self.successful_records()
        cases = []
        invalid_outcome = deepcopy(run); invalid_outcome["outcome"] = "pending"; cases.append(invalid_outcome)
        invalid_classification = deepcopy(run); invalid_classification["outcome"] = "failure"; invalid_classification["proposal"] = None; invalid_classification["proposal_digest"] = None; invalid_classification["error_classification"] = "secret"; cases.append(invalid_classification)
        invalid_proposal = deepcopy(run); invalid_proposal["proposal"]["schema_version"] = 2; invalid_proposal["proposal_digest"] = background.digest(invalid_proposal["proposal"]); cases.append(invalid_proposal)
        invalid_digest = deepcopy(run); invalid_digest["proposal_digest"] = "0" * 64; cases.append(invalid_digest)
        invalid_id = deepcopy(run); invalid_id["run_id"] = "../bad"; cases.append(invalid_id)
        for value in cases:
            with self.subTest(value=value):
                self.assert_persisted_corruption("runs", value)

    def test_valid_persisted_run_and_notification_records_still_load(self):
        run, notification = self.successful_records()
        self.assertEqual(self.store.records("runs"), [run])
        self.assertEqual(self.store.records("notifications"), [notification])

    def test_only_background_boundary_mutates_and_source_exposes_no_executor(self):
        before = sorted(path.relative_to(self.repository) for path in self.repository.rglob("*") if path.is_file())
        background.create_job(spec(self.repository), now=NOW)
        after = sorted(path.relative_to(self.repository) for path in self.repository.rglob("*") if path.is_file())
        self.assertEqual(before, [])
        self.assertTrue(all(str(path).startswith(".workbench/background/") for path in after))
        source = (SCRIPT_DIR / "ai_background.py").read_text()
        for forbidden in ("run_workflow(", "execute_agent_request", "subprocess", "systemd", "crontab", "git commit", "MCP"):
            self.assertNotIn(forbidden, source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
