#!/usr/bin/env python3
"""Focused P22.1 native Gemini mission tests — no live provider network calls."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ai_mission as mission
import ai_provider_gemini_cli as gemini
from ai_provider_process import BoundedProcessResult, ProviderOutputError
from test_ai_mission import _expect_error, _response, _start, isolated_repo


SENTINEL_KEY = "AIza" + 'SyTEST-SENTINEL-MUST-NEVER-LEAK-0001'


def _discovery(outcome: str = "PASS"):
    def build(_root: Path, provider: str) -> dict:
        return {
            "providers": [{
                "provider_id": provider,
                "outcome": outcome,
                "runtime_identity": {
                    "provider_id": provider,
                    "display_name": "Gemini CLI",
                    "runtime_kind": "gemini_cli",
                    "runtime_version": "gemini 0.51.0",
                    "model_id": None,
                },
            }],
        }
    return build


def _outer(response: str | dict, **extra: Any) -> dict[str, Any]:
    if isinstance(response, dict):
        payload = json.dumps(response, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    else:
        payload = response
    value: dict[str, Any] = {"response": payload, "error": None}
    value.update(extra)
    return value


def _process_result(
    stdout: bytes | str, *, returncode: int = 0, stderr: bytes = b""
) -> BoundedProcessResult:
    raw = stdout if isinstance(stdout, bytes) else stdout.encode("utf-8")
    return BoundedProcessResult(
        returncode=returncode, stdout=raw, stderr=stderr,
        stdout_truncated=False, stderr_truncated=False,
    )


class _Recorder:
    """Capture every child launch without ever running a provider."""

    def __init__(self, stdout: str | bytes, *, returncode: int = 0, stderr: bytes = b"") -> None:
        self.stdout = stdout
        self.returncode = returncode
        self.stderr = stderr
        self.calls: list[dict[str, Any]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append({"argv": list(argv), **kwargs})
        if len(argv) == 2 and argv[1] == "--version":
            return _process_result("gemini 0.51.0\n")
        return _process_result(self.stdout, returncode=self.returncode, stderr=self.stderr)

    @property
    def invocation(self) -> dict[str, Any]:
        calls = [call for call in self.calls if "--admin-policy" in call["argv"]]
        assert len(calls) == 1, f"expected exactly one provider invocation, got {len(calls)}"
        return calls[0]


class _SequencedReadinessRunner:
    """Model a valid runtime whose second auth proof needs the normal CLI budget."""

    def __init__(self) -> None:
        self.readiness_calls = 0
        self.continuation = False

    def __call__(self, argv, **kwargs):
        if len(argv) == 2 and argv[1] == "--version":
            return _process_result("gemini 0.51.0\n")
        assert "--admin-policy" in argv
        assert kwargs["env"]["GEMINI_API_KEY"] == SENTINEL_KEY
        self.readiness_calls += 1
        if self.continuation and kwargs["timeout_seconds"] < gemini.INVOCATION_TIMEOUT_SECONDS:
            raise subprocess.TimeoutExpired(argv, kwargs["timeout_seconds"])
        return _process_result(json.dumps({"response": "READY", "error": None}))


@contextmanager
def _gemini_runtime(credential: str | None = SENTINEL_KEY) -> Iterator[None]:
    """Deterministic proposal-only policy and credential environment.

    Every allowlisted credential variable is controlled here so the host's own
    real key can never take part in — or be observed by — these tests.
    """
    previous = {name: os.environ.get(name) for name in gemini.CREDENTIAL_ENV_VARS}
    for name in gemini.CREDENTIAL_ENV_VARS:
        os.environ.pop(name, None)
    if credential is not None:
        os.environ["GEMINI_API_KEY"] = credential
    try:
        with patch.object(gemini, "_supplemental_admin_policy_is_authoritative", lambda: True):
            yield
    finally:
        for name, value in previous.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


def _invoke(root: Path, record: dict, runner: _Recorder, outcome: str = "PASS"):
    return mission.invoke_native_provider(
        root, record["mission_id"],
        discovery_builder=_discovery(outcome),
        process_runner=runner,
        executable_resolver=lambda: "/fixture/gemini",
    )


def _ready_mission(root: Path):
    record = _start(root, provider="gemini")
    pack, record = mission.build_model_pack(
        root, record["mission_id"], discovery_builder=_discovery("PASS")
    )
    return record, pack


def test_gemini_provider_command_reports_native_mode_when_ready() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="gemini")
        value = mission.build_provider_command(
            root, record["mission_id"], discovery_builder=_discovery("PASS")
        )
        assert value["mode"] == "native"
        assert value["selected_provider"] == "gemini"
        assert value["automatic_fallback"] is False
        assert value["provider_command"] == f"./ai mission invoke {record['mission_id']}"
        assert value["next_workbench_command"].startswith("./ai mission resume")
        assert "grok" not in value["provider_command"]
        assert "codex" not in value["provider_command"]
        for field in ("execution_authorized", "commit_authorized", "merge_authorized", "push_authorized"):
            assert value["authority_restrictions"][field] is False
        next_action = mission.build_next_action(
            root, record["mission_id"], discovery_builder=_discovery("PASS")
        )
        assert next_action["mode"] == "native"
        assert "mission invoke" in str(next_action["next_command"])


def test_gemini_managed_invoke_selects_the_gemini_adapter() -> None:
    with isolated_repo() as root:
        record, pack = _ready_mission(root)
        runner = _Recorder(json.dumps(_outer(_response(record, pack))))
        with _gemini_runtime():
            result = _invoke(root, record, runner)
        assert result["outcome"] == "PASS"
        assert result["selected_provider"] == "gemini"
        assert result["mission_state"] == "PROPOSAL_READY"
        argv = runner.invocation["argv"]
        assert argv[0] == "/fixture/gemini"
        assert argv[argv.index("--output-format") + 1] == "json"
        assert argv[argv.index("--approval-mode") + 1] == "plan"
        assert "--admin-policy" in argv
        # No other provider's flags may leak into the Gemini invocation.
        assert "--prompt-file" not in argv
        assert "--disallowed-tools" not in argv
        assert "--permission-mode" not in argv
        policy = Path(argv[argv.index("--admin-policy") + 1])
        assert policy.name == "workbench-proposal-only.toml"


def test_authenticated_readiness_survives_approval_and_second_native_turn() -> None:
    with isolated_repo() as root:
        record, pack = _ready_mission(root)
        review = _response(
            record,
            pack,
            status="review_complete",
            proposal=None,
            affected_paths=[],
            acceptance_mapping={},
            requested_next_action="none",
        )
        readiness_runner = _SequencedReadinessRunner()
        adapter = gemini.GeminiCliProviderAdapter()
        with (
            _gemini_runtime(),
            patch.object(gemini.shutil, "which", return_value="/fixture/gemini"),
            patch.object(gemini, "run_bounded_process", readiness_runner),
        ):
            initial = adapter.probe()
            assert initial["authentication"] == "authenticated"
            assert initial["readiness"] == "ready"

            first_turn = _invoke(root, record, _Recorder(json.dumps(_outer(review))))
            assert first_turn["mission_state"] == "APPROVAL_REQUIRED"
            mission.approve_mission(
                root,
                record["mission_id"],
                allowed_paths=["demo.txt"],
                acceptance=["python3 test_demo.py"],
            )

            readiness_runner.continuation = True
            continuation = adapter.probe()
            assert continuation["authentication"] == "authenticated"
            assert continuation["readiness"] == "ready"
            assert continuation["reason"] == "ready"
        assert readiness_runner.readiness_calls == 2


def test_prompt_uses_stdin_and_never_argv() -> None:
    with isolated_repo() as root:
        record, pack = _ready_mission(root)
        runner = _Recorder(json.dumps(_outer(_response(record, pack))))
        with _gemini_runtime():
            _invoke(root, record, runner)
        call = runner.invocation
        assert "--prompt" not in call["argv"]
        assert isinstance(call["input_text"], str)
        assert "workbench_model_session_pack" in call["input_text"]
        assert "Hello old" in call["input_text"]  # complete allowed-path body
        assert all(len(item) <= 4096 for item in call["argv"])
        prompt_path = root / ".workbench" / "missions" / record["mission_id"] / "provider-prompt.txt"
        assert prompt_path.is_file()
        assert (prompt_path.stat().st_mode & 0o077) == 0


def test_credentials_never_appear_in_any_artifact() -> None:
    with isolated_repo() as root:
        record, pack = _ready_mission(root)
        runner = _Recorder(json.dumps(_outer(_response(record, pack))))
        with _gemini_runtime():
            result = _invoke(root, record, runner)
        call = runner.invocation
        # The credential reaches the child environment and nothing else.
        assert call["env"]["GEMINI_API_KEY"] == SENTINEL_KEY
        assert SENTINEL_KEY not in json.dumps(call["argv"])
        assert SENTINEL_KEY not in call["input_text"]
        mission_dir = root / ".workbench" / "missions" / record["mission_id"]
        for name in (
            "provider-prompt.txt", "provider-outer-response.json",
            "provider-response.json", "provider-invocation.json",
        ):
            assert SENTINEL_KEY not in (mission_dir / name).read_text(encoding="utf-8"), name
        assert SENTINEL_KEY not in json.dumps(result)
        assert SENTINEL_KEY not in json.dumps(mission.build_report(root, record["mission_id"]))
        invocation = json.loads((mission_dir / "provider-invocation.json").read_text(encoding="utf-8"))
        assert invocation["credential_env_var"] == "GEMINI_API_KEY"
        assert invocation["credential_source"] == "environment"


def test_outer_response_preserved_and_inner_json_extracted() -> None:
    with isolated_repo() as root:
        record, pack = _ready_mission(root)
        response = _response(record, pack)
        runner = _Recorder(json.dumps(_outer(response)))
        with _gemini_runtime():
            _invoke(root, record, runner)
        mission_dir = root / ".workbench" / "missions" / record["mission_id"]
        outer = json.loads((mission_dir / "provider-outer-response.json").read_text(encoding="utf-8"))
        assert isinstance(outer["response"], str)
        inner = json.loads((mission_dir / "provider-response.json").read_text(encoding="utf-8"))
        assert inner["record_type"] == mission.RESPONSE_TYPE
        assert inner["proposal"] == response["proposal"]
        assert (mission_dir / "provider-outer-response.json").stat().st_mode & 0o077 == 0


def test_result_digest_is_recomputed_not_trusted() -> None:
    with isolated_repo() as root:
        record, pack = _ready_mission(root)
        response = _response(record, pack)
        response["result_digest"] = "0" * 64
        runner = _Recorder(json.dumps(_outer(response)))
        with _gemini_runtime():
            result = _invoke(root, record, runner)
        body = dict(response)
        body.pop("result_digest")
        expected = mission._digest(body)
        assert result["response_digest"] == expected
        assert result["response_digest"] != "0" * 64
        inner = json.loads(
            (root / ".workbench" / "missions" / record["mission_id"] / "provider-response.json")
            .read_text(encoding="utf-8")
        )
        assert inner["result_digest"] == expected


def test_invalid_schema_rejected_before_ingest() -> None:
    with isolated_repo() as root:
        record, pack = _ready_mission(root)
        broken = _response(record, pack)
        del broken["affected_paths"]
        runner = _Recorder(json.dumps(_outer(broken)))
        with _gemini_runtime():
            _expect_error(lambda: _invoke(root, record, runner), "fields")
        loaded = mission.load_mission(root, record["mission_id"], verify_live=False)
        assert loaded["mission_state"] == "AWAITING_MODEL"
        assert not (
            root / ".workbench" / "missions" / record["mission_id"] / "model-response.json"
        ).exists()


def test_authority_expansion_rejected() -> None:
    with isolated_repo() as root:
        record, pack = _ready_mission(root)
        runner = _Recorder(json.dumps(_outer(_response(record, pack, mutation_authorized=True))))
        with _gemini_runtime():
            try:
                _invoke(root, record, runner)
            except (mission.MissionError, mission.MissionPolicyStop) as exc:
                assert "authority expansion" in str(exc).lower()
            else:
                raise AssertionError("authority expansion accepted")
        stopped = mission.load_mission(root, record["mission_id"], verify_live=False)
        assert stopped["mission_state"] == "POLICY_STOP"
        assert stopped["final_outcome"] == "MODEL_AUTHORITY_POLICY_STOP"


def test_empty_gemini_output_has_a_factual_error() -> None:
    with isolated_repo() as root:
        record, _ = _ready_mission(root)
        runner = _Recorder(json.dumps({"response": "", "error": None}))
        with _gemini_runtime():
            _expect_error(lambda: _invoke(root, record, runner), "empty response text")
        artifact = json.loads(
            (root / ".workbench" / "missions" / record["mission_id"] / "provider-invocation.json")
            .read_text(encoding="utf-8")
        )
        assert artifact["outcome"] == "RESPONSE_REJECTED"
        assert artifact["argv"][0] == "/fixture/gemini"


def test_gemini_error_field_preserves_diagnostics() -> None:
    with isolated_repo() as root:
        record, _ = _ready_mission(root)
        payload = json.dumps({
            "response": "", "error": {"type": "FatalTurnError", "message": "quota exhausted"},
        })
        runner = _Recorder(payload, returncode=1, stderr=b"gemini: quota exhausted\n")
        with _gemini_runtime():
            _expect_error(lambda: _invoke(root, record, runner), "quota exhausted")
        mission_dir = root / ".workbench" / "missions" / record["mission_id"]
        artifact = json.loads((mission_dir / "provider-invocation.json").read_text(encoding="utf-8"))
        assert artifact["outcome"] == "PROVIDER_FAILED"
        assert artifact["details"]["exit_code"] == 1
        assert "quota exhausted" in artifact["stderr_excerpt"]
        assert artifact["argv"][0] == "/fixture/gemini"
        assert SENTINEL_KEY not in json.dumps(artifact)
        assert (mission_dir / "provider-outer-response.json").is_file()


def test_no_silent_fallback_when_not_ready() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="gemini")
        value = mission.build_provider_command(
            root, record["mission_id"], discovery_builder=_discovery("NOT_READY")
        )
        assert value["mode"] == "manual"
        assert value["selected_provider"] == "gemini"
        assert value["automatic_fallback"] is False
        assert "mission invoke" not in value["provider_command"]

        def must_not_run(*_args, **_kwargs):
            raise AssertionError("provider must not be invoked when NOT_READY")

        try:
            mission.invoke_native_provider(
                root, record["mission_id"],
                discovery_builder=_discovery("NOT_READY"),
                process_runner=must_not_run,
                executable_resolver=lambda: "/fixture/gemini",
            )
        except mission.MissionPolicyStop as exc:
            assert "readiness" in str(exc).lower()
        else:
            raise AssertionError("NOT_READY did not stop native invoke")
        loaded = mission.load_mission(root, record["mission_id"], verify_live=False)
        assert loaded["selected_provider"] == "gemini"
        assert loaded["mission_state"] == "AWAITING_MODEL"


def test_metrics_are_honest_and_never_invented() -> None:
    with isolated_repo() as root:
        record, pack = _ready_mission(root)
        runner = _Recorder(json.dumps(_outer(_response(record, pack))))
        with _gemini_runtime():
            result = _invoke(root, record, runner)
        metrics = result["metrics"]
        assert metrics["runtime_version"] == "gemini 0.51.0"
        for field in (
            "input_tokens", "output_tokens", "total_tokens", "reasoning_tokens",
            "cache_read_input_tokens", "model_calls", "total_cost_usd", "turns",
        ):
            assert metrics[field] == gemini.NOT_MEASURED, field
        for field in ("model_id", "session_id", "request_id", "stop_reason"):
            assert metrics[field] == gemini.UNAVAILABLE, field
        report = mission.build_report(root, record["mission_id"])
        assert report["metrics"]["provider_cost"] == gemini.NOT_MEASURED


def test_no_automatic_commit_merge_or_push() -> None:
    with isolated_repo() as root:
        head = subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
        ).strip()
        record, pack = _ready_mission(root)
        runner = _Recorder(json.dumps(_outer(_response(record, pack))))
        with _gemini_runtime():
            _invoke(root, record, runner)
        completed, code = mission.resume_mission(root, record["mission_id"])
        assert code == 0
        assert completed["mission_state"] == "COMPLETED"
        assert subprocess.check_output(
            ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
        ).strip() == head
        status = subprocess.check_output(["git", "-C", str(root), "status", "--short"], text=True)
        assert "demo.txt" in status
        assert (root / "demo.txt").read_text(encoding="utf-8") == "Hello new\n"


def test_gemini_argv_and_parsers_are_exact() -> None:
    argv = gemini.gemini_native_mission_argv("/fixture/gemini", policy_path="/tmp/policy.toml")
    assert argv[0] == "/fixture/gemini"
    assert "--prompt" not in argv
    assert argv[argv.index("--admin-policy") + 1] == "/tmp/policy.toml"
    parsed = gemini.parse_gemini_outer_response(json.dumps({"response": '{"a":1}'}))
    assert gemini.parse_gemini_inner_response(parsed) == {"a": 1}
    for raw, needle in (
        ("not-json", "valid JSON"),
        (json.dumps([1, 2]), "one JSON object"),
        (json.dumps({"error": {"message": "boom"}}), "provider error"),
        (json.dumps({"stats": {}}), "missing the response field"),
        (json.dumps({"response": 12}), "must be a string"),
    ):
        try:
            gemini.parse_gemini_outer_response(raw)
        except ProviderOutputError as exc:
            assert needle in str(exc), (raw, str(exc))
        else:
            raise AssertionError(f"accepted malformed outer response: {raw}")
    for outer, needle in (
        ({"response": "   "}, "empty response text"),
        ({"response": "```json\n{}\n```"}, "code fence"),
        ({"response": "All done."}, "prose"),
        ({"response": "{broken"}, "not valid Workbench response JSON"),
        ({"response": "[1,2]"}, "prose"),
    ):
        try:
            gemini.parse_gemini_inner_response(outer)
        except ProviderOutputError as exc:
            assert needle in str(exc), (outer, str(exc))
        else:
            raise AssertionError(f"accepted malformed inner response: {outer}")
    assert gemini.gemini_credential_env_var({"GEMINI_API_KEY": SENTINEL_KEY}) == "GEMINI_API_KEY"
    assert gemini.gemini_credential_env_var({"GEMINI_API_KEY": " "}) is None
    assert gemini.gemini_credential_env_var({}) is None


def main() -> None:
    tests = [
        test_gemini_provider_command_reports_native_mode_when_ready,
        test_gemini_managed_invoke_selects_the_gemini_adapter,
        test_authenticated_readiness_survives_approval_and_second_native_turn,
        test_prompt_uses_stdin_and_never_argv,
        test_credentials_never_appear_in_any_artifact,
        test_outer_response_preserved_and_inner_json_extracted,
        test_result_digest_is_recomputed_not_trusted,
        test_invalid_schema_rejected_before_ingest,
        test_authority_expansion_rejected,
        test_empty_gemini_output_has_a_factual_error,
        test_gemini_error_field_preserves_diagnostics,
        test_no_silent_fallback_when_not_ready,
        test_metrics_are_honest_and_never_invented,
        test_no_automatic_commit_merge_or_push,
        test_gemini_argv_and_parsers_are_exact,
    ]
    for test in tests:
        test()
        print(f"PASS: {test.__name__}")
    print(f"\n{len(tests)}/{len(tests)} P22.1 native Gemini mission tests passed.")


if __name__ == "__main__":
    raise SystemExit(main() or 0)
