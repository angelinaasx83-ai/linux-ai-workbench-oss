#!/usr/bin/env python3
"""Focused acceptance tests for provider-ready observation capsule v1."""

from __future__ import annotations

import hashlib
import json
import subprocess
import tempfile
from pathlib import Path
from unittest import mock

import ai_observation_capsule as capsule
import ai_relevant_context as context
from ai_provider_gateway import ProviderGateway


def run(root: Path, *argv: str) -> str:
    result = subprocess.run(argv, cwd=root, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    return result.stdout


def fixture(parent: Path) -> tuple[Path, dict[str, object]]:
    root = parent / "repo"
    root.mkdir()
    run(root, "git", "init", "-q", "-b", "main")
    run(root, "git", "config", "user.name", "Capsule Test")
    run(root, "git", "config", "user.email", "capsule@example.invalid")
    (root / "value.txt").write_text("value\n", encoding="utf-8")
    run(root, "git", "add", ".")
    run(root, "git", "commit", "-qm", "fixture")
    package = context.build_package({
        "schema_version": 1, "record_type": context.REQUEST_TYPE,
        "repository_root": str(root.resolve()), "seed_paths": ["value.txt"],
    })
    package_path = root / "context.json"
    package_path.write_text(context.serialize_package(package), encoding="utf-8")
    repository = package["repository"]
    repository["status_short"] = run(root, "git", "status", "--short", "--untracked-files=all", "--", ".", ":(exclude).workbench/**")
    package["repository"] = repository
    package_path.write_text(context.serialize_package(package), encoding="utf-8")
    request = {
        "schema_version": 1, "record_type": capsule.REQUEST_TYPE,
        "objective": "Explain the supplied evidence.", "repository": repository,
        "relevant_context_package": {"path": "context.json", "sha256": hashlib.sha256(capsule._canonical_bytes(package)).hexdigest()},
        "observations": [], "requested_provider_capability": "bounded_workflow_proposal",
    }
    return root, request


def write_record(root: Path, request: dict[str, object], name: str, record: dict[str, object], record_type: str, version: int) -> None:
    (root / name).write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    request["repository"]["status_short"] = run(root, "git", "status", "--short", "--untracked-files=all", "--", ".", ":(exclude).workbench/**")
    package = json.loads((root / "context.json").read_text(encoding="utf-8"))
    package["repository"] = request["repository"]
    (root / "context.json").write_text(context.serialize_package(package), encoding="utf-8")
    request["relevant_context_package"]["sha256"] = hashlib.sha256(capsule._canonical_bytes(package)).hexdigest()
    request["observations"].append({"path": name, "sha256": hashlib.sha256(capsule._canonical_bytes(record)).hexdigest(), "schema_version": version, "record_type": record_type})


def command_record() -> dict[str, object]:
    git = {"available": False, "branch": None, "head": None, "status_short": None}
    return {
        "schema_version": 1, "record_type": "command_execution",
        "command": {"argv": ["true"], "display": "true"}, "cwd": "/tmp",
        "started_at": "2026-01-01T00:00:00+00:00", "finished_at": "2026-01-01T00:00:00+00:00", "duration_ms": 0.0,
        "exit_code": 0, "stdout": "ok\n", "stderr": "", "execution_error": None, "execution_error_type": None,
        "git": {"before": git, "after": git},
        "outcome": {"execution_status": "success", "git_snapshot_change": "unavailable", "error_class": None},
        "execution_policy": {"mode": "explicit_argv_no_shell", "shell": False, "auto_retry": False, "auto_patch": False, "auto_fix": False, "auto_commit": False, "destructive_command_classification": False},
        "share_warning": "review",
    }


def expect(error: type[Exception], function, *args) -> None:
    try:
        function(*args)
    except error:
        return
    raise AssertionError(f"expected {error.__name__}")


def test_zero_observations_repeat_schema_digest_and_read_only() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root, request = fixture(Path(temporary))
        before = run(root, "git", "status", "--short", "--untracked-files=all")
        first = capsule.build_observation_capsule(request)
        second = capsule.build_observation_capsule(request)
        assert capsule.serialize_observation_capsule(first) == capsule.serialize_observation_capsule(second)
        assert first["observations"] == [] and first["exclusions"] == []
        assert first["policy"] == capsule.POLICY
        assert list(json.loads(capsule.serialize_observation_capsule(first))) == sorted(first)
        assert run(root, "git", "status", "--short", "--untracked-files=all") == before
        assert not (root / ".workbench").exists()
        request_path = Path(temporary) / "request.json"
        request_path.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
        cli = subprocess.run(["python3", str(Path(__file__).with_name("ai_observation_capsule.py")), str(request_path)], text=True, capture_output=True, check=False)
        assert cli.returncode == 0 and cli.stderr == "" and cli.stdout == capsule.serialize_observation_capsule(first)


def test_canonical_order_source_digest_and_duplicate_failures() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root, request = fixture(Path(temporary))
        write_record(root, request, "z.json", command_record(), "command_execution", 1)
        result = capsule.build_observation_capsule(request)
        assert result["observations"][0]["source"]["path"] == "z.json"
        corrupt = json.loads(json.dumps(request))
        corrupt["observations"][0]["sha256"] = "0" * 64
        expect(capsule.ObservationInputError, capsule.build_observation_capsule, corrupt)
        duplicate = json.loads(json.dumps(request))
        duplicate["observations"].append(dict(duplicate["observations"][0]))
        expect(capsule.ObservationInputError, capsule.validate_request, duplicate)


def test_capability_declarations_only_and_no_probe_or_invoke() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        _, request = fixture(Path(temporary))
        with mock.patch.object(ProviderGateway, "status", side_effect=AssertionError("probe")), mock.patch.object(ProviderGateway, "invoke", side_effect=AssertionError("invoke")):
            capsule.build_observation_capsule(request)
        request["requested_provider_capability"] = "unsupported"
        expect(capsule.ObservationInputError, capsule.build_observation_capsule, request)


def test_exclusion_precedence_for_each_soft_limit() -> None:
    cases = (
        ("max_included_observations", 0, "record_count_budget"),
        ("max_observation_bytes", 1, "observation_bytes_budget"),
        ("max_observation_lines", 1, "observation_lines_budget"),
        ("max_observation_characters", 1, "observation_characters_budget"),
        ("max_capsule_bytes", 1, "capsule_budget"),
    )
    for key, limit, reason in cases:
        with tempfile.TemporaryDirectory() as temporary:
            root, request = fixture(Path(temporary))
            write_record(root, request, "record.json", command_record(), "command_execution", 1)
            limits = dict(capsule.BUDGETS)
            limits[key] = limit
            with mock.patch.object(capsule, "BUDGETS", limits):
                result = capsule.build_observation_capsule(request)
            assert result["observations"] == []
            assert result["exclusions"][0]["reason"] == reason


def test_malformed_duplicate_nonfinite_paths_identity_and_budgets() -> None:
    base = {"schema_version": 1, "record_type": capsule.REQUEST_TYPE, "objective": "x", "repository": {"root": "/tmp/x", "head": "0" * 40, "branch": "main", "status_short": ""}, "relevant_context_package": {"path": "c.json", "sha256": "0" * 64}, "observations": [], "requested_provider_capability": "bounded_workflow_proposal"}
    for changed in ({**base, "unknown": 1}, {**base, "objective": "x" * 2001}, {**base, "relevant_context_package": {"path": "../c", "sha256": "0" * 64}}, {**base, "schema_version": True}):
        expect(capsule.ObservationInputError, capsule.validate_request, changed)
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "bad.json"
        path.write_text('{"schema_version":1,"schema_version":1}', encoding="utf-8")
        expect(capsule.ObservationInputError, capsule.load_request, str(path))
        path.write_text('{"x":NaN}', encoding="utf-8")
        expect(capsule.ObservationInputError, capsule.load_request, str(path))


def test_observation_schema_version_requires_exact_integer() -> None:
    script = Path(__file__).with_name("ai_observation_capsule.py")
    source = {
        "path": "record.json", "sha256": "1" * 64,
        "schema_version": 1, "record_type": "command_execution",
    }
    base = {
        "schema_version": 1, "record_type": capsule.REQUEST_TYPE,
        "objective": "x",
        "repository": {
            "root": "/tmp/x", "head": "0" * 40, "branch": "main",
            "status_short": "",
        },
        "relevant_context_package": {"path": "c.json", "sha256": "0" * 64},
        "observations": [source],
        "requested_provider_capability": "bounded_workflow_proposal",
    }
    assert capsule.validate_request(base)["observations"][0]["schema_version"] == 1
    for invalid_version in (True, False, "1", 1.0, -1, 999):
        invalid = json.loads(json.dumps(base))
        invalid["observations"][0]["schema_version"] = invalid_version
        expect(capsule.ObservationInputError, capsule.validate_request, invalid)
    for boolean_version in (True, False):
        invalid = json.loads(json.dumps(base))
        invalid["observations"][0]["schema_version"] = boolean_version
        cli = subprocess.run(
            ["python3", str(script), "-"], input=json.dumps(invalid), text=True,
            capture_output=True, check=False,
        )
        assert cli.returncode == 2 and cli.stdout == ""
        assert cli.stderr.startswith("ERROR:") and len(cli.stderr) <= 240
        assert "Traceback" not in cli.stderr


def test_corrupt_context_metrics_fail_closed_before_arithmetic() -> None:
    script = Path(__file__).with_name("ai_observation_capsule.py")
    metric_cases = (
        ("included", "original_bytes", "1"),
        ("included", "original_bytes", True),
        ("included", "original_bytes", False),
        ("included", "included_lines", "1"),
        ("included", "estimated_tokens", True),
        ("totals", "included_bytes", "6"),
        ("totals", "candidate_count", False),
    )
    for section, field, corrupt_value in metric_cases:
        with tempfile.TemporaryDirectory() as temporary:
            root, request = fixture(Path(temporary))
            package_path = root / "context.json"
            package = json.loads(package_path.read_text(encoding="utf-8"))
            target = package[section][0] if section == "included" else package[section]
            target[field] = corrupt_value
            package_path.write_text(context.serialize_package(package), encoding="utf-8")
            request["relevant_context_package"]["sha256"] = hashlib.sha256(
                capsule._canonical_bytes(package)
            ).hexdigest()
            request_path = Path(temporary) / "request.json"
            request_path.write_text(json.dumps(request, ensure_ascii=False), encoding="utf-8")
            before_status = run(root, "git", "status", "--short", "--untracked-files=all")
            before_files = {
                path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in root.rglob("*") if path.is_file() and ".git" not in path.parts
            }
            with mock.patch.object(ProviderGateway, "status", side_effect=AssertionError("probe")), \
                    mock.patch.object(ProviderGateway, "invoke", side_effect=AssertionError("invoke")):
                expect(capsule.ObservationInputError, capsule.build_observation_capsule, request)
            cli = subprocess.run(
                ["python3", str(script), str(request_path)], text=True,
                capture_output=True, check=False,
            )
            assert cli.returncode == 2 and cli.stdout == ""
            assert cli.stderr.startswith("ERROR:") and len(cli.stderr) <= 240
            assert "Traceback" not in cli.stderr
            assert run(root, "git", "status", "--short", "--untracked-files=all") == before_status
            after_files = {
                path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in root.rglob("*") if path.is_file() and ".git" not in path.parts
            }
            assert after_files == before_files and not (root / ".workbench").exists()


def test_symlink_baseline_drift_and_cli_exit_classes() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root, request = fixture(Path(temporary))
        real = root / "context.json"
        real.rename(root / "real.json")
        (root / "context.json").symlink_to("real.json")
        expect(capsule.ObservationPolicyStop, capsule.build_observation_capsule, request)
    script = Path(__file__).with_name("ai_observation_capsule.py")
    invalid = subprocess.run(["python3", str(script), "-"], input="{}", text=True, capture_output=True, check=False)
    assert invalid.returncode == 2 and invalid.stdout == "" and invalid.stderr.startswith("ERROR:")


def main() -> int:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} observation capsule tests")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
