#!/usr/bin/env python3
"""Focused deterministic tests for P11.3 project portfolio and resume."""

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
import ai_product_portfolio as portfolio

os.environ["GIT_CONFIG_GLOBAL"] = "/dev/null"
os.environ["GIT_CONFIG_SYSTEM"] = "/dev/null"
os.environ["GIT_TERMINAL_PROMPT"] = "0"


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


def base_brief(local_parent: Path, *, name: str, product_name: str | None = None) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "record_type": "product_factory_brief",
        "product_name": product_name or name.replace("-", " ").title(),
        "repository": f"acme/{name}",
        "visibility": "private",
        "local_parent": str(local_parent),
        "description": f"Demo product {name} for portfolio tests.",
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
        "product_brief": "# Product brief\n\nDemo brief body.\n",
        "architecture": "# Architecture\n\nDemo architecture body.\n",
        "bootstrap_id": f"portfolio-src-{name}",
    }


def make_managed_project(
    parent: Path,
    *,
    name: str,
    product_name: str | None = None,
    commit: bool = True,
) -> Path:
    """Create an isolated managed project with Memory + Git (no network)."""
    parent.mkdir(parents=True, exist_ok=True)
    brief = base_brief(parent, name=name, product_name=product_name)
    validated = factory.validate_brief(brief)
    checkout = parent / name
    checkout.mkdir()
    git(checkout, "init")
    git(checkout, "config", "user.name", "Portfolio Test")
    git(checkout, "config", "user.email", "portfolio-test@workbench.local")
    public = factory._public_brief(validated)
    public["repo_name"] = name
    bodies = factory._planned_file_bodies(public)
    for relative, content in bodies.items():
        path = checkout / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    if commit:
        git(checkout, "add", "-A")
        git(checkout, "commit", "-m", f"Initialize {name}")
    factory.check_project_structure(checkout)
    return checkout


def list_request(roots: list[Path], *, portfolio_id: str = "portfolio-test-001") -> dict[str, Any]:
    return {
        "schema_version": 1,
        "record_type": "product_portfolio_list_request",
        "roots": [str(r) for r in roots],
        "max_candidates": 64,
        "portfolio_id": portfolio_id,
    }


def resume_request(
    selector: str,
    *,
    roots: list[Path] | None = None,
    resume_id: str = "resume-test-001",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "schema_version": 1,
        "record_type": "product_portfolio_resume_request",
        "selector": selector,
        "resume_id": resume_id,
    }
    if roots is not None:
        payload["roots"] = [str(r) for r in roots]
    return payload


def _project_snapshot(root: Path) -> dict[str, str]:
    """Capture file digests for mutation detection."""
    digests: dict[str, str] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and ".git" not in path.parts:
            digests[str(path.relative_to(root))] = path.read_bytes().hex()
    return digests


class ProductPortfolioTests(unittest.TestCase):
    def test_one_valid_managed_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "projects"
            parent.mkdir()
            project = make_managed_project(parent, name="alpha-app")
            discovery = portfolio.discover_portfolio([parent])
            self.assertEqual(discovery["project_count"], 1)
            self.assertEqual(discovery["invalid_count"], 0)
            entry = discovery["projects"][0]
            self.assertEqual(entry["local_id"], "alpha-app")
            self.assertEqual(entry["repository_root"], str(project.resolve()))
            self.assertEqual(entry["worktree_state"], "CLEAN")
            self.assertEqual(entry["memory_validity"], "PASS")
            self.assertEqual(entry["documented_phase"], "P1")
            self.assertEqual(entry["current_milestone"], "P1.1")
            self.assertEqual(entry["current_work_item"], "MVP-001")
            self.assertEqual(entry["work_item_status"], "READY")
            self.assertIn(entry["branch"], {"master", "main"})
            self.assertRegex(entry["head"], r"^[0-9a-f]{40}$")

    def test_multiple_valid_projects_and_deterministic_sorting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "projects"
            parent.mkdir()
            make_managed_project(parent, name="zeta-tool", product_name="Zeta Tool")
            make_managed_project(parent, name="alpha-app", product_name="Alpha App")
            make_managed_project(parent, name="mid-service", product_name="Mid Service")
            first = portfolio.discover_portfolio([parent])
            second = portfolio.discover_portfolio([parent])
            names = [p["project_name"] for p in first["projects"]]
            self.assertEqual(names, ["Alpha App", "Mid Service", "Zeta Tool"])
            self.assertEqual(first["projects"], second["projects"])
            self.assertEqual(
                portfolio.render_portfolio_text(first),
                portfolio.render_portfolio_text(second),
            )

    def test_empty_portfolio(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "empty"
            parent.mkdir()
            (parent / "noise.txt").write_text("not a project\n", encoding="utf-8")
            (parent / "subdir").mkdir()
            discovery = portfolio.discover_portfolio([parent])
            self.assertEqual(discovery["project_count"], 0)
            self.assertEqual(discovery["projects"], [])
            text = portfolio.render_portfolio_text(discovery)
            self.assertIn("no valid managed projects found", text)

            workbench = Path(tmp) / "wb"
            workbench.mkdir()
            with mock.patch("ai_product_portfolio.Path.cwd", return_value=workbench):
                # list_portfolio uses workbench_root explicitly
                record, code = portfolio.list_portfolio(
                    list_request([parent], portfolio_id="empty-list-001"),
                    workbench_root=workbench,
                )
            self.assertEqual(code, 0)
            self.assertEqual(record["outcome"], "NO_VALID_PROJECTS")
            self.assertFalse(record["mutation_performed"])
            self.assertFalse(record["network_access"])

    def test_bounded_root_validation(self) -> None:
        with self.assertRaises(portfolio.PortfolioPolicyError):
            portfolio._resolve_scan_root("/")
        with self.assertRaises(portfolio.PortfolioPolicyError):
            portfolio._resolve_scan_root(str(Path.home()))
        with self.assertRaises(portfolio.PortfolioPolicyError):
            portfolio._resolve_scan_root("~")
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does-not-exist"
            with self.assertRaises(portfolio.PortfolioPolicyError):
                portfolio._resolve_scan_root(str(missing))
            # Reject more than MAX_ROOTS
            roots = [str(Path(tmp) / f"r{i}") for i in range(portfolio.MAX_ROOTS + 1)]
            for r in roots:
                Path(r).mkdir()
            with self.assertRaises(portfolio.PortfolioError) as ctx:
                portfolio.validate_list_request(
                    {
                        "schema_version": 1,
                        "record_type": "product_portfolio_list_request",
                        "roots": roots,
                    }
                )
            self.assertIn("roots exceeds", str(ctx.exception))

    def test_missing_repository_and_missing_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "projects"
            parent.mkdir()
            # Directory with no git and no memory → non_candidate (excluded)
            plain = parent / "plain-dir"
            plain.mkdir()
            # Git repo without memory → invalid
            bare = parent / "git-only"
            bare.mkdir()
            git(bare, "init")
            git(bare, "config", "user.name", "T")
            git(bare, "config", "user.email", "t@t.local")
            (bare / "README.md").write_text("x\n", encoding="utf-8")
            git(bare, "add", "README.md")
            git(bare, "commit", "-m", "init")
            # Memory without git → invalid
            mem_only = parent / "memory-only"
            mem_only.mkdir()
            for name in ("AGENTS.md", "ROADMAP.md", "STATE.md"):
                (mem_only / name).write_text(f"# {name}\n", encoding="utf-8")

            discovery = portfolio.discover_portfolio([parent])
            self.assertEqual(discovery["project_count"], 0)
            reasons = " ".join(
                f"{item['path']}:{'/'.join(item['reasons'])}"
                for item in discovery["invalid_candidates"]
            )
            self.assertIn("git-only", reasons)
            self.assertIn("memory-only", reasons)
            self.assertNotIn("plain-dir", reasons)

    def test_malformed_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "projects"
            parent.mkdir()
            project = make_managed_project(parent, name="broken-mem")
            # Break STATE frontmatter
            (project / "STATE.md").write_text(
                "not frontmatter\n## Product position\nX\n",
                encoding="utf-8",
            )
            discovery = portfolio.discover_portfolio([parent])
            self.assertEqual(discovery["project_count"], 0)
            self.assertEqual(discovery["invalid_count"], 1)
            self.assertIn("malformed Memory", discovery["invalid_candidates"][0]["reasons"][0])

    def test_duplicate_paths_and_symlink_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "projects"
            parent.mkdir()
            make_managed_project(parent, name="real-app")
            # Symlinked project directory under scan root → invalid
            link = parent / "link-app"
            link.symlink_to(parent / "real-app")
            discovery = portfolio.discover_portfolio([parent])
            # real-app valid; link-app invalid
            self.assertEqual(discovery["project_count"], 1)
            invalid_paths = [item["path"] for item in discovery["invalid_candidates"]]
            self.assertTrue(any("link-app" in p or "symlink" in str(item.get("reasons"))
                                for item in discovery["invalid_candidates"]
                                for p in [item["path"]]))
            # Symlinked scan root refused
            root_link = Path(tmp) / "root-link"
            root_link.symlink_to(parent)
            with self.assertRaises(portfolio.PortfolioPolicyError):
                portfolio.discover_portfolio([root_link])
            # Symlinked Memory file → invalid
            project2 = make_managed_project(parent, name="sym-mem")
            target = project2 / "STATE.md"
            backup = target.read_text(encoding="utf-8")
            target.unlink()
            external = Path(tmp) / "external-state.md"
            external.write_text(backup, encoding="utf-8")
            target.symlink_to(external)
            discovery2 = portfolio.discover_portfolio([parent])
            sym_invalid = [
                item for item in discovery2["invalid_candidates"]
                if item["path"].endswith("sym-mem")
            ]
            self.assertEqual(len(sym_invalid), 1)
            self.assertIn("symlink", sym_invalid[0]["reasons"][0])

    def test_dirty_worktree_and_detached_head_reporting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "projects"
            parent.mkdir()
            dirty = make_managed_project(parent, name="dirty-app")
            (dirty / "extra.txt").write_text("dirty\n", encoding="utf-8")
            detached = make_managed_project(parent, name="detached-app")
            head = git(detached, "rev-parse", "HEAD")
            git(detached, "checkout", "--detach", head)

            discovery = portfolio.discover_portfolio([parent])
            by_id = {p["local_id"]: p for p in discovery["projects"]}
            self.assertEqual(by_id["dirty-app"]["worktree_state"], "DIRTY")
            self.assertEqual(by_id["detached-app"]["worktree_state"], "CLEAN")
            self.assertTrue(by_id["detached-app"]["detached_head"])
            self.assertEqual(by_id["detached-app"]["branch"], "DETACHED")

    def test_stale_documented_checkpoint_reconciliation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "projects"
            parent.mkdir()
            project = make_managed_project(parent, name="stale-app")
            # Rewrite STATE with a different documented checkpoint SHA
            text = (project / "STATE.md").read_text(encoding="utf-8")
            fake = "a" * 40
            text = text.replace(
                "last_verified_product_checkpoint: initial_bootstrap",
                f"last_verified_product_checkpoint: {fake}",
            )
            (project / "STATE.md").write_text(text, encoding="utf-8")
            # Commit so worktree clean; live HEAD differs from fake checkpoint
            git(project, "add", "STATE.md")
            git(project, "commit", "-m", "stale checkpoint doc")
            discovery = portfolio.discover_portfolio([parent])
            entry = discovery["projects"][0]
            self.assertEqual(entry["checkpoint_reconciliation"], "stale")
            self.assertNotEqual(entry["head"], fake)
            # Live Git authoritative in resume capsule
            workbench = Path(tmp) / "wb"
            workbench.mkdir()
            record, code = portfolio.resume_project(
                resume_request(
                    "stale-app",
                    roots=[parent],
                    resume_id="resume-stale-001",
                ),
                workbench_root=workbench,
            )
            self.assertEqual(code, 0)
            self.assertEqual(record["project"]["checkpoint_reconciliation"], "stale")
            self.assertIn("live Git", record["capsule_text"])
            self.assertEqual(record["project"]["head"], entry["head"])

    def test_ambiguous_and_exact_selection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "projects"
            parent.mkdir()
            a = make_managed_project(parent, name="twin-app", product_name="Twin Product")
            other = Path(tmp) / "other"
            other.mkdir()
            b = make_managed_project(other, name="twin-app", product_name="Twin Product")
            discovery = portfolio.discover_portfolio([parent, other])
            self.assertEqual(discovery["project_count"], 2)
            with self.assertRaises(portfolio.PortfolioPolicyError) as ctx:
                portfolio.select_project(discovery, "twin-app")
            self.assertIn("Ambiguous", str(ctx.exception))

            selected = portfolio.select_project(discovery, str(a.resolve()))
            self.assertEqual(selected["repository_root"], str(a.resolve()))
            selected2 = portfolio.select_project(discovery, str(b.resolve()))
            self.assertEqual(selected2["repository_root"], str(b.resolve()))

            # Unique name selection
            solo_parent = Path(tmp) / "solo"
            solo_parent.mkdir()
            make_managed_project(solo_parent, name="solo-app", product_name="Solo Product")
            solo = portfolio.discover_portfolio([solo_parent])
            chosen = portfolio.select_project(solo, "Solo Product")
            self.assertEqual(chosen["local_id"], "solo-app")

    def test_resume_capsule_exact_next_action_no_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "projects"
            parent.mkdir()
            project = make_managed_project(parent, name="resume-me", product_name="Resume Me")
            before = _project_snapshot(project)
            head_before = git(project, "rev-parse", "HEAD")
            workbench = Path(tmp) / "wb"
            workbench.mkdir()
            record, code = portfolio.resume_project(
                resume_request(
                    "resume-me",
                    roots=[parent],
                    resume_id="resume-capsule-001",
                ),
                workbench_root=workbench,
            )
            self.assertEqual(code, 0)
            self.assertEqual(record["outcome"], "RESUME_SUCCESS")
            self.assertFalse(record["mutation_performed"])
            self.assertFalse(record["network_access"])
            self.assertFalse(record["policy"]["auto_execute_next_action"])
            self.assertFalse(record["policy"]["chdir_performed"])
            self.assertIn("Exact next action", record["capsule_text"])
            self.assertIn("MVP-001", record["project"]["exact_next_action"])
            self.assertIn("Begin `MVP-001`", record["project"]["exact_next_action"])
            self.assertEqual(record["project"]["repository_root"], str(project.resolve()))
            self.assertEqual(record["project"]["head"], head_before)
            after = _project_snapshot(project)
            self.assertEqual(before, after)
            self.assertEqual(git(project, "rev-parse", "HEAD"), head_before)
            # Evidence written only under workbench
            evidence = workbench / ".workbench" / "product-portfolio" / "resume" / "resume-capsule-001"
            self.assertTrue((evidence / "record.json").is_file())

    def test_resume_absolute_path_without_roots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "projects"
            parent.mkdir()
            project = make_managed_project(parent, name="path-only")
            workbench = Path(tmp) / "wb"
            workbench.mkdir()
            record, code = portfolio.resume_project(
                resume_request(str(project.resolve()), resume_id="resume-path-001"),
                workbench_root=workbench,
            )
            self.assertEqual(code, 0)
            self.assertEqual(record["project"]["local_id"], "path-only")

    def test_resume_invalid_and_missing_selector(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "projects"
            parent.mkdir()
            make_managed_project(parent, name="exists")
            workbench = Path(tmp) / "wb"
            workbench.mkdir()
            with self.assertRaises(portfolio.PortfolioPolicyError):
                portfolio.resume_project(
                    resume_request("missing-name", roots=[parent], resume_id="resume-miss-001"),
                    workbench_root=workbench,
                )
            # Name-only without roots
            with self.assertRaises(portfolio.PortfolioError):
                portfolio.resume_project(
                    resume_request("exists", resume_id="resume-noroot-001"),
                    workbench_root=workbench,
                )

    def test_strict_json_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp)
            parent.mkdir(exist_ok=True)
            # Missing required
            with self.assertRaises(portfolio.PortfolioError) as ctx:
                portfolio.validate_list_request({"schema_version": 1, "record_type": "product_portfolio_list_request"})
            self.assertIn("missing required fields", str(ctx.exception))
            # Unknown field
            with self.assertRaises(portfolio.PortfolioError) as ctx:
                portfolio.validate_list_request(
                    {
                        "schema_version": 1,
                        "record_type": "product_portfolio_list_request",
                        "roots": [str(parent)],
                        "unexpected": True,
                    }
                )
            self.assertIn("unsupported fields", str(ctx.exception))
            # Wrong types
            with self.assertRaises(portfolio.PortfolioError):
                portfolio.validate_list_request(
                    {
                        "schema_version": "1",
                        "record_type": "product_portfolio_list_request",
                        "roots": [str(parent)],
                    }
                )
            with self.assertRaises(portfolio.PortfolioError):
                portfolio.validate_resume_request(
                    {
                        "schema_version": 1,
                        "record_type": "product_portfolio_resume_request",
                        "selector": 123,
                    }
                )
            # Duplicate keys
            raw = '{"schema_version":1,"schema_version":1,"record_type":"product_portfolio_list_request","roots":[]}'
            with self.assertRaises(portfolio.PortfolioError) as ctx:
                json.loads(raw, object_pairs_hook=portfolio._reject_duplicates)
            self.assertIn("Duplicate JSON field", str(ctx.exception))

            # Wrong record_type
            with self.assertRaises(portfolio.PortfolioError):
                portfolio.validate_list_request(
                    {
                        "schema_version": 1,
                        "record_type": "product_mvp_specify_request",
                        "roots": [str(parent)],
                    }
                )

    def test_list_and_resume_cli_main_and_determinism(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "projects"
            parent.mkdir()
            make_managed_project(parent, name="cli-app")
            workbench = Path(tmp) / "wb"
            workbench.mkdir()
            req_path = Path(tmp) / "list.json"
            req_path.write_text(
                json.dumps(list_request([parent], portfolio_id="cli-list-001")),
                encoding="utf-8",
            )
            with mock.patch("ai_product_portfolio.Path.cwd", return_value=workbench):
                code1 = portfolio.main(["list", str(req_path)])
            self.assertEqual(code1, 0)
            record_path = (
                workbench
                / ".workbench"
                / "product-portfolio"
                / "list"
                / "cli-list-001"
                / "record.json"
            )
            self.assertTrue(record_path.is_file())
            first = json.loads(record_path.read_text(encoding="utf-8"))
            self.assertEqual(first["outcome"], "LIST_SUCCESS")
            self.assertEqual(first["discovery"]["project_count"], 1)

            # Second list with different id — same discovery content
            req2 = Path(tmp) / "list2.json"
            req2.write_text(
                json.dumps(list_request([parent], portfolio_id="cli-list-002")),
                encoding="utf-8",
            )
            with mock.patch("ai_product_portfolio.Path.cwd", return_value=workbench):
                code2 = portfolio.main(["list", str(req2)])
            self.assertEqual(code2, 0)
            second = json.loads(
                (
                    workbench
                    / ".workbench"
                    / "product-portfolio"
                    / "list"
                    / "cli-list-002"
                    / "record.json"
                ).read_text(encoding="utf-8")
            )
            self.assertEqual(first["discovery"]["projects"], second["discovery"]["projects"])
            self.assertEqual(first["human_summary"], second["human_summary"])

            # Invalid JSON CLI exit 2
            bad = Path(tmp) / "bad.json"
            bad.write_text("{", encoding="utf-8")
            with mock.patch("ai_product_portfolio.Path.cwd", return_value=workbench):
                code_bad = portfolio.main(["list", str(bad)])
            self.assertEqual(code_bad, portfolio.EXIT_INVALID_INPUT)

    def test_no_network_no_arbitrary_shell_policy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "projects"
            parent.mkdir()
            make_managed_project(parent, name="safe-app")
            workbench = Path(tmp) / "wb"
            workbench.mkdir()
            record, code = portfolio.list_portfolio(
                list_request([parent], portfolio_id="safe-list-001"),
                workbench_root=workbench,
            )
            self.assertEqual(code, 0)
            self.assertFalse(record["policy"]["network_allowed"])
            self.assertFalse(record["policy"]["network_access"])
            self.assertFalse(record["policy"]["shell_arbitrary"])
            self.assertFalse(record["policy"]["sudo"])
            self.assertFalse(record["policy"]["force_push"])
            self.assertFalse(record["policy"]["destructive_git"])
            self.assertFalse(record["policy"]["portfolio_database"])
            self.assertTrue(record["policy"]["read_only"])
            # Forbidden git subcommands
            with self.assertRaises(portfolio.PortfolioError):
                portfolio.run_git_readonly(parent / "safe-app", ["push", "origin", "HEAD"])
            with self.assertRaises(portfolio.PortfolioError):
                portfolio.run_git_readonly(parent / "safe-app", ["reset", "--hard"])

    def test_max_candidates_bound(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "projects"
            parent.mkdir()
            for i in range(3):
                make_managed_project(parent, name=f"app-{i}")
            discovery = portfolio.discover_portfolio([parent], max_candidates=2)
            self.assertTrue(discovery["candidate_limit_hit"])
            self.assertEqual(discovery["candidates_inspected"], 2)

    def test_list_evidence_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parent = Path(tmp) / "projects"
            parent.mkdir()
            project = make_managed_project(parent, name="ev-app")
            snap = _project_snapshot(project)
            workbench = Path(tmp) / "wb"
            workbench.mkdir()
            record, code = portfolio.list_portfolio(
                list_request([parent], portfolio_id="ev-list-001"),
                workbench_root=workbench,
            )
            self.assertEqual(code, 0)
            self.assertEqual(record["outcome"], "LIST_SUCCESS")
            self.assertFalse(record["mutation_performed"])
            self.assertEqual(_project_snapshot(project), snap)
            self.assertIn("run_reference", record)


if __name__ == "__main__":
    unittest.main()
