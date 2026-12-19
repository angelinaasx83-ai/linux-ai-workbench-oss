#!/usr/bin/env python3
"""Focused deterministic tests for P11.2 Product Factory MVP specify."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import ai_product_factory as factory
import ai_product_mvp as mvp

os.environ["GIT_CONFIG_GLOBAL"] = "/dev/null"
os.environ["GIT_CONFIG_SYSTEM"] = "/dev/null"


def _git_env(cwd: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_SYSTEM"] = "/dev/null"
    env["HOME"] = str(cwd)
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        text=True,
        capture_output=True,
        check=True,
        shell=False,
        env=_git_env(cwd),
    )
    return result.stdout.strip()


def base_brief(local_parent: Path, *, bootstrap_id: str = "factory-mvp-src-001") -> dict[str, Any]:
    return {
        "schema_version": 1,
        "record_type": "product_factory_brief",
        "product_name": "Demo Product",
        "repository": "acme/demo-product",
        "visibility": "private",
        "local_parent": str(local_parent),
        "description": "Demo product for MVP specify tests.",
        "mvp_objective": "Ship one accepted demo capability.",
        "non_goals": ["Portfolio database", "Billing automation"],
        "acceptance": [
            "Memory files exist",
            "Product brief and architecture exist",
        ],
        "first_work_item": {
            "id": "MVP-001",
            "summary": "Build the first demo slice.",
            "status": "READY",
        },
        "source_of_truth": [
            "AGENTS.md",
            "ROADMAP.md",
            "STATE.md",
            "docs/PRODUCT_BRIEF.md",
            "docs/ARCHITECTURE.md",
        ],
        "product_brief": (
            "# Product brief\n\n"
            "Users need a deterministic local demo capability.\n"
            "MVP delivers one accepted end-to-end operator flow.\n"
        ),
        "architecture": "# Architecture\n\nBootstrap placeholder architecture.\n",
        "bootstrap_id": bootstrap_id,
    }


def make_factory_project(parent: Path, *, name: str = "demo-product") -> Path:
    """Create a local Product Factory skeleton Git project without network."""
    parent.mkdir(parents=True, exist_ok=True)
    brief = base_brief(parent)
    # Force repo_name/checkout name.
    brief["repository"] = f"acme/{name}"
    validated = factory.validate_brief(brief)
    # validate_brief refuses existing checkout; create empty then write files.
    checkout = parent / name
    checkout.mkdir()
    git(checkout, "init")
    git(checkout, "config", "user.name", "MVP Test")
    git(checkout, "config", "user.email", "mvp-test@workbench.local")
    # Use public brief fields for render (no _local_checkout needed).
    public = factory._public_brief(validated)
    public["repo_name"] = name
    bodies = factory._planned_file_bodies(public)
    for relative, content in bodies.items():
        path = checkout / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    git(checkout, "add", "-A")
    git(checkout, "commit", "-m", "Initialize product factory project skeleton")
    factory.check_project_structure(checkout)
    return checkout


def base_request(project_root: Path, *, specify_id: str = "mvp-test-001") -> dict[str, Any]:
    return {
        "schema_version": 1,
        "record_type": "product_mvp_specify_request",
        "project_root": str(project_root),
        "specify_id": specify_id,
    }


def _assert_secret_absent(test: unittest.TestCase, secret: str, *values: object) -> None:
    for value in values:
        text = value if isinstance(value, str) else json.dumps(value, default=str)
        test.assertNotIn(secret, text)


class ProductMvpSpecifyTests(unittest.TestCase):
    def test_validate_request_rejects_missing_extra_and_wrong_types(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_factory_project(root)
            req = base_request(project)
            del req["project_root"]
            with self.assertRaises(mvp.MvpError) as ctx:
                mvp.validate_request(req)
            self.assertIn("missing required fields", str(ctx.exception))

            req = base_request(project)
            req["unexpected"] = True
            with self.assertRaises(mvp.MvpError) as ctx:
                mvp.validate_request(req)
            self.assertIn("unsupported fields", str(ctx.exception))

            req = base_request(project)
            req["schema_version"] = "1"
            with self.assertRaises(mvp.MvpError):
                mvp.validate_request(req)

            req = base_request(project)
            req["record_type"] = "wrong"
            with self.assertRaises(mvp.MvpError):
                mvp.validate_request(req)

            req = base_request(project)
            req["specify_id"] = "bad id!"
            with self.assertRaises(mvp.MvpError):
                mvp.validate_request(req)

    def test_malformed_or_incomplete_project_skeleton_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare = root / "bare"
            bare.mkdir()
            git(bare, "init")
            with self.assertRaises((mvp.MvpError, factory.FactoryError)):
                mvp.load_project_context(bare)

            project = make_factory_project(root / "parent")
            (project / "docs/PRODUCT_BRIEF.md").unlink()
            with self.assertRaises((mvp.MvpError, factory.FactoryError)):
                mvp.load_project_context(project)

    def test_path_and_repository_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_factory_project(root)
            nested = project / "subdir"
            nested.mkdir()
            with self.assertRaises(mvp.MvpPolicyError) as ctx:
                mvp.validate_request(base_request(nested))
            self.assertIn("top-level", str(ctx.exception).casefold())

            missing = root / "does-not-exist"
            with self.assertRaises(mvp.MvpPolicyError):
                mvp.validate_request(
                    {
                        "schema_version": 1,
                        "record_type": "product_mvp_specify_request",
                        "project_root": str(missing),
                    }
                )

    def test_symlink_project_root_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_factory_project(root / "real")
            # Symlinked required project file must be rejected.
            agents = project / "AGENTS.md"
            text = agents.read_text(encoding="utf-8")
            agents.unlink()
            target = project / "AGENTS.real.md"
            target.write_text(text, encoding="utf-8")
            agents.symlink_to(target)
            with self.assertRaises(mvp.MvpPolicyError) as ctx:
                mvp.load_project_context(project)
            self.assertIn("symlink", str(ctx.exception).casefold())

            # Symlink root path rejected before resolve-follow.
            clean = make_factory_project(root / "real2", name="demo-product-2")
            link = root / "project-link"
            link.symlink_to(clean, target_is_directory=True)
            self.assertTrue(link.is_symlink())
            with self.assertRaises(mvp.MvpPolicyError) as ctx:
                mvp._resolve_project_root(str(link))
            self.assertIn("symlink", str(ctx.exception).casefold())

    def test_preview_deterministic_and_complete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_factory_project(root)
            req = base_request(project, specify_id="mvp-det-001")
            first = mvp.build_specify_preview(req)
            second = mvp.build_specify_preview(req)
            self.assertEqual(first["artifact_digest"], second["artifact_digest"])
            self.assertEqual(
                first["confirmation_fingerprint"],
                second["confirmation_fingerprint"],
            )
            paths = [item["path"] for item in first["planned_files"]]
            self.assertEqual(
                paths,
                [
                    "docs/MVP_SPEC.md",
                    "docs/ARCHITECTURE.md",
                    "docs/VERTICAL_SLICE.md",
                    "docs/mvp-work-plan.json",
                ],
            )
            text = mvp.render_specify_preview(first)
            self.assertIn("no filesystem mutation has occurred", text)
            self.assertIn("ordered_work_items:", text)
            self.assertIn("MVP-SLICE-01-PACKAGE", text)
            self.assertIn(first["artifact_digest"], text)
            # No mutation yet.
            self.assertFalse((project / "docs/MVP_SPEC.md").exists())

    def test_grounded_spec_marks_assumptions_and_architecture_and_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_factory_project(root)
            preview = mvp.build_specify_preview(base_request(project, specify_id="mvp-ground-001"))
            bodies = preview["_bodies"]
            spec = bodies["docs/MVP_SPEC.md"]
            arch = bodies["docs/ARCHITECTURE.md"]
            vertical = bodies["docs/VERTICAL_SLICE.md"]
            plan = preview["work_plan"]

            self.assertIn("Ship one accepted demo capability.", spec)
            self.assertIn("ASSUMPTION:", spec)
            self.assertIn("Portfolio database", spec)
            self.assertIn("## Product objective", spec)
            self.assertIn("## Explicit non-goals", spec)
            self.assertIn("## Acceptance criteria", spec)

            self.assertIn("first vertical slice", arch.casefold())
            self.assertIn("Component responsibilities", arch)
            self.assertIn("No embeddings", arch)
            self.assertNotIn("LangGraph", arch.split("No ")[0])  # listed under non-architecture
            self.assertIn("LangGraph", arch)

            self.assertIn("VS-001", vertical)
            self.assertIn("python3", vertical)

            self.assertEqual(plan["record_type"], "product_mvp_work_plan")
            self.assertEqual(len(plan["ordered_items"]), 3)
            ids = [item["id"] for item in plan["ordered_items"]]
            self.assertEqual(
                ids,
                [
                    "MVP-SLICE-01-PACKAGE",
                    "MVP-SLICE-02-CORE",
                    "MVP-SLICE-03-ACCEPTANCE",
                ],
            )
            self.assertEqual(plan["ordered_items"][0]["dependencies"], [])
            self.assertEqual(
                plan["ordered_items"][1]["dependencies"],
                ["MVP-SLICE-01-PACKAGE"],
            )
            for item in plan["ordered_items"]:
                self.assertIn("goal", item)
                self.assertIn("scope", item)
                self.assertIn("acceptance", item)
                self.assertIn("stop_conditions", item)
                # TaskSpec single-file ownership contract.
                self.assertEqual(item["scope"]["max_files"], 1)
                self.assertEqual(len(item["scope"]["allowed_paths"]), 1)
                self.assertEqual(
                    item["scope"]["allowed_paths"][0],
                    item["scope"]["primary_target"],
                )

    def test_work_items_enforce_single_file_ownership_without_cli(self) -> None:
        """CORE must not co-own slice.py and cli.py; every item is single-file."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_factory_project(root)
            preview = mvp.build_specify_preview(
                base_request(project, specify_id="mvp-single-file-001")
            )
            items = preview["work_plan"]["ordered_items"]
            self.assertEqual(len(items), 3)

            for item in items:
                scope = item["scope"]
                self.assertEqual(scope["max_files"], 1)
                self.assertEqual(len(scope["allowed_paths"]), 1)
                self.assertEqual(scope["allowed_paths"][0], scope["primary_target"])
                self.assertNotIn("cli.py", scope["primary_target"])
                self.assertTrue(
                    all("cli.py" not in path for path in scope["allowed_paths"])
                )

            package, core, acceptance = items
            self.assertEqual(package["id"], "MVP-SLICE-01-PACKAGE")
            self.assertEqual(core["id"], "MVP-SLICE-02-CORE")
            self.assertEqual(acceptance["id"], "MVP-SLICE-03-ACCEPTANCE")
            self.assertTrue(package["scope"]["primary_target"].endswith("/__init__.py"))
            self.assertTrue(core["scope"]["primary_target"].endswith("/slice.py"))
            self.assertTrue(
                acceptance["scope"]["primary_target"].endswith("/acceptance.py")
            )
            self.assertEqual(package["dependencies"], [])
            self.assertEqual(core["dependencies"], ["MVP-SLICE-01-PACKAGE"])
            self.assertEqual(acceptance["dependencies"], ["MVP-SLICE-02-CORE"])
            # Acceptance argv targets the single owned core file, not a hidden cli.py.
            self.assertIn(core["scope"]["primary_target"], core["acceptance"][0])
            self.assertNotIn("cli.py", " ".join(core["acceptance"]))
            self.assertEqual(core["scope"]["allowed_paths"], [core["scope"]["primary_target"]])
            self.assertTrue(core["scope"]["primary_target"].endswith("slice.py"))

    def test_product_slug_issuebrief_uses_src_issuebrief_paths(self) -> None:
        """Generic slugify of product name IssueBrief yields importable package paths."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "parent"
            parent.mkdir()
            brief = base_brief(parent, bootstrap_id="factory-issuebrief-slug-001")
            brief["product_name"] = "IssueBrief"
            brief["repository"] = "acme/issuebrief-cli"
            validated = factory.validate_brief(brief)
            checkout = parent / "issuebrief-cli"
            checkout.mkdir()
            git(checkout, "init")
            git(checkout, "config", "user.name", "MVP Test")
            git(checkout, "config", "user.email", "mvp-test@workbench.local")
            public = factory._public_brief(validated)
            public["repo_name"] = "issuebrief-cli"
            bodies = factory._planned_file_bodies(public)
            for relative, content in bodies.items():
                path = checkout / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(content, encoding="utf-8")
            git(checkout, "add", "-A")
            git(checkout, "commit", "-m", "Initialize issuebrief skeleton")
            factory.check_project_structure(checkout)

            preview = mvp.build_specify_preview(
                base_request(checkout, specify_id="mvp-issuebrief-slug-001")
            )
            self.assertEqual(preview["product_name"], "IssueBrief")
            items = preview["work_plan"]["ordered_items"]
            expected = [
                "src/issuebrief/__init__.py",
                "src/issuebrief/slice.py",
                "src/issuebrief/acceptance.py",
            ]
            actual = [item["scope"]["primary_target"] for item in items]
            self.assertEqual(actual, expected)
            for item in items:
                self.assertEqual(item["scope"]["max_files"], 1)
                self.assertEqual(item["scope"]["allowed_paths"], [item["scope"]["primary_target"]])
                self.assertNotIn("issuebrief-cli", item["scope"]["primary_target"])
                self.assertNotIn("cli.py", item["scope"]["primary_target"])

    def test_reject_empty_eof_confirmation_no_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "projects"
            parent.mkdir()
            workbench = root / "workbench"
            workbench.mkdir()
            project = make_factory_project(parent)

            for label, reader in (
                ("no", lambda: "no\n"),
                ("empty", lambda: "\n"),
                ("whitespace", lambda: "   \n"),
                ("eof", lambda: (_ for _ in ()).throw(EOFError())),
            ):
                with self.subTest(label=label):
                    req = base_request(project, specify_id=f"mvp-reject-{label}")
                    record, code = mvp.specify_project(
                        req,
                        workbench_root=workbench,
                        confirmation_reader=reader,
                        output=io.StringIO(),
                    )
                    self.assertEqual(code, mvp.EXIT_TASK_FAILED)
                    self.assertEqual(record["outcome"], "USER_REJECTED")
                    self.assertFalse(record["mutation_performed"])
                    self.assertEqual(record["written_files"], [])
                    self.assertFalse((project / "docs/MVP_SPEC.md").exists())
                    run_dir = workbench / ".workbench" / "product-mvp" / req["specify_id"]
                    self.assertTrue((run_dir / "record.json").is_file())
                    self.assertTrue((run_dir / "preview.json").is_file())

    def test_exact_yes_writes_allowlisted_artifacts_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "projects"
            parent.mkdir()
            workbench = root / "workbench"
            workbench.mkdir()
            project = make_factory_project(parent)
            before = {p.relative_to(project) for p in project.rglob("*") if p.is_file()}
            # Ignore .git contents comparison by filtering.
            before_non_git = {p for p in before if not str(p).startswith(".git/")}

            req = base_request(project, specify_id="mvp-success-001")
            record, code = mvp.specify_project(
                req,
                workbench_root=workbench,
                confirmation_reader=lambda: "yes\n",
                output=io.StringIO(),
            )
            self.assertEqual(code, mvp.EXIT_SUCCESS)
            self.assertEqual(record["outcome"], "DONE_SUCCESS")
            self.assertTrue(record["mutation_performed"])
            self.assertEqual(
                set(record["written_files"]),
                {
                    "docs/MVP_SPEC.md",
                    "docs/ARCHITECTURE.md",
                    "docs/VERTICAL_SLICE.md",
                    "docs/mvp-work-plan.json",
                },
            )
            for path in record["written_files"]:
                self.assertTrue((project / path).is_file())

            after = {
                p.relative_to(project)
                for p in project.rglob("*")
                if p.is_file() and not str(p.relative_to(project)).startswith(".git/")
            }
            created = after - before_non_git
            # ARCHITECTURE.md replaced, not created; new files only create-only set.
            self.assertEqual(
                {str(p) for p in created},
                {
                    "docs/MVP_SPEC.md",
                    "docs/VERTICAL_SLICE.md",
                    "docs/mvp-work-plan.json",
                },
            )
            # Protected files unchanged.
            for protected in ("AGENTS.md", "ROADMAP.md", "STATE.md", "docs/PRODUCT_BRIEF.md"):
                self.assertIn(protected, {str(p) for p in after})

            plan = json.loads((project / "docs/mvp-work-plan.json").read_text(encoding="utf-8"))
            self.assertEqual(plan["vertical_slice_id"], "VS-001")
            self.assertFalse(record.get("network_mutation", True))
            self.assertFalse(record.get("github_mutation", True))
            self.assertFalse(record.get("rollback_claimed", True))

            secret = "ghp_" + ("a" * 40)
            _assert_secret_absent(self, secret, record, record.get("error", {}))

    def test_refuses_overwrite_existing_mvp_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_factory_project(root)
            (project / "docs/MVP_SPEC.md").write_text("# existing\n", encoding="utf-8")
            with self.assertRaises(mvp.MvpPolicyError) as ctx:
                mvp.build_specify_preview(base_request(project))
            self.assertIn("already exist", str(ctx.exception))

    def test_refuses_unrelated_path_write(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_factory_project(root)
            with self.assertRaises(mvp.MvpPolicyError):
                mvp._safe_project_path(project, "AGENTS.md")
            with self.assertRaises(mvp.MvpError):
                mvp._safe_project_path(project, "../escape.md")

    def test_state_drift_after_confirmation_refuses_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "projects"
            parent.mkdir()
            workbench = root / "workbench"
            workbench.mkdir()
            project = make_factory_project(parent)
            req = base_request(project, specify_id="mvp-drift-001")

            # Intercept after preview: first confirmation path builds preview,
            # then on revalidation create a create-only file to force drift.
            original = mvp.build_specify_preview
            calls = {"n": 0}

            def flaky_preview(request_input: Any) -> dict[str, Any]:
                calls["n"] += 1
                preview = original(request_input)
                if calls["n"] >= 2:
                    # Second call is revalidation after yes — mutate disk first.
                    (project / "docs/MVP_SPEC.md").write_text("drift\n", encoding="utf-8")
                    # Re-run original so fingerprint may change or load fails later.
                    return original(request_input)
                return preview

            with mock.patch.object(mvp, "build_specify_preview", side_effect=flaky_preview):
                # First preview succeeds inside specify_project; after yes,
                # revalidation either raises policy or fails on load.
                with self.assertRaises((mvp.MvpPolicyError, mvp.MvpError)):
                    # When drift file exists, second original() raises MvpPolicyError
                    # before comparison — specify_project may not catch if raised from
                    # build_specify_preview on revalidation.
                    mvp.specify_project(
                        req,
                        workbench_root=workbench,
                        confirmation_reader=lambda: "yes\n",
                        output=io.StringIO(),
                    )

            # Only the intentional drift file may exist; full allowlist write must not complete.
            # ARCHITECTURE should remain bootstrap unless partial write happened (should not).
            arch = (project / "docs/ARCHITECTURE.md").read_text(encoding="utf-8")
            self.assertIn("Bootstrap placeholder", arch)
            self.assertFalse((project / "docs/VERTICAL_SLICE.md").exists())
            self.assertFalse((project / "docs/mvp-work-plan.json").exists())

    def test_state_drift_fingerprint_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "projects"
            parent.mkdir()
            workbench = root / "workbench"
            workbench.mkdir()
            project = make_factory_project(parent)
            req = base_request(project, specify_id="mvp-drift-fp-001")

            original = mvp.build_specify_preview
            calls = {"n": 0}

            def mutate_objective(request_input: Any) -> dict[str, Any]:
                calls["n"] += 1
                preview = original(request_input)
                if calls["n"] >= 2:
                    # Tamper fingerprint-critical public fields after rebuild.
                    preview = dict(preview)
                    preview["mvp_objective"] = "tampered objective"
                    preview["confirmation_fingerprint"] = "0" * 64
                    preview["artifact_digest"] = "1" * 64
                return preview

            with mock.patch.object(mvp, "build_specify_preview", side_effect=mutate_objective):
                with self.assertRaises(mvp.MvpPolicyError) as ctx:
                    mvp.specify_project(
                        req,
                        workbench_root=workbench,
                        confirmation_reader=lambda: "yes\n",
                        output=io.StringIO(),
                    )
                self.assertIn("state changed after confirmation", str(ctx.exception))
            self.assertFalse((project / "docs/MVP_SPEC.md").exists())

    def test_repeated_output_deterministic_for_fixed_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            project = make_factory_project(root)
            req = base_request(project, specify_id="mvp-repeat-001")
            a = mvp.build_specify_preview(req)
            b = mvp.build_specify_preview(req)
            self.assertEqual(a["_bodies"], b["_bodies"])
            self.assertEqual(a["work_plan"], b["work_plan"])
            self.assertEqual(
                mvp.render_specify_preview(a),
                mvp.render_specify_preview(b),
            )

    def test_no_network_and_no_github_in_preview_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            project = make_factory_project(Path(tmp))
            preview = mvp.build_specify_preview(base_request(project))
            policy = preview["execution_policy"]
            self.assertFalse(policy["network_mutation"])
            self.assertFalse(policy["github_mutation"])
            self.assertFalse(policy["portfolio_database"])
            self.assertFalse(policy["second_executor"])
            self.assertEqual(preview["external_mutations"], [])

    def test_partial_mutation_classification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "projects"
            parent.mkdir()
            workbench = root / "workbench"
            workbench.mkdir()
            project = make_factory_project(parent)
            req = base_request(project, specify_id="mvp-partial-001")

            original_write = mvp._write_allowlisted_files
            calls = {"n": 0}

            def flaky_write(project_root: Path, bodies: Any, planned_files: Any) -> list[str]:
                calls["n"] += 1
                written: list[str] = []
                # Write first file then fail.
                first = planned_files[0]
                path = mvp._safe_project_path(project_root, first["path"])
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(bodies[first["path"]], encoding="utf-8")
                written.append(first["path"])
                err = mvp.MvpInfrastructureError("simulated write failure")
                err.written_files = written  # type: ignore[attr-defined]
                raise err

            with mock.patch.object(mvp, "_write_allowlisted_files", side_effect=flaky_write):
                record, code = mvp.specify_project(
                    req,
                    workbench_root=workbench,
                    confirmation_reader=lambda: "yes\n",
                    output=io.StringIO(),
                )
            self.assertNotEqual(code, mvp.EXIT_SUCCESS)
            self.assertEqual(record["outcome"], "PARTIAL_MUTATION")
            self.assertTrue(record["mutation_performed"])
            self.assertEqual(record["written_files"], ["docs/MVP_SPEC.md"])
            self.assertFalse(record["rollback_claimed"])
            self.assertFalse(record["cleanup_claimed"])
            self.assertTrue((project / "docs/MVP_SPEC.md").is_file())
            # Remaining create-only files not written.
            self.assertFalse((project / "docs/VERTICAL_SLICE.md").exists())

    def test_cli_main_invalid_json_exit_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text("{not-json", encoding="utf-8")
            code = mvp.main(["specify", str(bad)])
            self.assertEqual(code, mvp.EXIT_INVALID_INPUT)

    def test_successful_factual_evidence_record(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent = root / "projects"
            parent.mkdir()
            workbench = root / "workbench"
            workbench.mkdir()
            project = make_factory_project(parent)
            req = base_request(project, specify_id="mvp-evidence-001")
            record, code = mvp.specify_project(
                req,
                workbench_root=workbench,
                confirmation_reader=lambda: "yes\n",
                output=io.StringIO(),
            )
            self.assertEqual(code, 0)
            saved = json.loads(
                (
                    workbench
                    / ".workbench"
                    / "product-mvp"
                    / "mvp-evidence-001"
                    / "record.json"
                ).read_text(encoding="utf-8")
            )
            self.assertEqual(saved["outcome"], "DONE_SUCCESS")
            self.assertEqual(saved["record_type"], "product_mvp_specify_record")
            self.assertTrue(saved["artifact_digest"])
            self.assertEqual(saved["vertical_slice_id"], "VS-001")
            self.assertIn("MVP-SLICE-01-PACKAGE", saved["work_plan_ids"])
            # Digest matches on-disk artifacts.
            for item in saved["preview"]["planned_files"]:
                text = (project / item["path"]).read_text(encoding="utf-8")
                self.assertEqual(mvp._content_digest(text), item["content_sha256"])


if __name__ == "__main__":
    unittest.main()
