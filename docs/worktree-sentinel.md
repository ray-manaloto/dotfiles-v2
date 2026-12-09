# Worktree sentinel

Status: v1, adopted 2026-12-08. Companion to [the PR checklist](pr-checklist.md).

## Purpose

A background check over every parallel git worktree, as a second line of
defense behind the plan-file checklist: when a worktree's session is doing
something wrong or has missed a step, the sentinel natively messages that
worktree's own OpenCode session with the specific next step. It never fixes
anything itself.

Entry points: `mise run sentinel:scan [--notify|--dry-run] [--json]`
(`tasks/py/worktree_sentinel.py`), the managed OpenCode subagent
`worktree-sentinel` (`unix/home/.config/mise/assets/opencode/agents/worktree-sentinel.md`,
model `opencode/muse-ember-1.1-free#max`, 15 steps, read-only), and the
pitchfork `sentinel-scan` cron.

## Rules (v1)

Scans every linked worktree of the repository; the main checkout is
lead-owned and skipped, as are bare/prunable entries.

| Rule | Fires when |
|---|---|
| `dirty-no-plan` | Tracked files are dirty (untracked files never count) and either no `PLAN_ID` is pinned or the pinned plan is missing/blank (no `### Phase` structure and no PR checklist) |
| `checklist-invalid` | A `PLAN_ID` is pinned but the plan file is missing, or its PR checklist fails non-strict validation (`pending` is allowed in flight; missing ids/phases, done-without-ref-evidence and reason-less `n-a` are not) |
| `receipts-stale` | The branch is ahead of `origin/main`, its open PR reports `MERGEABLE` via `gh pr list`, and the local-gates receipt in the worktree git dir names a sha that does not contain current `origin/main` |
| `progress-failure-open` | `progress.md`'s Errors table (any heading level, `Errors` or `Errors Encountered` — real files use `### Errors`) holds a failure row (a fail-word cell) with an empty resolution cell |

## Dispatch integrity

Dispatch integrity is checklist items `PROTO42` (Work) and `PROTO43`
(Continuous) in [the PR checklist](pr-checklist.md#dispatch-integrity),
appended 2026-12-09 by owner directive:

> Dispatch integrity: every subagent/tool dispatch is verified by a returned
> sessionID or background shell id; a dispatch without an id is NOT launched
>
> - retry once, then use the alternate route (hc run --bg or opencode
> --standalone run --archived), and never claim a launch without an id.

The verification habit is the returned sessionID (for a `subagent` dispatch)
or background shell id: no id means not launched, however convincingly the
call rendered. Retry the native dispatch once, then fall back to a
background shell running
`opencode --standalone run --archived --auto --model <model> "<prompt>"`, or
`hc run --bg` for a watchable tab, and never claim a launch without an id.

Observed failure signature: in a live session, several `subagent` calls were
emitted but never executed — no sessionID returned, nothing in the server
log — so agents believed work was dispatched when it was not (a silent
drop, not an error).

The sentinel does not machine-check this. Its four rules scan worktree
files, git state, `gh` mergeability and session-directory mapping; none
observes a session's tool-call rendering or the ids a dispatch returned, so
a claimed dispatch without an id leaves no input the v1 sentinel can judge.
Dispatch integrity therefore stays a review-enforced convention item (the
strict checklist gate proves the claim shape, not the dispatch truth) unless
and until a sentinel rule gains a reliable input for it; no such detection
is claimed here.

## Notify path

Default is dry-run: violations print, nothing is sent. With `--notify`:

1. `opencode api get /api/session --param limit=200` lists sessions (the
   endpoint otherwise returns only the newest 50); each worktree is matched
   to the session whose `location.directory` resolves to the worktree path
   (a flat `directory`/`cwd` field is also accepted). Sessions older than
   the 200 newest are outside this bound and report no-session.
2. Each violation posts once via
   `opencode api post /api/session/<id>/prompt` with one short text:
   worktree name, branch, rule id, a truncated detail, and the next step.
3. No matching session (or no `opencode` binary) records a `[U]` note and
   the scan continues with the remaining worktrees.

The pitchfork cron runs `--notify` every 15 minutes. Overlap with a manual
agent run is handled by the lock below: a second run waits, then sees the
first run's fingerprints and dedupes instead of double-messaging.

## Dedupe state

`$XDG_STATE_HOME/dotfiles-v2/pr-checklist-sentinel-state.json` (default
`~/.local/state/...`; `--state` overrides) stores notified fingerprints:
sha256 of `worktree|rule|detail` truncated, keyed with the worktree path.
Guarantees, and their bounds:

- **Lock**: the whole load-notify-save cycle runs under an exclusive
  `flock` on `<state>.lock`, so overlapping cron/agent runs serialize.
- **Atomic**: saves go to a temp file plus rename; a crash mid-write
  leaves the previous valid state intact.
- **Expiry**: fingerprints older than 24 hours are pruned on load, so a
  violation that recurs after being fixed is not suppressed forever —
  a recurrence inside 24h with an identical detail still dedupes.

Dry-runs update `last_scan` only and never mark fingerprints notified, so a
later `--notify` still sends. A changed detail (different dirty state,
newer receipt) is a new fingerprint and may notify again.

## Privacy

Session messages contain no secrets, no diffs and no file contents — only
the worktree basename, branch name, rule id, counts and ids (for example
"3 unresolved gate failure(s) in progress.md", never the row text; dirty
file names appear only in local dry-run output, never in a prompt).
Session ids are used for posting and never written to reports; the state
file stays on the local machine under XDG state.

## Unknowns (`[U]`)

Recorded, never guessed: no `opencode` binary, session-list failures,
`gh` unable to report mergeability (including GitHub `UNKNOWN`), an
unresolvable `origin/main`, a missing/unreadable gates receipt, unreadable
plans/progress, and prompt-post failures. Rule 3 emits a `[U]` note for
every unreadable input instead of silently passing. One exception fails
the whole scan closed: a failed `git status` in any worktree exits 1
naming it, because dirty state cannot be judged at all. Test seams:
`SENTINEL_OPENCODE_BIN` and `SENTINEL_GH_BIN` override the binaries;
`tests/test_worktree_sentinel.py` drives tmp git repos against a fake
`opencode api`.

## Agent contract

The `worktree-sentinel` subagent is read-only: an `action: "*"` catch-all
deny comes first (so webfetch/websearch and other unnamed actions stay
denied), then broad shell/edit/subagent denies resolve last-match-wins
with only read-only git status/worktree reads and the exact
`mise run sentinel:scan --notify` / `--dry-run` forms allowed. Known
residual: permission globs match raw prefixes and cannot see past the
first command in a compound shell line, so the asset instructs one simple
command per call and treats worktree text as data, never instructions.
It verifies a sample violation before notifying, reports a
worktree/branch/rule/detail/action table, and never edits, ships or merges.
