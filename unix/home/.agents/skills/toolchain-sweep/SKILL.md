---
name: toolchain-sweep
description: >-
  Use when a toolchain sweep is due (major version drift, new feature majors,
  quarterly) or when the lead asks for one: decomposes the sweep into bounded
  per-family streams (renovate, python, jsts, ai-clis, hk, cpp, mise, github,
  devops, apt), gives each stream its canonical brief and report schema, and
  sequences synthesis, dual-pass review, reprioritization automation, retro and
  learn close-out.
---

# Toolchain sweep

Codified playbook for the recurring cross-OS toolchain sweep. This repository
is the source of truth; run the deterministic helpers instead of restating
them by hand:

- `mise run sweep:brief <family>` prints one family's canonical stream brief
  (routes, report path, schema).
- `mise run sweep:check` validates the reports under
  `.planning/<PLAN_ID>/reports/`.
- `mise run sweep:status` prints the family x report x outdated table. By
  default it probes `mise outdated --json` (network-capable, up to 120 s);
  pass `--no-mise` to stay offline and read the reports' pin tables. A tool
  listed in two families counts only in the first (`FAMILY_ORDER` precedence),
  and the status output names such shared tools.
- `mise run sweep:reprioritize` builds EGM critic briefs from live state (and
  with `--run` executes them headless).

The family parameters live in `tasks/py/sweep_families.py`; do not copy them
into prose that can drift.

## When to run

Run a sweep when one of these is true:

- A family carries **major version drift** (a runtime, hk, LLVM, mise, or the
  GitHub CLI is a major behind).
- Upstream shipped **new feature majors** we should adopt, not only safe
  bumps. Pair with `mise run deps:release-delta` and Step 4 of the
  `toolchain-update-review` skill.
- The **quarterly cadence** comes due, or the lead asks for one.

Do not run a sweep for routine patch bumps: Renovate and `mise run deps:bulk`
own those, and the `toolchain-update-review` skill owns the per-bump review.

## Family decomposition

The canonical families are `renovate`, `python`, `jsts`, `ai-clis`, `hk`,
`cpp`, `mise`, `github`, `devops` and `apt`. Each family is one bounded
stream with one report file.

- Split a family only when one report would be unreadable. Give each piece its
  own report file (`python-runtime.md`, `python-packages.md`) and list every
  requested report in `.planning/<PLAN_ID>/reports/requested.txt` (one per
  line, `#` comments allowed) as `python`, `python.md`, `python-runtime.md`
  or `python/runtime`; `sweep:check` maps each token to its family and
  validates exactly that list. An empty `requested.txt` is an error (exit 2).
- **Anti-compaction rule:** every finding goes into the report file as it is
  made. Never keep sweep state only in session memory; a stream that cannot
  write its report has not made a finding. Checkpoint long streams by
  appending to the report, not by summarizing in chat.
- One writer per worktree. Pin `PLAN_ID` in the worktree's `mise.local.toml`
  before editing (the main checkout never pins one).

## Per-family stream template

Start every stream with `mise run sweep:brief <family>`. The brief is
deterministic and carries the family's upstream sources, preset, pin files,
history terms and focus list. Then work the template in order.

### 1. Upstream releases

Use the route order and record every route, including failures:

1. `gh release list --repo <repo>` then `gh release view <tag> --repo <repo>`.
2. `webfetch` the project release notes or docs when `gh` is unavailable or
   thin.
3. ctx7 (the `find-docs` skill) only when available. A missing ctx7 is a
   recorded gap, never a blocker.

### 2. Preset gap

Compare our configuration with the family's preset, usually a
`ray-manaloto/*` mirror of a `risu729/*` reference (see
`docs/references/dotfiles-catalog.toml`) or the official upstream preset.
Record every gap as `feature | upstream reference | our state | adopt-now /
later / skip`.

### 3. Session-history mining

Search prior sessions before re-deciding anything:

```sh
agentsview session search "<term>" --server <hub-url> --server-token-file <path>
```

The `agentsview-finding-history` skill documents the exact server flags; use
the family's `history_terms`. Use `agy-history-fallback` only for an
identified agy-only miss (for example a `brain/` artifact).

### 4. Current-state audit (pins)

Read the family's pin files (the brief lists them) and run
`mise run deps:audit --offline --json` first (local parity, digests, locks),
then the online scan for upstream latest versions. Prefer the repo's own
audit over hand-grepping versions.

### 5. Decisions log FIRST

Search `docs/decisions/decisions-log.md` for the family's D-ids **before**
proposing anything. A planned-but-unlogged D-id is a known failure: the work
was decided in chat but never recorded, so verify the row exists before
citing it. `sweep:check` fails an unknown D-id, and a real ruling that is
missing belongs in the log (via the normal decisions process), not in a
report citation.

### 6. Report schema

Write the report at `.planning/<PLAN_ID>/reports/<family>.md`:

```markdown
# <family> sweep

## Pins

| Pin | Current | Upstream latest | Outdated |
| --- | --- | --- | --- |

## Gaps

| Rank | Feature / gap | Source | Recommendation |
| --- | --- | --- | --- |

## Recommendations

- adopt-now: ...
- later: ...
- skip: ...

## Risks

- ...
```

`Pins`, `Gaps` and `Risks` are required. `sweep:check` accepts heading
aliases (a pins section such as `Pin table` or `Snapshot`, a gaps section such
as `Gap list, ranked`, a risks section) and a ranked gap list as either a
`| Rank |` table or an ordered list. Rank gaps best-first; every
recommendation is `adopt-now`, `later` or `skip`, and a `skip` says why. Cite
only D-ids that exist in the decisions log, and leave no `TODO` or `TBD`
placeholder. Register every report — split or unsplit — in `requested.txt`
(or pass `--families`); `sweep:check` validates only registered reports and
exits 2 when none are named. The brief prints the registration step so a
stream cannot finish unregistered.

## Prechecks before the first land

- **Shipkit credential scope per target repo.** Before starting, dry-run the
  land/ship path for the target repository and confirm the credential can
  push and open a PR there. The knowledge-base-v2 scope gap precedent: a
  missing scope discovered at land time wastes the whole stream.
- **Ambient proxy scrub for gate runs.** Run gates as
  `env -u NO_PROXY -u no_proxy <gate>` (proposal `gate-env-scrub-ambient-proxy`).
  An ambient `NO_PROXY`/`no_proxy` leaking into tests or gates produces a
  false green or a mysterious red.
- **Gitignored checkpointing.** `.planning/` is gitignored: checkpoint plans
  and reports there, but commit durable rulings to
  `docs/decisions/decisions-log.md` and durable knowledge to the skill or
  docs, never only to `.planning/`.
- Pin `PLAN_ID`, confirm the free-tier headless models are reachable, and
  confirm the hardware lane the stream needs (containers on pc/mac, no Docker
  on the VM).

## Synthesis and build sequencing

Synthesize every family report into one ranked list, deduplicated across
families and split into adopt-now / later / skip. Verify each cited D-id and
each claimed version against the pin file before it enters the list.

Build in D135-style dependency order: lower-level repositories first
(`hk-config` -> `renovate-config` -> `skills` -> `shipkit` ->
`dotfiles-v2`), and inside this repository: deterministic gates first, then
configuration, then docs and skills. One worktree and one PR per item; never
batch unrelated families. Every adopt-now item names its verification
altitude (the `verification-altitude` skill) before it is dispatched.

## SubQ dual-pass review gate

Two independent passes, both read-only, both stamped:

1. **Plan pass (before building):** adversarial review of the plan with the
   EGM protocol (`egm-adversarial-review` skill), design critic in hostile
   mode plus an implementation-readiness critic.
2. **Diff pass (after building):** a fresh-session reviewer on the exact
   diff. A self-review never counts. Follow Stage 1 of
   `docs/shipping/review-and-receipts.md`.

Both passes tag claims `[V]` (verified directly), `[S]` (single-reviewer
claim) or `[U]` (runtime check still needed) and end with a
`Research checked:` line naming every route and its status. Fix every
CRITICAL, HIGH and MEDIUM finding, re-run the gates, and re-review the new
head; bots do not re-review.

## Reprioritization automation

Reprioritize selectively, per the EGM protocol, never by blanket re-runs.

### Trigger taxonomy

Run `mise run sweep:reprioritize` before dispatching affected work when:

- **(a)** a new owner instruction or requirement changes scope or order;
- **(b)** a major issue appears: a repeated gate-failure pattern, a guest red
  cell, or a dependency landing that changes the critical path;
- **(c)** model/effort routing or a sandbox/isolation boundary changes;
- **(d)** core `AGENTS.md` or the EGM rubric standard changes materially.

Explicit non-triggers: routine single-PR tweaks, which the deterministic
gates already cover.

### How to run it

- Default (`mise run sweep:reprioritize`) prints two critic briefs built from
  live state: open PRs (`gh pr list`), the open issue backlog (`gh issue list`
  across dotfiles-v2 and the pinned sibling repos — knowledge-base-v2, shipkit,
  hk-config, renovate-config, toolchains, skills — with each unreachable repo
  a `[U]` row, never a crash), worktrees, running phases from
  `.planning/<PLAN_ID>/task_plan.md`, the hardware lane constraints, and the
  `ready:table --deep` mission anchor. The lead dispatches the critics
  supervised; that is the default path.
- `--run` executes both critics headless through `opencode run` (pinned
  `opencode/subq-savant-1.4-free#max` for design and
  `opencode/muse-ember-1.1-free#max` for readiness), read-only prompts, and
  writes `.planning/<PLAN_ID>/reviews/reprioritize-<UTCts>.md`.
- Use `--critics readiness` for a small delta: at most two critics, one
  readiness critic when the change is small.
- The lead synthesizes the outputs; the resulting order **replaces** the
  prior sequencing in `task_plan.md`.
- **Cost guard:** headless runs respect the free-tier daily limits. A 429 or
  a missing model is a recorded skip in the report, never a crash; fall back
  to supervised dispatch.
- **Issue disposition:** critics propose keep / close-superseded / needs-work
  per open issue with evidence (in-flight PR, landed commit, or stream gap),
  flag issues superseded by in-flight or landed work (duplicate-work risk),
  and flag expected features no current stream covers (lost-work risk).

Every reprioritization brief and report carries `harness_rev` (short sha over
`unix/home/{.agents,.claude,.codex,.gemini,.config/mise/assets}` plus
`opencode --version` and `egm_rev`), requires a `Research checked:` line, and
instructs `[V]`/`[S]`/`[U]` tagging. `sweep:check` fails a
`reprioritize-*.md` review missing the stamp or the research line.

## Review self-improvement loop

Bot and OpenAI reviews caught real issues our local reviews missed. Close the
loop instead of thanking the bot.

- **Calibration.** Every bot/OpenAI finding dispositioned at merge is
  classified in `docs/shipping/review-calibration.md` as
  `real-missed-by-local`, `false-positive`, `already-known` or
  `local-only-catch`. Recurring missed classes graduate to a checklist item in
  this skill, then to a deterministic gate on the 5-tier ladder
  (`hk.pkl` -> `mise doctor project` -> hook -> skill -> rule), and the
  catch rate is reviewed at each sweep retro.
- **Adversarial checklist classes** (each backed by a calibration row):
  - **Absence is not evidence:** a missing label, field or key must not pass a
    filter. Require a positive match on the expected value, and fail closed on
    unknown.
  - **TOCTOU / symbolic refs:** pin full SHAs, and make the reviewer consume
    the saved scanned artifact, not a re-read of a moving target.
  - **Ambient-env dependence:** `NO_PROXY`-class environment leaks into tests
    and gates; scrub with `env -u NO_PROXY -u no_proxy` and assert the gate's
    inputs.
  - **Label/identity matching across spaces and directories:** match whole
    identities (space, directory, name), never a substring that another space
    can also satisfy.
  - **Executed-probe requirement:** the reviewer runs the tests or probes, not
    only reads them; a claim that a command passes needs its output.
  - **Caller census:** grep every call site of a changed function before
    judging the change; one fixed caller does not prove the others.
- **Context-free final review.** The ship-gate review of the FINAL head is a
  full-diff review with NO framing such as "previous rounds passed" or
  "only review the fix". Intermediate fix-scoped rounds are allowed; the
  final round is never scoped (anti-anchoring).
- Route order and fallbacks are unchanged by this loop.

## Retro and learn close-out

After the PRs land:

1. Write the retro in `.planning/<PLAN_ID>/` (what changed, what was missed,
   calibration rows).
2. Record the review (provenance is required by the ledger — pass
   `--transcript-step <step>` or `--plan-error-ref <ref>`):
   `mise run learn:record-review --plan-key <plan_path> --plan-sha256 <sha256> --outcome <outcome> --survivor-count <n> --transcript-step <step>`.
3. File surviving proposals with
   `mise run learn:propose --dedup-key <key> --title <title> --summary <summary> --target-path <path> --tier <tier> --retention-class <class> --transcript-step <step>`
   (provenance via `--transcript-step` or `--plan-error-ref`); a repeat issue
   escalates the 5-tier ladder.
4. `mise run learn:heal --check` must be clean before the plan closes.
5. Skills and rules are updated **only** through proposals plus owner
   approval. A sweep never edits a skill or rule silently.

## Proposed review-standards.md additions (owner approval via PR)

Draft only. `~/.agents/review-standards.md` is not edited by this skill;
landing these needs owner approval. They reference the calibration rows in
`docs/shipping/review-calibration.md`.

### Absence is not evidence

A filter that accepts a missing label, field or key is a bug: require a
positive match on the expected value and fail closed on unknown.

### Symbolic references are pinned and consumed once

Pin full SHAs and let the reviewer consume the saved scanned artifact; never
re-resolve a moving reference between scan and use.

### Gates declare their ambient environment

A gate that depends on `NO_PROXY`, `PATH` or another ambient variable scrubs
it explicitly (`env -u ...`) or asserts it; otherwise a leak decides the
result. (proposal `gate-env-scrub-ambient-proxy`.)

### Identities match whole, across spaces and directories

Match a label with its space and directory, never as a substring that another
identity can satisfy.

### The reviewer executes the probe

A review claim that a test or command passes includes its executed output;
reading the code is not running it.

### Census the callers

Before judging a change to a function, grep every call site and say which
ones the diff fixes and which it leaves.
