# Upgrade and recover Linux AI Workbench

Use [INSTALL.md](INSTALL.md) only for a fresh clone. Use this workflow when the
canonical repository already exists on disk and must be updated or diagnosed.

## Run the bounded upgrade

From the existing repository, run:

```bash
cd ~/projects/linux-ai-workbench-oss
./ai upgrade
```

The command requires the actual Linux AI Workbench Git root, branch `main`, the
canonical `origin` URL, a readable HEAD, and no tracked, staged or unexpected
untracked work. It fetches only `origin main`. It updates only when the fetched
commit is a strict descendant of local HEAD, using fast-forward-only semantics.

Ignored `.workbench/` proof and runtime artifacts are allowed. The helper never
deletes, moves, overwrites, stashes or cleans them. All user work remains the
user's responsibility and is preserved on every blocked path.

After an already-current or successful fast-forward result, the helper runs:

```text
./ai doctor
./ai selftest
./ai context
python3 scripts/project_memory.py check
```

Success is `Status: PASS` with exit code `0`.

## Blocked states and recovery

- `PREFLIGHT_BLOCKED` (exit `3`): identity, branch, origin, HEAD or worktree is
  unsafe. Inspect the reported fact. Commit or otherwise preserve user work
  manually; do not ask the helper to hide it.
- `LOCAL_AHEAD` (exit `5`): local commits are absent from the fetched remote.
  Keep the clone unchanged and review those commits before choosing whether to
  preserve this clone or create a separate fresh clone.
- `DIVERGED` (exit `5`): both histories contain unique commits. Keep both
  histories and ask a trusted maintainer to choose an explicit reconciliation.
- `FETCH_FAILED` or another Git failure (exit `4`): resolve only the reported
  transport or Git problem, then retry.
- Post-check failure (exit `6`): final HEAD is retained. Fix only the named
  failing check and rerun the command.

The helper never chooses recovery automatically. It does not use or recommend
automatic stash, reset, clean, checkout, rebase, force, history rewriting,
rollback, or deletion of user files. Automatic rollback is not performed.

## Exit codes

| Code | Meaning |
|---:|---|
| 0 | Upgrade state and all verification checks passed |
| 2 | Invalid command usage |
| 3 | Preflight safety check blocked before fetch |
| 4 | Fetch, relationship inspection or fast-forward failed factually |
| 5 | Local-ahead or diverged history requires a human choice |
| 6 | Update state is retained, but a post-upgrade check failed |
