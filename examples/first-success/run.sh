#!/usr/bin/env bash

set -u
set -o pipefail

SCRIPT_DIR="$(
    cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &&
    pwd -P
)"

PROJECT_ROOT="$(
    cd -- "$SCRIPT_DIR/../.." &&
    pwd -P
)"

TEMPLATE_PATH="$SCRIPT_DIR/intent.template.json"
TEMP_PARENT="${FIRST_SUCCESS_PARENT:-/tmp}"
DEMO_ROOT=""

stop_example() {
    local exit_code="$1"
    local message="$2"

    printf 'FIRST_SUCCESS: BLOCKED_OR_FAIL\n' >&2
    printf 'REASON: %s\n' "$message" >&2
    printf 'EXIT_CODE: %s\n' "$exit_code" >&2

    if [[ -n "$DEMO_ROOT" ]]; then
        printf 'DEMO_ROOT=%q\n' "$DEMO_ROOT" >&2
    fi

    exit "$exit_code"
}

if [[ ! -x "$PROJECT_ROOT/ai" ]]; then
    stop_example 4 "Workbench ./ai entrypoint is not executable."
fi

if [[ ! -f "$TEMPLATE_PATH" ]]; then
    stop_example 4 "Versioned bounded intent template is missing."
fi

if [[ ! -d "$TEMP_PARENT" ]]; then
    stop_example 4 "Temporary parent directory does not exist: $TEMP_PARENT"
fi

workbench_head_before="$(
    git -C "$PROJECT_ROOT" rev-parse HEAD 2>/dev/null
)"
workbench_head_exit=$?

workbench_status_before="$(
    git -C "$PROJECT_ROOT" status --porcelain=v1 --untracked-files=all 2>/dev/null
)"
workbench_status_exit=$?

if [[
    "$workbench_head_exit" -ne 0 ||
    "$workbench_status_exit" -ne 0 ||
    -z "$workbench_head_before"
]]; then
    stop_example 4 "Unable to capture the Workbench repository baseline."
fi

DEMO_ROOT="$(
    mktemp -d "$TEMP_PARENT/linux-ai-workbench-first-success-XXXXXX"
)"
mktemp_exit=$?

if [[ "$mktemp_exit" -ne 0 || ! -d "$DEMO_ROOT" ]]; then
    stop_example 4 "Unable to create the isolated temporary example directory."
fi

DEMO_REPOSITORY="$DEMO_ROOT/demo-repository"
INTENT_PATH="$DEMO_ROOT/intent.json"
TASK_STDOUT="$DEMO_ROOT/task.stdout.json"
TASK_STDERR="$DEMO_ROOT/task.stderr"
VERIFIER_STDOUT="$DEMO_ROOT/verifier.json"
VERIFIER_STDERR="$DEMO_ROOT/verifier.stderr"
TASK_ID="FIRST-SUCCESS-001"
CAPSULE_DIR="$DEMO_REPOSITORY/.workbench/tasks/$TASK_ID"

mkdir -- "$DEMO_REPOSITORY" ||
    stop_example 4 "Unable to create the isolated demo repository."

git -C "$DEMO_REPOSITORY" init -q ||
    stop_example 4 "Unable to initialize the isolated demo Git repository."

git -C "$DEMO_REPOSITORY" config user.name "Linux AI Workbench First Success" ||
    stop_example 4 "Unable to configure the local demo Git user name."

git -C "$DEMO_REPOSITORY" config user.email "first-success@example.invalid" ||
    stop_example 4 "Unable to configure the local demo Git email."

printf 'Workbench is ready.\n' >"$DEMO_REPOSITORY/welcome.txt" ||
    stop_example 4 "Unable to create the bounded demo target."

printf 'This control file must not change.\n' >"$DEMO_REPOSITORY/unchanged.txt" ||
    stop_example 4 "Unable to create the unrelated control file."

git -C "$DEMO_REPOSITORY" add -- welcome.txt unchanged.txt ||
    stop_example 4 "Unable to stage the isolated demo baseline."

git -C "$DEMO_REPOSITORY" commit -q -m "Create first-success baseline" ||
    stop_example 4 "Unable to commit the isolated demo baseline."

demo_head_before="$(
    git -C "$DEMO_REPOSITORY" rev-parse HEAD 2>/dev/null
)"

python3 - "$TEMPLATE_PATH" "$INTENT_PATH" "$DEMO_REPOSITORY" <<'PY_RENDER_INTENT'
import json
import sys
from pathlib import Path


template_path = Path(sys.argv[1])
intent_path = Path(sys.argv[2])
repository_root = Path(sys.argv[3]).resolve()

intent = json.loads(template_path.read_text(encoding="utf-8"))

if intent.get("repository_root") != "__DEMO_REPOSITORY_ROOT__":
    raise SystemExit("Unexpected first-success repository placeholder.")

intent["repository_root"] = str(repository_root)

intent_path.write_text(
    json.dumps(intent, indent=2, sort_keys=True) + "\n",
    encoding="utf-8",
)
PY_RENDER_INTENT
render_exit=$?

if [[ "$render_exit" -ne 0 || ! -s "$INTENT_PATH" ]]; then
    stop_example 4 "Unable to render the bounded intent for the temporary repository."
fi

"$PROJECT_ROOT/ai" task execute "$INTENT_PATH" \
    >"$TASK_STDOUT" \
    2>"$TASK_STDERR"
task_exit=$?

if [[ "$task_exit" -ne 0 ]]; then
    printf 'TASK_STDOUT=%q\n' "$TASK_STDOUT" >&2
    printf 'TASK_STDERR=%q\n' "$TASK_STDERR" >&2
    stop_example "$task_exit" "Bounded task execution did not reach DONE_SUCCESS."
fi

if [[ -s "$TASK_STDERR" ]]; then
    stop_example 4 "Successful task execution produced unexpected stderr: $TASK_STDERR"
fi

"$PROJECT_ROOT/ai" task verify "$CAPSULE_DIR" \
    >"$VERIFIER_STDOUT" \
    2>"$VERIFIER_STDERR"
verifier_exit=$?

if [[ "$verifier_exit" -ne 0 ]]; then
    printf 'VERIFIER_STDOUT=%q\n' "$VERIFIER_STDOUT" >&2
    printf 'VERIFIER_STDERR=%q\n' "$VERIFIER_STDERR" >&2
    stop_example "$verifier_exit" "Deterministic capsule verification did not PASS."
fi

if [[ -s "$VERIFIER_STDERR" ]]; then
    stop_example 4 "Successful proof verification produced unexpected stderr: $VERIFIER_STDERR"
fi

python3 - \
    "$TASK_STDOUT" \
    "$VERIFIER_STDOUT" \
    "$DEMO_REPOSITORY" \
    "$CAPSULE_DIR" \
    "$demo_head_before" <<'PY_VALIDATE_RESULT'
import json
import subprocess
import sys
from pathlib import Path


task_result_path = Path(sys.argv[1])
verifier_result_path = Path(sys.argv[2])
repository_root = Path(sys.argv[3])
capsule_dir = Path(sys.argv[4])
expected_head = sys.argv[5]

task_result = json.loads(task_result_path.read_text(encoding="utf-8"))
verifier_result = json.loads(verifier_result_path.read_text(encoding="utf-8"))

assert task_result["record_type"] == "task_cli_result"
assert task_result["task_id"] == "FIRST-SUCCESS-001"
assert task_result["terminal_outcome"] == "DONE_SUCCESS"
assert task_result["task_success"] is True
assert task_result["current_state"] == "DONE_SUCCESS"
assert task_result["report_generated"] is True

assert verifier_result["verdict"] == "PASS"
assert verifier_result["task_id"] == "FIRST-SUCCESS-001"
assert verifier_result["task_terminal_outcome"] == "DONE_SUCCESS"
assert verifier_result["task_success"] is True
assert verifier_result["checks_passed"] == verifier_result["checks_total"]

assert (repository_root / "welcome.txt").read_text(
    encoding="utf-8"
) == "Workbench completed one bounded task.\n"

assert (repository_root / "unchanged.txt").read_text(
    encoding="utf-8"
) == "This control file must not change.\n"

for artifact in (
    "task.json",
    "state.json",
    "journal.jsonl",
    "report.json",
    "digest.md",
):
    assert (capsule_dir / artifact).is_file(), artifact

report = json.loads((capsule_dir / "report.json").read_text(encoding="utf-8"))
assert report["terminal_outcome"] == "DONE_SUCCESS"
assert report["task_success"] is True
assert report["edit"]["changed_files"] == ["welcome.txt"]
assert report["criteria"]["all_task_criteria_passed"] is True
assert report["criteria"]["all_system_criteria_passed"] is True
assert report["evidence_coverage"]["complete"] is True

head = subprocess.run(
    ["git", "-C", str(repository_root), "rev-parse", "HEAD"],
    check=True,
    capture_output=True,
    text=True,
).stdout.strip()
assert head == expected_head

status = subprocess.run(
    [
        "git",
        "-C",
        str(repository_root),
        "status",
        "--short",
        "--untracked-files=normal",
    ],
    check=True,
    capture_output=True,
    text=True,
).stdout
assert status == " M welcome.txt\n?? .workbench/\n"
PY_VALIDATE_RESULT
validation_exit=$?

if [[ "$validation_exit" -ne 0 ]]; then
    stop_example 4 "Final bounded-change and evidence validation failed."
fi

workbench_head_after="$(
    git -C "$PROJECT_ROOT" rev-parse HEAD 2>/dev/null
)"
workbench_status_after="$(
    git -C "$PROJECT_ROOT" status --porcelain=v1 --untracked-files=all 2>/dev/null
)"

if [[
    "$workbench_head_after" != "$workbench_head_before" ||
    "$workbench_status_after" != "$workbench_status_before"
]]; then
    stop_example 4 "The Workbench repository changed during the isolated example."
fi

printf 'FIRST_SUCCESS: PASS\n'
printf 'TASK_STATUS: DONE_SUCCESS\n'
printf 'TASK_EXIT_CODE: %s\n' "$task_exit"
printf 'PROOF_VERDICT: PASS\n'
printf 'PROVIDER_REQUIRED: no\n'
printf 'DEMO_ROOT=%q\n' "$DEMO_ROOT"
printf 'TARGET: %s\n' "$DEMO_REPOSITORY/welcome.txt"
printf 'CAPSULE: %s\n' "$CAPSULE_DIR"
printf 'REPORT: %s\n' "$CAPSULE_DIR/report.json"
printf 'DIGEST: %s\n' "$CAPSULE_DIR/digest.md"
printf 'JOURNAL: %s\n' "$CAPSULE_DIR/journal.jsonl"
printf 'VERIFIER: %s\n' "$VERIFIER_STDOUT"

exit 0
