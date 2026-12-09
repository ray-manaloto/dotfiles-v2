# Local graphify index

`graphify` (PyPI `graphifyy`) builds a local code graph by AST extraction:
`extract --code-only --no-cluster` needs no API key and no network. Queries
then read `graph.json` directly: `def`, `callers`, `callees`, `chain`,
`importers`, `tests`, `outline`, `affected`, `path`, `explain`, `query`,
`god-nodes`, `cycles`, `section`. The LLM semantic/clustering modes (backend
keys, community labels, HTML/wiki exports, `watch`) are separate `graphify`
features; this setup uses only the offline AST surface.

## Install

- Package: `graphifyy` 0.9.128 on PyPI. Verified resolution:
  `mise x pypi:graphifyy@0.9.128 -- graphify --version` prints
  `graphify 0.9.128` (pypi backend via mise).
- `Requires-Python` comes from package metadata (`>=3.11.5, <3.15` for
  0.9.128; verified from the installed dist-info and uv resolver output), so
  the repo-default Python 3.15 is unsupported and the highest allowed is
  3.14. The staged pin uses `python = "3.14"`; install and imports of the
  heaviest extras (`matplotlib`/`svg`, `neo4j`, `watchdog`/`watch`, `mcp`)
  are verified on a 3.14 venv.
- Extras verified from the installed 0.9.128 `METADATA` (`Provides-Extra`):
  `all`, `mcp`, `neo4j`, `falkordb`, `pdf`, `watch`, `svg`, `leiden`,
  `office`, `google`, `postgres`, `video`, `kimi`, `ollama`, `bedrock`,
  `anthropic`, `gemini`, `openai`, `chinese`, `sql`, `pascal`, `dm`,
  `terraform`, `ocaml`, `commonlisp`, `robot`, `vbnet`, `r`, `erlang`,
  `solidity` — 30 groups enumerated from metadata. The pin installs 28 of
  them (every group except `vbnet`; the `all` union group is replaced by
  the enumeration — see Dropped group below). There is no
  `html`/`graphml` extra. Extras relevant here:
  `watch` (watch mode), `svg` (SVG export), `neo4j`/`falkordb` (graph-DB
  export), `mcp` (MCP server), `leiden` (clustering).
- Dropped group: `vbnet` (sole dep `tree-sitter-vb-dotnet==0.3.0` per wheel
  `METADATA` `Requires-Dist ... extra == "vbnet"`). Its published wheels
  cover macos-arm64, manylinux-x86_64, and win_amd64 only (PyPI file list),
  so locked installs cannot satisfy linux-arm64 — CI Image Build failed
  verbatim: `Distribution \`tree-sitter-vb-dotnet==0.3.0 @ registry+<https://pypi.org/simple/>\` can't be installed because it is marked as \`--no-build\` but has no binary distribution`.
  mise locked installs never build source distributions
  (`docs/dev-tools/backends/pypi.md`: "`mise lock` and locked installs
  never build source distributions") and no allow-builds tool option
  exists, so the group is dropped rather than built from sdist in the
  container. Every other locked dist publishes cp314/abi3 wheels for
  linux-arm64 and linux-x64 (verified against PyPI file lists; `pywin32`
  is win32-marker-gated).
- Install pin: `"pypi:graphifyy" = { version = "0.9.128", python = "3.14", extras = "<28 groups enumerated>" }`
  in `unix/home/.config/mise/config.toml` `[tools]` (dependency graph
  recorded in `mise.lock`). Per mise documentation, `pipx:` is another name
  for the same backend as `pypi:` but a distinct mise tool (separate install
  and lockfile entry); `pypi:` is canonical here and records the full
  dependency graph in the lockfile. The installed wheel declares both `graphify` and
  `graphify-mcp` console entry points unconditionally (verified via
  `importlib.metadata` on the installed dist and `graphify-mcp --help`);
  `extras = "all"` adds the optional feature dependencies on top.
- `.graphifyrc`: `graphify --help` documents per-project `query_budget` /
  `query_depth` keys (CLI defaults: budget 2000, depth 2). No `.graphifyrc`
  is shipped yet; the supported-key set is [U] pending confirmation from
  upstream docs/source.

## Commands

```sh
mise run graphify:index [--repo <path>] [--out <dir>]
mise run graphify:verify [--base <ref>] [--repo <path>] [--out <dir>] [--strict]
mise run graphify:blast <symbol> [--repo <path>] [--no-refresh]
```

All flags are verified against `graphify --help` (0.9.128).

- `graphify:index` runs `extract <repo> --code-only --no-cluster` and prints
  node/edge counts plus the artifact path. Default repo: git toplevel of the
  current directory (else the dotfiles-v2 root).
- `graphify:verify` refreshes first (see Refresh), maps the diff vs `--base`
  (default `main`; working tree vs base) to symbols via `outline`, and prints
  a ranked report (`MISSING-DEF`, then `NO-TEST` = has callers but no tests,
  then `OK`) with `def`/`callers`/`tests`/`affected`/`chain` per symbol
  (qualified `FILE:NAME`, bare name as fallback). Warn-only (exit 0) by
  default; `--strict` exits 1 on `MISSING-DEF`/`NO-TEST`/`OUTLINE-FAIL`
  lines. Tracked files are never modified. Only symbols whose spans
  intersect a changed hunk are checked; symbols without a location are
  reported separately as `UNLOCATED`; a failed/empty outline for a
  supported source file is an `OUTLINE-FAIL` verification failure.
- `graphify:blast <symbol>` refreshes each repo index and re-registers it in
  the global graph, resolves the symbol there with
  `def`/`callers`/`importers`/`affected`, and attributes same-label
  definition hits to repos via the nodes' `repo` attribute (caller/
  importer/affected lines are repo-relative and not attributed per repo;
  sequential per-repo fallback if the global query fails). Warn-only
  exit 0. `--repo` limits refresh to one repo and filters attribution
  (subdirectories resolve to the checkout root first); an absolute
  `GRAPHIFY_OUT` is rejected for multi-repo runs (exit 2, every repo would
  share one graph file); `--no-refresh` queries the stored global graph
  as-is.
- Direct queries: `mise x pypi:graphifyy -- graphify def <symbol> --graph <path/to/graph.json>`.

## Index storage and per-repo indexing

- dotfiles-v2 checkouts: in-repo `graphify-out/` (git-ignored via the root
  `.gitignore` entry `graphify-out/`). Keep the output directory named
  exactly `graphify-out/` by default — upstream tooling assumes that name
  (`cluster-only --graph` otherwise falls back to the current directory).
  `GRAPHIFY_OUT` below is the deliberate per-worktree override; our tasks
  resolve it consistently, but tooling that assumes the default name may
  not find a renamed directory.

- Every other repo: `~/.local/state/graphify/<basename>-<pathhash12>/graphify-out/`
  via the verified `extract --out <dir>` flag, so foreign checkouts stay
  clean (verified: after indexing all four repos below, each checkout has
  no `graphify-out/` residue). `--out <dir>` overrides either default. The
  key is `<basename>-<sha256(canonical repo path)[:12]>` (global-graph tags
  use the same key), so sibling checkouts sharing a basename — e.g. two
  hk-config worktrees — never collide; `--repo` subdirectories resolve to
  the checkout root first. Pre-keying state dirs (`<basename>/`) and
  plain-basename global tags are orphaned by the re-keying: re-running
  `index`/`blast` recreates keyed entries; drop stale tags with
  `graphify global remove <tag>`.

- `GRAPHIFY_OUT`: the tasks honor it with graphify's own resolution —
  relative values join under the storage root (the repo or the state dir),
  absolute values replace it, unset defaults to `graphify-out/`. For
  per-worktree indexes set e.g. `GRAPHIFY_OUT=graphify-out-<slug>`; query
  tasks compute the same path as `index`.

- Caveat: a state-dir index reflects the checkout as of the last index run;
  refresh after pulls. The tasks refresh before querying (see below), which
  bounds staleness to "index built from current checkout at query time".

- Observed indexes (2026-12-08, this setup):

  | Repo | Storage | Nodes | Edges |
  |------|---------|------:|------:|
  | dotfiles-v2 | in-repo `graphify-out/` | 19812 | 48484 |
  | knowledge-base-v2 | state dir | 1482 | 4166 |
  | shipkit | state dir | 1040 | 1883 |
  | hk-config | state dir | 394 | 576 |
  | renovate-config | state dir | 779 | 1147 |

## Global graph

Per `graphify --help`: `global add <graph.json> --as <tag>` registers a
per-repo graph in the global graph (`global path` →
`~/.graphify/global-graph.json`); `global list|remove` manage tags.
Verified 2026-12-08: all five repos added (`dotfiles-v2` 19647,
`knowledge-base-v2` 1412, `shipkit` 994, `hk-config` 394,
`renovate-config` 776 nodes in the global graph per
`graphify global list`; counts differ slightly from per-repo graphs due to
global-graph pruning/dedup; tags are canonical-path keys since the
re-keying, so re-run blast to re-register under keyed tags).

`graphify:blast` queries the global graph
(`--graph "$(graphify global path)"`) and attributes same-label definition
hits to repos via the nodes' `repo` attribute (CLI text output shows
repo-relative paths only; caller/importer/affected lines are not attributed
per repo, so attribution comes from `graph.json` definition nodes). Each
blast run refreshes the relevant per-repo indexes and re-registers them
with `global add` first. If the global `def` query exits other than 0
(hit) or 4 (not found), blast reports the rc and falls back to sequential
per-repo queries (`GRAPHIFY_BLAST_SEQUENTIAL=1` forces the fallback).

Upstream limit #3744: general cross-repo imports are not linked in the
global graph. Cross-repo coverage is member calls in supported languages,
shared type declarations, and shared external nodes — a missing cross-repo
edge does not prove independence; confirm with `rg`.

## Harness skill registration (owner-run, one-time)

`graphify install --platform <p>` writes live harness configuration (for
`opencode`: an AGENTS.md section plus a `tool.execute.before` plugin; for
`agents`: the skill under the platform config dir — per `--help` platform
list). 0.9.128 has no print/dry-run mode (`install --help` verified: only
`--project`/`--strict`; `--strict` gates Claude Code project hooks and
needs `--project`). Because harness config here is rendered from managed
assets, do **not** run the installer from tasks or CI. Owner-run once per
machine instead:

```sh
mise x pypi:graphifyy -- graphify install --platform opencode
mise x pypi:graphifyy -- graphify install --platform agents
```

Re-running after upgrades is the matching `uninstall` + `install` pair
(per `--help`).

## Refresh options

- Manual via tasks (current): `index` re-extracts incrementally (manifest +
  AST cache; probed 100% cache hit in ~0.3s on a small repo);
  `verify`/`blast` refresh before querying (`graphify update` for in-repo
  graphs, incremental `extract` for state-dir graphs).
- `graphify hook install`: installs post-commit/post-checkout/post-merge
  git hooks that rebuild the graph after commits, checkouts, and merges.
  Optional and per-repo; **not installed by these tasks**. Upstream hooks
  skip linked worktrees, so in a linked worktree the tasks'
  explicit `update`-before-query is the mechanism of record; when indexing
  from a linked worktree, set `GRAPHIFY_OUT` per worktree so worktrees do
  not share one output directory (resolution semantics under Index
  storage).
- `graphify watch <path>`: rebuilds on file changes while running
  (per `--help`); not used.

Recommendation: manual via tasks now; add hooks per repo later only if
stale indexes become a practical problem.

## Blast radius and ownership

Blast answers "who breaks if this symbol/tool changes?" across the five
repos. Cheap ownership snapshot (blast queries supersede this with
graph-derived hits):

| Repo | Owns (churn surface) |
|------|----------------------|
| dotfiles-v2 | mise tool pins/hooks, hk.pkl, tasks, harness assets |
| hk-config | hk presets (Pkl) shared by all repos |
| shipkit | shipkit CLI/tooling used by every repo's ship flow |
| knowledge-base-v2 | KB content and its tooling |
| renovate-config | shared Renovate preset (`default.json`: `config:best-practices`, `:pinVersions`, `:automergeMinor`, `:automergeDigest`, customManagers) consumed via `github>ray-manaloto/renovate-config` |

## Caveats and blind spots

- Pkl: no extractor in 0.9.128 — `hk.pkl`/`helpers.pkl` are skipped
  (observed in extraction logs). Read Pkl files directly.
- CMake: no extractor in 0.9.128 (extraction skips unclassified files;
  observed across repos). CMake wiring is invisible to the graph.
- C++: confirm graph hits with `rg` before acting. Upstream bug #5219
  still mislinks some C++ symbols in 0.9.128; #5218 angle-include
  resolution is fixed in 0.9.128.
- The graph includes non-code structure (e.g. YAML keys); hub labels such
  as `packages` may dominate `god-nodes` without being code symbols.
- Indexes are per-checkout snapshots (see storage caveat); the global
  graph is only as fresh as the last `global add` per repo.
