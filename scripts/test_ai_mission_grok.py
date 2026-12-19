#!/usr/bin/env python3
"""Focused P21.2 native Grok bridge tests — no live provider network calls."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ai_mission as mission
import ai_provider_grok as grok
from ai_provider_process import BoundedProcessResult, ProviderOutputError
from test_ai_mission import _expect_error, _response, _start, _write_response, isolated_repo


def _discovery(outcome: str = "PASS"):
    def build(_root: Path, provider: str) -> dict:
        return {
            "providers": [{
                "provider_id": provider,
                "outcome": outcome,
                "runtime_identity": {
                    "provider_id": provider,
                    "display_name": "Grok command runtime",
                    "runtime_kind": "grok_command",
                    "runtime_version": "grok 0.2.106",
                    "model_id": None,
                },
            }],
        }
    return build


def _outer(
    text: str | dict,
    *,
    thought: str = "internal reasoning must not leak",
    model_id: str = "grok-4.5-build",
) -> dict[str, Any]:
    if isinstance(text, dict):
        payload = json.dumps(text, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    else:
        payload = text
    return {
        "text": payload,
        "stopReason": "EndTurn",
        "sessionId": "session-test-1",
        "requestId": "request-test-1",
        "thought": thought,
        "usage": {
            "input_tokens": 100,
            "cache_read_input_tokens": 20,
            "output_tokens": 30,
            "reasoning_tokens": 5,
            "total_tokens": 155,
        },
        "num_turns": 1,
        "total_cost_usd": 0.0123,
        "total_cost_usd_ticks": 123000,
        "modelUsage": {
            model_id: {
                "inputTokens": 100,
                "outputTokens": 30,
                "cacheReadInputTokens": 20,
                "modelCalls": 1,
                "costUSD": 0.0123,
            }
        },
    }


CONTROL_HEADER = "## Mission control block\n\n```json\n"
FILES_HEADER = "\n```\n\n## Allowed file contents"


def _control_block(prompt: str) -> dict[str, Any]:
    """Extract the compact prompt's JSON control block exactly.

    Splitting on fences alone is ambiguous once raw file bodies are projected,
    so the section headers delimit the block.
    """
    _, header, rest = prompt.partition(CONTROL_HEADER)
    assert header, "compact prompt must carry one mission control block"
    body, files_header, _ = rest.partition(FILES_HEADER)
    assert files_header, "compact prompt must carry one allowed file contents section"
    return json.loads(body)


def _file_bodies(prompt: str) -> dict[str, str]:
    """Return each projected raw file body keyed by its declared path."""
    bodies: dict[str, str] = {}
    for chunk in prompt.split("[WORKBENCH-FILE path=")[1:]:
        head, _, rest = chunk.partition("\n")
        path = head.split(" ", 1)[0]
        end = "[WORKBENCH-FILE-END path=" + path + "]"
        assert end in rest, f"unterminated file block for {path}"
        bodies[path] = rest.split(end, 1)[0]
    return bodies


def _process_result(stdout: bytes | str, *, returncode: int = 0) -> BoundedProcessResult:
    raw = stdout if isinstance(stdout, bytes) else stdout.encode("utf-8")
    return BoundedProcessResult(
        returncode=returncode,
        stdout=raw,
        stderr=b"",
        stdout_truncated=False,
        stderr_truncated=False,
    )


def test_grok_command_construction_is_exact_and_read_only() -> None:
    argv = grok.grok_native_mission_argv(
        "/fixture/grok",
        prompt_file="/tmp/prompt.txt",
        repository_root="/tmp/repo",
    )
    assert argv[0] == "/fixture/grok"
    assert "--prompt-file" in argv and "/tmp/prompt.txt" in argv
    assert "--output-format" in argv and "json" in argv
    assert "--cwd" in argv and "/tmp/repo" in argv
    assert "--permission-mode" in argv and "dontAsk" in argv
    assert "--disallowed-tools" in argv
    disallowed = argv[argv.index("--disallowed-tools") + 1]
    assert "--disable-web-search" in argv
    assert "--no-subagents" in argv
    assert "--no-plan" in argv
    assert "--rules" in argv
    assert "--max-turns" not in argv
    disallowed = argv[argv.index("--disallowed-tools") + 1].split(",")
    assert "read_file" not in disallowed
    assert "list_dir" not in disallowed
    assert "grep" not in disallowed
    assert "run_terminal_command" in disallowed
    assert "search_replace" in disallowed
    assert "write" in disallowed
    assert "--no-auto-update" in argv
    assert "-p" not in argv  # prompt-file is the mission transport


def test_outer_json_parsing_and_metrics_extraction() -> None:
    outer = _outer('{"hello":"world"}')
    parsed = grok.parse_grok_outer_response(json.dumps(outer))
    assert parsed["text"] == '{"hello":"world"}'
    metrics = grok.extract_grok_metrics(parsed, runtime_version="grok 0.2.106", provider_invocation_count=1)
    assert metrics["runtime_version"] == "grok 0.2.106"
    assert metrics["model_id"] == "grok-4.5-build"
    assert metrics["session_id"] == "session-test-1"
    assert metrics["request_id"] == "request-test-1"
    assert metrics["stop_reason"] == "EndTurn"
    assert metrics["input_tokens"] == 100
    assert metrics["cache_read_input_tokens"] == 20
    assert metrics["output_tokens"] == 30
    assert metrics["reasoning_tokens"] == 5
    assert metrics["total_tokens"] == 155
    assert metrics["model_calls"] == 1
    assert metrics["total_cost_usd"] == 0.0123
    assert metrics["turns"] == 1
    assert metrics["provider_invocation_count"] == 1
    assert "thought" not in metrics
    projected = grok.human_report_metrics(metrics)
    assert "thought" not in projected
    assert projected["total_cost_usd"] == 0.0123


def test_inner_response_extraction_rejects_prose_and_fences() -> None:
    ok = grok.parse_grok_inner_response({"text": '{"a":1}'})
    assert ok == {"a": 1}
    for bad in (
        {"text": "I finished the change successfully."},
        {"text": "```json\n{\"a\":1}\n```"},
        {"text": ""},
        {"text": "   "},
    ):
        try:
            grok.parse_grok_inner_response(bad)
        except ProviderOutputError:
            pass
        else:
            raise AssertionError(f"accepted malformed text: {bad!r}")
    try:
        grok.parse_grok_outer_response("{not-json")
    except ProviderOutputError as exc:
        assert "valid JSON" in str(exc)
    else:
        raise AssertionError("malformed outer JSON accepted")
    try:
        grok.parse_grok_outer_response(json.dumps({"stopReason": "EndTurn"}))
    except ProviderOutputError as exc:
        assert "text" in str(exc)
    else:
        raise AssertionError("missing text accepted")


def test_grok_transport_discards_surrounding_prose_and_handles_string_braces() -> None:
    leading_outer = _outer('Diagnostic prefix.\n{"value":"ok"}')
    leading, diagnostics = mission._parse_native_inner("grok", leading_outer)
    assert leading == {"value": "ok"}
    assert diagnostics == {"discarded_prefix_excerpt": "Diagnostic prefix."}
    assert leading_outer["text"] == '{"value":"ok"}'

    trailing_outer = _outer('{"value":"ok"}\nDiagnostic suffix.')
    trailing, diagnostics = mission._parse_native_inner("grok", trailing_outer)
    assert trailing == {"value": "ok"}
    assert diagnostics == {"discarded_suffix_excerpt": "Diagnostic suffix."}
    assert trailing_outer["text"] == '{"value":"ok"}'

    string_outer = _outer(
        'Before\n{"value":"braces { and } plus an escaped quote: \\\"ok\\\""}\nAfter'
    )
    string_value, diagnostics = mission._parse_native_inner("grok", string_outer)
    assert string_value == {"value": 'braces { and } plus an escaped quote: "ok"'}
    assert diagnostics == {
        "discarded_prefix_excerpt": "Before",
        "discarded_suffix_excerpt": "After",
    }


def test_grok_transport_rejects_multiple_truncated_and_missing_json() -> None:
    for text, expected in (
        ('{"first":1}\nprose\n{"second":2}', "multiple"),
        ('prose before {"malformed": nope} prose after', "valid workbench response json"),
        ('prose before {"unfinished":"value"', "truncated"),
        ("Only prose, no object.", "prose"),
    ):
        try:
            mission._parse_native_inner("grok", _outer(text))
        except ProviderOutputError as exc:
            assert expected in str(exc).lower(), (expected, str(exc))
        else:
            raise AssertionError(f"accepted invalid Grok transport text: {text!r}")


def test_mixed_grok_response_still_rejects_wrong_mission_provider_and_schema() -> None:
    for field, value, expected in (
        ("mission_id", "mission-ffffffffffffffff", "mission ID"),
        ("provider_id", "other", "provider/model"),
        ("schema_version", 999, "unsupported model response contract"),
    ):
        with isolated_repo() as root:
            record = _start(root, provider="grok")
            pack, record = mission.build_model_pack(
                root, record["mission_id"], discovery_builder=_discovery("PASS")
            )
            response = _response(record, pack, **{field: value})
            mixed_text = "Discard this diagnostic sentence.\n" + json.dumps(response)

            def runner(argv, **kwargs):
                if len(argv) == 2 and argv[1] == "--version":
                    return _process_result("grok 0.2.106\n")
                return _process_result(json.dumps(_outer(mixed_text)))

            _expect_error(
                lambda: mission.invoke_native_provider(
                    root, record["mission_id"],
                    discovery_builder=_discovery("PASS"),
                    process_runner=runner,
                    executable_resolver=lambda: "/fixture/grok",
                ),
                expected,
            )
            mission_dir = root / ".workbench" / "missions" / record["mission_id"]
            assert not (mission_dir / "model-response.json").exists()


def test_native_provider_command_selects_exact_grok_and_no_fallback() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="grok")
        value = mission.build_provider_command(
            root, record["mission_id"], discovery_builder=_discovery("PASS")
        )
        assert value["mode"] == "native"
        assert value["selected_provider"] == "grok"
        assert value["automatic_fallback"] is False
        assert value["authority_restrictions"]["execution_authorized"] is False
        assert value["authority_restrictions"]["commit_authorized"] is False
        assert value["authority_restrictions"]["merge_authorized"] is False
        assert value["authority_restrictions"]["push_authorized"] is False
        assert "mission invoke" in value["provider_command"]
        assert "codex" not in value["provider_command"]
        assert "claude" not in value["provider_command"]
        assert value["next_workbench_command"].startswith("./ai mission resume")
        next_action = mission.build_next_action(
            root, record["mission_id"], discovery_builder=_discovery("PASS")
        )
        assert next_action["mode"] == "native"
        assert "mission invoke" in str(next_action["next_command"])


def test_not_ready_never_silent_fallback() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="grok")
        value = mission.build_provider_command(
            root, record["mission_id"], discovery_builder=_discovery("NOT_READY")
        )
        assert value["mode"] == "manual"
        assert value["selected_provider"] == "grok"
        assert value["automatic_fallback"] is False
        assert "No provider fallback occurred" in value["message"]
        assert "codex" not in value["provider_command"]
        assert "mission invoke" not in value["provider_command"]


def test_complete_deterministic_grok_bridge_flow() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="grok")
        head = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
        pack, record = mission.build_model_pack(
            root, record["mission_id"], discovery_builder=_discovery("PASS")
        )
        response = _response(record, pack, model_id="grok-4.5-build")
        # Simulate model returning a wrong digest; transport recomputes it.
        response["result_digest"] = "0" * 64
        discarded_prefix = "token=diagnostic-secret " + ("x" * 600)
        outer = _outer(
            discarded_prefix
            + "\n"
            + json.dumps(response, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        )
        calls: list[list[str]] = []

        def fake_runner(argv, **kwargs):
            calls.append(list(argv))
            if argv[-1:] == ["--version"] or (len(argv) == 2 and argv[1] == "--version"):
                return _process_result("grok 0.2.106 (test)\n")
            return _process_result(json.dumps(outer))

        result = mission.invoke_native_provider(
            root,
            record["mission_id"],
            discovery_builder=_discovery("PASS"),
            process_runner=fake_runner,
            executable_resolver=lambda: "/fixture/grok",
        )
        assert result["outcome"] == "PASS"
        assert result["selected_provider"] == "grok"
        assert result["mission_state"] == "PROPOSAL_READY"
        assert result["automatic_fallback"] is False
        assert result["metrics"]["model_id"] == "grok-4.5-build"
        assert result["metrics"]["input_tokens"] == 100
        assert result["metrics"]["total_cost_usd"] == 0.0123
        assert "thought" not in json.dumps(result)
        mission_dir = root / ".workbench" / "missions" / record["mission_id"]
        assert (mission_dir / "provider-outer-response.json").is_file()
        assert (mission_dir / "provider-response.json").is_file()
        assert (mission_dir / "provider-invocation.json").is_file()
        outer_saved = json.loads((mission_dir / "provider-outer-response.json").read_text(encoding="utf-8"))
        assert outer_saved.get("thought") == "internal reasoning must not leak"
        assert outer_saved["text"].startswith("{")
        assert discarded_prefix not in outer_saved["text"]
        invocation = json.loads((mission_dir / "provider-invocation.json").read_text(encoding="utf-8"))
        prefix_excerpt = invocation["diagnostics"]["discarded_prefix_excerpt"]
        assert prefix_excerpt.startswith("token=[redacted]")
        assert prefix_excerpt.endswith("...[truncated]")
        assert len(prefix_excerpt) <= mission.MAX_DISCARDED_TEXT_EXCERPT_CHARS + len("...[truncated]")
        assert "thought" not in json.dumps(invocation)
        assert GROK_ENV_SAFE not in json.dumps(invocation)
        assert "/home/" not in json.dumps(result.get("metrics", {}))
        # Exactly one provider proposal invocation (version probe may also run).
        proposal_calls = [c for c in calls if "--output-format" in c]
        assert len(proposal_calls) == 1
        assert proposal_calls[0][0] == "/fixture/grok"
        assert "--prompt-file" in proposal_calls[0]
        completed, code = mission.resume_mission(root, record["mission_id"])
        assert code == 0
        assert completed["mission_state"] == "COMPLETED"
        report = mission.build_report(root, record["mission_id"])
        assert report["terminal_outcome"] == "DONE_SUCCESS"
        assert "thought" not in json.dumps(report)
        assert report["metrics"]["provider_cost"] == 0.0123
        assert report["metrics"]["provider_tokens"]["total_tokens"] == 155
        assert subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip() == head
        assert (root / "demo.txt").read_text(encoding="utf-8") == "Hello new\n"
        # No automatic commit/merge/push.
        status = subprocess.check_output(["git", "-C", str(root), "status", "--short"], text=True)
        assert "demo.txt" in status
        assert not status.strip().startswith("A ")


GROK_ENV_SAFE = "SHOULD-NOT-LEAK-TOKEN-9f3a"


def test_secret_safe_artifacts_and_report_exclude_thought() -> None:
    with isolated_repo() as root:
        os.environ["WORKBENCH_TEST_SECRET"] = GROK_ENV_SAFE
        record = _start(root, provider="grok")
        pack, record = mission.build_model_pack(
            root, record["mission_id"], discovery_builder=_discovery("PASS")
        )
        response = _response(record, pack)
        outer = _outer(response, thought=f"secret={GROK_ENV_SAFE}")

        def fake_runner(argv, **kwargs):
            if len(argv) == 2 and argv[1] == "--version":
                return _process_result("grok 0.2.106\n")
            return _process_result(json.dumps(outer))

        result = mission.invoke_native_provider(
            root, record["mission_id"],
            discovery_builder=_discovery("PASS"),
            process_runner=fake_runner,
            executable_resolver=lambda: "/fixture/grok",
        )
        blob = json.dumps(result)
        assert GROK_ENV_SAFE not in blob
        assert "thought" not in blob
        assert "auth" not in blob.lower() or "authority" in blob.lower()
        report = mission.build_report(root, record["mission_id"])
        assert GROK_ENV_SAFE not in json.dumps(report)
        assert "thought" not in json.dumps(report)


def test_malformed_outer_and_inner_rejected_without_ingest() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="grok")
        mission.build_model_pack(root, record["mission_id"], discovery_builder=_discovery("PASS"))

        def bad_outer(argv, **kwargs):
            if len(argv) == 2 and argv[1] == "--version":
                return _process_result("grok 0.2.106\n")
            return _process_result("not-json")

        _expect_error(
            lambda: mission.invoke_native_provider(
                root, record["mission_id"],
                discovery_builder=_discovery("PASS"),
                process_runner=bad_outer,
                executable_resolver=lambda: "/fixture/grok",
            ),
            "valid JSON",
        )
        loaded = mission.load_mission(root, record["mission_id"])
        assert loaded["mission_state"] == "AWAITING_MODEL"
        assert not (root / ".workbench" / "missions" / record["mission_id"] / "model-response.json").exists()

    with isolated_repo() as root:
        record = _start(root, provider="grok")
        mission.build_model_pack(root, record["mission_id"], discovery_builder=_discovery("PASS"))

        def prose_inner(argv, **kwargs):
            if len(argv) == 2 and argv[1] == "--version":
                return _process_result("grok 0.2.106\n")
            return _process_result(json.dumps(_outer("All done, no JSON here.")))

        _expect_error(
            lambda: mission.invoke_native_provider(
                root, record["mission_id"],
                discovery_builder=_discovery("PASS"),
                process_runner=prose_inner,
                executable_resolver=lambda: "/fixture/grok",
            ),
            "prose",
        )


def test_digest_mismatch_authority_and_provider_failures() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="grok")
        pack, record = mission.build_model_pack(
            root, record["mission_id"], discovery_builder=_discovery("PASS")
        )
        # After digest recompute, authority expansion still rejects.
        bad = _response(record, pack, execution_authorized=True)

        def runner(argv, **kwargs):
            if len(argv) == 2 and argv[1] == "--version":
                return _process_result("grok 0.2.106\n")
            return _process_result(json.dumps(_outer(bad)))

        try:
            mission.invoke_native_provider(
                root, record["mission_id"],
                discovery_builder=_discovery("PASS"),
                process_runner=runner,
                executable_resolver=lambda: "/fixture/grok",
            )
        except (mission.MissionError, mission.MissionPolicyStop) as exc:
            assert "authority expansion" in str(exc).lower()
        else:
            raise AssertionError("authority expansion accepted")
        stopped = mission.load_mission(root, record["mission_id"], verify_live=False)
        assert stopped["mission_state"] == "POLICY_STOP"

    with isolated_repo() as root:
        record = _start(root, provider="grok")
        mission.build_model_pack(root, record["mission_id"], discovery_builder=_discovery("PASS"))

        def nonzero(argv, **kwargs):
            if len(argv) == 2 and argv[1] == "--version":
                return _process_result("grok 0.2.106\n")
            return _process_result("{}", returncode=7)

        _expect_error(
            lambda: mission.invoke_native_provider(
                root, record["mission_id"],
                discovery_builder=_discovery("PASS"),
                process_runner=nonzero,
                executable_resolver=lambda: "/fixture/grok",
            ),
            "exited with code 7",
        )

    with isolated_repo() as root:
        record = _start(root, provider="grok")
        _expect_error(
            lambda: mission.invoke_native_provider(
                root, record["mission_id"],
                discovery_builder=_discovery("PASS"),
                process_runner=lambda *a, **k: _process_result(""),
                executable_resolver=lambda: None,
            ),
            "executable missing",
        )

    with isolated_repo() as root:
        record = _start(root, provider="grok")
        try:
            mission.invoke_native_provider(
                root, record["mission_id"],
                discovery_builder=_discovery("NOT_READY"),
                process_runner=lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not run")),
                executable_resolver=lambda: "/fixture/grok",
            )
        except mission.MissionPolicyStop as exc:
            assert "readiness" in str(exc).lower() or "NOT_READY" in str(exc)
        else:
            raise AssertionError("NOT_READY did not stop invoke")


def test_timeout_and_no_automatic_commit_merge_push() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="grok")
        mission.build_model_pack(root, record["mission_id"], discovery_builder=_discovery("PASS"))

        def boom(argv, **kwargs):
            if len(argv) == 2 and argv[1] == "--version":
                return _process_result("grok 0.2.106\n")
            raise subprocess.TimeoutExpired(cmd=argv, timeout=1)

        _expect_error(
            lambda: mission.invoke_native_provider(
                root, record["mission_id"],
                discovery_builder=_discovery("PASS"),
                process_runner=boom,
                executable_resolver=lambda: "/fixture/grok",
            ),
            "timed out",
        )
        health = json.loads(
            (root / ".workbench" / "provider-health-v1.json").read_text(
                encoding="utf-8"
            )
        )
        assert health["providers"]["grok"] == {
            "health_state": "DEGRADED",
            "reasons": ["provider_invocation_timeout"],
        }
        assert subprocess.check_output(["git", "-C", str(root), "status", "--short"], text=True) == ""


def test_non_grok_invoke_is_explicit_not_fallback() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="claude")
        try:
            mission.invoke_native_provider(
                root, record["mission_id"],
                discovery_builder=_discovery("PASS"),
                process_runner=lambda *a, **k: (_ for _ in ()).throw(AssertionError("no")),
                executable_resolver=lambda: "/fixture/grok",
            )
        except mission.MissionPolicyStop as exc:
            assert "grok only" in str(exc).lower() or "implemented for grok" in str(exc).lower()
            assert "fallback" in str(exc).lower()
        else:
            raise AssertionError("non-grok invoke should POLICY_STOP")


def _oversize_repo_file(root: Path, name: str = "wide.py") -> tuple[str, int]:
    """Write one allowed-path file far larger than the shared context budget."""
    line = "# deterministic filler line for the native projection budget test\n"
    body = "def build_provider_command():\n    return 'native'\n\n" + line * 900
    body += "\ndef invoke_native_provider():\n    return 'managed'\n"
    (root / name).write_text(body, encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "add", name], check=True)
    subprocess.run(["git", "-C", str(root), "commit", "-qm", "Add wide fixture"], check=True)
    return name, len(body)


def test_allowed_paths_are_projected_completely_when_within_budget() -> None:
    """Direct regression: an over-budget allowed path lost its tail silently."""
    with isolated_repo() as root:
        name, total = _oversize_repo_file(root)
        assert total > 32000  # exceeds ai_relevant_context max_included_characters
        record = mission.start_mission(
            root, "Extend the native provider bridge", provider="grok", model=None,
            allowed_paths=[name, "demo.txt"], acceptance=["python3 test_demo.py"],
            mission_id="mission-0000000000000002",
        )
        pack, record = mission.build_model_pack(
            root, record["mission_id"], discovery_builder=_discovery("PASS")
        )
        included = pack["bounded_task_context"]["workflow"]["package"]["included"]
        clipped = [item for item in included if item["path"] == name and item["truncated"]]
        assert clipped, "fixture must be clipped by the shared context budget"
        prompt = mission.render_native_prompt(
            pack, provider="grok", root=root, pack_path=None
        )
        assert "def build_provider_command" in prompt
        assert "def invoke_native_provider" in prompt
        assert "[WORKBENCH-TRUNCATED path=" not in prompt  # marker only when clipped
        projection = _control_block(prompt)
        assert sorted(projection["allowed_path_projection"]["complete"]) == sorted([name, "demo.txt"])
        assert projection["allowed_path_projection"]["truncated"] == []
        # The compact projection never points Grok at the offloaded pack.
        assert "full_pack_path" not in projection
        bodies = _file_bodies(prompt)
        assert sorted(bodies) == sorted([name, "demo.txt"])
        assert bodies[name] == (root / name).read_text(encoding="utf-8")


def test_workbench_mission_module_projects_completely() -> None:
    """The incident's exact assertion: both target functions must be present."""
    workbench = Path(__file__).resolve().parent.parent
    target = "scripts/ai_mission.py"
    contents, projection = mission._native_allowed_contents(
        workbench, {"allowed_paths": [target]}
    )
    body = contents[target]
    assert projection["complete"] == [target]
    assert projection["truncated"] == []
    assert body == (workbench / target).read_text(encoding="utf-8")
    assert "def build_provider_command" in body
    assert "def invoke_native_provider" in body


def test_truncated_allowed_path_is_explicitly_marked() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="grok")
        pack, record = mission.build_model_pack(
            root, record["mission_id"], discovery_builder=_discovery("PASS")
        )
        (root / "demo.txt").write_text("A" * 4096 + "\n", encoding="utf-8")
        with patch.object(mission, "NATIVE_ALLOWED_PATH_MAX_BYTES", 64), \
                patch.object(mission, "NATIVE_ALLOWED_PATH_BUDGET_BYTES", 64):
            prompt = mission.render_native_prompt(
                pack, provider="grok", root=root, pack_path=Path("pack.json")
            )
        assert "[WORKBENCH-TRUNCATED path=demo.txt" in prompt
        projection = _control_block(prompt)
        marked = projection["allowed_path_projection"]["truncated"]
        assert [item["path"] for item in marked] == ["demo.txt"]
        assert marked[0]["omitted_characters"] > 0
        assert "truncated_sources" in projection
        # Truncation stays explicit in three independent places, and the pack
        # path is still never offered as a place to search.
        assert "complete=false" in prompt
        assert "full_pack_path" not in projection
        assert "pack.json" not in prompt
        assert _file_bodies(prompt)["demo.txt"].rstrip("\n").endswith("]")


PACK_ONLY_SENTINEL = "WORKBENCH-PACK-ONLY-SENTINEL-7a1c"


def _grok_pack(root: Path, *, mission_id: str, role: str = "builder") -> tuple[dict, dict]:
    """Start one grok mission over an oversize allowed path and pack it."""
    name, _ = _oversize_repo_file(root)
    record = mission.start_mission(
        root, "Compact the native Grok mission prompt", provider="grok", model=None,
        allowed_paths=[name, "demo.txt"], acceptance=["python3 test_demo.py"],
        mission_id=mission_id,
    )
    pack, record = mission.build_model_pack(
        root, record["mission_id"], role=role, discovery_builder=_discovery("PASS")
    )
    return pack, record


def test_compact_grok_prompt_never_duplicates_the_canonical_pack() -> None:
    """Root cause of mission-45352387add75df4: pack bodies delivered twice."""
    with isolated_repo() as root:
        pack, _ = _grok_pack(root, mission_id="mission-0000000000000003")
        pack = dict(pack)
        # Sentinel lives only in the nested layers the compact prompt must drop.
        pack["bounded_task_context"] = {"sentinel": PACK_ONLY_SENTINEL}
        pack["context_manifest"] = {"sentinel": PACK_ONLY_SENTINEL, "truncated_sources": []}
        prompt = mission.render_native_prompt(
            pack, provider="grok", root=root, pack_path=None
        )
        assert PACK_ONLY_SENTINEL not in prompt
        assert mission._canonical(pack) not in prompt
        control = _control_block(prompt)
        for dropped in (
            "bounded_task_context", "context_manifest", "grounded_handoff",
            "portable_metadata", "machine_metadata", "full_pack_path",
        ):
            assert dropped not in control, dropped
        # The provider overlay was previously restated inside the pack's
        # output_instructions.provider_hint as well.
        assert "provider_hint" not in control["output_instructions"]
        assert prompt.count(mission._provider_overlay("grok")) == 1


def test_compact_grok_prompt_projects_allowed_contents_exactly_once() -> None:
    with isolated_repo() as root:
        pack, _ = _grok_pack(root, mission_id="mission-0000000000000004")
        prompt = mission.render_native_prompt(
            pack, provider="grok", root=root, pack_path=None
        )
        wide = (root / "wide.py").read_text(encoding="utf-8")
        demo = (root / "demo.txt").read_text(encoding="utf-8")
        assert prompt.count(wide) == 1
        assert prompt.count(demo) == 1
        assert prompt.count("def invoke_native_provider():") == 1
        assert prompt.count("[WORKBENCH-FILE path=wide.py ") == 1
        assert prompt.count("[WORKBENCH-FILE-END path=wide.py]") == 1
        bodies = _file_bodies(prompt)
        assert bodies == {"wide.py": wide, "demo.txt": demo}
        # Bodies are raw text, never a second JSON-escaped copy in the block.
        control_text = json.dumps(_control_block(prompt), sort_keys=True)
        assert "def build_provider_command" not in control_text
        assert "allowed_path_contents" not in control_text


def test_compact_grok_prompt_keeps_response_critical_fields() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="grok")
        pack, record = mission.build_model_pack(
            root, record["mission_id"], discovery_builder=_discovery("PASS")
        )
        prompt = mission.render_native_prompt(
            pack, provider="grok", root=root, pack_path=None
        )
        control = _control_block(prompt)
        assert control["mission_id"] == pack["mission_id"]
        assert control["provider_id"] == "grok"
        assert control["pack_digest"] == pack["pack_digest"]
        assert control["goal"] == pack["goal"]
        assert control["milestone"] == pack["milestone"]
        assert control["assigned_role"] == pack["assigned_role"]
        assert control["repository_head"] == record["current_git_head"]
        assert control["authority_envelope"] == mission.AUTHORITY
        assert control["forbidden_actions"] == mission.FORBIDDEN_ACTIONS
        assert control["allowed_paths"] == pack["allowed_paths"]
        assert control["acceptance_contract"] == pack["acceptance_contract"]
        assert control["canonical_digests"] == pack["canonical_digests"]
        assert control["response_schema"] == pack["response_schema"]
        assert control["existing_builder_schema"] == pack["existing_builder_schema"]
        assert control["output_instructions"]["response_record_type"] == mission.RESPONSE_TYPE
        assert control["output_instructions"]["digest"].startswith("SHA-256")
        assert "truncated_sources" in control
        assert "Grok Build headless" in prompt
        assert "one raw workbench_model_response JSON object" in prompt
        # Every digest the ingest validator compares is answerable from here.
        for field in ("context_digest", "handoff_digest"):
            assert control["canonical_digests"][field] == pack["canonical_digests"][field]


def test_compact_grok_prompt_does_not_send_grok_searching() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="grok")
        pack, _ = mission.build_model_pack(
            root, record["mission_id"], discovery_builder=_discovery("PASS")
        )
        prompt = mission.render_native_prompt(
            pack, provider="grok", root=root, pack_path=Path("pack-fixture.json")
        )
        assert mission.PACK_SEARCH_DIRECTIVE not in prompt
        assert "Read the full" not in prompt
        assert mission.PROJECTION_DIRECTIVE in prompt
        assert "do not search or re-read any other" in prompt
        assert "do not open, search or re-read it" in prompt
        assert "pack-fixture.json" not in prompt
        # Read-only tools stay available, but only for a marked gap.
        assert "complete=false ends with an explicit [WORKBENCH-TRUNCATED" in prompt
        assert "read exactly that repository path, and nothing else" in prompt


def test_compact_grok_prompt_is_materially_smaller() -> None:
    """Representative reviewer prompt: the shape that was cancelled live."""
    with isolated_repo() as root:
        pack, _ = _grok_pack(root, mission_id="mission-0000000000000005", role="reviewer")
        pack_path = Path(f"{pack['pack_id']}.json")
        before = mission._render_full_native_projection(
            pack, provider="grok", root=root, pack_path=pack_path
        )
        after = mission.render_native_prompt(
            pack, provider="grok", root=root, pack_path=pack_path
        )
        assert len(after) < len(before)
        assert len(before) - len(after) >= 3000
        assert len(after) <= int(len(before) * 0.95)
        print(
            f"  prompt bytes before={len(before.encode('utf-8'))} "
            f"after={len(after.encode('utf-8'))} "
            f"saved={len(before.encode('utf-8')) - len(after.encode('utf-8'))}"
        )
        control = _control_block(after)
        # A reviewer may not return an executable proposal, so the builder step
        # schema is not projected for it at all.
        assert control["assigned_role"] == "reviewer"
        assert "existing_builder_schema" not in control
        assert "existing_builder_schema" in before


def test_gemini_native_prompt_is_unchanged_by_grok_compaction() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="gemini")
        pack, _ = mission.build_model_pack(
            root, record["mission_id"], provider="gemini",
            discovery_builder=_discovery("PASS"),
        )
        prompt = mission.render_native_prompt(
            pack, provider="gemini", root=root, pack_path=Path("pack-fixture.json")
        )
        assert prompt == mission._render_full_native_projection(
            pack, provider="gemini", root=root, pack_path=Path("pack-fixture.json")
        )
        projection = json.loads(prompt.split("```json\n", 1)[1].rsplit("\n```", 1)[0])
        assert projection["allowed_path_contents"]["demo.txt"] == "Hello old\n"
        assert projection["full_pack_path"] is None
        assert "## Mission control block" not in prompt


def test_native_projection_preserves_deny_policy() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="grok")
        pack, _ = mission.build_model_pack(
            root, record["mission_id"], discovery_builder=_discovery("PASS")
        )
        (root / "service.token").write_text("SECRET-NATIVE-VALUE\n", encoding="utf-8")
        pack = dict(pack)
        pack["allowed_paths"] = ["service.token", "demo.txt"]
        contents, projection = mission._native_allowed_contents(root, pack)
        assert "service.token" not in contents
        assert {"path": "service.token", "reason": "denied_path"} in projection["excluded"]
        assert "SECRET-NATIVE-VALUE" not in json.dumps(contents)


def test_rules_do_not_forbid_permitted_read_tools() -> None:
    argv = grok.grok_native_mission_argv(
        "/fixture/grok", prompt_file="/tmp/prompt.txt", repository_root="/tmp/repo"
    )
    rules = argv[argv.index("--rules") + 1]
    assert "No tools." not in rules
    assert "one raw Workbench model-response JSON object" in rules
    assert "No markdown fences." in rules
    disallowed = argv[argv.index("--disallowed-tools") + 1].split(",")
    assert "read_file" not in disallowed


def test_missing_allowed_path_fails_before_invocation() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="grok")
        (root / "demo.txt").unlink()
        try:
            mission.invoke_native_provider(
                root, record["mission_id"],
                discovery_builder=_discovery("PASS"),
                process_runner=lambda *a, **k: (_ for _ in ()).throw(
                    AssertionError("provider must not be invoked")
                ),
                executable_resolver=lambda: "/fixture/grok",
            )
        except mission.MissionPolicyStop as exc:
            assert "demo.txt" in str(exc)
            assert "before any provider invocation" in str(exc)
        else:
            raise AssertionError("absent allowed path did not stop invoke")
        artifact = json.loads(
            (root / ".workbench" / "missions" / record["mission_id"] / "provider-invocation.json")
            .read_text(encoding="utf-8")
        )
        assert artifact["outcome"] == "NOT_READY"
        assert artifact["details"]["missing_allowed_paths"] == ["demo.txt"]


CANCELLED_OUTER = {
    "text": "The pack projection looks truncated mid-file. Reading the rest of the file.",
    "stopReason": "Cancelled",
    "sessionId": "session-live-1",
    "requestId": "request-live-1",
    "usage": {"input_tokens": 41273, "output_tokens": 1528, "total_tokens": 44337},
    "num_turns": 2,
    "total_cost_usd": 0.0921748,
    "modelUsage": {"grok-4.5-build": {"modelCalls": 2}},
}


def test_cancellation_preserves_factual_diagnostics() -> None:
    with isolated_repo() as root:
        record = _start(root, provider="grok")
        mission.build_model_pack(root, record["mission_id"], discovery_builder=_discovery("PASS"))

        def cancelled(argv, **kwargs):
            if len(argv) == 2 and argv[1] == "--version":
                return _process_result("grok 0.2.106\n")
            result = _process_result(json.dumps(CANCELLED_OUTER))
            return BoundedProcessResult(
                returncode=0, stdout=result.stdout, stderr=b"grok: turn cancelled\n",
                stdout_truncated=False, stderr_truncated=False,
            )

        _expect_error(
            lambda: mission.invoke_native_provider(
                root, record["mission_id"],
                discovery_builder=_discovery("PASS"),
                process_runner=cancelled,
                executable_resolver=lambda: "/fixture/grok",
            ),
            "cancelled",
        )
        mission_dir = root / ".workbench" / "missions" / record["mission_id"]
        artifact = json.loads((mission_dir / "provider-invocation.json").read_text(encoding="utf-8"))
        assert artifact["outcome"] == "RESPONSE_REJECTED"
        assert artifact["metrics"]["stop_reason"] == "Cancelled"
        assert artifact["metrics"]["total_tokens"] == 44337
        assert artifact["metrics"]["total_cost_usd"] == 0.0921748
        assert artifact["metrics"]["turns"] == 2
        assert artifact["argv"][0] == "/fixture/grok"
        assert "--prompt-file" in artifact["argv"]
        assert "turn cancelled" in artifact["stderr_excerpt"]
        assert "truncated mid-file" in artifact["details"]["provider_text_excerpt"]
        assert artifact["details"]["stop_reason"] == "Cancelled"
        assert "thought" not in json.dumps(artifact)
        report = mission.build_report(root, record["mission_id"])
        assert "thought" not in json.dumps(report)
        assert report["metrics"]["provider_tokens"]["total_tokens"] == 44337
        assert (mission_dir / "provider-outer-response.json").is_file()
        assert not (mission_dir / "model-response.json").exists()


def test_missing_metrics_use_not_measured_or_unavailable() -> None:
    sparse = {"text": "{}", "usage": {}, "modelUsage": {}}
    metrics = grok.extract_grok_metrics(sparse)
    assert metrics["session_id"] == grok.UNAVAILABLE
    assert metrics["request_id"] == grok.UNAVAILABLE
    assert metrics["stop_reason"] == grok.UNAVAILABLE
    assert metrics["input_tokens"] == grok.NOT_MEASURED
    assert metrics["total_cost_usd"] == grok.NOT_MEASURED
    assert metrics["model_id"] == grok.UNAVAILABLE


def main() -> None:
    tests = [
        test_grok_command_construction_is_exact_and_read_only,
        test_outer_json_parsing_and_metrics_extraction,
        test_inner_response_extraction_rejects_prose_and_fences,
        test_grok_transport_discards_surrounding_prose_and_handles_string_braces,
        test_grok_transport_rejects_multiple_truncated_and_missing_json,
        test_mixed_grok_response_still_rejects_wrong_mission_provider_and_schema,
        test_native_provider_command_selects_exact_grok_and_no_fallback,
        test_not_ready_never_silent_fallback,
        test_complete_deterministic_grok_bridge_flow,
        test_secret_safe_artifacts_and_report_exclude_thought,
        test_malformed_outer_and_inner_rejected_without_ingest,
        test_digest_mismatch_authority_and_provider_failures,
        test_timeout_and_no_automatic_commit_merge_push,
        test_non_grok_invoke_is_explicit_not_fallback,
        test_allowed_paths_are_projected_completely_when_within_budget,
        test_workbench_mission_module_projects_completely,
        test_truncated_allowed_path_is_explicitly_marked,
        test_compact_grok_prompt_never_duplicates_the_canonical_pack,
        test_compact_grok_prompt_projects_allowed_contents_exactly_once,
        test_compact_grok_prompt_keeps_response_critical_fields,
        test_compact_grok_prompt_does_not_send_grok_searching,
        test_compact_grok_prompt_is_materially_smaller,
        test_gemini_native_prompt_is_unchanged_by_grok_compaction,
        test_native_projection_preserves_deny_policy,
        test_rules_do_not_forbid_permitted_read_tools,
        test_missing_allowed_path_fails_before_invocation,
        test_cancellation_preserves_factual_diagnostics,
        test_missing_metrics_use_not_measured_or_unavailable,
    ]
    for test in tests:
        test()
        print(f"PASS: {test.__name__}")
    print(f"\n{len(tests)}/{len(tests)} P21.2 native Grok bridge tests passed.")


if __name__ == "__main__":
    raise SystemExit(main() or 0)
