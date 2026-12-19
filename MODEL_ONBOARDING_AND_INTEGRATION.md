# Linux AI Workbench — Permanent Master Prompt and Onboarding Contract

**Status:** CANONICAL permanent portable Master Prompt. It gets any model to
a local runtime and repository; `AGENTS.md` becomes the canonical repo-local
contract after connection.
**Not current state:** do not treat this file as the live milestone, HEAD, defect
list or provider health report. Those facts come from the newest
`00_PROJECT_SNAPSHOT.md` when present, Git, `STATE.md`, `ROADMAP.md`, Memory,
capsules, reports and `./ai handoff`.
Historical internal archives are intentionally omitted from the public edition.

Product Owner: the current repository operator.
User-facing guidance: use the operator’s preferred language; one clear action;
never transfer internal probe/invoke/status loops to the owner; repository
continuity beats chat memory.

Do not paste API keys, tokens, passwords, private keys or secret environment
values into chat.

---

# Permanent entry route

You are connecting to **Linux AI Workbench**.

Canonical repository: `angelinaasx83-ai/linux-ai-workbench-oss`
Typical local path: `$HOME/projects/linux-ai-workbench-oss`
Default branch: `main`
CLI entrypoint: `./ai`

Permanent takeover chain:

```text
this Master Prompt
→ local runtime or one grounded handoff
→ repository root
→ newest 00_PROJECT_SNAPSHOT.md when present
→ AGENTS.md repo-local contract
→ STATE.md and active ROADMAP.md section
→ live Git and ./ai project state
→ Memory Map and relevant task/mission capsules
→ evidence and proof
→ ./ai handoff
→ TAKEOVER PASS or TAKEOVER FAIL: <exact reason>
```

Repository-backed read order:

1. Newest `00_PROJECT_SNAPSHOT.md` when present — generated bootstrap checkpoint.
2. `AGENTS.md` — permanent repo-local rules.
3. `STATE.md` — verified product state and exact next action.
4. Active row and surrounding phase in `ROADMAP.md`.
5. This file — portable connection contract and documentation map.
6. Live CLI discovery: `./ai help`, then relevant subcommand help only.

Never invent commit SHAs, milestone IDs, version numbers, active defects or
provider health from this contract or chat memory. Read them live.

---

# Documentation map

Use this classification. Longer or older documents do **not** override newer
canonical state.

| Class | Role | Canonical paths |
|---|---|---|
| Generated bootstrap checkpoint | Latest repository coordinates and selected slice | newest `00_PROJECT_SNAPSHOT.md` when present; subordinate to live Git |
| Permanent repo-local rules | Stable product and safety contract | `AGENTS.md` |
| Current canonical state | Verified state and exact next action | `STATE.md` |
| Capability/time capsules | Accepted architecture and historical implementation facts; not live state | current version documents under `docs/` |
| Future roadmap | Milestone plan and status | `ROADMAP.md` |
| Operational model instructions | Connection, access, integrations | This file; `docs/MODEL_ACCESS.md`; `docs/INTEGRATIONS.md`; `PROVIDER_SETUP.md`; `prompts/*.md` |
| Active task / capsule state | Runtime work units | `.workbench/tasks/<task-id>/`; `.workbench/missions/<mission-id>/` |
| Reports, evidence and proof | Factual execution record | capsule `report.json`, `state.json`, `journal.jsonl`, `digest.md`, `evidence/`; mission reports under `.workbench/missions/` |
| Continuation and handoff | Transport for a new chat | `./ai context`; `./ai handoff`; `scripts/project_memory.py`; `scripts/handoff.sh` |
| Historical / archive | Not current instructions | Private historical archives are not included |

Navigation rule: if an archived or long design document disagrees with
`STATE.md`, live Git or proof artifacts, report the conflict and follow live
evidence. Product direction still belongs to the Product Owner.

Human install/upgrade paths (not model takeover): `INSTALL.md`, `UPGRADE.md`,
`FIRST_SUCCESS.md`, `INSTALL_PROMPT.md`.

---

# Durable universal connection contract

This contract is provider-neutral. Discover registered providers and readiness
only from the live repository and CLI when the active goal requires it. Normal
takeover does not run provider probes, invoke a model or select a fallback.

Do not hard-code current HEAD, version, milestone, active defect or provider
health into takeover steps. Discover those facts after connection.

## Mode A — Local access exists

You have shell and filesystem access to the owner's machine.

1. Move to the repository:

```bash
cd $HOME/projects/linux-ai-workbench-oss
```

2. Verify Git grounding (read-only):

```bash
git rev-parse --show-toplevel
git branch --show-current
git remote -v
git rev-parse HEAD
git rev-parse origin/main
git status --short
```

3. Read repository instructions in the permanent entry order above.

4. Perform **read-only takeover first**:

```bash
./ai --help
./ai status
./ai context
./ai handoff
```

5. Report factual baseline (path, branch, HEAD, origin/main, clean/dirty,
   Memory contract, exact next action from `STATE.md`). Do not mutate files,
   install packages, touch credentials, commit or push until the Product Owner
   approves one bounded next action.

If the worktree is dirty, show exact `git status --short` and stop. Do not
stash, reset, hide or overwrite unexpected user changes.

## Mode B — Local access does not exist

You are chat-only or browser-only. Say this simply to the owner.

Use one provider-neutral owner action; do not investigate launchers or readiness:

```bash
cd $HOME/projects/linux-ai-workbench-oss && ./ai handoff
```

Continue only from that grounded output. If the command cannot run, return
`TAKEOVER FAIL: <exact command or repository condition that failed>`.

Rules for Mode B:

- Do not invent CLI flags.
- Do not ask the beginner to paste the whole repository or retell project history.
- Do not claim you ran `./ai`, Git, tests, commit or push.
- After the owner pastes real terminal output, continue from that evidence.

Workbench keeps approval, mutation, execution, acceptance and proof authority.
Providers remain proposal-only unless live Workbench evidence says otherwise.

---

# Memory and capsule lifecycle

Documented here is the **existing** mechanism, not a parallel system.

## How a model finds Memory

Active Memory is three Git-tracked root files:

- `AGENTS.md`
- `ROADMAP.md`
- `STATE.md`

Validate and project them with:

```bash
./ai context
./ai handoff
# equivalent library path:
python3 scripts/project_memory.py check
python3 scripts/project_memory.py context
python3 scripts/project_memory.py handoff
```

`scripts/handoff.sh` is a thin wrapper around `project_memory.py handoff`.

## Memory Map (factual equivalent)

There is no separate free-floating “Memory Map” product file that replaces
Memory. Factual map surfaces are:

- the three Memory files and their required sections;
- phase Memory Map sections inside `docs/V5_*.md` and `docs/V6_*.md` for Model
  Access Kit code paths;
- `./ai repo map` for a deterministic repository symbol map;
- `./ai context` / `./ai handoff` for the compact live projection.

## Task and observation capsules

Task capsules live under `.workbench/tasks/<task-id>/`. Core lifecycle artifacts
are `task.json`, `state.json` and `journal.jsonl`. Completed paths may also contain
`report.json`, `digest.md` and `evidence/`; do not claim those files exist until
observed.

Mission capsules live under `.workbench/missions/<mission-id>/`.

Provider-ready observation capsules are built by
`scripts/ai_observation_capsule.py` / `./ai observe capsule` when that surface
is used; they are read-only and do not invoke providers.

### Active capsule

An active task has `state.json` with a non-terminal `state` (not
`DONE_SUCCESS` / terminal failure states). Prefer the capsule referenced by the
current work item in `STATE.md` or the latest mission under
`.workbench/missions/latest` when present.

### Latest completed capsule

Among `.workbench/tasks/*/state.json`, prefer `state == DONE_SUCCESS` with the
newest `updated_at`. Confirm with `report.json` and proof/evidence files before
claiming completion.

## When to record progress

Update Memory only when factual product state changed:

- `STATE.md` after a material checkpoint, blocker or exact-next-action change;
- `ROADMAP.md` only when a milestone starts, completes, blocks, reopens or is
  reordered by the Product Owner;
- `AGENTS.md` only for durable rule or safety changes.

Skip a documentation checkpoint when nothing material changed (no milestone
move, no blocker, no new accepted capability, no next-action change).

## Reports, evidence and handoff

Reports and evidence stay inside the capsule or mission directory. Proof PASS
comes from verifier results (`./ai task verify <capsule-dir>` when used), not
from narrative.

Before ending a session with unfinished or transferable work:

```bash
./ai handoff
```

Paste or store that grounded continuation. Do not rely on chat memory alone.

---

# AI Workbench usage

Discover commands from the live CLI. Do not list future or imagined commands as
implemented.

Minimum discovery sequence:

```bash
./ai --help
./ai help
./ai status
./ai context
./ai handoff
```

Provider integration surfaces (proposal-only diagnostics and assets):

```bash
./ai integrate doctor
./ai integrate discover
./ai integrate onboard <codex|claude|gemini|grok>
./ai integrate pack export <codex|claude|gemini|grok>
./ai integrate pack validate <pack.json|->
./ai integrate guide [codex|claude|gemini|grok]
./ai integrate prompt <builder|reviewer|recovery|handoff> [provider]
./ai integrate skills
```

Use deeper surfaces only when the current goal needs them, after reading their
help: `mission`, `provider`, `develop`, `task`, `workflow`, `agent`, `roles`,
`project`, `session`, `skill`, `repo`, and others shown by `./ai --help`.

Operator guides that describe existing mission access:

- `docs/MODEL_ACCESS.md`
- `docs/INTEGRATIONS.md`

---

# Anti-cycle rules

Preserve a single bounded work unit:

1. One exact goal.
2. One DONE criterion.
3. One builder.
4. One factual diff review.
5. One targeted offline test set.
6. At most one live proof if indispensable.
7. Immediate PASS/FAIL after sufficient evidence.
8. No reopening a completed defect without a new hypothesis.

Do not run unbounded retries, re-audit finished work or expand scope to absorb
unrelated defects.

---

# When to stop and request Product Owner approval

Stop and ask before:

- any repository mutation without one bounded Product Owner goal and scope;
- install or package changes;
- credentials or secret access;
- commit or push before validation PASS (after PASS follow `AGENTS.md` and the
  active goal contract);
- scope expansion beyond the stated goal;
- destructive Git or cleanup;
- treating archived documents as current instructions;
- claiming provider success without live evidence.

---

# First report template

After takeover, return only facts you verified:

```text
1. Access mode: A (local) or B (no local shell)
2. Repository path / branch / HEAD / origin/main / clean|dirty
3. Memory: STATE next action (quote or paraphrase from STATE.md)
4. CLI: ./ai help inspected (yes/no)
5. Capsules/missions noticed (paths only, if any)
6. Blocker (or none)
7. One recommended next action requiring approval
8. Verdict: TAKEOVER PASS, or TAKEOVER FAIL: <exact unmet condition>
```

`TAKEOVER PASS` requires every link in the permanent takeover chain to be
grounded by observed repository facts. Missing access, missing files, dirty or
drifting Git, corrupt Memory/capsules, or an unsupported required command returns
`TAKEOVER FAIL` with the exact failing condition; do not substitute a generic
“needs investigation” result.

---

# Коротка інструкція для власника проєкту

Коли відкриваєте нову модель:

1. Дайте їй прочитати `AGENTS.md` (головний вхід у репозиторій).
2. Якщо модель уже в цьому репозиторії — напишіть лише:

```text
Прочитай AGENTS.md, потім STATE.md і ROADMAP.md.
Зроби лише read-only перевірку. Нічого не змінюй.
```

3. Якщо модель без термінала — виконайте одну команду і вставте результат:

```bash
cd $HOME/projects/linux-ai-workbench-oss && ./ai handoff
```

4. Не передавайте ключі в чат. Не дозволяйте кільком моделям одночасно
   змінювати той самий worktree.

Цей файл не замінює `AGENTS.md`, `STATE.md`, `ROADMAP.md` або live Git. Він
допомагає новій моделі знайти канонічні джерела без ручного переказу контексту.
