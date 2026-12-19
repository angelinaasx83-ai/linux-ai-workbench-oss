#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(
    cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &&
    pwd -P
)"

if [[ "$#" -eq 0 ]]; then
    exec python3 "$SCRIPT_DIR/project_memory.py" context
fi

if [[ "$#" -eq 2 && "$1" == "package" ]]; then
    exec python3 "$SCRIPT_DIR/ai_relevant_context.py" "$2"
fi

printf 'ERROR: context accepts no arguments or package <request.json|->.\n' >&2
printf 'Usage: ./ai context package <request.json|->\n' >&2
exit 2
