#!/usr/bin/env bash
set -u

SCRIPT_DIR="$(
    cd -- "$(dirname -- "${BASH_SOURCE[0]}")" 2>/dev/null &&
    pwd -P
)"

REPO_ROOT="$(
    cd -- "$SCRIPT_DIR/.." 2>/dev/null &&
    pwd -P
)"

first_nonempty_line() {
    awk 'NF { print; exit }' "$1"
}

printf 'Linux AI Workbench status\n'
printf 'Repository root: %s\n' "$REPO_ROOT"

if command -v git >/dev/null 2>&1 &&
   git -C "$REPO_ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1
then
    branch="$(
        git -C "$REPO_ROOT" branch --show-current 2>/dev/null || true
    )"

    if [[ -n "$branch" ]]; then
        printf 'Branch: %s\n' "$branch"
    else
        printf 'Branch: detached HEAD or unavailable\n'
    fi

    head_line="$(
        git -C "$REPO_ROOT" log -1 --oneline 2>/dev/null || true
    )"

    if [[ -n "$head_line" ]]; then
        printf 'HEAD: %s\n' "$head_line"
    else
        printf 'HEAD: unavailable\n'
    fi

    porcelain="$(
        git -C "$REPO_ROOT" status --porcelain 2>/dev/null || true
    )"

    if [[ -z "$porcelain" ]]; then
        printf 'Git state: clean\n'
    else
        printf 'Git state: dirty\n'
        printf 'Git changes:\n'

        while IFS= read -r line; do
            printf '  %s\n' "$line"
        done <<< "$porcelain"
    fi

    remote_names="$(
        git -C "$REPO_ROOT" remote 2>/dev/null || true
    )"

    if [[ -n "$remote_names" ]]; then
        printf 'Git remotes:\n'

        while IFS= read -r remote; do
            [[ -z "$remote" ]] && continue

            remote_url="$(
                git -C "$REPO_ROOT" remote get-url "$remote" 2>/dev/null || true
            )"

            if [[ -n "$remote_url" ]]; then
                printf '  %s: %s\n' "$remote" "$remote_url"
            else
                printf '  %s: URL unavailable\n' "$remote"
            fi
        done <<< "$remote_names"
    else
        printf 'Git remotes: none configured\n'
    fi
else
    printf 'Branch: unavailable\n'
    printf 'HEAD: unavailable\n'
    printf 'Git state: unavailable\n'
    printf 'Git remotes: unavailable\n'
fi

printf '\nWorkbench state:\n'

current_task_path="$REPO_ROOT/.ai/current_task.md"

if [[ -s "$current_task_path" ]]; then
    current_task="$(
        first_nonempty_line "$current_task_path"
    )"

    if [[ -n "$current_task" ]]; then
        printf '  Current task: %s\n' "$current_task"
    else
        printf '  Current task: initialized but empty\n'
    fi
else
    printf '  Current task: not initialized\n'
fi

mode_path="$REPO_ROOT/.ai/mode"

if [[ -s "$mode_path" ]]; then
    mode="$(
        first_nonempty_line "$mode_path"
    )"

    if [[ -n "$mode" ]]; then
        printf '  Agent mode: %s\n' "$mode"
    else
        printf '  Agent mode: configured but empty\n'
    fi
else
    printf '  Agent mode: not configured\n'
fi

result_path="$REPO_ROOT/.ai/result.md"

if [[ -s "$result_path" ]]; then
    result_summary="$(
        first_nonempty_line "$result_path"
    )"

    if [[ -n "$result_summary" ]]; then
        printf '  Last result: %s\n' "$result_summary"
    else
        printf '  Last result: initialized but empty\n'
    fi
else
    printf '  Last result: not initialized\n'
fi

printf '\nCurrent boundary:\n'
printf '  Status is read-only.\n'
printf '  Missing task, mode, and result state is reported explicitly.\n'
printf '  This command does not create state files or modify the repository.\n'
