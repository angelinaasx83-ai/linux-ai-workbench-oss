#!/usr/bin/env python3
"""Behavioral contract tests for the P5.4 upgrade and recovery workflow."""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
CANONICAL_ORIGIN = "https://github.com/angelinaasx83-ai/linux-ai-workbench-oss.git"
GIT = shutil.which("git")
assert GIT is not None


def run(
    argv: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        argv,
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    if check and result.returncode != 0:
        raise AssertionError(
            f"command failed ({result.returncode}): {' '.join(argv)}\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
    return result


def git(cwd: Path, *argv: str) -> str:
    return run([GIT, *argv], cwd=cwd).stdout.strip()


class Fixture:
    def __init__(self, *, valid_identity: bool = True) -> None:
        self.temporary = tempfile.TemporaryDirectory(
            prefix="linux-ai-workbench-upgrade-",
            dir="/tmp",
        )
        self.root = Path(self.temporary.name)
        self.upstream = self.root / "upstream"
        self.remote = self.root / "remote.git"
        self.work = self.root / "work"
        self.audit = self.root / "verification.audit"
        self._create(valid_identity=valid_identity)

    def __enter__(self) -> Fixture:
        return self

    def __exit__(self, *unused: object) -> None:
        self.temporary.cleanup()

    def _create(self, *, valid_identity: bool) -> None:
        scripts = self.upstream / "scripts"
        scripts.mkdir(parents=True)
        shutil.copy2(ROOT / "ai", self.upstream / "ai")
        shutil.copy2(ROOT / "scripts" / "upgrade.py", scripts / "upgrade.py")

        project = "Linux AI Workbench" if valid_identity else "Different Project"
        (self.upstream / "AGENTS.md").write_text("# Agent contract\n", encoding="utf-8")
        (self.upstream / "ROADMAP.md").write_text("# Roadmap\n", encoding="utf-8")
        (self.upstream / "STATE.md").write_text(
            f"---\nproject: {project}\n---\n",
            encoding="utf-8",
        )
        (self.upstream / ".gitignore").write_text(".workbench/\n", encoding="utf-8")
        (self.upstream / "version.txt").write_text("one\n", encoding="utf-8")

        check_stub = (
            "#!/usr/bin/env bash\n"
            "set -u\n"
            "name=\"${0##*/}\"\n"
            "printf '%s\\n' \"$name\" >> \"${AI_UPGRADE_TEST_AUDIT:?}\"\n"
            "if [[ \"${AI_UPGRADE_TEST_FAIL:-}\" == \"$name\" ]]; then\n"
            "  printf 'injected %s failure\\n' \"$name\" >&2\n"
            "  exit 9\n"
            "fi\n"
            "printf '%s pass\\n' \"$name\"\n"
        )
        for name in ("doctor.sh", "selftest.sh", "context.sh"):
            path = scripts / name
            path.write_text(check_stub, encoding="utf-8")
            path.chmod(0o755)

        (scripts / "project_memory.py").write_text(
            "#!/usr/bin/env python3\n"
            "import os\n"
            "import sys\n"
            "with open(os.environ['AI_UPGRADE_TEST_AUDIT'], 'a', encoding='utf-8') as stream:\n"
            "    stream.write('memory\\n')\n"
            "if os.environ.get('AI_UPGRADE_TEST_FAIL') == 'memory':\n"
            "    print('injected memory failure', file=sys.stderr)\n"
            "    raise SystemExit(9)\n"
            "print('memory pass')\n",
            encoding="utf-8",
        )

        git(self.upstream, "init", "-q", "--initial-branch=main")
        git(self.upstream, "config", "user.name", "Upgrade Test")
        git(self.upstream, "config", "user.email", "upgrade@example.invalid")
        git(self.upstream, "add", "--all")
        git(self.upstream, "commit", "-q", "-m", "Initial fixture")
        git(self.root, "clone", "-q", "--bare", str(self.upstream), str(self.remote))
        git(self.upstream, "remote", "add", "origin", str(self.remote))
        git(self.root, "clone", "-q", str(self.remote), str(self.work))
        git(self.work, "config", "user.name", "Upgrade Test")
        git(self.work, "config", "user.email", "upgrade@example.invalid")
        git(self.work, "remote", "set-url", "origin", CANONICAL_ORIGIN)
        git(
            self.work,
            "config",
            f"url.{self.remote.resolve().as_uri()}.insteadOf",
            CANONICAL_ORIGIN,
        )

    def environment(self, **changes: str) -> dict[str, str]:
        environment = os.environ.copy()
        environment["AI_UPGRADE_TEST_AUDIT"] = str(self.audit)
        environment.update(changes)
        return environment

    def upgrade(self, **environment: str) -> subprocess.CompletedProcess[str]:
        return run(
            [str(self.work / "ai"), "upgrade"],
            cwd=self.work,
            env=self.environment(**environment),
            check=False,
        )

    def head(self, repository: Path | None = None) -> str:
        return git(repository or self.work, "rev-parse", "HEAD")

    def advance_remote(self, name: str = "remote.txt") -> str:
        path = self.upstream / name
        previous = path.read_text(encoding="utf-8") if path.exists() else ""
        path.write_text(previous + "remote\n", encoding="utf-8")
        git(self.upstream, "add", "--", name)
        git(self.upstream, "commit", "-q", "-m", f"Advance {name}")
        git(self.upstream, "push", "-q", "origin", "main")
        return self.head(self.upstream)

    def commit_local(self, name: str = "local.txt") -> str:
        (self.work / name).write_text("local\n", encoding="utf-8")
        git(self.work, "add", "--", name)
        git(self.work, "commit", "-q", "-m", f"Add {name}")
        return self.head()

    def verification_calls(self) -> list[str]:
        if not self.audit.exists():
            return []
        return self.audit.read_text(encoding="utf-8").splitlines()


def assert_not_fetched(fixture: Fixture, before: str | None) -> None:
    fetch_head = fixture.work / ".git" / "FETCH_HEAD"
    after = fetch_head.read_text(encoding="utf-8") if fetch_head.exists() else None
    assert after == before


def fetch_head(fixture: Fixture) -> str | None:
    path = fixture.work / ".git" / "FETCH_HEAD"
    return path.read_text(encoding="utf-8") if path.exists() else None


def test_cli_help_and_usage_wiring() -> None:
    help_result = run([str(ROOT / "ai"), "help"], cwd=ROOT)
    assert "./ai upgrade" in help_result.stdout
    assert "upgrade       Safely update an existing canonical clone" in help_result.stdout
    usage = run([str(ROOT / "ai"), "upgrade", "extra"], cwd=ROOT, check=False)
    assert usage.returncode == 2
    assert "Usage: ./ai upgrade" in usage.stderr
    capabilities = run([str(ROOT / "ai"), "capabilities"], cwd=ROOT)
    assert "Safe existing-clone upgrade and recovery: ./ai upgrade" in capabilities.stdout


def test_wrong_repository_identity_blocks_before_fetch() -> None:
    with Fixture(valid_identity=False) as fixture:
        before = fetch_head(fixture)
        result = fixture.upgrade()
        assert result.returncode == 3
        assert "Repository identity: BLOCKED" in result.stdout
        assert "Fetched remote commit: NOT FETCHED" in result.stdout
        assert_not_fetched(fixture, before)


def test_wrong_branch_blocks_before_fetch() -> None:
    with Fixture() as fixture:
        git(fixture.work, "switch", "-q", "-c", "topic")
        before = fetch_head(fixture)
        result = fixture.upgrade()
        assert result.returncode == 3
        assert "Branch: topic" in result.stdout
        assert "expected branch main" in result.stdout
        assert_not_fetched(fixture, before)


def test_missing_and_wrong_origin_block_before_fetch() -> None:
    with Fixture() as fixture:
        git(fixture.work, "remote", "remove", "origin")
        result = fixture.upgrade()
        assert result.returncode == 3
        assert "origin is missing" in result.stdout
        assert "Fetched remote commit: NOT FETCHED" in result.stdout
    with Fixture() as fixture:
        git(fixture.work, "remote", "set-url", "origin", "file:///wrong/repository")
        result = fixture.upgrade()
        assert result.returncode == 3
        assert "origin URL mismatch" in result.stdout
        assert "file:///wrong/repository" in result.stdout


def test_dirty_tracked_file_blocks_before_fetch() -> None:
    with Fixture() as fixture:
        fixture.advance_remote()
        (fixture.work / "version.txt").write_text("dirty\n", encoding="utf-8")
        before = fetch_head(fixture)
        result = fixture.upgrade()
        assert result.returncode == 3
        assert "tracked working-tree modifications are present" in result.stdout
        assert_not_fetched(fixture, before)


def test_staged_change_blocks_before_fetch() -> None:
    with Fixture() as fixture:
        (fixture.work / "version.txt").write_text("staged\n", encoding="utf-8")
        git(fixture.work, "add", "--", "version.txt")
        before = fetch_head(fixture)
        result = fixture.upgrade()
        assert result.returncode == 3
        assert "staged modifications are present" in result.stdout
        assert_not_fetched(fixture, before)


def test_untracked_file_blocks_before_fetch() -> None:
    with Fixture() as fixture:
        (fixture.work / "notes.txt").write_text("user work\n", encoding="utf-8")
        before = fetch_head(fixture)
        result = fixture.upgrade()
        assert result.returncode == 3
        assert "unexpected untracked files: notes.txt" in result.stdout
        assert_not_fetched(fixture, before)


def test_ignored_workbench_evidence_is_allowed_and_preserved() -> None:
    with Fixture() as fixture:
        evidence = fixture.work / ".workbench" / "proof" / "report.json"
        evidence.parent.mkdir(parents=True)
        evidence.write_text('{"proof": true}\n', encoding="utf-8")
        result = fixture.upgrade()
        assert result.returncode == 0
        assert "Update classification: ALREADY_UP_TO_DATE" in result.stdout
        assert evidence.read_text(encoding="utf-8") == '{"proof": true}\n'


def test_already_up_to_date_succeeds() -> None:
    with Fixture() as fixture:
        expected = fixture.head()
        result = fixture.upgrade()
        assert result.returncode == 0
        assert "Status: PASS" in result.stdout
        assert "Update classification: ALREADY_UP_TO_DATE" in result.stdout
        assert f"Old HEAD: {expected}" in result.stdout
        assert f"Final HEAD: {expected}" in result.stdout


def test_safe_fast_forward_succeeds() -> None:
    with Fixture() as fixture:
        old_head = fixture.head()
        remote_head = fixture.advance_remote()
        result = fixture.upgrade()
        assert result.returncode == 0
        assert "Update classification: SAFE_FAST_FORWARD" in result.stdout
        assert f"Old HEAD: {old_head}" in result.stdout
        assert f"Fetched remote commit: {remote_head}" in result.stdout
        assert fixture.head() == remote_head


def test_fetch_failure_is_factual_exit_four_and_keeps_head() -> None:
    with Fixture() as fixture:
        old_head = fixture.head()
        rewrite_key = f"url.{fixture.remote.resolve().as_uri()}.insteadOf"
        git(fixture.work, "config", "--unset", rewrite_key)
        missing = (fixture.root / "missing.git").resolve().as_uri()
        git(
            fixture.work,
            "config",
            f"url.{missing}.insteadOf",
            CANONICAL_ORIGIN,
        )
        result = fixture.upgrade()
        assert result.returncode == 4
        assert "Status: FAIL" in result.stdout
        assert "Update classification: FETCH_FAILED" in result.stdout
        assert "git fetch --no-tags -- origin main exited" in result.stdout
        assert fixture.head() == old_head
        assert fixture.verification_calls() == []


def test_local_ahead_blocks_without_branch_update() -> None:
    with Fixture() as fixture:
        remote_head = fixture.head()
        local_head = fixture.commit_local()
        result = fixture.upgrade()
        assert result.returncode == 5
        assert "Status: BLOCKED" in result.stdout
        assert "Update classification: LOCAL_AHEAD" in result.stdout
        assert local_head in result.stdout and remote_head in result.stdout
        assert fixture.head() == local_head
        assert fixture.verification_calls() == []


def test_diverged_history_blocks_without_branch_update() -> None:
    with Fixture() as fixture:
        local_head = fixture.commit_local()
        remote_head = fixture.advance_remote()
        result = fixture.upgrade()
        assert result.returncode == 5
        assert "Update classification: DIVERGED" in result.stdout
        assert local_head in result.stdout and remote_head in result.stdout
        assert fixture.head() == local_head
        assert fixture.verification_calls() == []


def test_only_fetch_and_fast_forward_mutations_are_used() -> None:
    with Fixture() as fixture:
        fixture.advance_remote()
        fake_bin = fixture.root / "fake-bin"
        fake_bin.mkdir()
        git_audit = fixture.root / "git.audit"
        wrapper = fake_bin / "git"
        wrapper.write_text(
            "#!/usr/bin/env bash\n"
            "printf '%s\\n' \"$*\" >> \"${AI_UPGRADE_GIT_AUDIT:?}\"\n"
            f"exec {GIT} \"$@\"\n",
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        result = fixture.upgrade(
            PATH=f"{fake_bin}{os.pathsep}{os.environ['PATH']}",
            AI_UPGRADE_GIT_AUDIT=str(git_audit),
        )
        assert result.returncode == 0
        commands = [f" {line} " for line in git_audit.read_text(encoding="utf-8").splitlines()]
        assert any(" fetch --no-tags -- origin main " in line for line in commands)
        assert any(" merge --ff-only " in line for line in commands)
        assert any(" core.hooksPath=/dev/null " in line for line in commands)
        forbidden = ("stash", "reset", "clean", "checkout", "rebase", "rollback")
        assert not any(f" {verb} " in line for line in commands for verb in forbidden)


def test_all_post_upgrade_checks_are_invoked_in_order() -> None:
    with Fixture() as fixture:
        result = fixture.upgrade()
        assert result.returncode == 0
        assert fixture.verification_calls() == [
            "doctor.sh",
            "selftest.sh",
            "context.sh",
            "memory",
        ]
        assert "./ai doctor=PASS(0)" in result.stdout
        assert "./ai selftest=PASS(0)" in result.stdout
        assert "./ai context=PASS(0)" in result.stdout
        assert "python3 scripts/project_memory.py check=PASS(0)" in result.stdout


def test_post_check_failure_is_factual_and_does_not_roll_back() -> None:
    with Fixture() as fixture:
        evidence = fixture.work / ".workbench" / "proof.txt"
        evidence.parent.mkdir()
        evidence.write_text("preserve\n", encoding="utf-8")
        old_head = fixture.head()
        remote_head = fixture.advance_remote()
        result = fixture.upgrade(AI_UPGRADE_TEST_FAIL="doctor.sh")
        assert result.returncode == 6
        assert "Status: FAIL" in result.stdout
        assert "./ai doctor=FAIL(9)" in result.stdout
        assert "injected doctor.sh failure" in result.stdout
        assert "Automatic rollback is not performed" in result.stdout
        assert fixture.head() == remote_head
        assert fixture.head() != old_head
        assert evidence.read_text(encoding="utf-8") == "preserve\n"
        assert fixture.verification_calls() == [
            "doctor.sh",
            "selftest.sh",
            "context.sh",
            "memory",
        ]


def test_exit_codes_are_documented_and_output_is_compact() -> None:
    guide = (ROOT / "UPGRADE.md").read_text(encoding="utf-8")
    for code in (0, 2, 3, 4, 5, 6):
        assert f"| {code} |" in guide
    with Fixture() as fixture:
        result = fixture.upgrade()
        assert result.returncode == 0
        assert len(result.stdout.splitlines()) <= 14
        for label in (
            "Status:",
            "Repository identity:",
            "Branch:",
            "Old HEAD:",
            "Fetched remote commit:",
            "Final HEAD:",
            "Update classification:",
            "Verification:",
            "Next safe action:",
        ):
            assert label in result.stdout


def main() -> None:
    tests = [
        test_cli_help_and_usage_wiring,
        test_wrong_repository_identity_blocks_before_fetch,
        test_wrong_branch_blocks_before_fetch,
        test_missing_and_wrong_origin_block_before_fetch,
        test_dirty_tracked_file_blocks_before_fetch,
        test_staged_change_blocks_before_fetch,
        test_untracked_file_blocks_before_fetch,
        test_ignored_workbench_evidence_is_allowed_and_preserved,
        test_already_up_to_date_succeeds,
        test_safe_fast_forward_succeeds,
        test_fetch_failure_is_factual_exit_four_and_keeps_head,
        test_local_ahead_blocks_without_branch_update,
        test_diverged_history_blocks_without_branch_update,
        test_only_fetch_and_fast_forward_mutations_are_used,
        test_all_post_upgrade_checks_are_invoked_in_order,
        test_post_check_failure_is_factual_and_does_not_roll_back,
        test_exit_codes_are_documented_and_output_is_compact,
    ]
    for test in tests:
        test()
    print(f"PASS: {len(tests)}/{len(tests)} upgrade contract tests passed.")


if __name__ == "__main__":
    main()
