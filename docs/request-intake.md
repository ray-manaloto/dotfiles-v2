# Request intake and lost-message reconciliation

Every owner request gets an id — a GitHub issue or a planning-with-files
`PLAN_ID` — within minutes, and a reconciliation loop catches requests that
fell through any single session. This page is the protocol; the moving parts
are the `intake:reconcile` task, the `request-dispatcher` OpenCode subagent,
the pitchfork cron, and the warn-only `request-intake` doctor check.

## Marker convention

Each request-like user message is normalized (whitespace collapsed) and
hashed: `sha256(normalized)` first 12 hex characters. Its **intake marker**
is the HTML comment `<!-- intake:<sha12> -->` (single spaces). The marker is
the dedupe key everywhere:

- an issue whose title or body carries the marker (or the bare hash) owns
  that request;
- a plan whose `PLAN_ID` is named in the message, or whose plan markdown
  carries the marker/hash, owns it;
- a board message carrying the marker/hash owns it;
- otherwise the request is **unmatched** and needs an id.

Messages already carrying a marker are skipped by the scanner, as are tool
results, `<background-result>`/system/harness synthetic context,
agent-to-agent status reports (review/merge tallies injected as user-role
messages), and short non-imperative chatter. The heuristic is deliberately
simple (imperative start — including short imperatives like "deploy it
now" — `?` plus length, or a long message). Skipped messages are counted
(`skipped_count`) but never appear as rows; a skipped short imperative is a
known false negative the count makes visible in aggregate.

## Single intake writer

Exactly one writer creates intake issues: `intake:reconcile --create-issues`
(never in its default `--dry-run` mode). The `request-dispatcher` subagent
is **REPORT-only** — it runs read-only checks (`gh issue list/view`,
`vb read`, dry-run reconcile), decides issue vs `PLAN_ID` vs already-tracked,
and answers with the id plus a one-line rationale. It never creates issues,
edits files, launches subagents, ships, or merges. There is no
`dotfiles-sanctioned gh:issue-create` task yet; widening the trusted
launcher's task allowlist is a separate owner-approved change ([U] below).

## Reconciliation cadence

- Pitchfork daemon `request-intake-reconcile` runs
  `mise run intake:reconcile --json --output …/request-intake/last-run.json`
  every 30 minutes at :07/:37. Check mode exits 0 always; degraded sources
  appear as named `[U]` error rows (`ERR_AGENTS_VIEW_DEGRADED`,
  `ERR_GH_UNAVAILABLE`, `ERR_BOARD_UNAVAILABLE`), never as crashes.
- The scan reads recent sessions from AgentsView: the pc hub server first
  (`agentsview session list/messages --server … --server-token-file …`),
  falling back to the local SQLite/daemon path with an
  `ERR_AGENTS_VIEW_DEGRADED` row when the server is unreachable. The server
  URL is host-local configuration, never committed: `--server-url`, then
  `$AGENTSVIEW_SERVER`, then the `AGENTSVIEW_SERVER` export in
  `~/.config/agentsview/env.sh` (written by `hub:sync-clients`; example
  shape `https://<agentsview-host>/agentsview`). Per-session message-read
  failures add `[U] ERR_AGENTS_VIEW_UNAVAILABLE` rows naming the session, so
  a partial scan never looks complete. Session search is not used for
  enumeration because it needs a pattern and returns truncated snippets,
  which cannot produce a stable content hash.
- The warn-only `request-intake` doctor check reports the snapshot age and
  unmatched count; it warns when the snapshot is missing, older than
  90 minutes (three missed runs), shows unmatched requests, or recorded an
  AgentsView degradation (`ERR_AGENTS_VIEW_UNAVAILABLE` with nothing
  scanned, or `ERR_AGENTS_VIEW_DEGRADED` local-only data) — a degraded
  snapshot never passes as clean. It never fails a doctor run.
- Creating issues stays a deliberate human/agent action:
  `mise run intake:reconcile --create-issues --no-dry-run` opens one
  `intake`-labelled issue per unmatched request, body carrying the marker,
  so the next run dedupes instead of duplicating. Request text quoted into
  the body (and title) is redacted first: token-shaped strings and private
  tailnet hostnames never reach GitHub. Snapshots are written atomically
  (temp file + rename).

## How an id closes

An id (issue or `PLAN_ID`) closes only when its work merges, or on an
explicit owner drop recorded on the issue/plan. Intake never closes,
labels-to-close, or archives ids; reconciliation only reports matches
against open **and** closed issues so a finished request is recognised as
tracked rather than re-filed.

## State and verification

- Snapshot: `${XDG_STATE_HOME:-~/.local/state}/dotfiles-v2/request-intake/last-run.json`
  (schema `schemas/request_intake.schema.json`, generated model via
  `mise run py:codegen`).
- Manual check: `mise run intake:reconcile --hours 24` (table) or `--json`.
- Doctor: `mise run doctor:explain request-intake`.

## Known gaps ([U])

- The brief cites an existing `assets/opencode/agents/pr-shepherd.md`
  pattern; no such file exists on the base branch, so `request-dispatcher.md`
  was authored directly from the OpenCode V2 agents documentation. The
  installed OpenCode CLI build exposes no `agent list` subcommand to
  live-verify the asset; format conformance is covered by tests instead.
- No sanctioned `gh:issue-create` task exists, so the dispatcher reports
  `NEEDS-ID <!-- intake:<sha12> -->` rather than creating. Adding one means
  a pinned-repo/labels/title allowlist task like `gh:dispatch`, approved
  separately.
- Board matching is best-effort over `vb read` output (latest threads);
  marker text in older threads may not be seen. Issue/plan matching carries
  the dedupe load.
