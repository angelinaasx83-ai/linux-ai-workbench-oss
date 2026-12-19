# Universal Model Access Kit

P20.1 gives every language model the same mission contract while Workbench
retains repository mutation, execution, acceptance, evidence and proof
authority. A model receives grounded context and returns a proposal; it never
receives commit, merge or push authority.

## Daily operator path

Start a bounded mission, then use its returned mission ID in the remaining
commands:

```bash
./ai mission start "Add a bounded Markdown report export" \
  --provider codex \
  --allow src/report.py \
  --accept "python3 tests/test_report.py"
./ai mission status
./ai mission next
./ai mission provider-command <mission-id>
# Codex/Claude: run the printed provider_command, then ingest.
# Grok (native ready): run ./ai mission invoke <mission-id> instead.
./ai mission next <mission-id>
./ai mission resume <mission-id>
./ai mission report <mission-id>
```

`./ai mission status` without a mission ID resolves the latest persisted
mission. Codex native mode only transports a grounded proposal; it never grants
mutation, execution, commit, merge or push authority. `provider-command`
creates/reuses the pack and prints its exact path, the expected response path
and the explicit provider command. For Codex and Claude it never launches a
provider itself. For a ready Grok runtime it prints
`./ai mission invoke <mission-id>`, which is the Workbench-managed native
bridge (outer JSON extract → validate → ingest).

## Start a mission

Start from ordinary text. With no scope flags, Workbench persists the mission
in `APPROVAL_REQUIRED` and performs no model or repository action:

```bash
./ai mission start "Add a bounded Markdown report export"
```

Approve that persisted mission later without JSON:

```bash
./ai mission approve <mission-id> \
  --allow src/report.py \
  --accept "python3 tests/test_report.py"
```

For a bounded executable mission, the human supplies paths and acceptance in
plain CLI arguments (repeat either flag for up to three distinct steps):

```bash
./ai mission start "Add a bounded Markdown report export" \
  --provider codex \
  --allow src/report.py \
  --accept "python3 tests/test_report.py"
```

Mission IDs are generated from 64 bits of cryptographic randomness and become
stable persisted identities. Mission records and every model artifact carry
canonical SHA-256 digests and exact repository identity/HEAD grounding.

## Connect a model

```bash
./ai mission instructions codex
./ai mission provider-command <mission-id>
./ai mission resume <mission-id>
./ai mission next <mission-id>
./ai mission report <mission-id>
```

Use `claude`, `gemini` or `grok` in place of `codex` for registered adapters.
Use any lowercase provider ID, such as `local-model`, for manual mode. Native
readiness is factual; `NOT_READY` never silently selects another model and does
not block explicit prompt/file mode. `model-pack --format json` writes the
portable structured pack, while `--format prompt` adds the reusable generic
instruction and a factual provider invocation overlay.

For a ready Codex or Claude runtime, `provider-command` prints one
copy/paste-ready native launch command and an exact response destination.
Codex uses `codex exec --ephemeral --sandbox read-only`. Claude Code uses
`claude --print --permission-mode bypassPermissions --tools Read,Glob,Grep`
piped through a local digest-recompute step: Claude's restricted read-only
tool set cannot execute code to compute the response digest itself, so a
short deterministic transport step fills it in before the response file is
written; `--permission-mode plan` is avoided because it can make Claude Code
apply its interactive Plan Mode system prompt and refuse to emit raw JSON.
For Gemini and custom providers without a native launcher, the same command
reports selected identity/readiness and an explicit manual prompt/file path.
Grok native mission invoke (P21.2) is available when readiness is PASS:
`provider-command` prints `./ai mission invoke <mission-id>`, and
`./ai mission invoke` runs one Workbench-managed Grok Build headless turn
(`--prompt-file`, `--output-format json`, mutation tools disabled). Workbench
extracts the outer JSON `text` field, recomputes `result_digest`, validates
the response contract, then ingests. Manual prompt/file mode remains explicit
and available; it is never used as a silent fallback. Grok never receives
mutation, execution, commit, merge or push authority. A `NOT_READY` result
remains on the selected provider and manual mode; it never silently switches
to Codex or another provider. When the human leaves `--model` unset, a native
provider's factual self-reported `model_id` is accepted and recorded on the
mission; pinning `--model` still rejects any silent model switch. `--json`
gives the same stable, digest-bound projection to scripts.

Use `./ai mission handoff <mission-id> --provider <provider>` to create a new
handoff-role pack without changing mission goal, HEAD, scope, acceptance,
authority or response semantics.

## Roles and response

Packs declare one role: `builder`, `reviewer`, `recovery` or `handoff`.
Every response must satisfy
[`workbench-model-response-v1.json`](../schemas/workbench-model-response-v1.json)
and return through a file or stdin. Workbench rejects prose, malformed or stale
JSON, unsupported schema, identity/mission/HEAD/context/handoff mismatch,
undeclared paths, acceptance changes, invented evidence, malformed edits,
authority expansion and missing/invalid digests before execution.
Acceptance mapping may be keyed by exact target path or the proposal's stable
task ID, but every value must still equal one approved command exactly (a
single nested argv spelling is normalized without expanding authority).

Provider overlays may describe only factual CLI/runtime hints. They cannot
change goal, role, repository facts, allowed paths, acceptance, authority or
response semantics. The checked-in reusable assets are:

- [`workbench-client.md`](../prompts/workbench-client.md);
- [`workbench-client` skill](../.ai/skills/workbench-client/skill.json);
- [`workbench-model-response-v1.json`](../schemas/workbench-model-response-v1.json).

`resume` delegates validated proposals to the existing bounded Workflow and
TaskSpec executor. It does not repeat an accepted milestone, commit, merge,
push, install a provider, discover credentials or delete retained artifacts.
