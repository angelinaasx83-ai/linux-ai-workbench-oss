#!/usr/bin/env python3
"""Repository-local bounded background planning jobs and notifications."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from ai_agent_runner import plan_agent_request, validate_agent_request
from ai_provider_gateway import ProviderGatewayError
from ai_task_runner import RepositoryBaselineError, TaskSpecContractError
from ai_workflow_runner import (
    EXIT_EXECUTION_ERROR,
    EXIT_INVALID_INPUT,
    EXIT_POLICY_STOP,
    WorkflowContractError,
    validate_workflow,
)


JOB_ID_RE = re.compile(r"^[a-z0-9_-]{1,64}$", re.ASCII)
STORAGE_ID_RE = re.compile(r"^[a-z0-9_-]{1,96}$", re.ASCII)
PROVIDERS = {"codex", "claude", "ollama", "auto"}
STATES = {"active", "cancelled", "exhausted", "blocked"}
RUN_OUTCOMES = {"success", "failure"}
ERROR_CLASSIFICATIONS = {"timeout", "provider_error", "policy_stop", "invalid_proposal", "planning_runtime_error"}
NOTIFICATION_EVENTS = {"first_success", "success_changed", "first_failure", "failure_changed", "blocked", "exhausted", "cancelled"}
DIGEST_RE = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
RUN_ID_RE = re.compile(r"^([a-z0-9_-]{1,64})-([0-9]{6})$", re.ASCII)
NOTIFICATION_ID_RE = re.compile(r"^notification-[0-9a-f]{24}$", re.ASCII)
ROOT_FIELDS = {
    "schema_version", "job_id", "objective", "repository", "provider",
    "routing_policy", "schedule", "limits", "notification_policy",
}
REQUIRED_ROOT_FIELDS = ROOT_FIELDS - {"routing_policy"}
SCHEDULE_FIELDS = {"interval_seconds", "max_runs"}
LIMIT_FIELDS = {"timeout_seconds", "max_consecutive_failures"}
NOTIFICATION_FIELDS = {"on_success_change", "on_failure_change", "on_exhausted"}


class BackgroundContractError(ValueError):
    """Malformed input or persisted background data."""


class BackgroundPolicyError(RuntimeError):
    """Unsafe storage, lock, or lifecycle policy boundary."""


class BackgroundRuntimeError(RuntimeError):
    """Bounded planning attempt failed."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def timestamp(value: datetime) -> str:
    if value.tzinfo is None:
        raise BackgroundContractError("Timestamp must be timezone-aware.")
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def parse_timestamp(value: Any) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise BackgroundContractError("Persisted timestamp is invalid.")
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise BackgroundContractError("Persisted timestamp is invalid.") from exc
    if timestamp(parsed) != value:
        raise BackgroundContractError("Persisted timestamp is not canonical.")
    return parsed


def _duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise BackgroundContractError(f"Duplicate JSON field is not allowed: {key}.")
        result[key] = value
    return result


def load_json(path_value: str) -> Any:
    if path_value == "-":
        text = sys.stdin.read()
    else:
        with Path(path_value).open("r", encoding="utf-8") as source:
            text = source.read()
    if not text.strip():
        raise BackgroundContractError("Background job input must not be empty.")
    return json.loads(text, object_pairs_hook=_duplicates)


def _exact_object(value: Any, fields: set[str], context: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != fields:
        raise BackgroundContractError(f"{context} must contain exactly: {', '.join(sorted(fields))}.")
    return value


def _bounded_integer(value: Any, low: int, high: int, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise BackgroundContractError(f"{field} must be an integer from {low} through {high}.")
    return value


def validate_job_spec(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict) or not REQUIRED_ROOT_FIELDS <= set(value) <= ROOT_FIELDS:
        raise BackgroundContractError("Background job has missing or unknown fields.")
    if value["schema_version"] != 1 or isinstance(value["schema_version"], bool):
        raise BackgroundContractError("schema_version must equal 1.")
    job_id = value["job_id"]
    if not isinstance(job_id, str) or JOB_ID_RE.fullmatch(job_id) is None:
        raise BackgroundContractError("job_id must contain 1-64 lowercase ASCII letters, digits, hyphens, or underscores.")
    if job_id.strip(".") == "":
        raise BackgroundContractError("job_id is unsafe.")
    provider = value["provider"]
    if not isinstance(provider, str) or provider not in PROVIDERS:
        raise BackgroundContractError("provider must be codex, claude, ollama, or auto.")
    agent_request: dict[str, Any] = {
        "objective": value["objective"], "repository": value["repository"], "provider": provider,
    }
    if "routing_policy" in value:
        agent_request["routing_policy"] = value["routing_policy"]
    # Reuse the canonical agent request validator exactly, without provider activity.
    validated_request = _validate_agent_request_object(agent_request)
    repository_text = validated_request["repository"]
    repository = Path(repository_text)
    if not repository.is_absolute() or repository.resolve() != repository or not repository.is_dir():
        raise BackgroundContractError("repository must be an existing absolute canonical directory.")
    schedule = _exact_object(value["schedule"], SCHEDULE_FIELDS, "schedule")
    limits = _exact_object(value["limits"], LIMIT_FIELDS, "limits")
    notification = _exact_object(value["notification_policy"], NOTIFICATION_FIELDS, "notification_policy")
    if any(not isinstance(notification[field], bool) for field in NOTIFICATION_FIELDS):
        raise BackgroundContractError("notification_policy values must be JSON booleans.")
    result = {
        "schema_version": 1,
        "job_id": job_id,
        "objective": validated_request["objective"],
        "repository": str(repository),
        "provider": provider,
        "schedule": {
            "interval_seconds": _bounded_integer(schedule["interval_seconds"], 300, 86400, "interval_seconds"),
            "max_runs": _bounded_integer(schedule["max_runs"], 1, 100, "max_runs"),
        },
        "limits": {
            "timeout_seconds": _bounded_integer(limits["timeout_seconds"], 10, 600, "timeout_seconds"),
            "max_consecutive_failures": _bounded_integer(limits["max_consecutive_failures"], 1, 10, "max_consecutive_failures"),
        },
        "notification_policy": {field: notification[field] for field in sorted(NOTIFICATION_FIELDS)},
    }
    if provider == "auto":
        result["routing_policy"] = validated_request["routing_policy"]
    return result


def _validate_agent_request_object(value: dict[str, Any]) -> dict[str, Any]:
    """Use canonical validation without a second schema or file transport."""
    try:
        return validate_agent_request(value)
    except WorkflowContractError as exc:
        raise BackgroundContractError(str(exc)) from exc


def canonical_bytes(value: Any) -> bytes:
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False) + "\n").encode()


def digest(value: Any) -> str:
    return hashlib.sha256(canonical_bytes(value).rstrip(b"\n")).hexdigest()


class BackgroundStore:
    def __init__(self, repository: Path) -> None:
        self.repository = repository.resolve()
        self.root = self.repository / ".workbench" / "background"

    def ensure(self, *, create: bool = False) -> None:
        current = self.repository
        for part in (".workbench", "background"):
            current = current / part
            if current.is_symlink():
                raise BackgroundPolicyError(f"Unsafe symlink in background storage: {current}.")
        if create:
            for name in ("jobs", "runs", "notifications", "locks"):
                path = self.root / name
                if path.is_symlink():
                    raise BackgroundPolicyError(f"Unsafe symlink in background storage: {path}.")
                path.mkdir(parents=True, exist_ok=True)
        if self.root.exists() and self.root.resolve() != self.root:
            raise BackgroundPolicyError("Background storage escapes its fixed boundary.")

    def path(self, kind: str, name: str) -> Path:
        if kind not in {"jobs", "runs", "notifications", "locks"} or STORAGE_ID_RE.fullmatch(name) is None:
            raise BackgroundPolicyError("Unsafe background storage identifier.")
        self.ensure(create=True)
        parent = self.root / kind
        if parent.is_symlink() or parent.resolve() != parent:
            raise BackgroundPolicyError("Background storage path is unsafe.")
        suffix = ".lock" if kind == "locks" else ".json"
        return parent / f"{name}{suffix}"

    def write_new(self, path: Path, value: dict[str, Any]) -> None:
        if path.exists() or path.is_symlink():
            raise BackgroundContractError(f"Background record already exists: {path.name}.")
        self._atomic(path, value, replace=False)

    def write(self, path: Path, value: dict[str, Any]) -> None:
        self._atomic(path, value, replace=True)

    def _atomic(self, path: Path, value: dict[str, Any], *, replace: bool) -> None:
        temporary = path.with_name(f".{path.name}.tmp-{os.getpid()}")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            descriptor = os.open(temporary, flags, 0o600)
            with os.fdopen(descriptor, "wb") as output:
                output.write(canonical_bytes(value)); output.flush(); os.fsync(output.fileno())
            if not replace and (path.exists() or path.is_symlink()):
                raise BackgroundContractError(f"Background record already exists: {path.name}.")
            os.replace(temporary, path)
        finally:
            if temporary.exists():
                temporary.unlink()

    def read(self, path: Path) -> dict[str, Any]:
        if path.is_symlink() or not path.is_file():
            raise BackgroundContractError(f"Background record is missing or unsafe: {path.name}.")
        try:
            value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_duplicates)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise BackgroundContractError(f"Background record is corrupted: {path.name}.") from exc
        if not isinstance(value, dict):
            raise BackgroundContractError(f"Background record is corrupted: {path.name}.")
        return value

    def records(self, kind: str) -> list[dict[str, Any]]:
        validators = {
            "jobs": validate_job_record,
            "runs": validate_run_record,
            "notifications": validate_notification_record,
        }
        if kind not in validators:
            raise BackgroundPolicyError("Unsafe background record kind.")
        self.ensure(create=True)
        directory = self.root / kind
        if directory.is_symlink():
            raise BackgroundPolicyError("Background record directory is unsafe.")
        result = []
        for path in sorted(directory.iterdir(), key=lambda item: item.name):
            if path.name.startswith("."):
                raise BackgroundContractError(f"Unexpected background record: {path.name}.")
            if path.suffix != ".json" or path.is_symlink():
                raise BackgroundContractError(f"Unexpected background record: {path.name}.")
            result.append(validators[kind](self.read(path)))
        if kind == "notifications":
            event_order = {"first_success": 0, "success_changed": 0, "first_failure": 0, "failure_changed": 0, "blocked": 1, "exhausted": 2, "cancelled": 3}
            result.sort(key=lambda item: (item.get("timestamp", ""), event_order.get(item.get("event_type"), 9), item.get("notification_id", "")))
        return result

    @contextmanager
    def lock(self, job_id: str) -> Iterator[None]:
        path = self.path("locks", job_id)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        try:
            descriptor = os.open(path, flags, 0o600)
        except FileExistsError as exc:
            raise BackgroundPolicyError(f"Background job lock is contended: {job_id}.") from exc
        os.close(descriptor)
        try:
            yield
        finally:
            if path.is_symlink():
                raise BackgroundPolicyError("Background lock became unsafe.")
            path.unlink(missing_ok=True)


def validate_job_record(value: dict[str, Any]) -> dict[str, Any]:
    expected = {"schema_version", "record_type", "spec", "state", "created_at", "next_due_at", "run_count", "consecutive_failures", "last_success_digest", "last_error_classification"}
    _exact_object(value, expected, "Persisted job")
    if isinstance(value["schema_version"], bool) or value["schema_version"] != 1 or value["record_type"] != "background_job":
        raise BackgroundContractError("Persisted job identity is invalid.")
    value["spec"] = validate_job_spec(value["spec"])
    if not isinstance(value["state"], str) or value["state"] not in STATES:
        raise BackgroundContractError("Persisted job state is invalid.")
    parse_timestamp(value["created_at"]); parse_timestamp(value["next_due_at"])
    for field in ("run_count", "consecutive_failures"):
        if isinstance(value[field], bool) or not isinstance(value[field], int) or value[field] < 0:
            raise BackgroundContractError(f"Persisted {field} is invalid.")
    if value["last_success_digest"] is not None and (
        not isinstance(value["last_success_digest"], str) or DIGEST_RE.fullmatch(value["last_success_digest"]) is None
    ):
        raise BackgroundContractError("Persisted last_success_digest is invalid.")
    if value["last_error_classification"] is not None and (
        not isinstance(value["last_error_classification"], str) or value["last_error_classification"] not in ERROR_CLASSIFICATIONS
    ):
        raise BackgroundContractError("Persisted last_error_classification is invalid.")
    return value


def _validate_identity(value: Any, expected_type: str, context: str) -> None:
    if isinstance(value.get("schema_version"), bool) or value.get("schema_version") != 1 or value.get("record_type") != expected_type:
        raise BackgroundContractError(f"{context} identity is invalid.")


def _validate_job_id(value: Any, context: str) -> str:
    if not isinstance(value, str) or JOB_ID_RE.fullmatch(value) is None:
        raise BackgroundContractError(f"{context} job_id is invalid.")
    return value


def _validate_run_id(value: Any, job_id: str, context: str) -> str:
    match = RUN_ID_RE.fullmatch(value) if isinstance(value, str) else None
    if match is None or match.group(1) != job_id or int(match.group(2)) < 1:
        raise BackgroundContractError(f"{context} run_id is invalid.")
    return value


def _validate_provider(value: Any, context: str) -> None:
    if value is not None and (not isinstance(value, str) or value not in PROVIDERS - {"auto"}):
        raise BackgroundContractError(f"{context} provider_selected is invalid.")


def validate_run_record(value: dict[str, Any]) -> dict[str, Any]:
    expected = {"schema_version", "record_type", "run_id", "job_id", "attempted_at", "provider_selected", "outcome", "proposal_digest", "proposal", "error_classification"}
    _exact_object(value, expected, "Persisted run")
    _validate_identity(value, "background_run", "Persisted run")
    job_id = _validate_job_id(value["job_id"], "Persisted run")
    _validate_run_id(value["run_id"], job_id, "Persisted run")
    parse_timestamp(value["attempted_at"])
    _validate_provider(value["provider_selected"], "Persisted run")
    if not isinstance(value["outcome"], str) or value["outcome"] not in RUN_OUTCOMES:
        raise BackgroundContractError("Persisted run outcome is invalid.")
    if value["outcome"] == "success":
        if not isinstance(value["proposal"], dict):
            raise BackgroundContractError("Successful persisted run proposal is invalid.")
        if isinstance(value["proposal"].get("schema_version"), bool):
            raise BackgroundContractError("Successful persisted run proposal is invalid.")
        try:
            validate_workflow(value["proposal"])
        except (WorkflowContractError, TaskSpecContractError) as exc:
            raise BackgroundContractError("Successful persisted run proposal is invalid.") from exc
        if not isinstance(value["proposal_digest"], str) or DIGEST_RE.fullmatch(value["proposal_digest"]) is None or value["proposal_digest"] != digest(value["proposal"]):
            raise BackgroundContractError("Successful persisted run proposal_digest is invalid.")
        if value["error_classification"] is not None:
            raise BackgroundContractError("Successful persisted run error_classification is invalid.")
    elif value["proposal"] is not None or value["proposal_digest"] is not None or not isinstance(value["error_classification"], str) or value["error_classification"] not in ERROR_CLASSIFICATIONS:
        raise BackgroundContractError("Failed persisted run metadata is invalid.")
    return value


def validate_notification_record(value: dict[str, Any]) -> dict[str, Any]:
    expected = {"schema_version", "record_type", "notification_id", "job_id", "run_id", "event_type", "state", "timestamp", "provider_selected", "result_digest", "error_classification", "summary"}
    _exact_object(value, expected, "Persisted notification")
    _validate_identity(value, "background_notification", "Persisted notification")
    if not isinstance(value["notification_id"], str) or NOTIFICATION_ID_RE.fullmatch(value["notification_id"]) is None:
        raise BackgroundContractError("Persisted notification_id is invalid.")
    job_id = _validate_job_id(value["job_id"], "Persisted notification")
    if not isinstance(value["event_type"], str) or value["event_type"] not in NOTIFICATION_EVENTS:
        raise BackgroundContractError("Persisted notification event_type is invalid.")
    if not isinstance(value["state"], str) or value["state"] not in STATES:
        raise BackgroundContractError("Persisted notification state is invalid.")
    parse_timestamp(value["timestamp"])
    if value["run_id"] is not None:
        _validate_run_id(value["run_id"], job_id, "Persisted notification")
    identity = {"job_id": job_id, "run_id": value["run_id"], "event": value["event_type"], "timestamp": value["timestamp"]}
    if value["notification_id"] != f"notification-{digest(identity)[:24]}":
        raise BackgroundContractError("Persisted notification_id is invalid.")
    _validate_provider(value["provider_selected"], "Persisted notification")
    expected_summary = f"Background job {job_id}: {value['event_type'].replace('_', ' ')}."
    if value["summary"] != expected_summary:
        raise BackgroundContractError("Persisted notification summary is invalid.")
    success_event = value["event_type"] in {"first_success", "success_changed"}
    failure_event = value["event_type"] in {"first_failure", "failure_changed", "blocked"}
    if success_event:
        valid = value["state"] == "active" and value["run_id"] is not None and isinstance(value["result_digest"], str) and DIGEST_RE.fullmatch(value["result_digest"]) is not None and value["error_classification"] is None
    elif failure_event:
        valid = value["state"] == ("blocked" if value["event_type"] == "blocked" else "active") and value["run_id"] is not None and value["result_digest"] is None and isinstance(value["error_classification"], str) and value["error_classification"] in ERROR_CLASSIFICATIONS
    elif value["event_type"] == "exhausted":
        digest_valid = value["result_digest"] is None or isinstance(value["result_digest"], str) and DIGEST_RE.fullmatch(value["result_digest"]) is not None
        error_valid = value["error_classification"] is None or isinstance(value["error_classification"], str) and value["error_classification"] in ERROR_CLASSIFICATIONS
        valid = value["state"] == "exhausted" and value["run_id"] is not None and digest_valid and error_valid and ((value["result_digest"] is None) != (value["error_classification"] is None))
    else:
        valid = value["state"] == "cancelled" and all(value[field] is None for field in ("run_id", "provider_selected", "result_digest", "error_classification"))
    if not valid:
        raise BackgroundContractError("Persisted notification event metadata is invalid.")
    return value


def create_job(spec_value: Any, *, now: datetime | None = None) -> dict[str, Any]:
    spec = validate_job_spec(spec_value)
    store = BackgroundStore(Path(spec["repository"]))
    created = now or utc_now()
    record = {
        "schema_version": 1, "record_type": "background_job", "spec": spec, "state": "active",
        "created_at": timestamp(created),
        "next_due_at": timestamp(created + timedelta(seconds=spec["schedule"]["interval_seconds"])),
        "run_count": 0, "consecutive_failures": 0,
        "last_success_digest": None, "last_error_classification": None,
    }
    store.write_new(store.path("jobs", spec["job_id"]), record)
    return record


def _jobs(store: BackgroundStore) -> list[dict[str, Any]]:
    jobs = [validate_job_record(item) for item in store.records("jobs")]
    ids = [item["spec"]["job_id"] for item in jobs]
    if len(ids) != len(set(ids)):
        raise BackgroundContractError("Duplicate persisted job identifiers.")
    return sorted(jobs, key=lambda item: item["spec"]["job_id"])


def show_job(store: BackgroundStore, job_id: str) -> dict[str, Any]:
    if not isinstance(job_id, str) or JOB_ID_RE.fullmatch(job_id) is None:
        raise BackgroundContractError("Unsafe job ID.")
    return validate_job_record(store.read(store.path("jobs", job_id)))


def _notification(store: BackgroundStore, job: dict[str, Any], event: str, when: datetime, *, run_id: str | None = None, provider: str | None = None, result_digest: str | None = None, error: str | None = None) -> dict[str, Any]:
    job_id = job["spec"]["job_id"]
    identity = {"job_id": job_id, "run_id": run_id, "event": event, "timestamp": timestamp(when)}
    notification_id = f"notification-{digest(identity)[:24]}"
    summary = f"Background job {job_id}: {event.replace('_', ' ')}."
    value = {
        "schema_version": 1, "record_type": "background_notification",
        "notification_id": notification_id, "job_id": job_id, "run_id": run_id,
        "event_type": event, "state": job["state"], "timestamp": timestamp(when),
        "provider_selected": provider, "result_digest": result_digest,
        "error_classification": error, "summary": summary,
    }
    store.write_new(store.path("notifications", notification_id), value)
    return value


class _TimedOut(Exception):
    pass


@contextmanager
def _timeout(seconds: int) -> Iterator[None]:
    if not hasattr(signal, "SIGALRM"):
        yield; return
    def handler(_signum: int, _frame: Any) -> None:
        raise _TimedOut()
    old = signal.signal(signal.SIGALRM, handler)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def _classification(exc: Exception) -> str:
    if isinstance(exc, _TimedOut): return "timeout"
    if isinstance(exc, ProviderGatewayError): return "provider_error"
    if isinstance(exc, RepositoryBaselineError): return "policy_stop"
    if isinstance(exc, (WorkflowContractError, TaskSpecContractError, json.JSONDecodeError)): return "invalid_proposal"
    return "planning_runtime_error"


def tick(store: BackgroundStore, *, max_jobs: int = 10, now: datetime | None = None, planner: Callable[..., dict[str, Any]] = plan_agent_request) -> tuple[dict[str, Any], int]:
    _bounded_integer(max_jobs, 1, 10, "max_jobs")
    scheduled = now or utc_now()
    active = [job for job in _jobs(store) if job["state"] == "active"]
    due = [job for job in active if parse_timestamp(job["next_due_at"]) <= scheduled]
    selected = due[:max_jobs]
    summary = {"schema_version": 1, "record_type": "background_tick_summary", "tick_at": timestamp(scheduled), "considered_jobs": len(active), "due_jobs": len(due), "attempted_jobs": 0, "succeeded": 0, "failed": 0, "blocked": 0, "exhausted": 0, "notifications_created": 0}
    for listed_job in selected:
        job_id = listed_job["spec"]["job_id"]
        with store.lock(job_id):
            job = show_job(store, job_id)
            if job["state"] != "active" or parse_timestamp(job["next_due_at"]) > scheduled:
                continue
            spec = job["spec"]
            run_number = job["run_count"] + 1
            run_id = f"{job_id}-{run_number:06d}"
            request = {"objective": spec["objective"], "repository": spec["repository"], "provider": spec["provider"], "constraints": []}
            if spec["provider"] == "auto": request["routing_policy"] = spec["routing_policy"]
            summary["attempted_jobs"] += 1
            job["run_count"] = run_number
            job["next_due_at"] = timestamp(scheduled + timedelta(seconds=spec["schedule"]["interval_seconds"]))
            workflow: dict[str, Any] | None = None
            error: str | None = None
            try:
                with _timeout(spec["limits"]["timeout_seconds"]):
                    workflow = planner(request)
            except Exception as exc:
                error = _classification(exc)
            provider = None if request["provider"] == "auto" else request["provider"]
            run = {"schema_version": 1, "record_type": "background_run", "run_id": run_id, "job_id": job_id, "attempted_at": timestamp(scheduled), "provider_selected": provider, "outcome": "success" if error is None else "failure", "proposal_digest": digest(workflow) if workflow is not None else None, "proposal": workflow, "error_classification": error}
            store.write_new(store.path("runs", run_id), run)
            before_notifications = len(store.records("notifications"))
            if error is None:
                result_digest = run["proposal_digest"]
                first = job["last_success_digest"] is None
                changed = not first and job["last_success_digest"] != result_digest
                job["consecutive_failures"] = 0
                job["last_success_digest"] = result_digest
                summary["succeeded"] += 1
                if first or (changed and spec["notification_policy"]["on_success_change"]):
                    _notification(store, job, "first_success" if first else "success_changed", scheduled, run_id=run_id, provider=provider, result_digest=result_digest)
            else:
                first = job["last_error_classification"] is None
                changed = not first and job["last_error_classification"] != error
                job["consecutive_failures"] += 1
                job["last_error_classification"] = error
                summary["failed"] += 1
                if first or (changed and spec["notification_policy"]["on_failure_change"]):
                    _notification(store, job, "first_failure" if first else "failure_changed", scheduled, run_id=run_id, provider=provider, error=error)
                if job["consecutive_failures"] >= spec["limits"]["max_consecutive_failures"]:
                    job["state"] = "blocked"; summary["blocked"] += 1
                    _notification(store, job, "blocked", scheduled, run_id=run_id, provider=provider, error=error)
            if job["run_count"] >= spec["schedule"]["max_runs"] and job["state"] in {"active", "blocked"}:
                job["state"] = "exhausted"; summary["exhausted"] += 1
                if spec["notification_policy"]["on_exhausted"]:
                    _notification(store, job, "exhausted", scheduled, run_id=run_id, provider=provider, result_digest=run["proposal_digest"], error=error)
            store.write(store.path("jobs", job_id), job)
            summary["notifications_created"] += len(store.records("notifications")) - before_notifications
    return summary, (EXIT_EXECUTION_ERROR if summary["failed"] else 0)


def cancel_job(store: BackgroundStore, job_id: str, *, now: datetime | None = None) -> dict[str, Any]:
    with store.lock(job_id):
        job = show_job(store, job_id)
        changed = job["state"] in {"active", "blocked"}
        if changed:
            job["state"] = "cancelled"
            store.write(store.path("jobs", job_id), job)
            _notification(store, job, "cancelled", now or utc_now())
        return {"schema_version": 1, "record_type": "background_cancel_result", "job_id": job_id, "state": job["state"], "changed": changed}


def _human(value: Any) -> str:
    if isinstance(value, list):
        return "\n".join(f"{item.get('spec', item).get('job_id', item.get('notification_id', 'record'))}: {item.get('state', item.get('event_type', ''))}" for item in value) or "No records."
    if value.get("record_type") == "background_tick_summary":
        return " ".join(f"{key}={value[key]}" for key in ("considered_jobs", "due_jobs", "attempted_jobs", "succeeded", "failed", "blocked", "exhausted", "notifications_created"))
    return json.dumps(value, sort_keys=True, indent=2)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ai background")
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create"); create.add_argument("json_input")
    listing = sub.add_parser("list"); listing.add_argument("--json", action="store_true")
    show = sub.add_parser("show"); show.add_argument("job_id"); show.add_argument("--json", action="store_true")
    tick_parser = sub.add_parser("tick"); tick_parser.add_argument("--max-jobs", type=int, default=10)
    cancel = sub.add_parser("cancel"); cancel.add_argument("job_id")
    notifications = sub.add_parser("notifications"); notifications.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.command == "create": result = create_job(load_json(args.json_input)); json_output = True
        else:
            store = BackgroundStore(Path.cwd())
            if args.command == "list": result = _jobs(store); json_output = args.json
            elif args.command == "show": result = show_job(store, args.job_id); json_output = args.json
            elif args.command == "tick": result, exit_code = tick(store, max_jobs=args.max_jobs); print(_human(result)); return exit_code
            elif args.command == "cancel": result = cancel_job(store, args.job_id); json_output = True
            else: result = store.records("notifications"); json_output = args.json
        print(json.dumps(result, sort_keys=True, separators=(",", ":")) if json_output else _human(result))
        return 0
    except (OSError, UnicodeError, json.JSONDecodeError, BackgroundContractError) as exc:
        print(json.dumps({"error_category": "invalid_input", "message": str(exc)}, sort_keys=True, separators=(",", ":")), file=sys.stderr); return EXIT_INVALID_INPUT
    except BackgroundPolicyError as exc:
        print(json.dumps({"error_category": "policy_stop", "message": str(exc)}, sort_keys=True, separators=(",", ":")), file=sys.stderr); return EXIT_POLICY_STOP
    except BackgroundRuntimeError as exc:
        print(json.dumps({"error_category": "runtime_error", "message": str(exc)}, sort_keys=True, separators=(",", ":")), file=sys.stderr); return EXIT_EXECUTION_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
