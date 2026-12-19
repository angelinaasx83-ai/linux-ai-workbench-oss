#!/usr/bin/env python3
"""Deterministic tests for the P15.2 task-specific context compiler."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
from pathlib import Path

from ai_context_compiler import (
    FusionContextError,
    FusionContextPolicyStop,
    compile_task_context,
    derive_seed_paths,
    validate_context_manifest,
    validate_live_sources,
)
from ai_sessions import _digest


SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent


def _git(root: Path, *args: str) -> None:
    completed = subprocess.run(
        ["git", "-C", str(root), *args], text=True, capture_output=True, check=False
    )
    assert completed.returncode == 0, completed.stderr


def _repository(root: Path) -> None:
    for name in ("AGENTS.md", "ROADMAP.md", "STATE.md", ".gitignore"):
        shutil.copy2(REPO_ROOT / name, root / name)
    (root / "app.py").write_text("VALUE = 'alpha'\n", encoding="utf-8")
    (root / "test_app.py").write_text("from app import VALUE\nassert VALUE == 'alpha'\n", encoding="utf-8")
    _git(root, "init", "-b", "main")
    _git(root, "config", "user.name", "Fusion Test")
    _git(root, "config", "user.email", "fusion@example.invalid")
    _git(root, "add", ".")
    _git(root, "commit", "-m", "fixture")
    _git(root, "remote", "add", "origin", "https://example.invalid/fusion.git")
    _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")


def _contract(root: Path) -> dict:
    head = subprocess.check_output(["git", "-C", str(root), "rev-parse", "HEAD"], text=True).strip()
    return {
        "goal": "Change app.py with its test",
        "baseline": {"root": str(root), "head": head, "branch": "main", "status_short": ""},
        "allowed_scope": ["app.py", "test_app.py"],
    }


def _progress() -> dict:
    return {
        "satisfied_criteria": [],
        "unsatisfied_criteria": ["CRIT-001"],
        "counters": {
            "initial_provider_calls": 0,
            "automatic_continuations": 0,
            "correction_attempts": 0,
            "taskspec_executions": 0,
            "workflow_steps": 0,
            "acceptance_command_executions": 0,
        },
        "stop_reason": None,
        "last_outcome": None,
    }


def _compile(root: Path, compilation_id: str = "compilation-000001", **kwargs: object) -> dict:
    return compile_task_context(
        repository_root=root,
        session_id="session-0123456789abcdef",
        compilation_id=compilation_id,
        contract=_contract(root),
        progress=_progress(),
        expected_status_short="",
        relation=str(kwargs.pop("relation", "initial")),
        parent_manifest=kwargs.pop("parent_manifest", None),
        feedback_projection=kwargs.pop("feedback_projection", None),
        feedback_packet=kwargs.pop("feedback_packet", None),
    )


def test_digest_determinism_and_projection_separation() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        _repository(root)
        first = _compile(root)
        second = _compile(root)
        assert first == second
        assert first["canonical_digest"] == second["canonical_digest"]
        changed = json.loads(json.dumps(first))
        changed["provider_projection"] += "\n"
        from ai_coding_agent_runtime import _digest as runtime_digest

        changed["projection_digest"] = runtime_digest(changed["provider_projection"])
        changed["source_digests"]["provider:projection"] = __import__("hashlib").sha256(
            changed["provider_projection"].encode()
        ).hexdigest()
        changed["artifact_digest"] = _digest(changed)
        validate_context_manifest(changed)
        assert changed["canonical_digest"] == first["canonical_digest"]
        assert changed["projection_digest"] != first["projection_digest"]


def test_manifest_accounting_seed_order_and_hidden_denial() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        _repository(root)
        manifest = _compile(root)
        validate_context_manifest(manifest)
        identifiers = [item["identifier"] for item in manifest["included_sources"]]
        assert set(identifiers) == set(manifest["source_digests"])
        assert manifest["canonical_layers"]["workflow"]["seed_paths"][:2] == [
            "app.py",
            "test_app.py",
        ]
        assert all(
            not item["identifier"].startswith("workflow:.workbench")
            for item in manifest["included_sources"]
        )
        seeds, absent = derive_seed_paths(root, "app.py", ["app.py", "new_file.py"])
        assert seeds[0] == "app.py"
        assert absent == ["new_file.py"]


def test_parent_lineage_and_exact_validation() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        _repository(root)
        first = _compile(root)
        second = _compile(
            root,
            "compilation-000002",
            relation="continuation",
            parent_manifest=first,
        )
        assert second["parent"] == {
            "compilation_id": first["compilation_id"],
            "canonical_digest": first["canonical_digest"],
            "relation": "continuation",
        }
        malformed = dict(second)
        malformed["unknown"] = True
        try:
            validate_context_manifest(malformed)
        except FusionContextError:
            pass
        else:
            raise AssertionError("unknown manifest key accepted")


def test_stale_source_and_baseline_drift_stop() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        _repository(root)
        manifest = _compile(root)
        (root / "app.py").write_text("VALUE = 'changed'\n", encoding="utf-8")
        try:
            validate_live_sources(root, manifest)
        except FusionContextPolicyStop as exc:
            assert "STALE_CONTEXT" in str(exc)
        else:
            raise AssertionError("stale source was not rejected")
        validate_live_sources(root, manifest, expected_changed_paths={"app.py"})
        (root / "AGENTS.md").write_text(
            (root / "AGENTS.md").read_text(encoding="utf-8") + "\n",
            encoding="utf-8",
        )
        try:
            validate_live_sources(root, manifest, expected_changed_paths={"app.py"})
        except FusionContextPolicyStop as exc:
            assert "project:AGENTS.md" in str(exc)
        else:
            raise AssertionError("unexpected project-source drift was not rejected")
        try:
            _compile(root)
        except FusionContextPolicyStop as exc:
            assert "BASELINE_DRIFT" in str(exc)
        else:
            raise AssertionError("baseline status drift was not rejected")


def test_projection_prompt_bound_and_full_rehydrate_parent_modes() -> None:
    with tempfile.TemporaryDirectory() as temporary:
        root = Path(temporary)
        _repository(root)
        first = _compile(root)
        for relation in ("continuation", "correction", "rehydrate"):
            manifest = _compile(
                root,
                f"compilation-{len(relation):06d}",
                relation=relation,
                parent_manifest=first,
            )
            assert manifest["parent"]["relation"] == relation
            assert len(manifest["provider_projection"].encode("utf-8")) <= 65536


def main() -> None:
    tests = [
        test_digest_determinism_and_projection_separation,
        test_manifest_accounting_seed_order_and_hidden_denial,
        test_parent_lineage_and_exact_validation,
        test_stale_source_and_baseline_drift_stop,
        test_projection_prompt_bound_and_full_rehydrate_parent_modes,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} Fusion context compiler tests passed.")


if __name__ == "__main__":
    main()
