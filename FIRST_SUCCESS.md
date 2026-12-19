# First successful bounded task

Use this path after the installation checks have passed:

```bash
./ai doctor
./ai selftest
```

`doctor` must end with `READY: core Workbench foundation is healthy.` and
`selftest` must exit `0` and end with `SELFTEST: PASS`.

## Run the canonical example

From the Linux AI Workbench repository, run:

```bash
./examples/first-success/run.sh
```

The example creates a new temporary Git repository under `/tmp`. It commits a
two-file demonstration baseline, then asks the existing bounded Workbench task
executor to change only `welcome.txt` from:

```text
Workbench is ready.
```

to:

```text
Workbench completed one bounded task.
```

`unchanged.txt` is the unrelated control file and must remain unchanged. The
example does not modify, commit or push the Linux AI Workbench repository.

Success is factual only when the command exits `0` and prints all of these
fields:

```text
FIRST_SUCCESS: PASS
TASK_STATUS: DONE_SUCCESS
TASK_EXIT_CODE: 0
PROOF_VERDICT: PASS
PROVIDER_REQUIRED: no
```

The output also prints a ready-to-copy `DEMO_ROOT=...` assignment. Copy that
line into the same terminal, then inspect the result:

```bash
cat "$DEMO_ROOT/demo-repository/welcome.txt"
cat "$DEMO_ROOT/demo-repository/unchanged.txt"
git -C "$DEMO_ROOT/demo-repository" status --short
cat "$DEMO_ROOT/demo-repository/.workbench/tasks/FIRST-SUCCESS-001/digest.md"
./ai task verify "$DEMO_ROOT/demo-repository/.workbench/tasks/FIRST-SUCCESS-001"
```

The Git status must contain exactly the bounded target modification and the
runtime evidence directory:

```text
 M welcome.txt
?? .workbench/
```

The task capsule is:

```text
$DEMO_ROOT/demo-repository/.workbench/tasks/FIRST-SUCCESS-001/
```

It contains the canonical TaskSpec, state, append-only journal, execution
evidence, `report.json` and the human-readable `digest.md`. The separate
`$DEMO_ROOT/verifier.json` records the deterministic proof-verifier verdict.

## If the result is blocked or fails

Do not reinterpret a non-zero exit as success. The example preserves its
temporary directory and prints the paths to captured task or verifier stdout
and stderr. Inspect those files and the capsule if it exists. Exit `1` means
acceptance failed, `2` means invalid input, `3` means a policy stop, and `4`
means an execution or infrastructure failure.

Correct the stated cause before trying a new run. Do not use privilege
escalation, destructive Git recovery, forced pushes, automatic stashing or
credentials as a shortcut.

## Provider boundary

Codex and provider credentials are not required for this example. The
checked-in [bounded intent template](examples/first-success/intent.template.json)
contains the objective, single target, exact-text edit and acceptance command.
The runnable example renders only the temporary repository path, then reuses
`./ai task execute` for TaskSpec construction, validation, bounded execution
and acceptance, followed by `./ai task verify` for proof verification.

Codex is optional and is used only by the separate `./ai agent ...` commands
described in [PROVIDER_SETUP.md](PROVIDER_SETUP.md).
