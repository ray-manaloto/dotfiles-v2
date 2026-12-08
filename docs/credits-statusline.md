# AI-credits statusline

Every harness shows the same compact AI-credit segments (`api $37/$50 · colab
1,800CCU · ~anthropic-bal $122`) from one locally collected cache. The display
this replaces was the `env:board` API-credit lane (Herdr realtime-stats plus the
env-board-controls GPUI widget): its browser-only Anthropic balance refresh
paused on 2026-11-27 (last read $122.36) and the tab has been empty since. This
system keeps that carried balance visible — marked stale — next to every source
a CLI can read without a browser.

## Architecture

```text
collector ──► cache (0600 JSON) ──► renderer ──► Claude / agy pointers
   ▲                                    │
   └── pitchfork cron, every 10 min     ├──► OpenCode TUI plugin (direct read)
                                        └──► Herdr credits-stats mod (direct read)
```

- **Collector** (`mise run credits:collect`, `tasks/py/credits_collect.py`)
  folds the local API ledger (`$XDG_STATE_HOME/dotfiles-v2/api-ledger/<pool>.jsonl`
  settled + open reservations for the current month) against
  `unix/home/.config/mise/assets/api/caps.toml`, probes `colab usage`,
  `modal billing summary`, `gcloud billing budgets list` and `gh api` billing
  with an 8-second bound and stdin closed (an interactive auth prompt can never
  hang it), and reads the harness usage caches (`claude-usage.json`,
  `herdr-usage-limits/antigravity.json`). A failed probe becomes a row with
  `error` set; the collector still exits 0. It uses **zero agent tokens**: no
  model runs, no Chrome opens, nothing is sent anywhere.
- **Cache** (`$XDG_STATE_HOME/dotfiles-v2/credits/cache.json`, mode 0600,
  written atomically) is the only contract between collector and renderers:
  `credits-cache/v1` per `schemas/credits_cache.schema.json` —
  `{schema, generated_at, sources: [{id, kind, label, value, cap, unit, stale,
  read_at, error}]}`. The one browser-only balance (Anthropic prepaid credits)
  is never fetched by the collector: it is carried forward from the previous
  cache (seeded first time from the legacy env-board `balance-cache.json`) with
  `stale: true` and its original `read_at`, until the next manual
  `mise run api:balance` read.
- **Renderer** (`mise run credits:statusline`, `tasks/py/credits_statusline.py`)
  reads only the cache — no network, no locks, no subprocesses — and prints one
  compact line in ~30 ms. Stale rows get a `~` prefix; a cache older than
  15 minutes gains a `(~Nm)` age suffix; failed probes render `label !`.
  `--width N` drops trailing segments until the final line (age suffix
  included) fits; `--json` emits the segments plus sources for programmatic
  adapters, pinned by `schemas/credits_statusline.schema.json`
  (`CreditsStatuslineResult`, generated model via `mise run py:codegen`).
  Stdin is never read, so a harness payload piped (or left unread) cannot
  block it. The deployed wrapper requires the checkout's locked `.venv`
  python (≥ 3.14) and errors loudly on stderr when none is found; harness
  callers guard with `&&` and drop stderr, so they still see no segment.
- **Cron**: pitchfork daemon `credits-collect` in
  `unix/home/.config/pitchfork/config.toml` runs `mise run credits:collect`
  every 10 minutes (see `docs/mise-services.md`).

## Privacy

The cache holds only numbers, short labels and timestamps. Probes run the
owner's own already-authenticated CLIs; their output is parsed locally and
errors are truncated to one line. Environment variables are never echoed into
the cache, no cookie or token leaves its CLI's own config, and the browser-only
balance is read only by the pre-existing manual `api:balance` task inside the
owner's signed-in Chrome.

## Per-harness adapters

| Harness | Adapter | Status |
|---|---|---|
| Claude Code | `statusline.sh` prints a second line from the deployed `~/.local/bin/credits-statusline` wrapper (`--width $COLUMNS`, default 120); no cache or helper renders nothing | live-ready, tested (`tests/test_credits_statusline.py`) |
| agy | `agy-statusline` folds the first 4 segments into its single existing jq call (`--rawfile` on the cache) — zero extra subprocesses, preserving its <25 ms budget | live-ready, tested |
| OpenCode | TUI plugin `unix/home/.config/opencode/plugins/credits-status` registers the `prompt.footer.status` slot and reads the cache JSON directly (the V2 plugin API documents no shell execution for slots); as a TUI-only package it is registered in `~/.config/opencode/cli.json`, not `opencode.json`; recorded in `assets/mcp-policy.json` | formatter tested; **live slot wiring [U]** — verify in a running TUI (below) |
| Codex | none possible: Codex statusline segments are built-in enums only, with no custom command hook | docs only, by design |
| Herdr | `credits-stats` GPUI mod (`unix/home/.config/herdr-app/mods/credits-stats`, palette `tab.new` "AI Credits") polls the cache every 10 s, following the env-board-controls pattern; deployed by the `herdr-credits-stats` dotfile group in `config.macos.toml` | code-complete; live render is a manual check (below) |

Manual checks for the two `[U]` rows, after `mise dot apply`:

- OpenCode: start `opencode`, confirm the credits text appears in the prompt
  footer and no plugin error shows (`/plugins` or the plugin list). If the
  `./plugins/credits-status` entry in `~/.config/opencode/cli.json` is
  rejected, remove that entry and the slot stays empty — everything else is
  unaffected.
- Herdr: open the `AI Credits` palette entry and confirm one row per cache
  source, `~` on the carried Anthropic balance, and probe errors under their
  rows.

## Adding a source

1. Add a `*_source()` probe (or cache reader) in `tasks/py/credits_collect.py`
   returning one `_row(...)`; wrap CLI probes in `_probe_row` so failures are
   rows, and bound every probe (`CREDITS_CLI_TIMEOUT`, default 8 s).
2. Append it in `collect()` in display order. New source kinds join the
   `CreditsSourceKind` enum in `schemas/credits_cache.schema.json`; run
   `mise run py:codegen` to refresh the generated model.
3. The renderer needs no change for `USD`, `%`, `CCU` or counted units (the
   generic `value unit/cap` form covers the rest). Add a fake-CLI fixture test
   in `tests/test_credits_collect.py` — seeded fake secrets are built from
   concatenated pieces so betterleaks passes without an allowlist entry.

## Deferred

- Generated models type `value`/`cap` as `StrictFloat`, which rejects
  integer JSON numbers the schemas allow (`number`). Nothing imports the
  generated cache/statusline models for validation today (the collector
  validates via `schemas/credits_cache.schema.json` in tests, and the
  contract test validates `--json` output against
  `schemas/credits_statusline.schema.json` plus the generated model on a
  float-valued fixture), so this datamodel-codegen artifact is documented
  rather than hand-patched in generated files. Revisit if a future
  validator imports the models: prefer relaxing strictness in the codegen
  config over editing generated output.

## Checks

- `tests/test_credits_collect.py` — fake CLIs, ledger fold, carry-forward,
  timeouts, schema validation, 0600 mode, secret-free cache.
- `tests/test_credits_statusline.py` — segments, stale/age marking, width,
  JSON mode, Claude + agy adapter wiring.
- `tests/test_credits_opencode_plugin.py` — plugin formatter parity via node.
- `tests/test_credits_herdr_mod.py` — mod manifest/deploy contract.
- `mise doctor project` runs the `pitchfork-config` check over the cron entry.
