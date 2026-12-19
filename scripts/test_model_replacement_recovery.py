#!/usr/bin/env python3
"""P6.7 deterministic bounded Ollama model-replacement recovery tests."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any, Callable
from unittest.mock import patch


SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import ai_agent_runner  # noqa: E402
from ai_agent_runner import plan_agent_request  # noqa: E402
from ai_provider_gateway import (  # noqa: E402
    CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL,
    ProviderContractError,
    ProviderGateway,
    ProviderGatewayError,
    ProviderInvocationError,
)
from ai_provider_ollama import OLLAMA_MODEL_ENV, OllamaProviderAdapter  # noqa: E402
from ai_task_runner import RepositoryBaselineError  # noqa: E402
from ai_workflow_runner import WorkflowContractError  # noqa: E402


OLD_MODEL = "yi-coder:1.5b"
NEW_MODEL = "qwen2.5-coder:1.5b"


def command(argv: list[str], cwd: Path) -> str:
    return subprocess.run(
        argv, cwd=cwd, text=True, capture_output=True, check=True
    ).stdout.strip()


def create_repository(root: Path) -> Path:
    repository = root / "repository"
    repository.mkdir()
    command(["git", "init", "-q"], repository)
    command(["git", "config", "user.name", "Recovery Test"], repository)
    command(["git", "config", "user.email", "recovery@example.invalid"], repository)
    (repository / "value.py").write_text("VALUE = 'old'\n", encoding="utf-8")
    (repository / "test_value.py").write_text(
        "from pathlib import Path\n"
        "assert \"VALUE = 'new'\" in Path('value.py').read_text(encoding='utf-8')\n",
        encoding="utf-8",
    )
    command(["git", "add", "."], repository)
    command(["git", "commit", "-qm", "baseline"], repository)
    return repository


def tracked_digest(repository: Path) -> str:
    digest = hashlib.sha256()
    paths = command(["git", "ls-files"], repository).splitlines()
    for relative in paths:
        digest.update(relative.encode())
        digest.update(b"\0")
        digest.update((repository / relative).read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def baseline(repository: Path) -> dict[str, str]:
    return {
        "head": command(["git", "rev-parse", "HEAD"], repository),
        "status": command(["git", "status", "--short"], repository),
        "tracked_digest": tracked_digest(repository),
    }


def proposal() -> dict[str, Any]:
    return {
        "steps": [{
            "task_id": "MODEL-RECOVERY-1",
            "target_file": "value.py",
            "edit": {
                "type": "exact_text_replace",
                "old_text": "VALUE = 'old'\n",
                "new_text": "VALUE = 'new'\n",
                "content": "",
            },
            "acceptance_argv": ["python3", "test_value.py"],
            "verify_proof": True,
        }]
    }


def request(repository: Path, provider: str = "ollama") -> dict[str, Any]:
    return {
        "objective": "Replace the fixture value.",
        "repository": str(repository),
        "constraints": ["Plan only; do not execute."],
        "provider": provider,
    }


class Exchange:
    def __init__(
        self,
        inventory: Any,
        *,
        response_model: str = NEW_MODEL,
        response_body: Any | None = None,
        before_generate: Callable[[], None] | None = None,
    ) -> None:
        self.inventory = inventory
        self.response_model = response_model
        self.response_body = proposal() if response_body is None else response_body
        self.before_generate = before_generate
        self.requests: list[dict[str, Any]] = []

    def __call__(self, path: str, payload: Any, timeout: int) -> Any:
        if path == "/api/tags":
            self.requests.append({"path": path, "model": None})
            if isinstance(self.inventory, Exception):
                raise self.inventory
            return self.inventory
        if self.before_generate is not None:
            self.before_generate()
        self.requests.append({"path": path, "model": payload["model"]})
        if isinstance(self.response_body, bytes):
            return self.response_body
        if isinstance(self.response_body, dict) and "done" in self.response_body:
            return self.response_body
        response = self.response_body
        if not isinstance(response, str):
            response = json.dumps(response, separators=(",", ":"))
        return {"done": True, "model": self.response_model, "response": response}

    @property
    def generations(self) -> list[dict[str, Any]]:
        return [item for item in self.requests if item["path"] == "/api/generate"]


def assert_unchanged(repository: Path, before: dict[str, str]) -> None:
    assert baseline(repository) == before
    assert not (repository / ".workbench").exists()


def expect_failure(
    repository: Path,
    exchange: Exchange,
    error_types: tuple[type[BaseException], ...],
    *,
    gateway: ProviderGateway | None = None,
    agent_request: dict[str, Any] | None = None,
) -> dict[str, Any]:
    before = baseline(repository)
    selected_gateway = gateway or ProviderGateway([OllamaProviderAdapter()])
    with patch("ai_provider_ollama._request_json", side_effect=exchange):
        try:
            plan_agent_request(
                agent_request or request(repository), gateway=selected_gateway
            )
        except error_types as exc:
            evidence = {
                "result": None,
                "error_category": (
                    "invalid_input"
                    if isinstance(exc, (ProviderContractError, WorkflowContractError))
                    else "policy_stop"
                    if isinstance(exc, RepositoryBaselineError)
                    else "provider_error"
                ),
                "exception_type": type(exc).__name__,
                "invocation_count": len(exchange.generations),
                "generation_models": [item["model"] for item in exchange.generations],
                "before": before,
                "after": baseline(repository),
            }
        else:
            raise AssertionError("Expected fail-closed planning failure.")
    assert len(exchange.generations) <= 1
    assert_unchanged(repository, before)
    return evidence


def test_explicit_model_replacement_recovers_once_without_execution() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        before = baseline(repository)
        gateway = ProviderGateway([OllamaProviderAdapter()])
        old_exchange = Exchange({"models": [{"name": OLD_MODEL}]})
        with patch.dict(os.environ, {OLLAMA_MODEL_ENV: OLD_MODEL}, clear=False), patch(
            "ai_provider_ollama._request_json", side_effect=old_exchange
        ):
            initial = gateway.status(
                "ollama", requested_capability=CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL
            )
        assert initial["availability"] == "available"
        assert initial["readiness"] == "ready"
        assert initial["selected_model"] == OLD_MODEL
        assert initial["requested_capability_supported"] is True

        replacement_exchange = Exchange({"models": [{"name": NEW_MODEL}]})
        with patch.dict(os.environ, {OLLAMA_MODEL_ENV: NEW_MODEL}, clear=False), patch(
            "ai_provider_ollama._request_json", side_effect=replacement_exchange
        ):
            replacement = gateway.status(
                "ollama", requested_capability=CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL
            )
            workflow = plan_agent_request(request(repository), gateway=gateway)
        evidence = {
            "initial_selected_model": initial["selected_model"],
            "replacement_selected_model": replacement["selected_model"],
            "provider_id": replacement["provider"]["provider_id"],
            "capability": replacement["requested_capability"],
            "capability_supported": replacement["requested_capability_supported"],
            "invocation_count": len(replacement_exchange.generations),
            "generation_request_model": replacement_exchange.generations[0]["model"],
            "returned_response_model": replacement_exchange.response_model,
            "result": workflow["record_type"],
            "cli_exit_code": 0,
            "before": before,
            "after": baseline(repository),
        }
        assert replacement["availability"] == "available"
        assert replacement["readiness"] == "ready"
        assert replacement["selected_model"] == NEW_MODEL
        assert evidence["provider_id"] == "ollama"
        assert evidence["capability"] == CAPABILITY_BOUNDED_WORKFLOW_PROPOSAL
        assert evidence["capability_supported"] is True
        assert evidence["invocation_count"] == 1
        assert evidence["generation_request_model"] == NEW_MODEL
        assert evidence["returned_response_model"] == NEW_MODEL
        assert workflow["record_type"] == "bounded_workflow"
        assert len(workflow["steps"]) == 1
        assert_unchanged(repository, before)


def test_absent_old_and_replacement_models_stop_before_generation() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        for selected, inventory in (
            (OLD_MODEL, {"models": [{"name": NEW_MODEL}]}),
            (NEW_MODEL, {"models": [{"name": OLD_MODEL}]}),
        ):
            exchange = Exchange(inventory)
            with patch.dict(os.environ, {OLLAMA_MODEL_ENV: selected}, clear=False):
                evidence = expect_failure(repository, exchange, (ProviderGatewayError,))
            assert evidence["error_category"] == "provider_error"
            assert evidence["invocation_count"] == 0


def test_invalid_model_identifier_is_stable_invalid_input() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        exchange = Exchange({"models": [{"name": NEW_MODEL}]})
        with patch.dict(os.environ, {OLLAMA_MODEL_ENV: "../unsafe"}, clear=False):
            evidence = expect_failure(repository, exchange, (ProviderContractError,))
        assert evidence["error_category"] == "invalid_input"
        assert evidence["invocation_count"] == 0


def test_malformed_inventory_fails_provider_readiness() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        for inventory in ({}, {"models": "bad"}, {"models": [{}]}):
            exchange = Exchange(inventory)
            with patch.dict(os.environ, {OLLAMA_MODEL_ENV: NEW_MODEL}, clear=False):
                evidence = expect_failure(repository, exchange, (ProviderGatewayError,))
            assert evidence["error_category"] == "provider_error"
            assert evidence["invocation_count"] == 0


def test_malformed_generation_envelope_and_json_fail_once() -> None:
    malformed = (
        {"done": True, "model": NEW_MODEL, "response": "{}", "extra": True},
        {"done": False, "model": NEW_MODEL, "response": "{}"},
        "not-json",
    )
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        for body in malformed:
            exchange = Exchange({"models": [{"name": NEW_MODEL}]}, response_body=body)
            with patch.dict(os.environ, {OLLAMA_MODEL_ENV: NEW_MODEL}, clear=False):
                evidence = expect_failure(repository, exchange, (ProviderInvocationError,))
            assert evidence["error_category"] == "provider_error"
            assert evidence["invocation_count"] == 1
            assert evidence["generation_models"] == [NEW_MODEL]


def test_old_and_unknown_response_model_identities_fail_once() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        for returned_model in (OLD_MODEL, "unknown:1.5b"):
            exchange = Exchange(
                {"models": [{"name": NEW_MODEL}]}, response_model=returned_model
            )
            with patch.dict(os.environ, {OLLAMA_MODEL_ENV: NEW_MODEL}, clear=False):
                evidence = expect_failure(repository, exchange, (ProviderInvocationError,))
            assert evidence["invocation_count"] == 1
            assert evidence["generation_models"] == [NEW_MODEL]


def test_wrong_provider_and_changed_capability_never_generate() -> None:
    class ChangedCapabilityAdapter(OllamaProviderAdapter):
        def capability_contract(self) -> dict[str, Any]:
            value = super().capability_contract()
            value["capabilities"] = ["changed_capability"]
            return value

    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        wrong = Exchange({"models": [{"name": NEW_MODEL}]})
        evidence = expect_failure(
            repository,
            wrong,
            (ProviderContractError,),
            agent_request=request(repository, provider="unknown"),
        )
        assert evidence["invocation_count"] == 0
        changed = Exchange({"models": [{"name": NEW_MODEL}]})
        gateway = ProviderGateway([ChangedCapabilityAdapter()])
        with patch.dict(os.environ, {OLLAMA_MODEL_ENV: NEW_MODEL}, clear=False):
            evidence = expect_failure(
                repository, changed, (ProviderGatewayError,), gateway=gateway
            )
        assert evidence["invocation_count"] == 0


def test_status_and_invocation_model_disagreement_fails_before_generation() -> None:
    class SelectionChangingAdapter(OllamaProviderAdapter):
        def invoke(self, invocation: dict[str, Any]) -> Any:
            os.environ[OLLAMA_MODEL_ENV] = OLD_MODEL
            return super().invoke(invocation)

    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        exchange = Exchange({"models": [{"name": NEW_MODEL}]})
        gateway = ProviderGateway([SelectionChangingAdapter()])
        with patch.dict(os.environ, {OLLAMA_MODEL_ENV: NEW_MODEL}, clear=False):
            evidence = expect_failure(
                repository,
                exchange,
                (ProviderInvocationError,),
                gateway=gateway,
            )
        assert evidence["invocation_count"] == 0


def test_repository_drift_fails_without_real_fixture_mutation() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        exchange = Exchange({"models": [{"name": NEW_MODEL}]})
        real_capture = ai_agent_runner.capture_repository_baseline
        calls = 0

        def drift_on_second_capture(path: Path) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            value = real_capture(path)
            if calls == 2:
                return {**value, "status_short": " M value.py", "dirty": True}
            return value

        with patch.dict(os.environ, {OLLAMA_MODEL_ENV: NEW_MODEL}, clear=False), patch(
            "ai_provider_ollama._request_json", side_effect=exchange
        ), patch(
            "ai_agent_runner.capture_repository_baseline", side_effect=drift_on_second_capture
        ):
            evidence = expect_failure(
                repository, exchange, (RepositoryBaselineError,)
            )
        assert evidence["error_category"] == "policy_stop"
        assert evidence["invocation_count"] == 1


def test_cli_provider_error_is_exit_four_and_never_falls_back() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        before = baseline(repository)
        exchange = Exchange({"models": [{"name": OLD_MODEL}]})
        gateway = ProviderGateway([OllamaProviderAdapter()])
        stdout = io.StringIO()
        stderr = io.StringIO()
        with patch.dict(os.environ, {OLLAMA_MODEL_ENV: NEW_MODEL}, clear=False), patch(
            "ai_provider_ollama._request_json", side_effect=exchange
        ), patch(
            "ai_agent_runner.default_provider_gateway", return_value=gateway
        ), patch("sys.stdin", io.StringIO(json.dumps(request(repository)))), redirect_stdout(
            stdout
        ), redirect_stderr(stderr):
            exit_code = ai_agent_runner.main(["plan", "-"])
        error = json.loads(stderr.getvalue())
        assert exit_code == 4
        assert stdout.getvalue() == ""
        assert error["record_type"] == "agent_cli_error"
        assert error["error_category"] == "provider_error"
        assert exchange.generations == []
        assert_unchanged(repository, before)


def main() -> None:
    tests = [
        test_explicit_model_replacement_recovers_once_without_execution,
        test_absent_old_and_replacement_models_stop_before_generation,
        test_invalid_model_identifier_is_stable_invalid_input,
        test_malformed_inventory_fails_provider_readiness,
        test_malformed_generation_envelope_and_json_fail_once,
        test_old_and_unknown_response_model_identities_fail_once,
        test_wrong_provider_and_changed_capability_never_generate,
        test_status_and_invocation_model_disagreement_fails_before_generation,
        test_repository_drift_fails_without_real_fixture_mutation,
        test_cli_provider_error_is_exit_four_and_never_falls_back,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} P6.7 model replacement recovery tests passed.")


if __name__ == "__main__":
    main()
