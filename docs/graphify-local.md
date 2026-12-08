# Local graphify index

`graphify` (PyPI `graphifyy`, pinned `0.9.128` as `pipx:graphifyy` in
`unix/home/.config/mise/config.toml`) builds a code graph from local AST
extraction only: `extract --code-only --no-cluster` needs no API key and no
network. Graph queries (`def`, `callers`, `callees`, `chain`, `importers`,
`tests`, `outline`, `affected`, `path`, `explain`, `query`, `god-nodes`,
`cycles`, `section`) then read `graph.json` directly, so lookups are instant
and offline. The full/LLM graphify modes (semantic extraction, clustering
labels, HTML/wiki exports, `watch`) are out of scope here; they need a
backend API key (see `graphify --help`).

## Commands

```sh
mise run graphify:index [--repo <path>] [--out <dir>]
mise run graphify:verify [--base <ref>] [--repo <path>] [--out <dir>] [--strict]
```

All flags below are verified against `graphify --help` (0.9.128):

- `graphify:index` runs `extract <repo> --code-only --no-cluster` and prints
  node/edge counts plus the artifact path. Default repo: git toplevel of the
  current directory (else the dotfiles-v2 root). Default output is in-repo
  (`<repo>/graphify-out/graph.json`); `--out <dir>` writes
  `<dir>/graphify-out/` instead (the verified `extract --out` flag).
- `graphify:verify` refreshes the index first (`graphify update` for in-repo
  graphs, incremental re-`extract` for `--out` graphs; both reuse the
  manifest and AST cache), then maps the diff vs `--base` (default `main`;
  working tree vs base) to symbols via `outline` and prints a ranked report
  (`MISSING-DEF`, then `NO-TEST` = has callers but no tests, then `OK`) with
  `def`/`callers`/`tests`/`affected`/`chain` evidence per touched symbol
  (queries use qualified `FILE:NAME`, bare name as fallback). Warn-only
  (exit 0) by default; `--strict` exits 1 on `MISSING-DEF` or `NO-TEST`
  lines. It never modifies tracked files.
- Direct queries against any built graph, e.g.
  `mise x pipx:graphifyy -- graphify def <symbol> --graph <path/to/graph.json>`.

dotfiles-v2 indexes in-repo (`graphify-out/`). Refresh is on demand:
re-running `index`/`verify` re-extracts incrementally (unchanged files come
from the AST cache; probed 100% cache hit in ~0.3s on a small repo). No
watcher daemon runs, so between runs the graph can be stale, but `verify`
always refreshes before diffing.

Known gap: graphify 0.9.128 has no Pkl or CMake extractor — `hk.pkl`,
`helpers.pkl` and CMake files are skipped during extraction (probed on
hk-config). Read those files directly; revisit when upstream adds support.

## Pending lead decisions (research sweep running)

Do not assume these; the full setup follows the sweep's decisions:

- `--out` (state dir) vs in-repo `graphify-out/` for non-dotfiles repos, and
  the cross-repo indexing approach generally. (Probe artifacts from pre-sweep
  runs may exist under `~/.local/state/graphify/<repo>/`; they are not the
  chosen setup.)
- `.gitignore` strategy for `graphify-out/`.
- hk integration step.
- Whether Renovate needs a pipx-manager rule for the `pipx:graphifyy` pin.

## Package extras (verified facts, install decision pending)

Installed 0.9.128 metadata (`Provides-Extra`): `all`, `mcp`, `neo4j`,
`falkordb`, `pdf`, `watch`, `svg`, `leiden`, `office`, `google`, `postgres`,
`video`, `kimi`, `ollama`, `bedrock`, `anthropic`, `gemini`, `openai`,
`chinese`, `sql`, `pascal`, `dm`, `terraform`, `ocaml`, `commonlisp`,
`robot`, `vbnet`, `r`, `erlang`, `solidity`. Relevant here: `watch` (watch
mode), `svg` (SVG export), `neo4j`/`falkordb` (graph-DB export), `mcp` (MCP
server), `leiden` (clustering). There is no `html`/`graphml` extra. Which
extras to install rides on the held backend decision (pipx: vs pypi: prefix
and python pin); `.graphifyrc` query defaults likewise wait for the
official-sources research to return the supported keys.

## Planned: cross-repo blast radius (design sketch, not implemented)

Goal: for tool/dependency churn, resolve a symbol/path in one global graph
spanning dotfiles-v2, knowledge-base-v2, shipkit, hk-config and
renovate-config, and report cross-repo references/callers/importers plus
the affected repos (warn-only, exit 0).

Verified CLI surface on 0.9.128 (`graphify --help`): `global add <graph.json>`
(+ `global list|remove|path`; global graph at `global path`) and
`merge-graphs <g1> <g2> ... --out <path>`. Planned task
`graphify:blast <symbol-or-path> [--repo <path>]`: resolve the name in the
global graph, run `callers`/`importers`/`affected` against it, group hits by
source repo, print the affected-repo list. Not implemented yet: the research
stream must first confirm the global-graph query flags on 0.9.128; until
then this section is the design and the blocking item is that confirmation.

Repo -> tool/dependency ownership (cheap snapshot; blast-radius queries will
replace this with graph-derived data):

| Repo | Owns (churn surface) |
|------|----------------------|
| dotfiles-v2 | mise tool pins/hooks, hk.pkl, tasks, harness assets |
| hk-config | hk presets (Pkl) shared by all repos |
| shipkit | shipkit CLI/tooling used by every repo's ship flow |
| knowledge-base-v2 | KB content and its tooling |
| renovate-config | shared Renovate preset (`default.json`: `config:best-practices`, `:pinVersions`, `:automergeMinor`, `:automergeDigest`, customManagers) consumed via `github>ray-manaloto/renovate-config` |
