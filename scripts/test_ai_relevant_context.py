#!/usr/bin/env python3
"""Focused deterministic tests for bounded relevant-context packaging."""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path
from unittest import mock

import ai_relevant_context as context


def command(root: Path, *argv: str) -> str:
    result = subprocess.run(argv, cwd=root, text=True, capture_output=True, check=False)
    assert result.returncode == 0, result.stderr
    return result.stdout


def repository(parent: Path) -> Path:
    root = parent / "repo"
    root.mkdir()
    command(root, "git", "init", "-q", "-b", "main")
    command(root, "git", "config", "user.name", "Context Test")
    command(root, "git", "config", "user.email", "context@example.invalid")
    return root


def write(root: Path, relative: str, value: str | bytes) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(value, bytes):
        path.write_bytes(value)
    else:
        path.write_text(value, encoding="utf-8")


def commit(root: Path) -> None:
    command(root, "git", "add", ".")
    command(root, "git", "commit", "-qm", "fixture")


def request(root: Path, *paths: str) -> dict[str, object]:
    return {
        "schema_version": 1,
        "record_type": "relevant_context_request",
        "repository_root": str(root.resolve()),
        "seed_paths": list(paths),
    }


def expect(error: type[Exception], function, *args) -> None:
    try:
        function(*args)
    except error:
        return
    raise AssertionError(f"expected {error.__name__}")


def test_success_repeat_order_companion_and_untracked() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        write(root, "src/z.py", "z = 1\n")
        write(root, "src/a.py", "a = '✓'\n")
        write(root, "tests/test_a.py", "def test_a():\n    assert True\n")
        commit(root)
        write(root, "src/untracked.txt", "allowed\n")
        before = command(root, "git", "status", "--short", "--untracked-files=all")
        package = context.build_package(request(root, "src"))
        first = context.serialize_package(package)
        second = context.serialize_package(context.build_package(request(root, "src")))
        assert first == second
        decoded = json.loads(first)
        assert list(decoded) == sorted(decoded)
        paths = [item["path"] for item in decoded["included"]]
        assert paths == ["src/a.py", "src/untracked.txt", "src/z.py", "tests/test_a.py"]
        assert decoded["included"][1]["git_state"] == "??"
        assert decoded["included"][3]["source"] == "companion_test"
        assert decoded["repository"]["status_short"] == before
        assert first.endswith("\n") and not first.endswith("\n\n")
        assert command(root, "git", "status", "--short", "--untracked-files=all") == before
        assert not (root / ".workbench").exists()


def test_soft_budgets_truncation_and_exclusion() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        write(root, "a.txt", "1111\n2222\n3333\n")
        write(root, "b.txt", "next\n")
        commit(root)
        limits = dict(context.BUDGETS)
        limits.update(max_original_bytes_per_file=10, max_included_bytes=10,
                      max_included_lines=2, max_included_characters=10,
                      max_estimated_tokens=3)
        with mock.patch.object(context, "BUDGETS", limits):
            package = context.build_package(request(root, "a.txt", "b.txt"))
        assert package["included"][0]["content"] == "1111\n2222\n"
        assert package["included"][0]["truncated"] is True
        assert package["truncated"][0]["omitted_lines"] == 1
        assert package["excluded"] == [
            {"path": "b.txt", "source": "seed", "reason": "budget_exhausted"}
        ]
        assert package["totals"]["included_bytes"] == 10
        assert package["totals"]["estimated_tokens"] == 3


def test_explicit_seed_order_has_content_budget_priority() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        write(root, "a-large.txt", "1111\n2222\n3333\n")
        write(root, "z-target.txt", "target\n")
        commit(root)
        limits = dict(context.BUDGETS)
        limits.update(max_original_bytes_per_file=10, max_included_bytes=10,
                      max_included_lines=2, max_included_characters=10,
                      max_estimated_tokens=3)
        with mock.patch.object(context, "BUDGETS", limits):
            package = context.build_package(request(root, "z-target.txt", "a-large.txt"))
        assert package["included"][0]["path"] == "z-target.txt"
        assert package["included"][0]["content"] == "target\n"
        assert package["excluded"] == [
            {"path": "a-large.txt", "source": "seed", "reason": "budget_exhausted"}
        ]


def test_file_count_boundary_and_binary_companion() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        for number in range(9):
            write(root, f"d/{number}.txt", f"{number}\n")
        write(root, "code.py", "pass\n")
        write(root, "test_code.py", b"\0binary")
        commit(root)
        package = context.build_package(request(root, "d"))
        assert package["totals"]["included_count"] == 8
        assert package["excluded"] == [
            {"path": "d/8.txt", "source": "seed", "reason": "file_count_budget"}
        ]
        companion = context.build_package(request(root, "code.py"))
        assert companion["excluded"] == [
            {"path": "test_code.py", "source": "companion_test", "reason": "binary"}
        ]


def test_invalid_paths_secrets_binary_symlink_missing_and_nested_root() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        write(root, "safe.txt", "safe\n")
        write(root, "secret-token.txt", "never read\n")
        write(root, "binary.dat", b"\0bad")
        commit(root)
        (root / "link.txt").symlink_to("safe.txt")
        for path in ("../safe.txt", "/tmp/x", "a\\b", "./safe.txt", "secret-token.txt",
                     "binary.dat", "link.txt", "missing.txt"):
            expect(context.ContextInputError, context.build_package, request(root, path))
        nested = root / "nested"
        nested.mkdir()
        command(nested, "git", "init", "-q")
        write(root, "nested/value.txt", "nested\n")
        expect(context.ContextPolicyStop, context.build_package, request(root, "nested"))


def test_malformed_duplicate_unknown_and_case_collision() -> None:
    base = {"schema_version": 1, "record_type": context.REQUEST_TYPE,
            "repository_root": "/tmp/repo", "seed_paths": ["a"]}
    for changed in (
        {**base, "unknown": True},
        {**base, "seed_paths": ["a", "a"]},
        {**base, "seed_paths": ["A", "a"]},
        {**base, "schema_version": True},
        {**base, "seed_paths": [str(number) for number in range(9)]},
        {**base, "seed_paths": ["x" * 241]},
    ):
        expect(context.ContextInputError, context.validate_request, changed)
    with tempfile.TemporaryDirectory() as temporary:
        path = Path(temporary) / "request.json"
        path.write_text('{"schema_version":1,"schema_version":1}', encoding="utf-8")
        expect(context.ContextInputError, context.load_request, str(path))
        path.write_bytes(b"\xff")
        expect(context.ContextInputError, context.load_request, str(path))


def test_ignored_dotfile_non_utf8_and_unsafe_directory_descendant() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        write(root, ".gitignore", "ignored.txt\n")
        write(root, "visible.txt", "visible\n")
        commit(root)
        write(root, "ignored.txt", "ignored\n")
        write(root, "nonutf.txt", b"\xff")
        write(root, "dir/.hidden", "hidden\n")
        write(root, "dir/bad\\name.txt", "unsafe\n")
        expect(context.ContextInputError, context.build_package, request(root, "ignored.txt"))
        expect(context.ContextInputError, context.build_package, request(root, "nonutf.txt"))
        expect(context.ContextInputError, context.build_package, request(root, "dir"))
        (root / "dir/bad\\name.txt").unlink()
        package = context.build_package(request(root, "dir"))
        assert package["included"] == []
        assert package["excluded"] == [
            {"path": "dir/.hidden", "source": "seed", "reason": "denied_path"}
        ]


def test_hard_bounds_and_repository_drift_fail_closed() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        write(root, "large.txt", "one\ntwo\n")
        commit(root)
        for key, value in (
            ("max_discovered_candidates", 0),
            ("max_read_bytes_per_candidate", 1),
            ("max_read_bytes_total", 1),
            ("max_source_lines_inspected", 1),
        ):
            limits = dict(context.BUDGETS)
            limits[key] = value
            with mock.patch.object(context, "BUDGETS", limits):
                expect(context.ContextPolicyStop, context.build_package, request(root, "large.txt"))
        real_capture = context.capture_repository_baseline
        calls = 0

        def drift(path: Path):
            nonlocal calls
            calls += 1
            value = real_capture(path)
            if calls == 2:
                return {**value, "status_short": value["status_short"] + " M drift"}
            return value

        with mock.patch.object(context, "capture_repository_baseline", side_effect=drift):
            expect(context.ContextPolicyStop, context.build_package, request(root, "large.txt"))


def test_cli_exit_codes_and_no_request_execution() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = repository(Path(temporary))
        write(root, "value.txt", "value\n")
        commit(root)
        request_path = Path(temporary) / "request.json"
        request_path.write_text(json.dumps(request(root, "value.txt")), encoding="utf-8")
        script = Path(__file__).with_name("ai_relevant_context.py")
        success = subprocess.run(["python3", str(script), str(request_path)], text=True,
                                 capture_output=True, check=False)
        assert success.returncode == 0 and json.loads(success.stdout)["included"]
        request_path.write_text("{}", encoding="utf-8")
        invalid = subprocess.run(["python3", str(script), str(request_path)], text=True,
                                 capture_output=True, check=False)
        assert invalid.returncode == 2 and not invalid.stdout
        outside = request(root / "not-root", "value.txt")
        request_path.write_text(json.dumps(outside), encoding="utf-8")
        stopped = subprocess.run(["python3", str(script), str(request_path)], text=True,
                                 capture_output=True, check=False)
        assert stopped.returncode == 3 and not stopped.stdout
        assert not (root / ".workbench").exists()


def main() -> int:
    tests = [value for name, value in sorted(globals().items()) if name.startswith("test_")]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} relevant context tests passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
