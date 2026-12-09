# @ray-manaloto/opencode-picker

Headless picker core for OpenCode: a general palette library with fuzzy
matching, domain rankers, async providers, a list reducer, a keymap catalog,
and recents persistence. TUI-first, renderer-agnostic: the core has no
terminal, DOM, or host imports, so the same logic drives the OpenCode TUI
plugin, a future web renderer, or plain scripts.

## Architecture

```text
providers ──► reducer (query → filtered → ranked → sectioned → selection)
              ▲            │
   matcher ───┘            ├──► renderer (dialog, list, JSON, ...)
   rankers ─=end──▸        │
   keymap catalog          └──► recents (XDG JSON, atomic writes)
```

- **Providers** (`src/providers/`): async `items(query)` sources — models,
  sessions, files. Each returns `Row[]` (`id`, `title`, `category`,
  `searchText`, `data`). Providers never reject on source failure: they
  return a disabled `providerErrorRow` so one dead source cannot blank a
  palette that mixes providers.
- **Matcher** (`src/matcher.ts`): `Matcher` adapter over
  [fuzzysort](https://github.com/farzher/fuzzysort) 4.0.2 (MIT), with a
  subsequence fallback when fuzzysort is not installed. `searchRows` applies
  dialog-select weighting (title 2x + category + searchText) and the 0.7
  threshold scale.
- **Rankers** (`src/rankers.ts`): pure comparators — model
  cost-per-intelligence with free-tier first, session recency, file
  frecency, command usage. Lexicographic and explainable; fuzzy score is the
  tiebreak while searching.
- **Sections** (`src/sections.ts`): empty query shows curated
  Suggested/Favorites/Recent/Free sections, then provider groups; searching
  flattens.
- **Reducer** (`src/reducer.ts`): list-machine style pure transitions plus
  effects (`load`, `cancel.load`, `notify.filter`, `select`), epoch-guarded
  async loads, and `createPickerSession`, a minimal headless driver.
- **Keymap** (`src/keymap.ts`): host-agnostic command catalog
  (`id`/`title`/`group`/`keys`/`searchText`/`palette: true`) mirroring the
  OpenCode/@opentui keymap shape.
- **Recents** (`src/recents.ts`): per-provider recent ids + usage counts in
  XDG JSON (`$XDG_STATE_HOME/opencode-picker/recents.json`, else
  `~/.local/state/...`), written atomically (temp file + rename).

## Quick start (headless)

```ts
import {
  createPickerSession,
  createModelsProvider,
  getDefaultMatcher,
  mergePickerConfig,
  modelComparator,
} from "@ray-manaloto/opencode-picker";

const config = mergePickerConfig();
const session = createPickerSession(createModelsProvider({}), {
  matcher: await getDefaultMatcher(),
  threshold: config.threshold,
  fieldWeights: config.fieldWeights,
  rank: modelComparator(config.modelWeights),
});
await session.settle();
console.log(session.state.flat.map((row) => row.title));
session.dispatch({ type: "query.change", value: "sonnet" });
await session.settle();
console.log(session.state.flat[0]?.title);
```

## Add a provider

```ts
import type { Provider, Row } from "@ray-manaloto/opencode-picker";

export function createPullRequestsProvider(/* inject runner/client */): Provider<unknown> {
  return {
    id: "pull-requests",
    title: "Pull requests",
    async items(query) {
      return [{ id: "pr:123", title: "#123 Fix picker", category: "Pull requests", data: { number: 123 } }];
    },
  };
}
```

Register the id in `config.providers` order. Rows need stable ids (used for
recents and favorites); put domain fields in `data`.

## Add a ranker

A ranker is a `RowComparator<TData>` — a pure `(a, b) => number` over rows.
Apply it before search so fuzzy ties keep domain order, or let the reducer
apply it to the empty-query order:

```ts
import { applyRank, type RowComparator } from "@ray-manaloto/opencode-picker";

const byStars: RowComparator<{ stars?: number }> = (a, b) =>
  (b.data.stars ?? 0) - (a.data.stars ?? 0);
const sorted = applyRank(rows, byStars);
```

## Add a matcher backend

Implement `Matcher` (`score(query, text) => { score01, positions } | null`)
and pass it to the session config. Keep `score01` on the 0..1 per-field scale;
`searchRows` owns weighting and thresholding.

## Configuration

`mergePickerConfig(partial)` over `DEFAULT_PICKER_CONFIG`: `threshold` (0.7,
weighted-sum scale), `fieldWeights` (title 2 / category 1 / searchText 1),
`focusRestoreMs` (10), `loadTimeoutMs` (15000), `recentsLimitPerProvider`
(25), `providers` (`["models", "sessions", "files"]`), `modelWeights`,
`sectionOrder`. The OpenCode plugin reads an optional
`~/.config/opencode/opencode-picker.json` with the same shape.

## Scripts

- `npm test` — `node --test tests/` (pure; no terminal, no network).
- `npm run typecheck` — `tsc --noEmit`.
- `npm run build` — emit `dist/` with declarations.

## Extraction

This package is developed inside the dotfiles-v2 monorepo worktree at
`packages/opencode-picker/`. Extraction to `ray-manaloto/opencode-picker` is
mechanical: copy this directory to a new repo, keep the thin OpenCode TUI
plugin in dotfiles-v2, and point its import at the published package.

## Roadmap (v2)

- Pull-request provider (`gh pr list`).
- Web renderer over the same reducer/session API.
- Multi-select (`toggle`/`range` modes).
- Preview pane via `dialog.show` + `Select`/`Input`/`ScrollBox` in the TUI
  plugin (the plugin `dialog.select` API has no preview slot).
- Custom fuzzy backends (uFuzzy out-of-order, fzf-for-js fidelity).
