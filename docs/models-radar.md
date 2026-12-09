# Model radar

The free model catalog churns constantly: `opencode models` listed 12 `-free`
ids when this page was written, while the models.dev catalog for the same
provider carries many more free-priced entries and retires them without a
notice. The model radar keeps that picture current, ranks what is usable, and
feeds the staffing roles.

## Commands

| Command | What it does |
| --- | --- |
| `mise run models:scan` | Probes every source, merges the roster, ranks live models, prints the table, and writes the state files. `--json` prints the schema-valid roster instead; `--offline` skips every network probe. |
| `mise run models:report` | Diffs the latest run against the previous one. `--since <YYYY-MM-DD>` uses the last run on or before that date as the baseline. |
| `mise run models:pick --role <role>` | Prints one model id for a staffing role from the latest roster. |

Every command is advisory: `models:scan` always exits `0` (a failed probe is a
route outcome, never a task failure), `models:report` always exits `0`, and
`models:pick` exits `0` with an `[U] ...` message when it has nothing to
offer. Only `models:pick` without a roster (run `models:scan` first) exits `1`.

## Roster and state

The roster is `schemas/model_roster.schema.json`, generated into
`unix/home/.config/mise/lib/dotfiles_py/generated/model_roster_schema.py`:

- `schema_version`, `generated_at` (UTC), `source` (`cli`, `models-dev` or
  `merged`), and `models[]`.
- Per model: `id` (`<serving-provider>/<model>`), `provider`, `ctx`, `out`,
  `max_variant`, `retention` (`zero`, `improvement`, `misuse`, `unknown`),
  `released_at`, `status` (`live`, `retired`, `new`), `rank` (1-based among
  live models, `0` = unranked) and `notes`.

State lives under `${XDG_STATE_HOME:-~/.local/state}/model-radar/` (override
with `--state-dir`):

| File | Content |
| --- | --- |
| `roster.json` | Latest schema-valid roster; read by `models:pick`. |
| `runs.jsonl` | One compact snapshot per scan (last 500); the report baselines. |
| `routes.json` | Outcome of every probe in the last scan. |
| `cooling.json` | Model id to cooling deadline; a cooling model is skipped by `models:pick`. |
| `pick-state.json` | `last-picked` per role; drives the watcher rotation. |

Every write is atomic (temp file in the same directory, then `os.replace`).

## Sources and merge

1. **`opencode models` (authority for live).** Any id whose model name ends in
   `-free`, plus the free `big-pickle`, is live. A provider prefix is kept as
   printed; duplicates are dropped.

2. **models.dev `api.json` (metadata).** For provider `opencode`, entries whose
   input and output cost are both explicitly `0` contribute `ctx`, `out`,
   `release_date` and the display name.

3. **Announcement scan (best-effort, bounded, never fatal).**
   - `opencode.ai/docs/zen` through Firecrawl Local when it answers, else a
     plain fetch; free model mentions are recorded as candidates.
   - OpenRouter models API: free text-output models are merged by normalized
     model name (`meta/muse-ember-1.1:free` and `opencode/muse-ember-1.1-free`
     are one entry); unmatched ones become `openrouter/<id>` `new` entries.
   - NVIDIA NIM catalog: outcome only (`auth-required [U]` when it answers 401).
   - models.dev changelog: no changelog endpoint exists, so it is `[U]`; the
     roster diff covers changes.

   Firecrawl Local is `${FIRECRAWL_API_URL:-http://127.0.0.1:3002}`; it is used
   only when `/health` answers within 2 seconds. From the Mac host the service
   usually runs on `pc` loopback and is unreachable: that is recorded as an
   `unreachable` route and the scan falls back to plain fetch/curl.

Merge rules: one entry per normalized model name; the id prefers the `cli`
route, then `models-dev`, then the previous roster, then OpenRouter. A model
seen by `opencode models` is `live`. A previously live model that disappeared
is `retired` (kept, never lost). A catalog model that was never live is `new`.
Metadata is filled from the first source that knows it; the `notes` field lists
the contributing sources and every `[U]` gap.

## Ranking

Live models only, sorted by descending score, ties broken by id:

```text
score = 50 * min(ctx, 4194304) / 4194304
      + 30 * (aa_score / 100)          # 0.5 neutral when no measured AA score
      + 20 * max(0, 1 - age_days/365)  # 0.5 neutral when no release date
```

Context dominates because it decides which long jobs a model can take; the
measured Artificial Analysis score is a quality correction; recency rewards the
newest models. Measured AA scores live in
`unix/home/.config/mise/assets/model-radar/known-models.json` (`aa_scores`),
which also carries the documented `#max` variant list and the retention table.
A model missing from those tables is honestly `[U]`: `max_variant` stays
`false` and `retention` stays `unknown` - unknown is not zero retention.

HTTP 429 is a cooling skip: the route records `cooling`, nothing fails, and a
model with a cooling deadline in `cooling.json` is skipped by `models:pick`.

## Staffing policy

`models:pick` reads `roster.json` and prints one id, deterministically from
rank after the role filter (cooling models skipped):

| Role | Minimum context | Intent |
| --- | --- | --- |
| `builder` | 200k | Implement a change; broad, capable default. |
| `reviewer` | 200k | Independent review; ranked order favors quality/context. |
| `research` | 1M | Long documents and multi-source sweeps. |
| `gate` | none | Cheap checks and short prompts. |
| `watcher` | 1M | Cross-family oversight of another agent. |

`--family <f>` keeps only ids matching that family token. For `watcher`,
`--exclude-family <f>` is required: it is the watched agent's family, and only a
different family can give independent oversight. When several families qualify,
the watcher rotates: each call picks the next eligible family after the last one
in `pick-state.json`, so repeated calls try other models instead of always
taking the top-ranked one. The rotation is deterministic given that state. When
only the watched family is live it prints
`[U] watcher: no live cross-family model ...` and exits `0` without updating
state.

### Fallback ladder

1. `models:pick --role <role>` from the latest roster.
2. If it prints `[U]`, relax the role's context floor (never below 128k) and
   retry once.
3. If still `[U]`, use the newest live entry in `runs.jsonl` (a stale roster is
   better than none) and log the `[U]`.
4. If no roster exists, fall back to the documented zero-retention default
   `opencode/deepseek-v4.1-flash-free` for `builder`, `reviewer`, `research`
   and `gate`. For `watcher`, skip the watch pass (fail-open) rather than watch
   the same family.

The radar never blocks a gate: a missing or stale roster degrades to the
ladder above, and a `[U]` is reported, not hidden.

## Schedule

When the checkout is present, the Mac host runs `models:scan --json` every 6
hours through the pitchfork `models-radar` daemon
(`unix/home/.config/pitchfork/config.toml`), so `models:pick` has a fresh
roster. The daemon is supervised by the login pitchfork supervisor like the
other crons in `docs/mise-services.md`.
