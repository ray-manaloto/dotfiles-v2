# Herdr PR/issue phase dashboard

Two managed Herdr mods, source of truth in this repo under
`unix/home/.config/herdr-app/mods/` (the disk-stats/env-stats pattern),
rendered to the live `~/.config/herdr-app/mods/` dirs by the
`[dotfile_groups.herdr-pr-flow]` and `[dotfile_groups.herdr-usage-limits]`
copy groups in `unix/home/.config/mise/config.macos.toml`. The groups
exclude `gpui-kit.d.ts`/`jsconfig.json`: `herdr-app check` regenerates
them in the live dir, so rendering them would ship an 830 KB stale copy.

Adopted from the proven live copies (pr-flow for the PR/issue board,
usage-limits for quota display). The sibling `credits-stats` mod
(`wt/credits-statusline`) is untouched and keeps its own tab; the
usage-limits credits provider below reads the same collector cache file.

To land the managed copies on a live Mac host, sync normally
(`mise dot apply` / host sync renders the groups); this change never
edits the live `~/.config/herdr-app` from the repo side.

## pr-flow tabs

One snapshot shell per refresh (5 s timer, hidden/paused guards) feeds
five tabs (`1`-`5` keys, j/k + Enter, r refresh, p pause, Esc leaves):

- **Board** — tickets grouped Active/Idle/Open/Done with progress bars.
- **Phase** — one virtualized row per ticket (`v_virtual_list` +
  `Scrollbar.vertical`, selection via `on_item_click`): slug, PLAN_ID,
  current checklist phase with glyph+word state, agent matched by cwd,
  PR number+state, done/total progress bar.
- **Detail** — selected ticket: phases/items, PLAN_ID, PR state, and an
  "open terminal" drill-down (`terminal.open {folder, place: "right"}`).
- **Metrics** — phase counts, checklist rate, agents.
- **Activity** — recent commits on the watched repo.

Palette commands (`pr-flow.refresh|pause|active_only|metrics|phase`)
arrive via `nextCommand()`; view state (tab, selection, pause, filter)
persists in per-mod localStorage through the tolerant helpers in
`snapshot.js`.

### Data sources (one `exec` per refresh, `##SECTION` delimited)

| Section | Source |
|---|---|
| `##AGENTS` | `hc ls --json` (address, agent, cwd, state, where) |
| `##WT_<REPO>` | `git worktree list --porcelain` per watched repo |
| `##PR_<REPO>` | `gh pr list --state all --limit 50 --json number,title,headRefName,state,isDraft` per repo |
| `##LOG` | `git log --oneline -12` on the first repo |
| `##PLAN_<REPO>` | `.planning/*/task_plan.md` modified in the last 3 days, every line `\| `-prefixed |

Watched repos are home-relative (`opencode`, `dotfiles-v2` under
`~/dev/github/ray-manaloto/`), never literal home paths.

Plans merge with worktrees, and PRs with tickets, by *distinctive* slug
overlap (`snapshot.js:distinctiveSlugOverlap`): full-slug containment,
or at least two shared non-generic words, or one shared word of 7+
characters. Generic words (`task`, `plan`, `herdr`, `phase`, `wt`,
`feat`, …) never merge on their own, so two plans differing only after
generic words (…-herdr-task-alpha vs …-herdr-task-beta) stay separate.
The PLAN_ID itself is the `.planning/<PLAN_ID>` path component — never
the `task_plan.md` file name. PRs try exact head-branch match first.
Agents match by `hc ls` cwd prefix.

Checklist parsing (`snapshot.js:parsePlanDocument`) accepts both
dialects: classic PWF (`### Phase N: Name`, `- [x]`, `**Status:**`) and
the PR-checklist template from `tasks/checklist/pr`
(`## PR checklist`, `### Pre-work|Work|Pre-ship|Ship|Merge-land|Post|
Continuous`, `- [ ] \`ID\` text — status: pending|done|n-a`). Inline
`status:` is authoritative over the checkbox (the template emits `x`
for both done and n-a); phase status derives from items when no
explicit `**Status:**` line exists. Progress = done-or-n-a / total.

## usage-limits credits provider

`providers/credits.js` adds an **AI Credits** section beside the quota
providers. It reads only the collector cache
(`helpers/credits-cache.sh` cats
`${XDG_STATE_HOME:-~/.local/state}/dotfiles-v2/credits/cache.json`,
the same file `mise run credits:statusline --json` renders and the
credits-stats mod displays); it never probes CLIs or the network.

`lib/credits.js` (pure, node-testable) accepts both the
`credits-cache/v1` cache shape and the statusline `--json` shape.
Percent-computable sources (unit `%`, or value/cap) become windows;
failed probes and uncapped balances (USD remaining, CCU) never become
fake bars — they surface as the group's one-line notice
(`! credits unreadable: …`, `N uncapped (no bar): …`, stale-cache age).

Burn-down reuses the shared samples mechanism in `lib/format.js`,
including its 120 s freshness ceiling: credits windows have no
reset/duration for pace projection, so recent samples are the only
rate source, and the provider fetches every 60 s (`fetchEveryS`) to
stay inside the ceiling, where the default 300 s cadence would age
out. The minimum sample span (30 s in `format.js`) sits well below
that 60 s cadence, so ±jitter between the first two fetches cannot
drop the projection for a refresh. `observedAt` is read time; the
cache's own `generated_at` drives the stale notice (15 min ceiling,
matching `STALE_AFTER_S`).

Visibility is the `showCredits` pref with the established precedence —
saved pref > layout option `show_credits` > layout props > default
true — toggled sparsely (`toggleShowCredits` persists only that key,
so layout options keep applying to everything else). Switches: the
Settings provider row, the `usage-limits.credits` palette command, or
the layout option below.

### Layout option (manual, live layout only) [U]

The `main-stats` layout is live-machine state, not adopted here. To
expose the toggle in Settings > Look, add to its `options`:

```json
"show_credits": {
  "type": "switch",
  "label": "AI Credits section",
  "default": true
}
```

Shape follows the existing `show_bars` option in that layout. Until
then the section simply defaults to shown. Verify with
`herdr-app status` (no layout error) after editing.

## Verification

Deterministic (run from the repo root):

```bash
node unix/home/.config/herdr-app/mods/pr-flow/selftest.mjs
node unix/home/.config/herdr-app/mods/usage-limits/selftest.mjs
python3 -m pytest tests/test_herdr_phase_dashboard.py -q
```

- pr-flow selftest builds a real fixture git repo (worktree + plan
  files), runs the **exact** snapshot shell via the herdr-free
  `snapshot.js` builder, and asserts the sections (including the
  forged-`##LOG` plan line staying plan content), the Phase/PR
  parsers against both checklist dialects, persisted-view helpers
  against fake/throwing storage, palette/focusable pins, and the
  anti-pattern scan. It ends with `herdr-app check` on a **scratch
  copy** (see gotchas).
- usage-limits selftest is pure-function (`lib/credits.js`, prefs
  precedence/sparse patches, burn-down freshness ceiling) plus static
  pins for render-only surfaces, across every JS source.
- Manual [U]: `herdr-app shot` of the Phase tab and the usage panel
  after a live sync (rows have no handlers, so only a real render
  proves layout/tooltips), and keyboard walk (1-5, j/k, Enter, Esc)
  in a watched tab.

## Gotchas (learned from the live mods)

- **Own cx, always.** Handlers use their callback's `(event, cx)`;
  retaining the render `cx` silently breaks clicks. Every click
  target needs a nearby `.id()`.
- **Stable ids beat positions.** Sections are labelled
  (`##PR_OPENCODE`), never positional; a missing section degrades to
  empty instead of shifting every later field.
- **Trailing newline before sections.** A command whose output lacks
  a final newline glues the next `##HEADER` (or the next `@@ <path>`
  plan marker) to its last line and merges sections/plans silently.
  Emit a guard newline (`printf '\n'`) after every variable-output
  command — worktree list, each plan's `sed`, and the `gh` JSON.
- **Prefix/strip user text.** Plan lines are emitted `| `-prefixed so
  plan content can never forge a `##SECTION` header or an `@@` plan
  marker; the parser strips exactly that prefix.
- **Virtual-list rows have no handlers.** `v_virtual_list` renderers
  throw on `on_click` inside rows: selection is `on_item_click(key)`
  on the list, and `Scrollbar.vertical(id)` must pair by name in a
  definite-height (`flex_1 min_h(0) relative`) wrapper.
  `Scrollbar`/`v_virtual_list` import from `gpui-base`, not
  `gpui-kit` (`herdr-app check` rejects the wrong module).
- **Realpath fixtures.** macOS `/var` is a symlink; `git worktree
  list` prints resolved paths. Fixture assertions compare against
  `realpathSync(repo)`, not the tmpdir path as written.
- **`herdr-app check` writes into the mod dir** (`gpui-kit.d.ts`,
  `jsconfig.json`). Always check a scratch copy under `~/dev/tmp`;
  never the repo tree (which would dirty it with an 830 KB generated
  file) and never the live `~/.config/herdr-app` from a repo task.
- **No JS timers for animation.** Native `transition`/`frames`/`loop`
  only; `cx.timer` is for refresh cadence, paused while hidden.
- **Never fake a reading.** A failed `gh` emits an explicit
  `__PR_UNAVAILABLE__` sentinel: the last good PR list per repo is
  kept and the ticker marks the state stale, instead of replacing it
  with an empty "no PR" reading. A failed whole-snapshot `exec`
  likewise keeps the last good snapshot, marked stale — mirrors the
  disk-stats "Reading unavailable" rule.
