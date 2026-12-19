#!/usr/bin/env bash

set -u
set -o pipefail

SCRIPT_DIR="$(
    cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &&
    pwd -P
)"

PROJECT_ROOT="$(
    cd -- "$SCRIPT_DIR/.." &&
    pwd -P
)"

pass_count=0
fail_count=0
demo_root=""

pass_check() {
    printf 'PASS: %s\n' "$1"
    pass_count=$((pass_count + 1))
}

fail_check() {
    printf 'FAIL: %s\n' "$1" >&2
    fail_count=$((fail_count + 1))
}

cleanup() {
    if [[ -z "$demo_root" || ! -d "$demo_root" ]]; then
        return
    fi

    if [[ "${SELFTEST_KEEP_TEMP:-0}" == "1" || "$fail_count" -gt 0 ]]; then
        printf 'INFO: self-test artifacts preserved at: %s\n' \
            "$demo_root" >&2
        return
    fi

    rm -rf -- "$demo_root"
}

trap cleanup EXIT

printf 'Linux AI Workbench self-test\n'
printf 'Repository: %s\n' "$PROJECT_ROOT"
printf '\n'

baseline_head="$(
    git -C "$PROJECT_ROOT" rev-parse HEAD 2>/dev/null
)"
baseline_head_exit=$?

if [[ "$baseline_head_exit" -ne 0 || -z "$baseline_head" ]]; then
    fail_check "unable to capture Workbench Git HEAD."
    printf '\nSELFTEST: FAIL\n'
    exit 1
fi

baseline_status="$(
    git -C "$PROJECT_ROOT" status --porcelain=v1 2>/dev/null
)"
baseline_status_exit=$?

if [[ "$baseline_status_exit" -ne 0 ]]; then
    fail_check "unable to capture Workbench Git status."
    printf '\nSELFTEST: FAIL\n'
    exit 1
fi

pass_check "Workbench baseline Git state captured."

demo_root="$(
    mktemp -d /tmp/linux-ai-workbench-selftest-XXXXXX
)"
mktemp_exit=$?

if [[ "$mktemp_exit" -ne 0 || -z "$demo_root" || ! -d "$demo_root" ]]; then
    fail_check "unable to create isolated temporary self-test directory."
    printf '\nSELFTEST: FAIL\n'
    exit 1
fi

demo_repo="$demo_root/demo-repository"
intent_json="$demo_root/intent.json"
task_json="$demo_root/task.json"
task_build_stderr="$demo_root/task-build.stderr"
cli_stdout="$demo_root/cli.stdout"
cli_stderr="$demo_root/cli.stderr"
task_id="SELFTEST-E2E-001"

mkdir -p "$demo_repo"
mkdir_exit=$?

if [[ "$mkdir_exit" -ne 0 ]]; then
    fail_check "unable to create isolated demo repository directory."
    printf '\nSELFTEST: FAIL\n'
    exit 1
fi

git -C "$demo_repo" init -q
git_init_exit=$?

if [[ "$git_init_exit" -ne 0 ]]; then
    fail_check "unable to initialize isolated Git repository."
    printf '\nSELFTEST: FAIL\n'
    exit 1
fi

git -C "$demo_repo" config \
    user.name \
    "Linux AI Workbench Self-Test"

git_config_name_exit=$?

git -C "$demo_repo" config \
    user.email \
    "workbench-selftest@example.invalid"

git_config_email_exit=$?

if [[ "$git_config_name_exit" -ne 0 || "$git_config_email_exit" -ne 0 ]]; then
    fail_check "unable to configure isolated Git repository identity."
    printf '\nSELFTEST: FAIL\n'
    exit 1
fi

printf 'old\n' > "$demo_repo/example.txt"
target_create_exit=$?

if [[ "$target_create_exit" -ne 0 ]]; then
    fail_check "unable to create isolated target file."
    printf '\nSELFTEST: FAIL\n'
    exit 1
fi

git -C "$demo_repo" add -- example.txt
git_add_exit=$?

git -C "$demo_repo" commit -q -m "Create self-test baseline"
git_commit_exit=$?

if [[ "$git_add_exit" -ne 0 || "$git_commit_exit" -ne 0 ]]; then
    fail_check "unable to create isolated Git baseline commit."
    printf '\nSELFTEST: FAIL\n'
    exit 1
fi

demo_head="$(
    git -C "$demo_repo" rev-parse HEAD
)"
demo_head_exit=$?

if [[ "$demo_head_exit" -ne 0 || -z "$demo_head" ]]; then
    fail_check "unable to capture isolated repository HEAD."
    printf '\nSELFTEST: FAIL\n'
    exit 1
fi

pass_check "isolated demo Git repository created."

python3 - \
    "$demo_repo" \
    "$intent_json" \
    "$task_id" <<'PY_INTENT_SELFTEST'
import json
import sys
from pathlib import Path


repository_root = Path(
    sys.argv[1]
).resolve()

intent_json_path = Path(
    sys.argv[2]
)

task_id = sys.argv[3]


intent = {
    "task_id": task_id,
    "goal": (
        "Change example.txt from old to new and verify "
        "the exact resulting content."
    ),
    "repository_root": str(
        repository_root
    ),
    "target_file": "example.txt",
    "edit": {
        "type": "unified_diff",
        "patch": (
            "diff --git a/example.txt b/example.txt\n"
            "--- a/example.txt\n"
            "+++ b/example.txt\n"
            "@@ -1 +1 @@\n"
            "-old\n"
            "+new\n"
        ),
    },
    "acceptance_argv": [
        "python3",
        "-c",
        (
            "from pathlib import Path; "
            "raise SystemExit("
            "0 if Path('example.txt').read_text("
            "encoding='utf-8') == 'new\\n' else 1"
            ")"
        ),
    ],
}


intent_json_path.write_text(
    json.dumps(
        intent,
        ensure_ascii=False,
        indent=2,
    )
    + "\n",
    encoding="utf-8",
)
PY_INTENT_SELFTEST

intent_create_exit=$?

if [[ \
    "$intent_create_exit" -ne 0 \
    || ! -s "$intent_json" \
]]; then
    fail_check "unable to create bounded self-test intent JSON."
    printf '\nSELFTEST: FAIL\n'
    exit 1
fi


"$PROJECT_ROOT/ai" task build - \
    <"$intent_json" \
    >"$task_json" \
    2>"$task_build_stderr"

task_build_exit=$?

if [[ \
    "$task_build_exit" -ne 0 \
    || ! -s "$task_json" \
    || -s "$task_build_stderr" \
]]; then
    fail_check "real ./ai task build did not produce clean canonical TaskSpec output."

    if [[ -s "$task_json" ]]; then
        printf '\n--- TASK BUILD STDOUT ---\n' >&2
        cat "$task_json" >&2
    fi

    if [[ -s "$task_build_stderr" ]]; then
        printf '\n--- TASK BUILD STDERR ---\n' >&2
        cat "$task_build_stderr" >&2
    fi

    printf '\nSELFTEST: FAIL\n'
    exit 1
fi


python3 - \
    "$task_json" \
    "$demo_repo" \
    "$demo_head" \
    "$task_id" <<'PY_VERIFY_TASK_BUILD_SELFTEST'
import json
import subprocess
import sys
from pathlib import Path


task_json_path = Path(
    sys.argv[1]
)

repository_root = Path(
    sys.argv[2]
).resolve()

expected_head = sys.argv[3]
expected_task_id = sys.argv[4]


task_spec = json.loads(
    task_json_path.read_text(
        encoding="utf-8"
    )
)


assert (
    task_spec["schema_version"]
    == 1
)

assert (
    task_spec["record_type"]
    == "workbench_task"
)

assert (
    task_spec["task_id"]
    == expected_task_id
)

assert (
    Path(
        task_spec[
            "repository"
        ][
            "root"
        ]
    ).resolve()
    == repository_root
)

assert (
    task_spec[
        "repository"
    ][
        "created_from_head"
    ]
    == expected_head
)

assert (
    task_spec["target_file"]
    == "example.txt"
)

assert (
    repository_root
    / "example.txt"
).read_text(
    encoding="utf-8"
) == "old\n"


actual_head = subprocess.run(
    [
        "git",
        "-C",
        str(repository_root),
        "rev-parse",
        "HEAD",
    ],
    text=True,
    capture_output=True,
    check=True,
).stdout.strip()


assert actual_head == expected_head

assert not (
    repository_root
    / ".workbench"
).exists()
PY_VERIFY_TASK_BUILD_SELFTEST

task_build_verify_exit=$?

if [[ "$task_build_verify_exit" -ne 0 ]]; then
    fail_check "real ./ai task build failed canonical output or pre-run state verification."
    printf '\nSELFTEST: FAIL\n'
    exit 1
fi

pass_check "real ./ai task build returned exit code 0 and preserved pre-run state."

"$PROJECT_ROOT/ai" task run "$task_json" \
    >"$cli_stdout" \
    2>"$cli_stderr"

cli_exit=$?

if [[ "$cli_exit" -ne 0 ]]; then
    fail_check "real ./ai task run did not return exit code 0."

    if [[ -s "$cli_stdout" ]]; then
        printf '\n--- CLI STDOUT ---\n' >&2
        cat "$cli_stdout" >&2
    fi

    if [[ -s "$cli_stderr" ]]; then
        printf '\n--- CLI STDERR ---\n' >&2
        cat "$cli_stderr" >&2
    fi

    printf '\nSELFTEST: FAIL\n'
    exit 1
fi

pass_check "real ./ai task run returned exit code 0."

capsule_dir="$demo_repo/.workbench/tasks/$task_id"
report_path="$capsule_dir/report.json"
digest_path="$capsule_dir/digest.md"
journal_path="$capsule_dir/journal.jsonl"

for artifact_path in \
    "$report_path" \
    "$digest_path" \
    "$journal_path"
do
    if [[ ! -f "$artifact_path" ]]; then
        fail_check "required task artifact is missing: $artifact_path"
        printf '\nSELFTEST: FAIL\n'
        exit 1
    fi
done

pass_check "report.json, digest.md, and journal.jsonl exist."

python3 - \
    "$cli_stdout" \
    "$demo_repo/example.txt" \
    "$report_path" \
    "$digest_path" \
    "$journal_path" <<'PY_VALIDATE_SELFTEST'
import json
import sys
from pathlib import Path


cli_stdout_path = Path(sys.argv[1])
target_path = Path(sys.argv[2])
report_path = Path(sys.argv[3])
digest_path = Path(sys.argv[4])
journal_path = Path(sys.argv[5])

summary = json.loads(
    cli_stdout_path.read_text(
        encoding="utf-8"
    )
)

assert (
    summary["record_type"]
    == "task_cli_result"
)
assert (
    summary["terminal_outcome"]
    == "DONE_SUCCESS"
)
assert summary["task_success"] is True
assert (
    summary["current_state"]
    == "DONE_SUCCESS"
)
assert summary["report_generated"] is True
assert (
    Path(summary["report_path"]).resolve()
    == report_path.resolve()
)
assert (
    Path(summary["digest_path"]).resolve()
    == digest_path.resolve()
)

assert target_path.read_text(
    encoding="utf-8"
) == "new\n"

report = json.loads(
    report_path.read_text(
        encoding="utf-8"
    )
)

assert (
    report["record_type"]
    == "task_execution_report"
)
assert (
    report["terminal_outcome"]
    == "DONE_SUCCESS"
)
assert report["task_success"] is True
assert (
    report["state"]["current_state"]
    == "DONE_SUCCESS"
)
assert (
    report["edit"]["changed_files"]
    == ["example.txt"]
)
assert report["edit"]["changed_lines"] == 2

assert (
    report["criteria"][
        "all_task_criteria_passed"
    ]
    is True
)

assert (
    report["criteria"][
        "all_system_criteria_passed"
    ]
    is True
)

assert (
    report["evidence_coverage"]["complete"]
    is True
)

assert (
    report["evidence_coverage"][
        "criteria_total"
    ]
    == 6
)

assert (
    report["evidence_coverage"][
        "criteria_with_factual_status"
    ]
    == 6
)

system_criteria = report[
    "criteria"
][
    "system_criteria"
]

assert [
    criterion["criterion_id"]
    for criterion in system_criteria
] == [
    "SYSTEM-AC-001",
    "SYSTEM-AC-002",
    "SYSTEM-AC-003",
    "SYSTEM-AC-004",
    "SYSTEM-AC-005",
]

assert all(
    criterion["criterion_status"]
    == "passed"
    and criterion["criterion_passed"]
    is True
    for criterion in system_criteria
)

digest = digest_path.read_text(
    encoding="utf-8"
)

for required_text in (
    "DONE_SUCCESS",
    "AC-001",
    "SYSTEM-AC-005",
    "6/6",
    "report.json",
):
    assert required_text in digest

journal_events = [
    json.loads(line)
    for line in journal_path.read_text(
        encoding="utf-8"
    ).splitlines()
    if line
]

assert [
    event["state"]
    for event in journal_events
] == [
    "RECEIVED",
    "VALIDATING",
    "PREPARING",
    "EXECUTING",
    "CAPTURING",
    "CHECKING",
    "CHECKING",
    "CHECKING",
    "FINALIZING",
    "DONE_SUCCESS",
]

assert [
    event["event_type"]
    for event in journal_events
] == [
    "task_received",
    "validation_started",
    "validation_passed",
    "patch_execution_started",
    "patch_applied",
    "execution_ready_for_acceptance",
    "acceptance_started",
    "acceptance_finished",
    "criteria_evaluated",
    "task_completed",
]
PY_VALIDATE_SELFTEST

evidence_check_exit=$?

if [[ "$evidence_check_exit" -ne 0 ]]; then
    fail_check "proof-carrying artifacts failed factual validation."
    printf '\nSELFTEST: FAIL\n'
    exit 1
fi

pass_check "target content is exactly new."
pass_check "terminal outcome is DONE_SUCCESS."
pass_check "task_success is true."
pass_check "all task criteria passed."
pass_check "all 5 system criteria passed."
pass_check "evidence coverage is complete at 6/6."
pass_check "journal state progression is exact."

final_head="$(
    git -C "$PROJECT_ROOT" rev-parse HEAD 2>/dev/null
)"
final_head_exit=$?

final_status="$(
    git -C "$PROJECT_ROOT" status --porcelain=v1 2>/dev/null
)"
final_status_exit=$?

if \
    [[ "$final_head_exit" -ne 0 ]] \
    || [[ "$final_status_exit" -ne 0 ]] \
    || [[ "$final_head" != "$baseline_head" ]] \
    || [[ "$final_status" != "$baseline_status" ]]
then
    fail_check "Workbench repository changed during isolated self-test."
    printf '\nSELFTEST: FAIL\n'
    exit 1
fi

pass_check "Workbench repository remained unchanged."

printf '\nSELFTEST SUMMARY\n'
printf 'PASSED CHECKS: %s\n' "$pass_count"
printf 'FAILED CHECKS: %s\n' "$fail_count"
printf 'SELFTEST: PASS\n'

exit 0
