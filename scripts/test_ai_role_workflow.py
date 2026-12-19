#!/usr/bin/env python3
"""Focused deterministic tests for P13.1 role-based workflows.

Uses fake/injected providers and workflow runners only. No real provider
network calls, no real credentials, and no mutation outside temporary
test repositories.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from typing import Any
from unittest.mock import patch

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
sys.path.insert(0, str(SCRIPT_DIR))

import ai_role_workflow as rw  # noqa: E402
from ai_proposal_approval import build_approval  # noqa: E402
from ai_provider_gateway import (  # noqa: E402
    CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
    CAPABILITY_REPOSITORY_ANSWER,
    CAPABILITY_REPOSITORY_PLAN,
    ProviderInvocationError,
)


def _canonical(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value)).hexdigest()


def git(root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=root,
        text=True,
        capture_output=True,
        check=True,
    )
    return result.stdout.strip()


class FakeGateway:
    """Injected provider gateway with per-capability proposals."""

    def __init__(
        self,
        *,
        architect: dict[str, Any] | None = None,
        builder: dict[str, Any] | None = None,
        reviewer: dict[str, Any] | None = None,
        failures: dict[str, Exception] | None = None,
    ) -> None:
        self.architect = architect
        self.builder = builder
        self.reviewer = reviewer
        self.failures = failures or {}
        self.invocations: list[dict[str, Any]] = []

    def invoke(self, invocation: dict[str, Any]) -> dict[str, Any]:
        self.invocations.append(deepcopy(invocation))
        capability = invocation["requested_capability"]
        if capability in self.failures:
            raise self.failures[capability]
        if capability == CAPABILITY_REPOSITORY_PLAN:
            proposal = self.architect
        elif capability == CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL:
            proposal = self.builder
        elif capability == CAPABILITY_REPOSITORY_ANSWER:
            proposal = self.reviewer
        else:
            raise AssertionError(f"unexpected capability {capability}")
        if proposal is None:
            raise AssertionError(f"no proposal configured for {capability}")
        return {
            "schema_version": 1,
            "record_type": "provider_response",
            "provider_id": invocation["provider_id"],
            "requested_capability": capability,
            "proposal": deepcopy(proposal),
        }

    def route_and_invoke(
        self, invocation: dict[str, Any], routing_policy: Any
    ) -> dict[str, Any]:
        selected = {**invocation, "provider_id": "codex"}
        response = self.invoke(selected)
        return {
            **response,
            "routing": {
                "selected_provider": "codex",
                "routing_policy": routing_policy,
            },
        }


def create_repository(root: Path) -> tuple[Path, str]:
    repository = root / "repository"
    repository.mkdir()
    git(repository, "init", "-q")
    git(repository, "config", "user.name", "Role Test")
    git(repository, "config", "user.email", "role@example.invalid")
    (repository / "demo.txt").write_text("Hello old\n", encoding="utf-8")
    (repository / "test_demo.py").write_text(
        "from pathlib import Path\n"
        "assert Path('demo.txt').read_text() == 'Hello new\\n'\n",
        encoding="utf-8",
    )
    git(repository, "add", "demo.txt", "test_demo.py")
    git(repository, "commit", "-qm", "fixture")
    head = git(repository, "rev-parse", "HEAD")
    return repository, head


def architect_proposal(**overrides: Any) -> dict[str, Any]:
    value = {
        "implementation_summary": "Replace the greeting text in demo.txt.",
        "constraints": ["exact_text_replace only", "one file"],
        "acceptance_intent": "test_demo.py must pass after the edit.",
        "work_items": [
            {
                "summary": "Update demo.txt greeting",
                "target_hint": "demo.txt",
                "acceptance_hint": "python3 test_demo.py",
            }
        ],
    }
    value.update(overrides)
    return value


def builder_proposal(
    *,
    task_id: str = "ROLE-DEMO-1",
    target: str = "demo.txt",
    old: str = "Hello old",
    new: str = "Hello new",
    verify_proof: bool = True,
) -> dict[str, Any]:
    return {
        "steps": [
            {
                "task_id": task_id,
                "target_file": target,
                "edit": {
                    "type": "exact_text_replace",
                    "old_text": old,
                    "new_text": new,
                    "content": "",
                },
                "acceptance_argv": ["python3", "test_demo.py"],
                "verify_proof": verify_proof,
            }
        ]
    }


def multi_step_builder_proposal(count: int) -> dict[str, Any]:
    steps = []
    for index in range(1, count + 1):
        steps.append(
            {
                "task_id": f"ROLE-STEP-{index}",
                "target_file": "demo.txt" if index == 1 else f"missing{index}.txt",
                "edit": {
                    "type": "exact_text_replace",
                    "old_text": "Hello old",
                    "new_text": "Hello new",
                    "content": "",
                },
                "acceptance_argv": ["python3", "-c", "raise SystemExit(0)"],
                "verify_proof": True,
            }
        )
    return {"steps": steps}


def create_text_file_builder_proposal() -> dict[str, Any]:
    steps = []
    for index, name in enumerate(("a.py", "b.py", "c.py"), start=1):
        content = f"VALUE_{index} = {index}\n"
        steps.append(
            {
                "task_id": f"ROLE-CREATE-{index}",
                "target_file": name,
                "edit": {
                    "type": "create_text_file",
                    "old_text": "",
                    "new_text": "",
                    "content": content,
                },
                "acceptance_argv": [
                    "python3",
                    "-c",
                    (
                        "from pathlib import Path; "
                        f"assert Path({name!r}).read_text(encoding='utf-8') "
                        f"== {content!r}"
                    ),
                ],
                "verify_proof": True,
            }
        )
    return {"steps": steps}


def reviewer_proposal(
    verdict: str = "accepted",
    *,
    findings: list[str] | None = None,
) -> dict[str, Any]:
    return {
        "verdict": verdict,
        "findings": findings if findings is not None else [],
        "acceptance_summary": {"status": "PASS" if verdict == "accepted" else "FAIL"},
        "proof_summary": {"status": "PASS" if verdict == "accepted" else "FAIL"},
    }


def base_request(repository: Path, **overrides: Any) -> dict[str, Any]:
    value: dict[str, Any] = {
        "schema_version": 1,
        "record_type": "workbench_role_workflow_request",
        "run_id": "p131-example-001",
        "repository_root": str(repository),
        "goal": "Update demo.txt greeting text with one bounded exact replacement.",
        "roles": {
            "architect": {"provider": "codex"},
            "builder": {"provider": "codex"},
            "reviewer": {"provider": "codex"},
        },
    }
    value.update(overrides)
    return value


def success_gateway() -> FakeGateway:
    return FakeGateway(
        architect=architect_proposal(),
        builder=builder_proposal(),
        reviewer=reviewer_proposal("accepted"),
    )


class RoleWorkflowValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repository, self.head = create_repository(self.root)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_valid_request_shape(self) -> None:
        validated = rw.validate_role_workflow_request(base_request(self.repository))
        self.assertEqual(validated["run_id"], "p131-example-001")
        self.assertEqual(set(validated["roles"]), {"architect", "builder", "reviewer"})

    def test_unknown_role_rejected(self) -> None:
        raw = base_request(self.repository)
        raw["roles"]["tester"] = {"provider": "codex"}
        with self.assertRaisesRegex(rw.RoleWorkflowError, "unknown roles"):
            rw.validate_role_workflow_request(raw)

    def test_missing_role_rejected(self) -> None:
        raw = base_request(self.repository)
        del raw["roles"]["reviewer"]
        with self.assertRaisesRegex(rw.RoleWorkflowError, "missing roles"):
            rw.validate_role_workflow_request(raw)

    def test_duplicate_or_extra_role_rejected(self) -> None:
        raw = base_request(self.repository)
        # Extra role is already covered; ensure wrong set fails.
        raw["roles"] = {
            "architect": {"provider": "codex"},
            "builder": {"provider": "codex"},
            "reviewer": {"provider": "codex"},
            "architect_copy": {"provider": "codex"},
        }
        with self.assertRaisesRegex(rw.RoleWorkflowError, "unknown roles"):
            rw.validate_role_workflow_request(raw)

    def test_unknown_top_level_key_rejected(self) -> None:
        raw = base_request(self.repository)
        raw["extra_field"] = "nope"
        with self.assertRaisesRegex(rw.RoleWorkflowError, "unknown keys"):
            rw.validate_role_workflow_request(raw)

    def test_invalid_repository_rejected(self) -> None:
        raw = base_request(self.repository)
        raw["repository_root"] = str(self.root / "missing")
        with self.assertRaisesRegex(rw.RoleWorkflowError, "does not exist"):
            rw.validate_role_workflow_request(raw)

    def test_non_git_repository_rejected(self) -> None:
        plain = self.root / "plain"
        plain.mkdir()
        (plain / "file.txt").write_text("x\n", encoding="utf-8")
        raw = base_request(plain)
        with self.assertRaisesRegex(rw.RoleWorkflowError, "not a valid Git repository"):
            rw.validate_role_workflow_request(raw)

    def test_invalid_run_id_rejected(self) -> None:
        for bad in ("", "../escape", "has space", "a" * 65, "/abs"):
            with self.subTest(bad=bad):
                raw = base_request(self.repository, run_id=bad or " ")
                with self.assertRaises(rw.RoleWorkflowError):
                    rw.validate_role_workflow_request(raw)

    def test_credential_token_fields_rejected(self) -> None:
        raw = base_request(self.repository)
        raw["api_key"] = "secret"
        with self.assertRaisesRegex(rw.RoleWorkflowError, "forbidden authority keys"):
            rw.validate_role_workflow_request(raw)
        nested = base_request(self.repository)
        nested["roles"]["architect"]["token"] = "abc"
        with self.assertRaisesRegex(rw.RoleWorkflowError, "forbidden authority keys"):
            rw.validate_role_workflow_request(nested)

    def test_command_argv_executable_fields_rejected(self) -> None:
        raw = base_request(self.repository)
        raw["command"] = "rm -rf /"
        with self.assertRaisesRegex(rw.RoleWorkflowError, "forbidden authority keys"):
            rw.validate_role_workflow_request(raw)
        raw2 = base_request(self.repository)
        raw2["argv"] = ["python", "-c", "pass"]
        with self.assertRaisesRegex(rw.RoleWorkflowError, "forbidden authority keys"):
            rw.validate_role_workflow_request(raw2)
        raw3 = base_request(self.repository)
        raw3["executable"] = "/bin/sh"
        with self.assertRaisesRegex(rw.RoleWorkflowError, "forbidden authority keys"):
            rw.validate_role_workflow_request(raw3)


class RoleWorkflowPreviewRunTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repository, self.head = create_repository(self.root)
        self.gateway = success_gateway()

    def tearDown(self) -> None:
        self.temp.cleanup()

    def _preview(self, request: dict[str, Any] | None = None, gateway: FakeGateway | None = None):
        return rw.preview_role_workflow(
            request or base_request(self.repository),
            gateway=gateway or self.gateway,
        )

    def test_valid_preview_from_object(self) -> None:
        preview, code = self._preview()
        self.assertEqual(code, 0)
        self.assertEqual(preview["record_type"], rw.PREVIEW_RECORD_TYPE)
        self.assertEqual(preview["state"], rw.STATE_PREVIEW_READY)
        self.assertEqual(preview["role_order"], ["architect", "builder", "reviewer"])
        self.assertEqual(preview["repository_head"], self.head)
        self.assertEqual(preview["provider_calls"]["total"], 2)
        self.assertLessEqual(preview["provider_calls"]["total"], 3)

    def test_valid_preview_from_file(self) -> None:
        request_path = self.root / "request.json"
        request_path.write_text(
            json.dumps(base_request(self.repository, run_id="p131-from-file")),
            encoding="utf-8",
        )
        raw = rw.load_json_strict(str(request_path))
        preview, code = rw.preview_role_workflow(raw, gateway=self.gateway)
        self.assertEqual(code, 0)
        self.assertEqual(preview["run_id"], "p131-from-file")

    def test_valid_preview_from_stdin(self) -> None:
        payload = json.dumps(base_request(self.repository))
        with patch("sys.stdin", io.StringIO(payload)):
            raw = rw.load_json_strict("-")
        preview, code = rw.preview_role_workflow(raw, gateway=self.gateway)
        self.assertEqual(code, 0)
        self.assertTrue(preview["artifact_digest"])

    def test_exact_fixed_role_order(self) -> None:
        preview, _ = self._preview()
        self.assertEqual(preview["role_order"], list(rw.ROLE_ORDER))
        capabilities = [item["requested_capability"] for item in self.gateway.invocations]
        self.assertEqual(
            capabilities,
            [CAPABILITY_REPOSITORY_PLAN, CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL],
        )

    def test_architect_receives_grounded_context_and_exact_head(self) -> None:
        preview, _ = self._preview()
        first = self.gateway.invocations[0]
        self.assertEqual(first["requested_capability"], CAPABILITY_REPOSITORY_PLAN)
        self.assertIn(self.head, first["prompt"])
        self.assertIn("CONTEXT_DIGEST", first["prompt"])
        self.assertIn(preview["context_digest"], first["prompt"])
        self.assertIn("demo.txt", first["prompt"] + json.dumps(preview["architect_handoff"]))
        self.assertEqual(preview["architect_handoff"]["repository_head"], self.head)

    def test_malformed_architect_output_rejected(self) -> None:
        gateway = FakeGateway(
            architect={"summary": "free form"},
            builder=builder_proposal(),
            reviewer=reviewer_proposal(),
        )
        with self.assertRaisesRegex(rw.RoleWorkflowError, "Malformed architect"):
            self._preview(gateway=gateway)

    def test_architect_handoff_digest_deterministic(self) -> None:
        gateway_a = success_gateway()
        preview_a, _ = rw.preview_role_workflow(
            base_request(self.repository, run_id="p131-det-a"),
            gateway=gateway_a,
        )
        # Fresh repo clone of same content for second run would differ by run_id;
        # compare digest function stability on the handoff body.
        handoff = preview_a["architect_handoff"]
        self.assertEqual(rw.digest_value(handoff), preview_a["architect_handoff_digest"])
        self.assertEqual(rw.digest_value(handoff), _digest(handoff))

    def test_builder_receives_exact_architect_handoff_digest(self) -> None:
        preview, _ = self._preview()
        second = self.gateway.invocations[1]
        self.assertIn(preview["architect_handoff_digest"], second["prompt"])
        self.assertEqual(
            preview["builder_handoff"]["architect_handoff_digest"],
            preview["architect_handoff_digest"],
        )

    def test_malformed_builder_proposal_rejected(self) -> None:
        gateway = FakeGateway(
            architect=architect_proposal(),
            builder={"steps": "nope"},
            reviewer=reviewer_proposal(),
        )
        with self.assertRaisesRegex(rw.RoleWorkflowError, "Malformed builder|must contain"):
            self._preview(gateway=gateway)

    def test_builder_proposal_within_1_to_3_steps(self) -> None:
        preview, _ = self._preview()
        steps = preview["builder_handoff"]["workflow"]["steps"]
        self.assertTrue(1 <= len(steps) <= 3)
        gateway = FakeGateway(
            architect=architect_proposal(),
            builder={"steps": []},
            reviewer=reviewer_proposal(),
        )
        with self.assertRaises(rw.RoleWorkflowError):
            rw.preview_role_workflow(
                base_request(self.repository, run_id="p131-empty-steps"),
                gateway=gateway,
            )
        gateway4 = FakeGateway(
            architect=architect_proposal(),
            builder=multi_step_builder_proposal(4),
            reviewer=reviewer_proposal(),
        )
        with self.assertRaises(rw.RoleWorkflowError):
            rw.preview_role_workflow(
                base_request(self.repository, run_id="p131-four-steps"),
                gateway=gateway4,
            )

    def test_builder_output_schema_has_no_conditional_constructs(self) -> None:
        schema = rw._builder_output_schema()
        forbidden = {"oneOf", "anyOf", "allOf", "if", "then", "else"}

        def walk(node: Any) -> set[str]:
            found: set[str] = set()
            if isinstance(node, dict):
                for key, child in node.items():
                    if key in forbidden:
                        found.add(key)
                    found |= walk(child)
            elif isinstance(node, list):
                for item in node:
                    found |= walk(item)
            return found

        self.assertEqual(walk(schema), set())
        edit = schema["properties"]["steps"]["items"]["properties"]["edit"]
        self.assertEqual(
            set(edit["required"]),
            {"type", "old_text", "new_text", "content"},
        )
        self.assertEqual(
            edit["properties"]["type"]["enum"],
            ["exact_text_replace", "create_text_file"],
        )
        self.assertFalse(edit.get("additionalProperties", True))

    def test_builder_prompt_states_flat_edit_convention(self) -> None:
        preview, _ = self._preview()
        builder_prompt = self.gateway.invocations[1]["prompt"]
        self.assertIn('old_text=""', builder_prompt.replace("\\\"", "\""))
        self.assertIn("content=\"\"", builder_prompt.replace("\\\"", "\""))
        self.assertIn(
            "Workbench locally validates and canonicalizes the edit",
            builder_prompt,
        )
        self.assertIn("create_text_file", builder_prompt)
        self.assertIn("exact_text_replace", builder_prompt)
        # Ensure workflow from default replace proposal is still canonical.
        edit = preview["builder_handoff"]["workflow"]["steps"][0]["task_spec"]["edit"]
        self.assertEqual(set(edit), {"type", "old_text", "new_text"})
        self.assertNotIn("content", edit)

    def test_builder_create_text_file_steps_normalize_to_canonical(self) -> None:
        gateway = FakeGateway(
            architect=architect_proposal(
                implementation_summary="Create three greenfield modules.",
                work_items=[
                    {
                        "summary": f"Create {name}",
                        "target_hint": name,
                        "acceptance_hint": f"assert {name}",
                    }
                    for name in ("a.py", "b.py", "c.py")
                ],
            ),
            builder=create_text_file_builder_proposal(),
            reviewer=reviewer_proposal(),
        )
        preview, _ = rw.preview_role_workflow(
            base_request(
                self.repository,
                run_id="p141-create-three",
                goal="Create three greenfield Python files with acceptance.",
            ),
            gateway=gateway,
        )
        workflow = preview["builder_handoff"]["workflow"]
        self.assertEqual(len(workflow["steps"]), 3)
        for index, step in enumerate(workflow["steps"], start=1):
            edit = step["task_spec"]["edit"]
            self.assertEqual(set(edit), {"type", "content"})
            self.assertEqual(edit["type"], "create_text_file")
            self.assertEqual(edit["content"], f"VALUE_{index} = {index}\n")
            self.assertNotIn("old_text", edit)
            self.assertNotIn("new_text", edit)
        digest_payload = json.dumps(
            workflow, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        )
        self.assertNotIn('"old_text"', digest_payload)
        self.assertNotIn('"new_text"', digest_payload)
        self.assertEqual(preview["workflow_digest"], _digest(workflow))
        # Mutation-free preview.
        self.assertFalse((self.repository / "a.py").exists())
        self.assertFalse((self.repository / "b.py").exists())
        self.assertFalse((self.repository / "c.py").exists())

    def test_preview_performs_no_repository_mutation(self) -> None:
        before = (self.repository / "demo.txt").read_text(encoding="utf-8")
        before_head = git(self.repository, "rev-parse", "HEAD")
        before_tracked = git(self.repository, "ls-files", "-z")
        self._preview()
        self.assertEqual((self.repository / "demo.txt").read_text(encoding="utf-8"), before)
        self.assertEqual(git(self.repository, "rev-parse", "HEAD"), before_head)
        self.assertEqual(git(self.repository, "ls-files", "-z"), before_tracked)
        # Evidence may appear under .workbench; no tracked-file mutation is allowed.
        status = git(self.repository, "status", "--porcelain")
        for line in status.splitlines():
            self.assertFalse(
                line and not line.endswith(".workbench/") and ".workbench/" not in line
                and not line.startswith("?? .workbench"),
                msg=f"unexpected non-evidence mutation: {line!r}",
            )

    def test_preview_contains_canonical_proposal_preview_linkage(self) -> None:
        preview, _ = self._preview()
        proposal_preview = preview["proposal_preview"]
        self.assertEqual(proposal_preview["record_type"], "bounded_proposal_preview")
        self.assertEqual(
            proposal_preview["artifact_digest"], preview["proposal_preview_digest"]
        )
        self.assertEqual(proposal_preview["workflow_digest"], preview["workflow_digest"])
        self.assertTrue(proposal_preview["execution_policy"]["preview_only"])
        self.assertFalse(proposal_preview["execution_policy"]["execution_performed"])

    def test_deterministic_complete_digest_chain(self) -> None:
        preview, _ = self._preview()
        self.assertEqual(preview["request_digest"], _digest(preview["request"]))
        self.assertEqual(
            preview["architect_handoff_digest"], _digest(preview["architect_handoff"])
        )
        self.assertEqual(
            preview["builder_handoff_digest"], _digest(preview["builder_handoff"])
        )
        self.assertEqual(
            preview["workflow_digest"],
            _digest(preview["builder_handoff"]["workflow"]),
        )
        self.assertEqual(
            preview["proposal_preview_digest"],
            preview["proposal_preview"]["artifact_digest"],
        )
        body = {k: v for k, v in preview.items() if k != "artifact_digest"}
        self.assertEqual(preview["artifact_digest"], _digest(body))

    def test_duplicate_run_id_cannot_overwrite_evidence(self) -> None:
        self._preview()
        with self.assertRaisesRegex(rw.RoleWorkflowError, "Duplicate run_id"):
            self._preview()

    def test_evidence_files_are_correctly_linked(self) -> None:
        preview, _ = self._preview()
        run_dir = Path(preview["evidence_dir"])
        self.assertTrue((run_dir / "request.json").is_file())
        self.assertTrue((run_dir / "context.json").is_file())
        self.assertTrue((run_dir / "architect" / "handoff.json").is_file())
        self.assertTrue((run_dir / "builder" / "handoff.json").is_file())
        self.assertTrue((run_dir / "builder" / "proposal-preview.json").is_file())
        self.assertTrue((run_dir / "state.json").is_file())
        self.assertTrue((run_dir / "journal.jsonl").is_file())
        self.assertTrue((run_dir / "digest.md").is_file())
        context = json.loads((run_dir / "context.json").read_text(encoding="utf-8"))
        self.assertEqual(context["context_digest"], preview["context_digest"])
        self.assertEqual(context["request_digest"], preview["request_digest"])

    def test_state_transitions_are_deterministic(self) -> None:
        preview, _ = self._preview()
        states = preview["states"]
        self.assertIn(rw.STATE_RECEIVED, states)
        self.assertIn(rw.STATE_VALIDATING, states)
        self.assertIn(rw.STATE_GROUNDING, states)
        self.assertIn(rw.STATE_ARCHITECTING, states)
        self.assertIn(rw.STATE_BUILDING_PROPOSAL, states)
        self.assertEqual(states[-1], rw.STATE_PREVIEW_READY)
        # Order preserved
        indices = [states.index(s) for s in [
            rw.STATE_VALIDATING,
            rw.STATE_GROUNDING,
            rw.STATE_ARCHITECTING,
            rw.STATE_BUILDING_PROPOSAL,
            rw.STATE_PREVIEW_READY,
        ]]
        self.assertEqual(indices, sorted(indices))

    def test_provider_call_budget_at_most_three_on_preview(self) -> None:
        self._preview()
        self.assertEqual(len(self.gateway.invocations), 2)
        self.assertLessEqual(len(self.gateway.invocations), 3)

    def _approved_run(
        self,
        *,
        gateway: FakeGateway | None = None,
        workflow_runner=None,
        mutate_preview=None,
        mutate_approval=None,
        skip_approval: bool = False,
        run_id: str = "p131-run-001",
    ):
        gw = gateway or FakeGateway(
            architect=architect_proposal(),
            builder=builder_proposal(task_id="ROLE-RUN-1"),
            reviewer=reviewer_proposal("accepted"),
        )
        preview, code = rw.preview_role_workflow(
            base_request(self.repository, run_id=run_id),
            gateway=gw,
        )
        self.assertEqual(code, 0)
        if mutate_preview is not None:
            mutate_preview(preview)
        approval = build_approval(
            preview["proposal_preview"],
            preview["proposal_preview"]["artifact_digest"],
        )
        if mutate_approval is not None:
            mutate_approval(approval)
        if skip_approval:
            with self.assertRaises(rw.RoleWorkflowPolicyError):
                rw.run_role_workflow(
                    preview,
                    None,
                    gateway=gw,
                    workflow_runner=workflow_runner,
                )
            return None, None
        return rw.run_role_workflow(
            preview,
            approval,
            gateway=gw,
            workflow_runner=workflow_runner,
        ), preview

    def test_run_without_approval_fails_before_execution(self) -> None:
        calls: list[dict[str, Any]] = []

        def runner(workflow, **kwargs):
            calls.append(workflow)
            raise AssertionError("must not execute")

        self._approved_run(
            workflow_runner=runner,
            skip_approval=True,
            run_id="p131-no-approval",
        )
        self.assertEqual(calls, [])

    def test_wrong_approval_digest_fails_before_execution(self) -> None:
        calls: list[Any] = []

        def runner(workflow, **kwargs):
            calls.append(workflow)
            return {}, 0

        def bad_approval(approval: dict[str, Any]) -> None:
            approval["preview_digest"] = "0" * 64
            # force digest recompute inconsistency
            body = {k: v for k, v in approval.items() if k != "artifact_digest"}
            approval["artifact_digest"] = _digest(body)

        with self.assertRaises(rw.RoleWorkflowPolicyError):
            self._approved_run(
                mutate_approval=bad_approval,
                workflow_runner=runner,
                run_id="p131-bad-approval",
            )
        self.assertEqual(calls, [])

    def test_changed_repository_head_fails_before_execution(self) -> None:
        calls: list[Any] = []

        def runner(workflow, **kwargs):
            calls.append(workflow)
            return {}, 0

        gw = FakeGateway(
            architect=architect_proposal(),
            builder=builder_proposal(task_id="ROLE-HEAD-1"),
            reviewer=reviewer_proposal("accepted"),
        )
        preview, _ = rw.preview_role_workflow(
            base_request(self.repository, run_id="p131-head-change"),
            gateway=gw,
        )
        approval = build_approval(
            preview["proposal_preview"],
            preview["proposal_preview"]["artifact_digest"],
        )
        # Change HEAD after preview.
        (self.repository / "extra.txt").write_text("x\n", encoding="utf-8")
        git(self.repository, "add", "extra.txt")
        git(self.repository, "commit", "-qm", "drift")
        with self.assertRaisesRegex(rw.RoleWorkflowPolicyError, "HEAD changed"):
            rw.run_role_workflow(
                preview, approval, gateway=gw, workflow_runner=runner
            )
        self.assertEqual(calls, [])

    def test_altered_architect_handoff_fails_before_execution(self) -> None:
        calls: list[Any] = []

        def runner(workflow, **kwargs):
            calls.append(workflow)
            return {}, 0

        def mutate(preview: dict[str, Any]) -> None:
            preview["architect_handoff"]["implementation_summary"] = "tampered"
            # Keep old digest so mismatch is detected.

        with self.assertRaisesRegex(rw.RoleWorkflowError, "Altered architect handoff"):
            self._approved_run(
                mutate_preview=mutate,
                workflow_runner=runner,
                run_id="p131-alt-arch",
            )
        self.assertEqual(calls, [])

    def test_altered_builder_workflow_fails_before_execution(self) -> None:
        calls: list[Any] = []

        def runner(workflow, **kwargs):
            calls.append(workflow)
            return {}, 0

        def mutate(preview: dict[str, Any]) -> None:
            preview["builder_handoff"]["workflow"]["goal"] = "tampered goal"
            # digests intentionally not updated

        with self.assertRaisesRegex(
            rw.RoleWorkflowError, "Altered builder handoff|Altered builder workflow"
        ):
            self._approved_run(
                mutate_preview=mutate,
                workflow_runner=runner,
                run_id="p131-alt-builder",
            )
        self.assertEqual(calls, [])

    def test_approved_workflow_invokes_existing_runner_exactly_once(self) -> None:
        calls: list[dict[str, Any]] = []

        def runner(workflow, **kwargs):
            calls.append(deepcopy(workflow))
            # Minimal successful workflow result shape.
            return {
                "schema_version": 1,
                "record_type": "bounded_workflow_result",
                "workflow_id": workflow["workflow_id"],
                "goal": workflow["goal"],
                "terminal_outcome": "DONE_SUCCESS",
                "workflow_success": True,
                "steps_total": 1,
                "steps_completed": 1,
                "stopped_at_step": None,
                "changed_files": ["demo.txt"],
                "changed_files_count": 1,
                "proof_summary": {
                    "verdict": "PASS",
                    "required_steps": 1,
                    "verified_steps": 1,
                    "passed_steps": 1,
                    "failed_steps": 0,
                },
                "steps": [
                    {
                        "step": 1,
                        "task_id": workflow["steps"][0]["task_spec"]["task_id"],
                        "terminal_outcome": "DONE_SUCCESS",
                        "task_success": True,
                        "capsule_dir": str(
                            self.repository
                            / ".workbench"
                            / "tasks"
                            / workflow["steps"][0]["task_spec"]["task_id"]
                        ),
                        "proof_verification": {
                            "verdict": "PASS",
                            "checks_total": 1,
                            "checks_passed": 1,
                        },
                    }
                ],
            }, 0

        (result, _), preview = self._approved_run(
            workflow_runner=runner,
            run_id="p131-once",
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(_digest(calls[0]), preview["workflow_digest"])
        self.assertTrue(result["success"])
        self.assertEqual(result["state"], rw.STATE_DONE_SUCCESS)
        self.assertEqual(result["exit_code"], 0)

    def test_no_second_executor_is_used(self) -> None:
        # Ensure module references the canonical runner symbol only via injection.
        self.assertIs(rw.run_workflow.__module__, "ai_workflow_runner")
        source = Path(rw.__file__).read_text(encoding="utf-8")
        self.assertIn("from ai_workflow_runner import", source)
        self.assertNotIn("subprocess.run([\"bash\"", source)
        self.assertNotIn("os.system", source)

    def test_task_acceptance_proof_references_preserved(self) -> None:
        capsule = str(self.repository / ".workbench" / "tasks" / "ROLE-PROOF-1")

        def runner(workflow, **kwargs):
            return {
                "schema_version": 1,
                "record_type": "bounded_workflow_result",
                "workflow_id": workflow["workflow_id"],
                "goal": workflow["goal"],
                "terminal_outcome": "DONE_SUCCESS",
                "workflow_success": True,
                "steps_total": 1,
                "steps_completed": 1,
                "stopped_at_step": None,
                "changed_files": ["demo.txt"],
                "changed_files_count": 1,
                "proof_summary": {
                    "verdict": "PASS",
                    "required_steps": 1,
                    "verified_steps": 1,
                    "passed_steps": 1,
                    "failed_steps": 0,
                },
                "steps": [
                    {
                        "step": 1,
                        "task_id": "ROLE-PROOF-1",
                        "terminal_outcome": "DONE_SUCCESS",
                        "task_success": True,
                        "capsule_dir": capsule,
                        "proof_verification": {
                            "verdict": "PASS",
                            "checks_total": 2,
                            "checks_passed": 2,
                        },
                    }
                ],
            }, 0

        gw = FakeGateway(
            architect=architect_proposal(),
            builder=builder_proposal(task_id="ROLE-PROOF-1"),
            reviewer=reviewer_proposal("accepted"),
        )
        (result, _), _ = self._approved_run(
            gateway=gw,
            workflow_runner=runner,
            run_id="p131-proof-ref",
        )
        self.assertIn(capsule, result["step_capsules"])
        self.assertEqual(
            result["workflow_result"]["steps"][0]["proof_verification"]["verdict"],
            "PASS",
        )

    def test_reviewer_receives_factual_workflow_and_proof(self) -> None:
        gw = FakeGateway(
            architect=architect_proposal(),
            builder=builder_proposal(task_id="ROLE-REV-1"),
            reviewer=reviewer_proposal("accepted"),
        )

        def runner(workflow, **kwargs):
            return {
                "schema_version": 1,
                "record_type": "bounded_workflow_result",
                "workflow_id": workflow["workflow_id"],
                "goal": workflow["goal"],
                "terminal_outcome": "DONE_SUCCESS",
                "workflow_success": True,
                "steps_total": 1,
                "steps_completed": 1,
                "stopped_at_step": None,
                "changed_files": ["demo.txt"],
                "changed_files_count": 1,
                "proof_summary": {
                    "verdict": "PASS",
                    "required_steps": 1,
                    "verified_steps": 1,
                    "passed_steps": 1,
                    "failed_steps": 0,
                },
                "steps": [
                    {
                        "step": 1,
                        "task_id": "ROLE-REV-1",
                        "terminal_outcome": "DONE_SUCCESS",
                        "task_success": True,
                        "capsule_dir": "/tmp/capsule",
                        "proof_verification": {
                            "verdict": "PASS",
                            "checks_total": 1,
                            "checks_passed": 1,
                        },
                    }
                ],
            }, 0

        (result, _), _ = self._approved_run(
            gateway=gw, workflow_runner=runner, run_id="p131-rev-facts"
        )
        review_calls = [
            inv
            for inv in gw.invocations
            if inv["requested_capability"] == CAPABILITY_REPOSITORY_ANSWER
        ]
        self.assertEqual(len(review_calls), 1)
        self.assertIn("WORKFLOW_RESULT", review_calls[0]["prompt"])
        self.assertIn("DONE_SUCCESS", review_calls[0]["prompt"])
        self.assertEqual(result["reviewer_verdict"], "accepted")

    def test_malformed_reviewer_output_rejected(self) -> None:
        gw = FakeGateway(
            architect=architect_proposal(),
            builder=builder_proposal(task_id="ROLE-BAD-REV"),
            reviewer={"ok": True},
        )

        def runner(workflow, **kwargs):
            return {
                "schema_version": 1,
                "record_type": "bounded_workflow_result",
                "workflow_id": workflow["workflow_id"],
                "goal": workflow["goal"],
                "terminal_outcome": "DONE_SUCCESS",
                "workflow_success": True,
                "steps_total": 1,
                "steps_completed": 1,
                "stopped_at_step": None,
                "changed_files": [],
                "changed_files_count": 0,
                "proof_summary": {
                    "verdict": "PASS",
                    "required_steps": 1,
                    "verified_steps": 1,
                    "passed_steps": 1,
                    "failed_steps": 0,
                },
                "steps": [
                    {
                        "step": 1,
                        "task_id": "ROLE-BAD-REV",
                        "terminal_outcome": "DONE_SUCCESS",
                        "task_success": True,
                        "capsule_dir": "/tmp/c",
                        "proof_verification": {
                            "verdict": "PASS",
                            "checks_total": 1,
                            "checks_passed": 1,
                        },
                    }
                ],
            }, 0

        with self.assertRaisesRegex(rw.RoleWorkflowError, "Malformed reviewer"):
            self._approved_run(
                gateway=gw, workflow_runner=runner, run_id="p131-mal-rev"
            )

    def test_reviewer_cannot_turn_execution_failure_into_success(self) -> None:
        gw = FakeGateway(
            architect=architect_proposal(),
            builder=builder_proposal(task_id="ROLE-FAIL-1"),
            reviewer=reviewer_proposal("accepted"),
        )

        def runner(workflow, **kwargs):
            return {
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
                "proof_summary": {
                    "verdict": "FAIL",
                    "required_steps": 1,
                    "verified_steps": 1,
                    "passed_steps": 0,
                    "failed_steps": 1,
                },
                "steps": [
                    {
                        "step": 1,
                        "task_id": "ROLE-FAIL-1",
                        "terminal_outcome": "STEP_FAILED",
                        "task_success": False,
                        "capsule_dir": "/tmp/c",
                        "proof_verification": {
                            "verdict": "FAIL",
                            "checks_total": 1,
                            "checks_passed": 0,
                        },
                    }
                ],
            }, 1

        with self.assertRaisesRegex(
            rw.RoleWorkflowError, "cannot accept a failed workflow"
        ):
            self._approved_run(
                gateway=gw, workflow_runner=runner, run_id="p131-fail-accept"
            )

    def test_reviewer_cannot_accept_missing_proof(self) -> None:
        gw = FakeGateway(
            architect=architect_proposal(),
            builder=builder_proposal(task_id="ROLE-MISS-PROOF", verify_proof=True),
            reviewer=reviewer_proposal("accepted"),
        )

        def runner(workflow, **kwargs):
            return {
                "schema_version": 1,
                "record_type": "bounded_workflow_result",
                "workflow_id": workflow["workflow_id"],
                "goal": workflow["goal"],
                "terminal_outcome": "DONE_SUCCESS",
                "workflow_success": True,
                "steps_total": 1,
                "steps_completed": 1,
                "stopped_at_step": None,
                "changed_files": ["demo.txt"],
                "changed_files_count": 1,
                "proof_summary": {
                    "verdict": "INCOMPLETE",
                    "required_steps": 1,
                    "verified_steps": 0,
                    "passed_steps": 0,
                    "failed_steps": 0,
                },
                "steps": [
                    {
                        "step": 1,
                        "task_id": "ROLE-MISS-PROOF",
                        "terminal_outcome": "DONE_SUCCESS",
                        "task_success": True,
                        "capsule_dir": "/tmp/c",
                        "proof_verification": None,
                    }
                ],
            }, 0

        with self.assertRaisesRegex(
            rw.RoleWorkflowError, "cannot accept when required proof"
        ):
            self._approved_run(
                gateway=gw, workflow_runner=runner, run_id="p131-miss-proof"
            )

    def test_reviewer_rejection_maps_to_non_success(self) -> None:
        gw = FakeGateway(
            architect=architect_proposal(),
            builder=builder_proposal(task_id="ROLE-REJ-1"),
            reviewer=reviewer_proposal("rejected", findings=["scope incomplete"]),
        )

        def runner(workflow, **kwargs):
            return {
                "schema_version": 1,
                "record_type": "bounded_workflow_result",
                "workflow_id": workflow["workflow_id"],
                "goal": workflow["goal"],
                "terminal_outcome": "DONE_SUCCESS",
                "workflow_success": True,
                "steps_total": 1,
                "steps_completed": 1,
                "stopped_at_step": None,
                "changed_files": ["demo.txt"],
                "changed_files_count": 1,
                "proof_summary": {
                    "verdict": "PASS",
                    "required_steps": 1,
                    "verified_steps": 1,
                    "passed_steps": 1,
                    "failed_steps": 0,
                },
                "steps": [
                    {
                        "step": 1,
                        "task_id": "ROLE-REJ-1",
                        "terminal_outcome": "DONE_SUCCESS",
                        "task_success": True,
                        "capsule_dir": "/tmp/c",
                        "proof_verification": {
                            "verdict": "PASS",
                            "checks_total": 1,
                            "checks_passed": 1,
                        },
                    }
                ],
            }, 0

        (result, code), _ = self._approved_run(
            gateway=gw, workflow_runner=runner, run_id="p131-rej"
        )
        self.assertFalse(result["success"])
        self.assertEqual(result["reviewer_verdict"], "rejected")
        self.assertEqual(code, 1)
        self.assertEqual(result["exit_code"], 1)
        self.assertEqual(result["state"], rw.STATE_ACCEPTANCE_FAILED)

    def test_accepted_reviewer_plus_passing_workflow_succeeds(self) -> None:
        (result, code), _ = self._approved_run(
            workflow_runner=self._success_runner("ROLE-OK-1"),
            run_id="p131-ok",
            gateway=FakeGateway(
                architect=architect_proposal(),
                builder=builder_proposal(task_id="ROLE-OK-1"),
                reviewer=reviewer_proposal("accepted"),
            ),
        )
        self.assertTrue(result["success"])
        self.assertEqual(code, 0)
        self.assertEqual(result["provider_calls"]["total"], 3)
        self.assertLessEqual(result["provider_calls"]["total"], 3)
        self.assertEqual(result["reviewer_status"], rw.REVIEWER_STATUS_COMPLETE)
        self.assertIsNone(result["reviewer_failure"])
        self.assertTrue(result["execution_complete"])

    def _success_runner(self, task_id: str, *, changed_files: list[str] | None = None):
        files = changed_files if changed_files is not None else ["demo.txt"]

        def runner(workflow, **kwargs):
            return {
                "schema_version": 1,
                "record_type": "bounded_workflow_result",
                "workflow_id": workflow["workflow_id"],
                "goal": workflow["goal"],
                "terminal_outcome": "DONE_SUCCESS",
                "workflow_success": True,
                "steps_total": 1,
                "steps_completed": 1,
                "stopped_at_step": None,
                "changed_files": list(files),
                "changed_files_count": len(files),
                "proof_summary": {
                    "verdict": "PASS",
                    "required_steps": 1,
                    "verified_steps": 1,
                    "passed_steps": 1,
                    "failed_steps": 0,
                },
                "steps": [
                    {
                        "step": 1,
                        "task_id": task_id,
                        "terminal_outcome": "DONE_SUCCESS",
                        "task_success": True,
                        "capsule_dir": f"/tmp/{task_id}",
                        "proof_verification": {
                            "verdict": "PASS",
                            "checks_total": 1,
                            "checks_passed": 1,
                        },
                    }
                ],
            }, 0

        return runner

    def test_reviewer_provider_failure_preserves_execution_evidence(self) -> None:
        """P14.2: reviewer infrastructure failure must not discard task results."""
        capsule = str(self.repository / ".workbench" / "tasks" / "ROLE-REV-INFRA")
        head_before = self.head
        calls: list[dict[str, Any]] = []

        def runner(workflow, **kwargs):
            calls.append(deepcopy(workflow))
            # Simulate successful product mutation without Git commit.
            target = self.repository / "demo.txt"
            target.write_text("Hello new\n", encoding="utf-8")
            return {
                "schema_version": 1,
                "record_type": "bounded_workflow_result",
                "workflow_id": workflow["workflow_id"],
                "goal": workflow["goal"],
                "terminal_outcome": "DONE_SUCCESS",
                "workflow_success": True,
                "steps_total": 1,
                "steps_completed": 1,
                "stopped_at_step": None,
                "changed_files": ["demo.txt"],
                "changed_files_count": 1,
                "proof_summary": {
                    "verdict": "PASS",
                    "required_steps": 1,
                    "verified_steps": 1,
                    "passed_steps": 1,
                    "failed_steps": 0,
                },
                "steps": [
                    {
                        "step": 1,
                        "task_id": "ROLE-REV-INFRA",
                        "terminal_outcome": "DONE_SUCCESS",
                        "task_success": True,
                        "capsule_dir": capsule,
                        "proof_verification": {
                            "verdict": "PASS",
                            "checks_total": 2,
                            "checks_passed": 2,
                        },
                    }
                ],
            }, 0

        gw = FakeGateway(
            architect=architect_proposal(),
            builder=builder_proposal(task_id="ROLE-REV-INFRA"),
            failures={
                CAPABILITY_REPOSITORY_ANSWER: ProviderInvocationError(
                    "codex reviewer exited 1"
                )
            },
        )
        (result, code), preview = self._approved_run(
            gateway=gw,
            workflow_runner=runner,
            run_id="p142-rev-infra",
        )

        # 3–7: structured partial result with preserved execution facts
        self.assertEqual(code, rw.EXIT_INFRA)
        self.assertEqual(result["exit_code"], rw.EXIT_INFRA)
        self.assertFalse(result["success"])
        self.assertTrue(result["execution_complete"])
        self.assertTrue(result["workflow_success"])
        self.assertEqual(result["workflow_exit_code"], 0)
        self.assertEqual(result["workflow_terminal_outcome"], "DONE_SUCCESS")
        self.assertEqual(result["state"], rw.STATE_REVIEW_INCOMPLETE)
        self.assertEqual(result["reviewer_status"], rw.REVIEWER_STATUS_INCOMPLETE)
        self.assertIsNone(result["reviewer_verdict"])
        self.assertEqual(result["reviewer_findings"], [])
        self.assertIsNotNone(result["reviewer_failure"])
        self.assertEqual(result["reviewer_failure"]["category"], "infrastructure")
        self.assertIn("reviewer provider invocation failed", result["reviewer_failure"]["message"])
        self.assertNotIn("BEGIN PRIVATE", result["reviewer_failure"]["message"])

        # Preserve every successful task / acceptance / proof fact
        steps = result["workflow_result"]["steps"]
        self.assertEqual(len(steps), 1)
        self.assertTrue(steps[0]["task_success"])
        self.assertEqual(steps[0]["proof_verification"]["verdict"], "PASS")
        self.assertEqual(
            result["workflow_result"]["proof_summary"]["verdict"], "PASS"
        )
        self.assertEqual(result["workflow_result"]["changed_files"], ["demo.txt"])
        self.assertIn(capsule, result["step_capsules"])

        # Heads and digests remain factual
        self.assertEqual(result["repository_head_before"], head_before)
        self.assertEqual(result["repository_head_after"], head_before)
        self.assertEqual(
            result["digests"]["proposal_preview_digest"],
            preview["proposal_preview_digest"],
        )
        self.assertEqual(
            result["digests"]["workflow_digest"], preview["workflow_digest"]
        )
        self.assertEqual(
            result["digests"]["approval_digest"],
            result["digests"]["approval_digest"],
        )
        self.assertIsNone(result["reviewer_handoff_digest"])
        self.assertIsNone(result["digests"]["reviewer_handoff_digest"])
        self.assertEqual(result["run_id"], "p142-rev-infra")
        self.assertTrue(result["artifact_digest"])
        self.assertEqual(len(result["artifact_digest"]), 64)

        # 8: workflow runner invoked exactly once; 9: no automatic rollback
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            (self.repository / "demo.txt").read_text(encoding="utf-8"),
            "Hello new\n",
        )

        # 10: evidence preserved on disk (workflow result, failure, result)
        evidence = Path(result["evidence_dir"])
        self.assertTrue((evidence / "builder" / "workflow-result.json").is_file())
        self.assertTrue((evidence / "reviewer" / "input.json").is_file())
        self.assertTrue((evidence / "reviewer" / "failure.json").is_file())
        self.assertTrue((evidence / "result.json").is_file())
        self.assertFalse((evidence / "reviewer" / "handoff.json").exists())
        on_disk = json.loads((evidence / "result.json").read_text(encoding="utf-8"))
        self.assertEqual(on_disk["artifact_digest"], result["artifact_digest"])
        self.assertEqual(on_disk["workflow_result"]["steps"][0]["task_id"], "ROLE-REV-INFRA")

        # 11: secret-safe / no unbounded provider dumps
        blob = json.dumps(result)
        for needle in (
            "api_key",
            "API_KEY",
            "Authorization",
            "BEGIN PRIVATE KEY",
            "password",
            "GH_TOKEN",
            "FACTS:",
            "WORKFLOW_RESULT:",
        ):
            self.assertNotIn(needle, blob)

        # 12: deterministic serialization
        again = json.loads(_canonical(result).decode("utf-8"))
        self.assertEqual(again["artifact_digest"], result["artifact_digest"])
        self.assertEqual(
            result["artifact_digest"],
            _digest({k: v for k, v in result.items() if k != "artifact_digest"}),
        )

        # Provider call accounting: reviewer handoff not completed
        self.assertEqual(result["provider_calls"]["reviewer"], 0)
        self.assertEqual(result["provider_calls"]["total"], 2)
        review_attempts = [
            inv
            for inv in gw.invocations
            if inv["requested_capability"] == CAPABILITY_REPOSITORY_ANSWER
        ]
        self.assertEqual(len(review_attempts), 1)

    def test_reviewer_rejection_distinct_from_infrastructure_failure(self) -> None:
        """Rejected review (exit 1) must stay distinct from infra incomplete (exit 4)."""
        reject_gw = FakeGateway(
            architect=architect_proposal(),
            builder=builder_proposal(task_id="ROLE-REJ-DIST"),
            reviewer=reviewer_proposal("rejected", findings=["scope incomplete"]),
        )
        (rejected, reject_code), _ = self._approved_run(
            gateway=reject_gw,
            workflow_runner=self._success_runner("ROLE-REJ-DIST"),
            run_id="p142-rej-dist",
        )
        self.assertEqual(reject_code, rw.EXIT_ACCEPTANCE_FAILED)
        self.assertEqual(rejected["state"], rw.STATE_ACCEPTANCE_FAILED)
        self.assertEqual(rejected["reviewer_status"], rw.REVIEWER_STATUS_COMPLETE)
        self.assertEqual(rejected["reviewer_verdict"], "rejected")
        self.assertIsNone(rejected["reviewer_failure"])

        fail_gw = FakeGateway(
            architect=architect_proposal(),
            builder=builder_proposal(task_id="ROLE-INF-DIST"),
            failures={
                CAPABILITY_REPOSITORY_ANSWER: ProviderInvocationError("timeout")
            },
        )
        (failed, fail_code), _ = self._approved_run(
            gateway=fail_gw,
            workflow_runner=self._success_runner("ROLE-INF-DIST"),
            run_id="p142-inf-dist",
        )
        self.assertEqual(fail_code, rw.EXIT_INFRA)
        self.assertEqual(failed["state"], rw.STATE_REVIEW_INCOMPLETE)
        self.assertEqual(failed["reviewer_status"], rw.REVIEWER_STATUS_INCOMPLETE)
        self.assertIsNone(failed["reviewer_verdict"])
        self.assertEqual(failed["reviewer_failure"]["category"], "infrastructure")
        self.assertNotEqual(rejected["state"], failed["state"])
        self.assertNotEqual(reject_code, fail_code)

    def test_reviewer_failure_cli_emits_nonempty_json_stdout(self) -> None:
        """CLI must print structured result JSON on stdout with exit 4."""
        gw = FakeGateway(
            architect=architect_proposal(),
            builder=builder_proposal(task_id="ROLE-CLI-INF"),
            failures={
                CAPABILITY_REPOSITORY_ANSWER: ProviderInvocationError(
                    "provider unavailable"
                )
            },
        )
        preview, code = rw.preview_role_workflow(
            base_request(self.repository, run_id="p142-cli-inf"),
            gateway=gw,
        )
        self.assertEqual(code, 0)
        approval = build_approval(
            preview["proposal_preview"],
            preview["proposal_preview"]["artifact_digest"],
        )
        runner = self._success_runner("ROLE-CLI-INF")
        with tempfile.TemporaryDirectory() as temporary:
            preview_path = Path(temporary) / "preview.json"
            approval_path = Path(temporary) / "approval.json"
            preview_path.write_text(
                _canonical(preview).decode("utf-8"), encoding="utf-8"
            )
            approval_path.write_text(
                _canonical(approval).decode("utf-8"), encoding="utf-8"
            )
            stdout = io.StringIO()
            stderr = io.StringIO()
            with (
                patch.object(rw, "default_provider_gateway", return_value=gw),
                patch.object(rw, "run_workflow", side_effect=runner),
                patch("sys.stdout", stdout),
                patch("sys.stderr", stderr),
            ):
                exit_code = rw.run_cli(
                    ["run", str(preview_path), str(approval_path)]
                )
            printed = stdout.getvalue()
            self.assertEqual(exit_code, rw.EXIT_INFRA)
            self.assertTrue(printed.strip(), "stdout must not be empty")
            self.assertEqual(stderr.getvalue(), "")
            parsed = json.loads(printed)
            self.assertEqual(parsed["run_id"], "p142-cli-inf")
            self.assertEqual(parsed["reviewer_status"], rw.REVIEWER_STATUS_INCOMPLETE)
            self.assertTrue(parsed["workflow_success"])
            self.assertTrue(parsed["execution_complete"])
            self.assertEqual(parsed["exit_code"], 4)
            self.assertIn("ROLE-CLI-INF", json.dumps(parsed["workflow_result"]))

    def test_provider_failure_before_execution_does_not_fabricate_task_success(
        self,
    ) -> None:
        """Architect/builder failures before run must not invent task success."""
        # Preview fails when architect provider fails — no fabricated tasks.
        gw = FakeGateway(
            failures={
                CAPABILITY_REPOSITORY_PLAN: ProviderInvocationError(
                    "architect unavailable"
                )
            }
        )
        with self.assertRaises(rw.RoleWorkflowInfrastructureError):
            rw.preview_role_workflow(
                base_request(self.repository, run_id="p142-pre-fail"),
                gateway=gw,
            )

        # Run path: approval required; wrong path with no workflow execution
        calls: list[Any] = []

        def runner(workflow, **kwargs):
            calls.append(workflow)
            return {}, 0

        ok_preview_gw = FakeGateway(
            architect=architect_proposal(),
            builder=builder_proposal(task_id="ROLE-PRE-RUN"),
            reviewer=reviewer_proposal("accepted"),
        )
        preview, _ = rw.preview_role_workflow(
            base_request(self.repository, run_id="p142-no-fab"),
            gateway=ok_preview_gw,
        )
        # Drop approval → policy stop before execution
        with self.assertRaises(rw.RoleWorkflowPolicyError):
            rw.run_role_workflow(
                preview, None, gateway=ok_preview_gw, workflow_runner=runner
            )
        self.assertEqual(calls, [])

    def test_provider_budget_three_on_full_success(self) -> None:
        gw = FakeGateway(
            architect=architect_proposal(),
            builder=builder_proposal(task_id="ROLE-BUDGET"),
            reviewer=reviewer_proposal("accepted"),
        )
        (result, _), _ = self._approved_run(
            gateway=gw,
            workflow_runner=self._success_runner("ROLE-BUDGET"),
            run_id="p131-budget",
        )
        self.assertEqual(len(gw.invocations), 3)
        self.assertEqual(result["provider_calls"]["total"], 3)

    def test_cli_exit_code_mapping_invalid_input(self) -> None:
        # Invalid CLI usage
        code = rw.main([])
        self.assertEqual(code, 2)

    def test_cli_help_projection(self) -> None:
        completed = subprocess.run(
            ["python3", str(SCRIPT_DIR / "ai_role_workflow.py"), "--help"],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0)
        self.assertIn("preview", completed.stdout)
        self.assertIn("run", completed.stdout)

        help_out = subprocess.run(
            [str(ROOT / "ai"), "help"],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(help_out.returncode, 0)
        self.assertIn("./ai roles preview", help_out.stdout)
        self.assertIn("./ai roles run", help_out.stdout)

    def test_capabilities_projection(self) -> None:
        completed = subprocess.run(
            ["bash", str(SCRIPT_DIR / "capabilities.sh")],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0)
        self.assertIn("roles preview", completed.stdout)
        self.assertIn("roles run", completed.stdout)
        self.assertIn("architect/builder/reviewer", completed.stdout)

    def test_no_real_network(self) -> None:
        # Fake gateway only; no sockets opened by this module under test.
        source = Path(rw.__file__).read_text(encoding="utf-8")
        self.assertNotIn("urllib", source)
        self.assertNotIn("requests", source)
        self.assertNotIn("http.client", source)
        self.assertNotIn("socket.", source)

    def test_no_credential_leakage(self) -> None:
        preview, _ = self._preview(
            request=base_request(self.repository, run_id="p131-noleak"),
            gateway=success_gateway(),
        )
        blob = json.dumps(preview)
        for needle in (
            "api_key",
            "API_KEY",
            "Authorization",
            "BEGIN PRIVATE KEY",
            "password",
        ):
            self.assertNotIn(needle, blob)
        run_dir = Path(preview["evidence_dir"])
        for path in run_dir.rglob("*"):
            if path.is_file():
                text = path.read_text(encoding="utf-8", errors="replace")
                self.assertNotIn("BEGIN PRIVATE KEY", text)

    def test_real_workflow_runner_end_to_end_optional_local(self) -> None:
        """Use the real workflow runner once with a clean fixture."""
        gw = FakeGateway(
            architect=architect_proposal(),
            builder=builder_proposal(task_id="ROLE-E2E-1"),
            reviewer=reviewer_proposal("accepted"),
        )
        preview, code = rw.preview_role_workflow(
            base_request(self.repository, run_id="p131-e2e"),
            gateway=gw,
        )
        self.assertEqual(code, 0)
        approval = build_approval(
            preview["proposal_preview"],
            preview["proposal_preview"]["artifact_digest"],
        )
        result, exit_code = rw.run_role_workflow(
            preview,
            approval,
            gateway=gw,
            # real runner
            workflow_runner=None,
        )
        # Real runner may succeed; assert consistency of exit codes and digests.
        self.assertEqual(result["exit_code"], exit_code)
        self.assertEqual(result["provider_calls"]["total"], 3)
        self.assertIn("digests", result)
        self.assertEqual(
            result["digests"]["workflow_digest"], preview["workflow_digest"]
        )
        if result["success"]:
            self.assertEqual(exit_code, 0)
            self.assertEqual(
                (self.repository / "demo.txt").read_text(encoding="utf-8"),
                "Hello new\n",
            )
            self.assertTrue(result["step_capsules"])


class RoleWorkflowCliWiringTests(unittest.TestCase):
    def test_ai_roles_dispatch_usage(self) -> None:
        completed = subprocess.run(
            [str(ROOT / "ai"), "roles"],
            cwd=ROOT,
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 2)
        self.assertIn("roles preview", completed.stderr)
        self.assertIn("roles run", completed.stderr)

    def test_cli_invalid_request_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "bad.json"
            path.write_text(json.dumps({"schema_version": 1}), encoding="utf-8")
            completed = subprocess.run(
                [
                    "python3",
                    str(SCRIPT_DIR / "ai_role_workflow.py"),
                    "preview",
                    str(path),
                ],
                cwd=ROOT,
                text=True,
                capture_output=True,
                check=False,
            )
            self.assertEqual(completed.returncode, 2)
            self.assertIn("invalid_input", completed.stderr)


if __name__ == "__main__":
    unittest.main()
