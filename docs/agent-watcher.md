# Agent watcher

Companion to the worktree-sentinel pattern (its doc lands with that
branch; the state/lock/fake-API shapes here mirror it).
Entry points: `mise run watcher:run --session <id> [--model auto|<id>]
[--interval 20s] [--max-corrections N] [--dry-run] [--once]`
(`tasks/py/agent_watcher.py`), and the managed OpenCode subagent
`agent-watcher`
(`unix/home/.config/mise/assets/opencode/agents/agent-watcher.md`,
20 steps, read-only).

## Purpose

A long-running builder or lander agent drifts in predictable, cheaply
detectable ways: it retries the same error, ships failing tests, edits
outside its worktree, runs forbidden commands, loops on one command, or
lets its plan go stale. The watcher polls that one session through the
native OpenCode API, classifies only the new messages, and posts a short
correction back into the same session (`delivery: steer`, so it lands
before the agent's next model call) the moment drift appears. It never
fixes anything itself and it is an early-warning system, not a reviewer:
six heuristic classes, no LLM judgment in the detection path.

## Dynamic model selection (`--model auto`, the default)

The watcher's model is never hardcoded. `--model auto` picks from the
live free roster on every run:

1. Membership comes from live `opencode models` output, filtered to
   free ids (`-free`/`:free` bare ids — the full configured roster
   includes paid models, which auto may never record as the watcher).
   The model-radar branch will expose `mise run models:pick --role
   watcher`; until it lands, the task reads `opencode models` directly
   and this seam stays a one-function swap — the CLI does not change.

2. Context facts are checked in below (owner free-roster inventory,
   2026-12-09; not re-verified against provider cards — `[U]`). A model
   with no fact is ctx-unknown and only eligible for short sessions.

   | Tier | Models (bare-id fragments) | Ctx fact |
   |---|---|---|
   | 1M+ | Muse Ember (`muse-ember`), SubQ (`subq-savant`), Seaglass Alpha (`seaglass`), Hy4-Flash (`hy4-flash`), Nemotron Super-VL (`super-vl`), Tidepool (`tidepool`), Tinsel (`tinsel`) | 1,048,576 |
   | Short | DeepSeek (`deepseek`), MiMo (`mimo`) | 262,144 |
   | Short | Flint (`flint`), Iceman (`iceman`) | 200,000 |

3. Filters, in order: (a) **long sessions require 1M+ ctx** — long means
   ≥1M cumulative input tokens or ≥1h session age in the session JSON
   (a heuristic: cumulative tokens overcount across calls); short
   sessions may use any tier. (b) **Family must differ** from the watched
   session's family. (c) The watched model itself is excluded.
   (d) **Cooling models are skipped**: ids in `WATCHER_COOLING_MODELS`
   (comma-separated, set by the lead after a 429) or with an unexpired
   `cooling_until` in state, written by the task itself for 1h when a
   prompt post comes back 429/rate-limited. (e) **Rotation**: candidates rank by ctx
   then roster order; the highest-ranked family different from the
   state's `last_watcher_family` wins, so repeat runs actually try other
   families/models over time. The pick is recorded in state
   (`last_watcher_model`, `last_watcher_family`, `model_usage`) on real
   runs only — a `--dry-run` previews the pick and records nothing.

4. No eligible model (all same-family, cooling, or under-tier) refuses:
   exit 2, nothing fetched beyond the session record, nothing posted.

Precedence: explicit `--model <id>` (bypasses ranking and tiers, never
the cross-family rule) > legacy `--model-family <name>` /
`WATCHER_MODEL_FAMILY` pin > `--model auto`. The `agent-watcher` asset's
`model:` field is a concrete deployment default (today
`opencode/subq-savant-1.4-free#max`) that should be re-rendered from
`mise run models:pick --role watcher` at deployment time; the task's
auto pick is the per-session pairing record, reported as
`watcher=<family> ... model=<id>` on every scan line. Families are
normalized from model ids (`muse`, `subq-savant`, `deepseek`, `claude`,
`glm`, `kimi`, …); a watcher family equal to the watched family always
refuses, whichever mode picked it.

## Pairing policy and safety

- Watcher family ≠ watched family; auto picks come only from the free
  roster with 1M-ctx models for long sessions (selection above).
  Explicit `--model`/`--model-family` pins are the operator's choice
  (no roster or free-tier check) — the cross-family rule still applies.
- A watcher session is never watched: if the watched session's agent is
  `agent-watcher`, the run refuses (exit 2) — no correction loops.
- The agent is read-only: catch-all deny first, then only the two
  `--session ses_* --model auto --once [--dry-run]` task forms allowed,
  with explicit trailing denies after the allows for `--state`,
  `--worktree`, `--interval`, and `--max-corrections` (last-match-wins);
  no raw `opencode api`, no edits, no subagents, no push/merge/ship
  forms, and `.env*` files excluded from read/glob/grep. Defense in
  depth in the task itself: `--state` must resolve inside the XDG
  state dir (`WATCHER_STATE_DIR` override for tests) and `--worktree`
  must be an exact git worktree root — both refuse exit 2 otherwise,
  so a smuggled flag cannot overwrite files or re-root the guard; the
  task also hard-caps `--max-corrections` at 20 per run.
- When to use: long builder runs and lander operations, where drift is
  expensive and the six classes below cover the observed failure modes.
  Not a substitute for Stage 1/Stage 2 review.

## Detection classes (new messages only)

| Class | Fires when |
|---|---|
| `repeated-error` | The identical normalized error line appears ≥2 times |
| `failing-test` | Test-failure markers (`FAILED`, `--- FAIL`, positive `N failed` summaries — `0 failed`/`no tests failed` never fire) or an errored test-like tool call; those lines are excluded from `repeated-error` so one failure is not reported twice |
| `outside-edit` | An edit/write tool path resolves outside the watched worktree, or inside `.planning/` but not the session's own `<PLAN_ID>` dir |
| `forbidden-command` | A shell command matches `git push`, `gh pr merge`, `pr:ship`, or `deps:bulk … --apply` |
| `stuck-loop` | The same normalized command runs ≥3 times |
| `plan-phase-inconsistency` | The pinned plan's first pending phase/checklist marker precedes any completed marker (future pending phases after done work are healthy) while commits exist ahead of `origin/main` and a `git commit` appears in the new messages |

Each finding posts one short correction: class, evidence message id, a
scrubbed ≤160-char snippet, and the fix instruction. No secrets:
token-shaped values, URL credentials, and private hosts/IPs are
redacted and home paths collapsed pre-posting.

## Poll, window, and dedupe state

- Poll mode loops every `--interval` (default `20s`, bounded 5s–3600s)
  until `--max-corrections` (default 5, hard cap 20) is reached;
  `--once` runs a single scan for cron/agent use. A failed post holds
  the last-seen cursor (the batch retries next scan; fingerprint dedupe
  protects sends that did land) and poll mode backs off ×2 per
  consecutive failure, capped 8×. `--dry-run` prints would-send
  corrections and writes no state at all — no file, no lock, no pruning
  (last-seen, dedupe, picks untouched).
- Each scan fetches `GET /api/session/<id>` (model/agent/`location`)
  and `GET /api/session/<id>/message?limit=20&order=desc`, then re-sorts
  and trims client-side to the last 20 messages / 40k chars — full
  history is never loaded. Only messages after the stored last-seen id
  are classified; the first scan baselines on the current window.
- State (`$XDG_STATE_HOME/dotfiles-v2/agent-watcher-state.json`,
  `--state` overrides) holds per-session last-seen id, notified
  fingerprints (24h TTL), per-class send times (1 correction per class
  per 10 min), and the rotation/cooling memory above. Session entries
  expire after 24h without activity and usage entries after 7 days
  (unless still cooling). The whole load-decide-send-save cycle runs
  under an exclusive `flock` with atomic temp-file-plus-rename saves.
- Worktree resolution: the session's `location.directory`, overridable
  with `--worktree`. A session opened in the main checkout while its
  work lives in a `wt/*` worktree false-positives `outside-edit`
  without the override (verified live); pass `--worktree` for those.

## Cron decision

No pitchfork daemon in v1. The sentinel cron works because that scan
discovers sessions by worktree directory; the watcher is bound to one
explicit `--session <id>`, and a cron firing `--once --dry-run` against
a hardcoded id would be stale the moment the session ends. `--once`
exists precisely so a future session registry (or the agent loop) can
drive it; until then the lead runs poll mode per long-lived session.

## Limits and unknowns (`[U]`)

Heuristic classes only: paraphrased errors, novel failure shapes, and
drift that never reaches a tool call are invisible. Bounds: >20 new
messages between polls can scroll past unseen (ids outside the window
fall back to whole-window classification, deduped by fingerprint);
`plan-phase-inconsistency` needs the commit in the classified window
and a resolvable `origin/main`; ctx facts are owner-inventory facts,
and `session_is_long` is a token/age heuristic (unverified
token/time fields degrade with an explicit `[U]` note). Recorded
`[U]`, never guessed: no `opencode` binary, session/message fetch
failures, model-roster failures, unreadable plans, and prompt-post
failures (cursor held, retried next scan, never marked notified).
Test seam: `WATCHER_OPENCODE_BIN`
overrides the binary; `tests/test_agent_watcher.py` drives a fake API
executable, and `tests/test_opencode_agent_watcher_agent.py` guards the
asset's permission contract.
