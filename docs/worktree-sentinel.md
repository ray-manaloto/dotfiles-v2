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
| `progress-failure-open` | `progress.md`'s Errors table holds a failure row (a fail-word cell) with an empty resolution cell |

## Notify path

Default is dry-run: violations print, nothing is sent. With `--notify`:

1. `opencode api get /api/session` lists sessions; each worktree is matched
   to the session whose `location.directory` resolves to the worktree path
   (a flat `directory`/`cwd` field is also accepted).
2. Each violation posts once via
   `opencode api post /api/session/<id>/prompt` with one short text:
   worktree name, branch, rule id, a truncated detail, and the next step.
3. No matching session (or no `opencode` binary) records a `[U]` note and
   the scan continues with the remaining worktrees.

The pitchfork cron runs `--notify` every 15 minutes. That is safe because
of the dedupe state below; a manual agent run and a cron run can never
double-message the same violation.

## Dedupe state

`$XDG_STATE_HOME/dotfiles-v2/pr-checklist-sentinel-state.json` (default
`~/.local/state/...`; `--state` overrides) stores notified fingerprints:
sha256 of `worktree|rule|detail` truncated, keyed with the worktree path.
Dry-runs update `last_scan` only and never mark fingerprints notified, so a
later `--notify` still sends. A changed detail (different dirty files,
newer receipt) is a new fingerprint and may notify again.

## Privacy

Messages contain no secrets, no diffs and no file contents — only the
worktree basename, branch name, rule id and a short derived detail such as
dirty paths or the first checklist error. Session ids are used for posting
and never written to reports; the state file stays on the local machine
under XDG state.

## Unknowns (`[U]`)

Recorded, never guessed: no `opencode` binary, session-list failures,
`gh` unable to report mergeability (rule 3 is then skipped for that
worktree), unreadable plans, and prompt-post failures. Test seams:
`SENTINEL_OPENCODE_BIN` and `SENTINEL_GH_BIN` override the binaries;
`tests/test_worktree_sentinel.py` drives tmp git repos against a fake
`opencode api`.

## Agent contract

The `worktree-sentinel` subagent is read-only: broad shell/edit/subagent
denies resolve last-match-wins, with only read-only git status/worktree
reads and the exact `mise run sentinel:scan --notify` / `--dry-run` forms
allowed. It verifies a sample violation before notifying, reports a
worktree/branch/rule/detail/action table, and never edits, ships or merges.
