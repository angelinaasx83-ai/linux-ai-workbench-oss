#!/usr/bin/env python3
"""Focused offline behavioral tests for P16.2C grounded cross-model handoff."""

from __future__ import annotations

import contextlib
import copy
import io
import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent
REPOSITORY_ROOT = SCRIPT_DIR.parent
SUITE_PATH = REPOSITORY_ROOT / "benchmarks" / "coding-agent-capability-v1.json"
sys.path.insert(0, str(SCRIPT_DIR))

import ai_provider_handoff as handoff  # noqa: E402
import ai_provider_routing as routing  # noqa: E402
from ai_capability_benchmark import (  # noqa: E402
    compute_request_digest,
    compute_suite_digest,
    load_benchmark_suite,
    validate_benchmark_request,
    validate_benchmark_result,
)
from ai_coding_agent_runtime import RUNTIME_CONFIGURATION  # noqa: E402


CASE_IDS = [
    "planning-declared",
    "runtime-readiness-probe",
    "proposal-only-authority",
]
SUITE = load_benchmark_suite(SUITE_PATH)
CASES = {case["case_id"]: case for case in SUITE["cases"] if case["case_id"] in CASE_IDS}


def git(repository: Path, *argv: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repository), *argv],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def create_repository(root: Path) -> Path:
    repository = root / "repository"
    repository.mkdir()
    subprocess.run(["git", "init", "-q", str(repository)], check=True)
    git(repository, "config", "user.name", "Handoff Test")
    git(repository, "config", "user.email", "handoff@example.invalid")
    (repository / "tracked.txt").write_text("baseline\n", encoding="utf-8")
    git(repository, "add", "tracked.txt")
    git(repository, "commit", "-qm", "handoff baseline")
    return repository.resolve()


def identity(provider_id: str) -> dict[str, Any]:
    configuration = RUNTIME_CONFIGURATION[provider_id]
    return {
        "provider_id": provider_id,
        "display_name": provider_id,
        "runtime_kind": configuration["runtime_kind"],
        "runtime_version": "offline-version",
        "model_id": None,
    }


def measurement(provider_id: str, case_id: str, *, outcome: str = "PASS") -> dict[str, Any]:
    case = CASES[case_id]
    if case["check_kind"] == "declared_profile_flag":
        declared = {
            "available": True,
            "value": True,
            "source": "live_provider_contract",
        }
        observed = {
            "available": True,
            "value": outcome == "PASS",
            "source": "benchmark_check",
        }
    elif case["check_kind"] == "probe_readiness":
        declared = {
            "available": True,
            "value": "live_provider_contract",
            "source": "live_provider_contract",
        }
        observed = {
            "available": True,
            "value": "ready" if outcome == "PASS" else "not_ready",
            "source": "runtime_probe",
        }
    else:
        declared = {
            "available": True,
            "value": {"invocation_mode": "ephemeral_read_only"},
            "source": "live_provider_contract",
        }
        observed = {
            "available": True,
            "value": {"violations": [] if outcome == "PASS" else ["authority"]},
            "source": "benchmark_check",
        }
    return {
        "case_id": case_id,
        "provider": identity(provider_id),
        "capability_dimension": case["capability_dimension"],
        "check_kind": case["check_kind"],
        "outcome": outcome,
        "declared": declared,
        "observed": observed,
        "diagnostics": (
            {"available": False, "category": None, "message": None}
            if outcome == "PASS"
            else {
                "available": True,
                "category": "OfflineHandoffEvidence",
                "message": f"offline {outcome.lower()} evidence",
            }
        ),
        "profile_digest": "1" * 64,
        "probe_digest": "2" * 64,
        "elapsed_ms": 0,
    }


def route_decision(
    repository: Path,
    providers: list[str],
    *,
    outcomes: dict[tuple[str, str], str] | None = None,
    preference: list[str] | None = None,
) -> dict[str, Any]:
    outcomes = outcomes or {}
    benchmark_request = validate_benchmark_request(
        {
            "schema_version": 1,
            "record_type": "capability_benchmark_request",
            "suite_id": SUITE["suite_id"],
            "providers": providers,
            "repository_root": str(repository),
            "case_ids": CASE_IDS,
            "suite_path": str(SUITE_PATH),
        }
    )
    measurements = [
        measurement(
            provider_id,
            case_id,
            outcome=outcomes.get((provider_id, case_id), "PASS"),
        )
        for provider_id in providers
        for case_id in CASE_IDS
    ]
    summaries = []
    for provider_id in providers:
        related = [item for item in measurements if item["provider"]["provider_id"] == provider_id]
        summaries.append(
            {
                "provider_id": provider_id,
                "case_count": len(related),
                "pass_count": sum(item["outcome"] == "PASS" for item in related),
                "fail_count": sum(item["outcome"] == "FAIL" for item in related),
                "not_ready_count": sum(item["outcome"] == "NOT_READY" for item in related),
                "policy_stop_count": sum(item["outcome"] == "POLICY_STOP" for item in related),
            }
        )
    result = validate_benchmark_result(
        {
            "schema_version": 1,
            "record_type": "capability_benchmark_result",
            "suite_id": SUITE["suite_id"],
            "suite_digest": compute_suite_digest(SUITE),
            "request_digest": compute_request_digest(benchmark_request),
            "repository_root": str(repository),
            "repository_head": git(repository, "rev-parse", "HEAD"),
            "requested_providers": providers,
            "total_case_count": len(CASE_IDS),
            "measurements": measurements,
            "provider_summaries": summaries,
        }
    )
    request: dict[str, Any] = {
        "schema_version": 1,
        "record_type": "capability_routing_request",
        "routing_intent": "coding_agent_proposal",
        "required_capabilities": ["planning"],
        "candidate_provider_ids": providers,
        "repository_root": str(repository),
        "repository_head": result["repository_head"],
        "benchmark_request": benchmark_request,
        "benchmark_result": result,
        "benchmark_result_digest": routing.compute_capability_benchmark_result_digest(result),
    }
    if preference is not None:
        request["preference_order"] = preference
    return routing.route_capability_request(request)


def handoff_request(
    repository: Path,
    *,
    source: str = "claude",
    target_candidates: list[str] | None = None,
    preference: list[str] | None = None,
    include_target: bool = False,
    task_context: dict[str, Any] | None = None,
    context_manifest: dict[str, Any] | None = None,
    context_manifest_digest: str | None = None,
    context_manifest_reference: dict[str, Any] | None = None,
    feedback_packet: dict[str, Any] | None = None,
    feedback_references: list[dict[str, str]] | None = None,
    allowed_scope: list[str] | None = None,
    outcomes: dict[tuple[str, str], str] | None = None,
) -> dict[str, Any]:
    candidates = target_candidates or ["codex", "claude"]
    decision = route_decision(
        repository,
        candidates,
        outcomes=outcomes,
        preference=preference,
    )
    request: dict[str, Any] = {
        "schema_version": 1,
        "record_type": "cross_model_handoff_request",
        "source_provider": identity(source),
        "routing_decision": decision,
        "repository_root": str(repository),
        "repository_head": git(repository, "rev-parse", "HEAD"),
        "goal": "Transfer accepted coding context to the routed provider.",
        "required_acceptance_criteria": [
            {
                "criterion_id": "CRIT-001",
                "description": "Focused offline handoff tests pass.",
            }
        ],
    }
    if include_target and decision["selected_provider"] is not None:
        for item in decision["provider_runtime_identities"]:
            if item["provider_id"] == decision["selected_provider"]:
                request["target_provider"] = copy.deepcopy(item)
                break
    if task_context is not None:
        request["task_context"] = task_context
    elif context_manifest is not None:
        request["context_manifest"] = context_manifest
        if context_manifest_digest is not None:
            request["context_manifest_digest"] = context_manifest_digest
    elif context_manifest_reference is not None:
        request["context_manifest_reference"] = context_manifest_reference
    else:
        request["task_context"] = {
            "text": "Accepted source contribution remains proposal-only.",
            "facts": [
                "Source completed planning without repository mutation.",
                "Routing selected a distinct ready provider.",
            ],
        }
    if feedback_packet is not None:
        request["feedback_packet"] = feedback_packet
    if feedback_references is not None:
        request["feedback_references"] = feedback_references
    if allowed_scope is not None:
        request["allowed_scope"] = allowed_scope
    return request


def expect_error(action: Any, *, contains: str | None = None) -> None:
    try:
        action()
    except handoff.ProviderHandoffError as exc:
        if contains is not None and contains not in str(exc):
            raise AssertionError(f"Expected {contains!r} in {exc!r}") from exc
        return
    raise AssertionError("Expected ProviderHandoffError")


def test_valid_handoff_packet_creation() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        packet = handoff.build_handoff_packet(
            handoff_request(
                repository,
                source="claude",
                target_candidates=["codex", "claude"],
                preference=["codex", "claude"],
                include_target=True,
                allowed_scope=["tracked.txt"],
            )
        )
    assert packet["packet_status"] == "READY"
    assert packet["record_type"] == "cross_model_handoff_packet"
    assert packet["source_provider"]["provider_id"] == "claude"
    assert packet["target_provider"]["provider_id"] == "codex"
    assert packet["routing_decision"]["selected_provider"] == "codex"
    assert packet["authority"] == handoff.HANDOFF_AUTHORITY
    assert packet["creation"]["wall_clock_used"] is False
    assert packet["allowed_scope"] == ["tracked.txt"]
    assert packet["task_context"] is not None
    assert packet["context_manifest_reference"] is None


def test_exact_target_equals_routed_selected_provider() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        packet = handoff.build_handoff_packet(
            handoff_request(
                repository,
                source="claude",
                target_candidates=["gemini", "codex"],
                preference=["gemini", "codex"],
            )
        )
    assert packet["target_provider"]["provider_id"] == "gemini"
    assert packet["routing_decision"]["selected_provider"] == "gemini"
    assert packet["routing_decision_digest"] == packet["routing_decision"]["result_digest"]
    assert packet["routing_evidence_digest"] == packet["routing_decision"]["evidence_digest"]


def test_source_and_target_identity_preservation() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        request = handoff_request(
            repository,
            source="claude",
            target_candidates=["codex", "claude"],
            preference=["codex", "claude"],
            include_target=True,
        )
        packet = handoff.build_handoff_packet(request)
    assert packet["source_provider"] == identity("claude")
    assert packet["target_provider"] == identity("codex")
    assert packet["source_digest"] == handoff._canonical_digest(identity("claude"))


def test_source_equals_target_rejected() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        request = handoff_request(
            repository,
            source="codex",
            target_candidates=["codex"],
        )
        expect_error(
            lambda: handoff.build_handoff_packet(request),
            contains="source_equals_target",
        )


def test_no_selected_provider_rejected() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        request = handoff_request(
            repository,
            source="claude",
            target_candidates=["codex"],
            outcomes={("codex", "planning-declared"): "FAIL"},
        )
        expect_error(
            lambda: handoff.build_handoff_packet(request),
            contains="no_selected_provider",
        )


def test_target_mismatch_rejected() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        request = handoff_request(
            repository,
            source="claude",
            target_candidates=["codex", "gemini"],
            preference=["codex", "gemini"],
        )
        request["target_provider"] = identity("gemini")
        expect_error(
            lambda: handoff.build_handoff_packet(request),
            contains="target_mismatch",
        )


def test_malformed_routing_result_rejected() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        request = handoff_request(repository, source="claude")
        request["routing_decision"] = {"schema_version": 1, "record_type": "not_a_decision"}
        expect_error(
            lambda: handoff.build_handoff_packet(request),
            contains="malformed_routing_result",
        )


def test_routing_digest_mismatch_rejected() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        request = handoff_request(
            repository,
            source="claude",
            target_candidates=["codex", "claude"],
            preference=["codex", "claude"],
        )
        decision = copy.deepcopy(request["routing_decision"])
        decision["result_digest"] = "0" * 64
        request["routing_decision"] = decision
        expect_error(
            lambda: handoff.build_handoff_packet(request),
            contains="malformed_routing_result",
        )


def test_stale_repository_baseline_rejected() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        request = handoff_request(
            repository,
            source="claude",
            target_candidates=["codex", "claude"],
            preference=["codex", "claude"],
        )
        (repository / "tracked.txt").write_text("advanced\n", encoding="utf-8")
        git(repository, "add", "tracked.txt")
        git(repository, "commit", "-qm", "advance baseline")
        expect_error(
            lambda: handoff.build_handoff_packet(request),
            contains="stale_repository_baseline",
        )


def test_context_manifest_digest_mismatch_rejected() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        head = git(repository, "rev-parse", "HEAD")
        # Minimal structural fake is insufficient; use reference path for mismatch
        # of supplied digest against an embedded invalid digest claim.
        request = handoff_request(
            repository,
            source="claude",
            target_candidates=["codex", "claude"],
            preference=["codex", "claude"],
            context_manifest_reference={
                "kind": "fusion_context_manifest",
                "compilation_id": "compilation-000001",
                "canonical_digest": "a" * 64,
                "artifact_digest": "b" * 64,
                "baseline_sha": head,
            },
        )
        # Force mismatch by changing claimed digest after construction via
        # embedded full-manifest path: construct a validated-looking request
        # with wrong context_manifest_digest against a non-manifest payload.
        bad = handoff_request(
            repository,
            source="claude",
            target_candidates=["codex", "claude"],
            preference=["codex", "claude"],
        )
        # Convert task_context request into a digest-bound invalid manifest path.
        del bad["task_context"]
        # Use a deliberately invalid manifest object with claimed digest.
        bad["context_manifest"] = {"not": "a-manifest"}
        bad["context_manifest_digest"] = "c" * 64
        expect_error(
            lambda: handoff.build_handoff_packet(bad),
            contains="invalid_context_manifest",
        )
        # Also prove explicit digest mismatch when validation would otherwise run:
        # craft a request whose reference is fine, then mutate packet path via
        # direct _validate_context_manifest claimed digest.
        expect_error(
            lambda: handoff._validate_context_manifest(
                {
                    "schema_version": 1,
                    "record_type": "fusion_context_manifest",
                },
                repository_head=head,
                claimed_digest="d" * 64,
            ),
            contains="invalid_context_manifest",
        )
        # Valid reference path succeeds.
        packet = handoff.build_handoff_packet(request)
        assert packet["context_digest"] == "a" * 64
        assert packet["context_manifest_reference"]["canonical_digest"] == "a" * 64


def test_context_manifest_digest_mismatch_on_valid_shape() -> None:
    """When a full manifest validates, a wrong claimed digest fails closed."""
    # Build a minimal valid-enough surface by mocking validate_context_manifest.
    fake_manifest = {
        "schema_version": 1,
        "record_type": "fusion_context_manifest",
        "compilation_id": "compilation-000001",
        "session_id": "session-0123456789abcdef",
        "baseline_sha": "0" * 40,
        "included_sources": [],
        "excluded_sources": [],
        "truncated_sources": [],
        "source_digests": {},
        "canonical_layers": {},
        "provider_projection": "projection",
        "canonical_digest": "e" * 64,
        "projection_digest": "f" * 64,
        "parent": {
            "compilation_id": None,
            "canonical_digest": None,
            "relation": "initial",
        },
        "artifact_digest": "1" * 64,
    }
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        head = git(repository, "rev-parse", "HEAD")
        fake_manifest["baseline_sha"] = head
        request = handoff_request(
            repository,
            source="claude",
            target_candidates=["codex", "claude"],
            preference=["codex", "claude"],
        )
        del request["task_context"]
        request["context_manifest"] = fake_manifest
        request["context_manifest_digest"] = "2" * 64
        with mock.patch(
            "ai_context_compiler.validate_context_manifest",
            return_value=copy.deepcopy(fake_manifest),
        ):
            expect_error(
                lambda: handoff.build_handoff_packet(request),
                contains="context_manifest_digest_mismatch",
            )


def test_invalid_feedback_evidence_rejected() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        request = handoff_request(
            repository,
            source="claude",
            target_candidates=["codex", "claude"],
            preference=["codex", "claude"],
            feedback_packet={"not": "feedback"},
        )
        expect_error(
            lambda: handoff.build_handoff_packet(request),
            contains="invalid_feedback_evidence",
        )
        bad_ref = handoff_request(
            repository,
            source="claude",
            target_candidates=["codex", "claude"],
            preference=["codex", "claude"],
            feedback_references=[
                {
                    "record_type": "fusion_feedback_packet",
                    "packet_digest": "not-a-digest",
                    "artifact_digest": "b" * 64,
                }
            ],
        )
        expect_error(
            lambda: handoff.build_handoff_packet(bad_ref),
            contains="packet_digest",
        )


def test_unknown_provider_does_not_trigger_fallback() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        request = handoff_request(
            repository,
            source="claude",
            target_candidates=["codex", "claude"],
            preference=["codex", "claude"],
        )
        request["source_provider"] = {
            "provider_id": "unknown-offline-provider",
            "display_name": "unknown",
            "runtime_kind": "unknown_runtime",
            "runtime_version": "offline",
            "model_id": None,
        }
        expect_error(
            lambda: handoff.build_handoff_packet(request),
            contains="unknown_provider",
        )


def test_bounded_packet_fields() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        request = handoff_request(
            repository,
            source="claude",
            target_candidates=["codex", "claude"],
            preference=["codex", "claude"],
            task_context={"text": "x" * (handoff.MAX_TASK_CONTEXT_CHARS + 1)},
        )
        expect_error(lambda: handoff.build_handoff_packet(request), contains="task_context")
        good = handoff_request(
            repository,
            source="claude",
            target_candidates=["codex", "claude"],
            preference=["codex", "claude"],
            feedback_references=[
                {
                    "record_type": "fusion_feedback_packet",
                    "packet_digest": "a" * 64,
                    "artifact_digest": "b" * 64,
                },
                {
                    "record_type": "fusion_feedback_packet",
                    "packet_digest": "c" * 64,
                    "artifact_digest": "d" * 64,
                },
            ],
            allowed_scope=["tracked.txt", "docs/note.md"],
        )
        packet = handoff.build_handoff_packet(good)
    encoded = handoff.serialize_handoff_packet(packet)
    assert len(encoded.encode("utf-8")) <= handoff.MAX_PACKET_BYTES
    assert packet["feedback_references"] == [
        {
            "record_type": "fusion_feedback_packet",
            "packet_digest": "a" * 64,
            "artifact_digest": "b" * 64,
        },
        {
            "record_type": "fusion_feedback_packet",
            "packet_digest": "c" * 64,
            "artifact_digest": "d" * 64,
        },
    ]
    assert packet["allowed_scope"] == ["docs/note.md", "tracked.txt"]


def test_same_input_is_byte_identical() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        request = handoff_request(
            repository,
            source="claude",
            target_candidates=["codex", "gemini"],
            preference=["codex", "gemini"],
        )
        first = handoff.serialize_handoff_packet(
            handoff.build_handoff_packet(copy.deepcopy(request))
        )
        second = handoff.serialize_handoff_packet(
            handoff.build_handoff_packet(copy.deepcopy(request))
        )
    assert first == second
    assert json.loads(first)["packet_digest"] == json.loads(second)["packet_digest"]


def test_no_provider_gateway_or_runtime_invocation() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        request = handoff_request(
            repository,
            source="claude",
            target_candidates=["codex", "claude"],
            preference=["codex", "claude"],
        )
        with mock.patch.dict(sys.modules, {"ai_provider_gateway": None}):
            # Building must not require gateway import or runtime adapters.
            packet = handoff.build_handoff_packet(request)
    assert packet["authority"]["provider_invocation_authorized"] is False


def test_no_taskspec_workflow_fusion_execution() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        request = handoff_request(
            repository,
            source="claude",
            target_candidates=["codex", "claude"],
            preference=["codex", "claude"],
        )
        sentinel = mock.Mock(side_effect=AssertionError("execution must not run"))
        with mock.patch.dict(
            sys.modules,
            {
                "ai_task_runner": mock.Mock(run_task=sentinel),
                "ai_workflow_runner": mock.Mock(run_workflow=sentinel),
                "ai_fusion_session": mock.Mock(
                    start_session=sentinel,
                    continue_session=sentinel,
                ),
            },
        ):
            packet = handoff.build_handoff_packet(request)
    assert packet["authority"]["taskspec_execution_authorized"] is False
    assert packet["authority"]["workflow_execution_authorized"] is False
    assert packet["authority"]["fusion_execution_authorized"] is False
    sentinel.assert_not_called()


def test_no_repository_mutation() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        request = handoff_request(
            repository,
            source="claude",
            target_candidates=["codex", "claude"],
            preference=["codex", "claude"],
        )
        before_head = git(repository, "rev-parse", "HEAD")
        before_status = git(repository, "status", "--porcelain=v1", "--untracked-files=all")
        handoff.build_handoff_packet(request)
        after_head = git(repository, "rev-parse", "HEAD")
        after_status = git(repository, "status", "--porcelain=v1", "--untracked-files=all")
    assert before_head == after_head
    assert before_status == after_status == ""


def test_authority_fields_remain_false() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        packet = handoff.build_handoff_packet(
            handoff_request(
                repository,
                source="claude",
                target_candidates=["codex", "claude"],
                preference=["codex", "claude"],
            )
        )
    authority = packet["authority"]
    assert authority["mutation_authorized"] is False
    assert authority["execution_authorized"] is False
    assert authority["provider_invocation_authorized"] is False
    assert authority["workflow_execution_authorized"] is False
    assert authority["taskspec_execution_authorized"] is False
    assert authority["fusion_execution_authorized"] is False
    assert authority["approval_expansion_authorized"] is False
    assert authority["provider_output_authority"] == "proposal_only"


def test_cli_handoff_offline() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        request = handoff_request(
            repository,
            source="claude",
            target_candidates=["codex", "claude"],
            preference=["codex", "claude"],
        )
        request_path = root / "handoff.json"
        request_path.write_text(json.dumps(request), encoding="utf-8")
        completed = subprocess.run(
            [str(REPOSITORY_ROOT / "ai"), "provider", "handoff", str(request_path)],
            cwd=REPOSITORY_ROOT,
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
        )
    assert completed.returncode == 0, completed.stderr
    assert completed.stderr == ""
    packet = json.loads(completed.stdout)
    assert packet["record_type"] == "cross_model_handoff_packet"
    assert packet["packet_status"] == "READY"
    assert packet["target_provider"]["provider_id"] == "codex"


def test_main_dispatch_returns_canonical_packet() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        repository = create_repository(root)
        request_path = root / "handoff.json"
        request_path.write_text(
            json.dumps(
                handoff_request(
                    repository,
                    source="claude",
                    target_candidates=["codex", "claude"],
                    preference=["codex", "claude"],
                )
            ),
            encoding="utf-8",
        )
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            exit_code = handoff.main([str(request_path)])
    assert exit_code == 0
    packet = json.loads(output.getvalue())
    assert packet["packet_status"] == "READY"
    assert packet["authority"]["mutation_authorized"] is False


def main() -> None:
    tests = [
        test_valid_handoff_packet_creation,
        test_exact_target_equals_routed_selected_provider,
        test_source_and_target_identity_preservation,
        test_source_equals_target_rejected,
        test_no_selected_provider_rejected,
        test_target_mismatch_rejected,
        test_malformed_routing_result_rejected,
        test_routing_digest_mismatch_rejected,
        test_stale_repository_baseline_rejected,
        test_context_manifest_digest_mismatch_rejected,
        test_context_manifest_digest_mismatch_on_valid_shape,
        test_invalid_feedback_evidence_rejected,
        test_unknown_provider_does_not_trigger_fallback,
        test_bounded_packet_fields,
        test_same_input_is_byte_identical,
        test_no_provider_gateway_or_runtime_invocation,
        test_no_taskspec_workflow_fusion_execution,
        test_no_repository_mutation,
        test_authority_fields_remain_false,
        test_cli_handoff_offline,
        test_main_dispatch_returns_canonical_packet,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} provider handoff tests passed.")


if __name__ == "__main__":
    main()
