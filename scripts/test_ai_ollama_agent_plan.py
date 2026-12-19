#!/usr/bin/env python3
"""P6.4 focused tests for canonical local bounded proposal planning."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import patch


SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from ai_agent_runner import plan_agent_request  # noqa: E402
from ai_provider_gateway import (  # noqa: E402
    ProviderGateway,
    ProviderInvocationError,
    ProviderNotReadyError,
    ProviderUnavailableError,
)
from ai_provider_ollama import (  # noqa: E402
    DEFAULT_OLLAMA_MODEL,
    MAX_PROPOSAL_BYTES,
    OLLAMA_ENDPOINT,
    OllamaProviderAdapter,
)
from ai_workflow_runner import WorkflowContractError  # noqa: E402


def command(argv: list[str], cwd: Path) -> str:
    return subprocess.run(
        argv, cwd=cwd, text=True, capture_output=True, check=True
    ).stdout.strip()


def create_repository(root: Path) -> Path:
    repository = root / "repository"
    repository.mkdir()
    command(["git", "init", "-q"], repository)
    command(["git", "config", "user.name", "Ollama Plan Test"], repository)
    command(["git", "config", "user.email", "ollama@example.invalid"], repository)
    (repository / "value.txt").write_text("old\n", encoding="utf-8")
    (repository / "test_value.py").write_text(
        "from pathlib import Path\n"
        "assert Path('value.txt').read_text(encoding='utf-8') == 'new\\n'\n",
        encoding="utf-8",
    )
    (repository / ".gitignore").write_text(".workbench/\n", encoding="utf-8")
    command(["git", "add", "."], repository)
    command(["git", "commit", "-qm", "baseline"], repository)
    return repository


def proposal() -> dict[str, Any]:
    return {
        "steps": [
            {
                "task_id": "OLLAMA-STEP-1",
                "target_file": "value.txt",
                "edit": {
                    "type": "exact_text_replace",
                    "old_text": "old\n",
                    "new_text": "new\n",
                    "content": "",
                },
                "acceptance_argv": ["python3", "-c", "from pathlib import Path; assert Path('value.txt').read_text() == 'new\\n'"],
                "verify_proof": True,
            }
        ]
    }


def request(repository: Path) -> dict[str, Any]:
    return {
        "objective": "Update the explicit value.",
        "repository": str(repository),
        "constraints": ["Change only value.txt."],
        "provider": "ollama",
    }


def test_explicit_ollama_plan_is_canonical_bounded_and_read_only() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        before_head = command(["git", "rev-parse", "HEAD"], repository)
        captured: list[tuple[str, Any]] = []

        def mocked_request(path: str, payload: Any, timeout: int) -> Any:
            captured.append((path, payload))
            if path == "/api/tags":
                return {"models": [{"name": DEFAULT_OLLAMA_MODEL}]}
            return {
                "done": True,
                "model": DEFAULT_OLLAMA_MODEL,
                "response": json.dumps(proposal(), separators=(",", ":")),
            }

        gateway = ProviderGateway([OllamaProviderAdapter()])
        with patch("ai_provider_ollama._request_json", side_effect=mocked_request):
            workflow = plan_agent_request(request(repository), gateway=gateway)

        assert workflow["record_type"] == "bounded_workflow"
        assert workflow["steps"][0]["task_spec"]["target_file"] == "value.txt"
        assert [item[0] for item in captured] == ["/api/tags", "/api/generate"]
        payload = captured[1][1]
        assert payload["model"] == DEFAULT_OLLAMA_MODEL
        assert payload["stream"] is False
        assert payload["options"] == {
            "num_predict": 4096,
            "seed": 0,
            "temperature": 0,
        }
        assert payload["format"]["additionalProperties"] is False
        assert "tools" not in payload
        assert "tool calls" in payload["prompt"]
        assert "Return exactly one JSON object" in payload["prompt"]
        assert "Do not inspect or request repository files" in payload["prompt"]
        assert "Inspect only necessary repository files" not in payload["prompt"]
        assert json.dumps(request(repository), sort_keys=True, separators=(",", ":")) in payload["prompt"]
        assert command(["git", "rev-parse", "HEAD"], repository) == before_head
        assert command(["git", "status", "--short"], repository) == ""
        assert (repository / "value.txt").read_text(encoding="utf-8") == "old\n"
        assert not (repository / ".workbench").exists()


def test_unavailable_and_missing_model_stop_before_generation() -> None:
    adapter = OllamaProviderAdapter()
    gateway = ProviderGateway([adapter])
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        for response, error_type in (
            (ProviderInvocationError("offline"), ProviderUnavailableError),
            ({"models": [{"name": "other:local"}]}, ProviderNotReadyError),
        ):
            paths: list[str] = []

            def mocked_request(path: str, payload: Any, timeout: int) -> Any:
                paths.append(path)
                if isinstance(response, Exception):
                    raise response
                return response

            with patch("ai_provider_ollama._request_json", side_effect=mocked_request):
                try:
                    plan_agent_request(request(repository), gateway=gateway)
                except error_type:
                    pass
                else:
                    raise AssertionError(f"Expected {error_type.__name__}.")
            assert paths == ["/api/tags"]


def test_invalid_and_extra_generation_output_fail_closed() -> None:
    adapter = OllamaProviderAdapter()
    bad_outputs = ("", "not-json", "```json\n{}\n```", "{} trailing", "[]", "{}{}")
    for output in bad_outputs:
        with patch(
            "ai_provider_ollama._request_json",
            return_value={"done": True, "model": DEFAULT_OLLAMA_MODEL, "response": output},
        ):
            try:
                adapter.invoke(
                    {
                        "output_schema": {"type": "object"},
                        "prompt": "explicit",
                    }
                )
            except ProviderInvocationError:
                pass
            else:
                raise AssertionError(f"Expected rejection for {output!r}.")


def test_oversized_generation_output_fails_closed() -> None:
    response = "{" + (" " * MAX_PROPOSAL_BYTES) + "}"
    with patch(
        "ai_provider_ollama._request_json",
        return_value={"done": True, "model": DEFAULT_OLLAMA_MODEL, "response": response},
    ):
        try:
            OllamaProviderAdapter().invoke(
                {"output_schema": {"type": "object"}, "prompt": "explicit"}
            )
        except ProviderInvocationError:
            pass
        else:
            raise AssertionError("Expected oversized output rejection.")


def test_out_of_contract_workflows_fail_canonical_validation() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        repository = create_repository(Path(temporary))
        invalid = (
            {},
            {"steps": []},
            {"steps": proposal()["steps"] * 4},
            {"steps": [{**proposal()["steps"][0], "unsupported": True}]},
        )
        for value in invalid:
            gateway = ProviderGateway([OllamaProviderAdapter()])

            def mocked_request(path: str, payload: Any, timeout: int) -> Any:
                if path == "/api/tags":
                    return {"models": [{"name": DEFAULT_OLLAMA_MODEL}]}
                return {
                    "done": True,
                    "model": DEFAULT_OLLAMA_MODEL,
                    "response": json.dumps(value),
                }

            with patch("ai_provider_ollama._request_json", side_effect=mocked_request):
                try:
                    plan_agent_request(request(repository), gateway=gateway)
                except WorkflowContractError:
                    pass
                else:
                    raise AssertionError(f"Expected invalid workflow rejection: {value!r}")
            assert command(["git", "status", "--short"], repository) == ""
            assert not (repository / ".workbench").exists()


def test_adapter_source_has_no_external_authority_or_fallback() -> None:
    source = (SCRIPT_DIR / "ai_provider_ollama.py").read_text(encoding="utf-8").lower()
    assert OLLAMA_ENDPOINT == "http://127.0.0.1:11434"
    for forbidden in (
        "https://",
        "ollama.com",
        "/api/pull",
        "subprocess",
        "shutil",
        "authorization",
        "codexprovideradapter",
        "claudeprovideradapter",
        '"tools":',
    ):
        assert forbidden not in source


def main() -> None:
    tests = [
        test_explicit_ollama_plan_is_canonical_bounded_and_read_only,
        test_unavailable_and_missing_model_stop_before_generation,
        test_invalid_and_extra_generation_output_fail_closed,
        test_oversized_generation_output_fails_closed,
        test_out_of_contract_workflows_fail_canonical_validation,
        test_adapter_source_has_no_external_authority_or_fallback,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} P6.4 Ollama agent plan tests passed.")


if __name__ == "__main__":
    main()
