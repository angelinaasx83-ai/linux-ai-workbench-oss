#!/usr/bin/env python3
"""Safely fast-forward and verify an existing Linux AI Workbench clone."""

from __future__ import annotations

import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path


CANONICAL_ORIGIN = "https://github.com/angelinaasx83-ai/linux-ai-workbench-oss.git"
EXPECTED_BRANCH = "main"
PROJECT_NAME = "Linux AI Workbench"

EXIT_PASS = 0
EXIT_USAGE = 2
EXIT_PREFLIGHT_BLOCKED = 3
EXIT_GIT_FAILURE = 4
EXIT_HISTORY_BLOCKED = 5
EXIT_VERIFICATION_FAILED = 6


@dataclass
class UpgradeReport:
    root: Path
    status: str = "BLOCKED"
    identity: str = "UNKNOWN"
    branch: str = "UNAVAILABLE"
    old_head: str = "UNAVAILABLE"
    remote_head: str = "NOT FETCHED"
    final_head: str = "UNAVAILABLE"
    classification: str = "PREFLIGHT_BLOCKED"
    verification: list[str] = field(default_factory=list)
    details: list[str] = field(default_factory=list)
    next_action: str = "Inspect the factual failure; do not change Git state automatically."

    def print(self) -> None:
        print("Linux AI Workbench upgrade")
        print(f"Status: {self.status}")
        print(f"Repository: {self.root}")
        print(f"Repository identity: {self.identity}")
        print(f"Branch: {self.branch}")
        print(f"Old HEAD: {self.old_head}")
        print(f"Fetched remote commit: {self.remote_head}")
        print(f"Final HEAD: {self.final_head}")
        print(f"Update classification: {self.classification}")
        if self.verification:
            print("Verification: " + "; ".join(self.verification))
        else:
            print("Verification: NOT RUN")
        for detail in self.details:
            print(f"Detail: {detail}")
        print(f"Next safe action: {self.next_action}")


def command(
    argv: list[str], root: Path, *, text: bool = True
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        argv,
        cwd=root,
        text=text,
        capture_output=True,
        check=False,
    )


def git(
    root: Path, *argv: str, text: bool = True
) -> subprocess.CompletedProcess[str] | subprocess.CompletedProcess[bytes]:
    return command(["git", "-C", str(root), *argv], root, text=text)


def output(result: subprocess.CompletedProcess[str]) -> str:
    return result.stdout.strip()


def failure_detail(label: str, result: subprocess.CompletedProcess[str]) -> str:
    message = result.stderr.strip() or result.stdout.strip() or "no diagnostic output"
    message = " | ".join(message.splitlines())
    if len(message) > 800:
        message = message[:797] + "..."
    return f"{label} exited {result.returncode}: {message}"


def readable_head(root: Path) -> tuple[str | None, str | None]:
    result = git(root, "rev-parse", "--verify", "HEAD^{commit}")
    if result.returncode != 0 or not output(result):
        return None, failure_detail("git rev-parse HEAD", result)
    return output(result), None


def preflight(report: UpgradeReport) -> int | None:
    root = report.root

    actual_root = git(root, "rev-parse", "--show-toplevel")
    if actual_root.returncode != 0:
        report.identity = "BLOCKED"
        report.details.append(failure_detail("git rev-parse --show-toplevel", actual_root))
        return EXIT_PREFLIGHT_BLOCKED
    try:
        factual_root = Path(output(actual_root)).resolve(strict=True)
    except OSError as exc:
        report.identity = "BLOCKED"
        report.details.append(f"repository root is unreadable: {exc}")
        return EXIT_PREFLIGHT_BLOCKED
    if factual_root != root:
        report.identity = "BLOCKED"
        report.details.append(
            f"actual Git root is {factual_root}, but the Workbench entrypoint is in {root}"
        )
        return EXIT_PREFLIGHT_BLOCKED

    tracked_markers = git(
        root,
        "ls-files",
        "--error-unmatch",
        "--",
        "AGENTS.md",
        "ROADMAP.md",
        "STATE.md",
        "ai",
    )
    state_path = root / "STATE.md"
    try:
        state_text = state_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        report.identity = "BLOCKED"
        report.details.append(f"STATE.md is unreadable: {exc}")
        return EXIT_PREFLIGHT_BLOCKED
    project_line = f"project: {PROJECT_NAME}"
    if tracked_markers.returncode != 0 or project_line not in state_text.splitlines():
        report.identity = "BLOCKED"
        report.details.append(
            "tracked Workbench identity markers or the canonical STATE.md project identity are missing"
        )
        return EXIT_PREFLIGHT_BLOCKED
    report.identity = f"PASS ({PROJECT_NAME})"

    branch = git(root, "branch", "--show-current")
    if branch.returncode != 0:
        report.details.append(failure_detail("git branch --show-current", branch))
        return EXIT_PREFLIGHT_BLOCKED
    report.branch = output(branch) or "DETACHED"

    head, head_error = readable_head(root)
    if head is None:
        report.details.append(head_error or "HEAD is unreadable")
        return EXIT_PREFLIGHT_BLOCKED
    report.old_head = head
    report.final_head = head

    if report.branch != EXPECTED_BRANCH:
        report.details.append(f"expected branch main; found {report.branch}")
        report.next_action = "Return to the intended clean main clone manually, then rerun ./ai upgrade."
        return EXIT_PREFLIGHT_BLOCKED

    origin = git(root, "config", "--get", "remote.origin.url")
    if origin.returncode != 0 or not output(origin):
        report.details.append("origin is missing")
        report.next_action = "Verify this clone with its owner; do not add or change a remote automatically."
        return EXIT_PREFLIGHT_BLOCKED
    origin_url = output(origin)
    if origin_url != CANONICAL_ORIGIN:
        report.details.append(
            f"origin URL mismatch: expected {CANONICAL_ORIGIN}; found {origin_url}"
        )
        report.next_action = "Verify the intended repository; do not rewrite origin automatically."
        return EXIT_PREFLIGHT_BLOCKED

    tracked = git(root, "diff", "--quiet", "--")
    if tracked.returncode == 1:
        report.details.append("tracked working-tree modifications are present")
        report.next_action = "Review and commit or otherwise preserve your tracked work manually."
        return EXIT_PREFLIGHT_BLOCKED
    if tracked.returncode != 0:
        report.details.append(failure_detail("git diff --quiet", tracked))
        return EXIT_PREFLIGHT_BLOCKED

    staged = git(root, "diff", "--cached", "--quiet", "--")
    if staged.returncode == 1:
        report.details.append("staged modifications are present")
        report.next_action = "Review and commit or otherwise preserve your staged work manually."
        return EXIT_PREFLIGHT_BLOCKED
    if staged.returncode != 0:
        report.details.append(failure_detail("git diff --cached --quiet", staged))
        return EXIT_PREFLIGHT_BLOCKED

    untracked = git(root, "ls-files", "--others", "--exclude-standard", "-z", text=False)
    if untracked.returncode != 0:
        decoded = subprocess.CompletedProcess(
            untracked.args,
            untracked.returncode,
            untracked.stdout.decode(errors="replace"),
            untracked.stderr.decode(errors="replace"),
        )
        report.details.append(failure_detail("git ls-files --others", decoded))
        return EXIT_PREFLIGHT_BLOCKED
    unexpected = [
        name.decode(errors="replace")
        for name in untracked.stdout.split(b"\0")
        if name
    ]
    if unexpected:
        report.details.append("unexpected untracked files: " + ", ".join(unexpected))
        report.next_action = "Review and preserve or remove those files manually, then rerun ./ai upgrade."
        return EXIT_PREFLIGHT_BLOCKED

    return None


def ancestor(root: Path, older: str, newer: str) -> tuple[bool | None, str | None]:
    result = git(root, "merge-base", "--is-ancestor", older, newer)
    if result.returncode == 0:
        return True, None
    if result.returncode == 1:
        return False, None
    return None, failure_detail("git merge-base --is-ancestor", result)


def run_verification(report: UpgradeReport) -> int:
    checks = (
        ("./ai doctor", [str(report.root / "ai"), "doctor"]),
        ("./ai selftest", [str(report.root / "ai"), "selftest"]),
        ("./ai context", [str(report.root / "ai"), "context"]),
        (
            "python3 scripts/project_memory.py check",
            ["python3", str(report.root / "scripts" / "project_memory.py"), "check"],
        ),
    )
    failed = False
    for label, argv in checks:
        result = command(argv, report.root)
        if result.returncode == 0:
            report.verification.append(f"{label}=PASS(0)")
            continue
        failed = True
        report.verification.append(f"{label}=FAIL({result.returncode})")
        report.details.append(failure_detail(label, result))
    if failed:
        report.status = "FAIL"
        report.next_action = (
            "Keep the factual final HEAD and evidence; fix only the reported check, "
            "then rerun ./ai upgrade. Automatic rollback is not performed."
        )
        return EXIT_VERIFICATION_FAILED
    report.status = "PASS"
    report.next_action = "No recovery action is required."
    return EXIT_PASS


def upgrade(root: Path) -> int:
    report = UpgradeReport(root=root)
    try:
        blocked = preflight(report)
        if blocked is not None:
            report.print()
            return blocked

        fetched = git(root, "fetch", "--no-tags", "--", "origin", "main")
        if fetched.returncode != 0:
            report.status = "FAIL"
            report.classification = "FETCH_FAILED"
            report.details.append(failure_detail("git fetch --no-tags -- origin main", fetched))
            report.next_action = "Resolve the reported fetch problem without changing local history, then retry."
            report.print()
            return EXIT_GIT_FAILURE

        remote = git(root, "rev-parse", "--verify", "FETCH_HEAD^{commit}")
        if remote.returncode != 0 or not output(remote):
            report.status = "FAIL"
            report.classification = "FETCHED_STATE_UNREADABLE"
            report.details.append(failure_detail("git rev-parse FETCH_HEAD", remote))
            report.print()
            return EXIT_GIT_FAILURE
        report.remote_head = output(remote)

        if report.old_head == report.remote_head:
            report.classification = "ALREADY_UP_TO_DATE"
        else:
            local_before_remote, error = ancestor(root, report.old_head, report.remote_head)
            if local_before_remote is None:
                report.status = "FAIL"
                report.classification = "GIT_RELATIONSHIP_FAILED"
                report.details.append(error or "unable to classify Git relationship")
                report.print()
                return EXIT_GIT_FAILURE
            remote_before_local, error = ancestor(root, report.remote_head, report.old_head)
            if remote_before_local is None:
                report.status = "FAIL"
                report.classification = "GIT_RELATIONSHIP_FAILED"
                report.details.append(error or "unable to classify Git relationship")
                report.print()
                return EXIT_GIT_FAILURE

            if local_before_remote:
                report.classification = "SAFE_FAST_FORWARD"
                merged = git(
                    root,
                    "-c",
                    "core.hooksPath=/dev/null",
                    "merge",
                    "--ff-only",
                    report.remote_head,
                )
                if merged.returncode != 0:
                    report.status = "FAIL"
                    report.classification = "FAST_FORWARD_FAILED"
                    report.details.append(failure_detail("git merge --ff-only", merged))
                    final, _ = readable_head(root)
                    if final is not None:
                        report.final_head = final
                    report.next_action = "Inspect the factual Git failure; automatic rollback is not performed."
                    report.print()
                    return EXIT_GIT_FAILURE
            elif remote_before_local:
                report.classification = "LOCAL_AHEAD"
                report.details.append(
                    f"local HEAD {report.old_head} contains commits absent from remote {report.remote_head}"
                )
                report.next_action = (
                    "Keep this branch unchanged. Review local-only commits and choose manually "
                    "whether to preserve this clone or use a separate fresh clone."
                )
                report.print()
                return EXIT_HISTORY_BLOCKED
            else:
                report.classification = "DIVERGED"
                report.details.append(
                    f"local HEAD {report.old_head} and remote {report.remote_head} have diverged"
                )
                report.next_action = (
                    "Keep both histories unchanged. Review them with a trusted maintainer and "
                    "choose a separate, explicit reconciliation path."
                )
                report.print()
                return EXIT_HISTORY_BLOCKED

        final, final_error = readable_head(root)
        if final is None:
            report.status = "FAIL"
            report.classification = "FINAL_HEAD_UNREADABLE"
            report.details.append(final_error or "final HEAD is unreadable")
            report.print()
            return EXIT_GIT_FAILURE
        report.final_head = final
        if report.final_head != report.remote_head:
            report.status = "FAIL"
            report.classification = "FINAL_HEAD_MISMATCH"
            report.details.append("final HEAD does not equal the fetched remote commit")
            report.print()
            return EXIT_GIT_FAILURE

        result = run_verification(report)
        report.print()
        return result
    except OSError as exc:
        report.status = "FAIL"
        report.classification = "COMMAND_EXECUTION_FAILED"
        report.details.append(str(exc))
        report.print()
        return EXIT_GIT_FAILURE


def main(argv: list[str] | None = None) -> int:
    arguments = sys.argv[1:] if argv is None else argv
    if arguments:
        print("ERROR: upgrade accepts no additional arguments.", file=sys.stderr)
        print("Usage: ./ai upgrade", file=sys.stderr)
        return EXIT_USAGE
    root = Path(__file__).resolve().parent.parent
    return upgrade(root)


if __name__ == "__main__":
    raise SystemExit(main())
