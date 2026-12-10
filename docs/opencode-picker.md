# OpenCode picker

A general palette for OpenCode (models, sessions, files, and commands),
built on the standalone
[`@ray-manaloto/opencode-picker`](https://github.com/ray-manaloto/opencode-utils/tree/main/packages/opencode-picker)
package. This repo carries only the thin TUI renderer; all picker logic
(matcher, rankers, providers, reducer, keymap catalog, recents) lives in the
package, which has zero dotfiles-specific imports.

The package was extracted from this repo to `ray-manaloto/opencode-utils`
(`packages/opencode-picker`, verified byte-identical). Until it is published
to npm, the plugin imports it by path from the sibling `opencode-utils`
checkout; once published, that import becomes the bare specifier
`@ray-manaloto/opencode-picker`.

## Architecture

```text
headless core (opencode-utils packages/opencode-picker/src/)
  types · config · matcher (fuzzysort adapter)
  rankers (model/session/file/command) · sections · reducer · keymap · recents
        ▲                                   │
providers (models, sessions, files)         ▼
        └──────────────► TUI renderer (unix/home/.config/opencode/plugins/opencode-picker/tui.ts)
                         keymap.layer registration · dialog.select · search · focus-restore
```

- **Headless core** — pure TypeScript in `opencode-utils`
  `packages/opencode-picker/src/`:
  provider interface (`items(query)`), `Matcher` adapter (fuzzysort 4.0.2
  default, subsequence fallback), domain rankers, sections
  (Suggested/Favorites/Recent/Free/provider), the list reducer, the keymap
  catalog, and the recents store.
- **Providers** — `models` (host client ids → `opencode models` lines →
  optional roster facts), `sessions` (host cache → `opencode api get
  /api/session`), `files` (tolerant `git ls-files -z`). Each provider
  isolates its own failures as a disabled error row, and the renderer
  toasts an error state instead of opening an empty dialog. The
  pull-request provider is v2; see the package README roadmap.
- **TUI renderer** — `plugins/opencode-picker/tui.ts` registers a global
  keymap layer and renders through the plugin `dialog.select` API: empty
  query shows the curated Suggested view, searching is flat with the 0.7
  threshold and title-2x weighting, selections record recents and wait out
  the ~10 ms focus-restore before follow-up actions (sessions open via
  `ui.tabs.open`; models/files toast because the plugin API exposes no
  set-model or prompt-insert surface).

## Keybindings

| Keys | Command | Action |
|---|---|---|
| `ctrl+k` | `picker.open` | General palette (all enabled providers) |
| `ctrl+alt+m` | `picker.models` | Model picker (cost-per-intelligence) |
| `ctrl+alt+s` | `picker.sessions` | Session picker (recency) |
| `ctrl+alt+f` | `picker.files` | File picker (frecency) |

Navigation inside the dialog follows the built-in DialogSelect defaults:
`up`/`ctrl+p`, `down`/`ctrl+n`, page up/down, home/end, `return` to confirm,
`esc` to cancel. The full catalog (including navigation entries) is
`DEFAULT_KEYMAP` in the package's `src/keymap.ts` (opencode-utils); opener
commands are also `palette: true`, so they are reachable from the built-in
command palette (`ctrl+p`).

## Configuration and storage

- Optional user config: `~/.config/opencode/opencode-picker.json` (same
  shape as `PickerConfig`; missing file means defaults — threshold 0.7,
  title weight 2x, focus-restore 10 ms, providers models/sessions/files).
- Recents: `$XDG_STATE_HOME/opencode-picker/recents.json` (fallback
  `~/.local/state/opencode-picker/recents.json`), capped at 25 entries per
  provider, written atomically (temp file + rename).

## Registration

- `unix/home/.config/opencode/opencode.json`: `"./plugins/opencode-picker"`
  in `plugins` (the plugins directory is also auto-discovered).
- `unix/home/.config/mise/config.toml` `[dotfiles]`: the plugin files
  (`package.json`, `tui.ts`, `tui.test.ts`) with `main_checkout = true`; the
  package itself is imported by relative path through the deployed symlink
  realpath into the sibling `opencode-utils` checkout.
- `unix/home/.config/mise/assets/mcp-policy.json`: `keep` decision for the
  local `./plugins/opencode-picker` plugin entry.

## Tests

The picker suite (matcher adapter, rankers with fixtures, reducer
transitions, recents atomicity, provider parsers with fake runners, and a
plugin-load test written for the dotfiles layout that self-skips in
opencode-utils) moved with the package to `ray-manaloto/opencode-utils`; run
it there with `mise run picker:test` (and `mise run picker:check` to
type-check). This repo keeps the thin renderer's own headless load test at
`unix/home/.config/opencode/plugins/opencode-picker/tui.test.ts` (hk step
`opencode-picker-plugin`), which skips when the `opencode-utils` checkout is
absent.

## Deferred / open questions

- [U] Web renderer over the same reducer/session API.
- [U] Multi-select in the core and the TUI plugin.
- [U] PR provider (v2) and a `dialog.show` preview pane for model facts.
- [U] Model switching from the plugin once a set-model API exists.
