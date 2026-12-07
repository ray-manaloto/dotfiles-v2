# Handoff: github-app-permissions-as-code (P2, standalone small stream)

unblocks: none

## Background & Sources (self-contained)

Incident summary (from the 2026-12-06 retro): KB hit 403 on check-runs/status; the owner first approved Checks + Commit statuses (`"Approve, fold into current PR (Recommended)"`), then the lead also added `actions:read` beyond that scope before a second `AskUserQuestion` approved it (`"Yes, add actions=read too (Recommended)"`), alongside `issues:read` from an earlier permissions request. Nothing mechanically tied live `/apps/ray-manaloto-agents` and installation permissions to a recorded decision.

Sources and missing-file procedure: the retro scratch file (`~/dev/tmp/lead-2026-11-30/retro-2026-12-06-app-permission-scope.md`) is optional background only. If that scratch file is absent on your host, do NOT block or fail: proceed directly from this inlined incident summary and the numbered Scope below, read live App and installation identifiers from committed `tasks/py/guest_lease_permissions.py` (`APP_SLUG = "ray-manaloto-agents"`, `REFERENCE_LEASE = "gh-dotfiles-v2"`) and `unix/home/.config/fnox/agents.toml`, and retrieve verbatim owner quotes from `docs/decisions/` or `agentsview` (surfacing any missing verbatim quotes as a question to lead/owner per Boundaries below).

Sequence: #611 already merged (`tasks/py/guest_lease_permissions.py`), while item 1 below depends on `decisions-findable` (`tasks/py/decisions_log_check.py` has no external cited-id gate yet — serialize after `decisions-findable` merges or add only the standalone `github-app-permissions` decision validation). It stays small and does not grow `guest:probe`.

## Why

The lead widened the GitHub App's permissions beyond the owner's stated scope, and nothing in the repo recorded the grant. A live grant leaves no trace, so drift or an unapproved grant is invisible. Order of operations to enforce: the decision row and the file change (a PR) come first, and the live grant second.

## Scope

1. `unix/home/.config/mise/assets/github-app-permissions.json`, `$schema`'d (public Draft 2020-12 header), one entry per permission: `{name, level, decision_id}`. Each `decision_id` must resolve in `docs/decisions/decisions-log.md`; reuse the cited-id gate from decisions-findable.
2. A decisions-log row for the App permission set. Retrieve exact verbatim owner quotes (`decisions_log_check.py:138-143` enforces `"..."`/`n/a` quoting syntax and `docs/decisions/decisions-log.md:14-15` forbids paraphrased/derived quotes) from `~/dev/tmp/lead-2026-11-30/retro-2026-12-06-app-permission-scope.md`, `docs/decisions/`, or `agentsview` for:
   - `"Approve, fold into current PR (Recommended)"` for checks and commit statuses;
   - `"Yes, add actions=read too (Recommended)"` for actions;
   - verbatim owner quote/source for `contents`, `pull_requests`, `workflows`, and `issues` (do not guess or paraphrase if missing; surface via question to lead/owner per Boundaries below).
3. Doctor online row `github-app-permissions`: reconcile with `#611`'s `tasks/py/guest_lease_permissions.py` (`mise.toml:327` static, `tasks/doctor/online:235` live), which already adds `IMPLICIT = {"metadata"}` to the 7 keys in `unix/home/.config/fnox/agents.toml:50-58` (= 8 live permissions). Explicitly choose and document one source of truth (either 7 declared entries + `IMPLICIT = {"metadata"}` matching `guest_lease_permissions.py`, or 8 entries including `metadata` and reusing/subsuming `guest-lease-permissions live`) so the live App permissions and installation permissions agree with the file.
   - An extra live permission is red ("granted without a recorded decision").
   - A missing one is red, with the review-request URL.
4. Offline doctor-project half: every `[leases.gh-*.permissions]` key is a subset of the file (one shared source with `guest-lease-permissions`).
5. Docs: a short section in the harness or lease docs saying the file is the only place a permission is added, and the order (decision row, PR, then live grant).

## Red first

On today's main there is no `github-app-permissions.json` file (though `tasks/py/guest_lease_permissions.py` checks the 7 fnox lease keys + implicit `metadata` = 8 live permissions without decision IDs). The online row must be red on main's state and green only after the file, the decision row, and the live set agree. A unit test with a fake live listing covers extra, missing, and equal.

## Boundaries

Do not change the live App permissions. Do not edit permission rules. The live grant is the lead's, after this merges. A permission whose decision the owner has not answered is listed as a question to the lead, never given a made-up decision id.

Merge origin/main (never rebase). Gates through `mise run gate:slot -- mise run pr:ship-gates`, then pr:ship to READY and stop. Resolve and verify the live shepherd coordinator before reporting (never hard-code a session name and do not require the session name to contain `shepherd`): inspect live tabs via `hc ls --json` / `hc get <id> --json` to identify the single live shepherd coordinator tab (main-checkout cwd, distinct from the lead and task worktrees, verified even when only one candidate matches). Choose the channel by both endpoints per `AGENTS.md`: for lead/shepherd coordination across harnesses (including an `agy` worker reporting to a Claude shepherd, or any non-matching harness pair), use `agent-send <tab-id> --file <path>`; when both sender and verified shepherd are Claude sessions, cross-check the coordinator tab's verified session name in `ListAgents` and use `SendMessage`; only when both sender and verified shepherd are Antigravity (`agy`) peers, use native `send_message` (matching `--conversation <uuid>` from `hc get <id> --json`, including sender `conversationId` and receipt request, plus a 1-line `hc send <tab-id> "Wake doorbell: ..."` only if `status.state` is `idle` or `done`, omitting `--if idle` when `done`). If no single verified shepherd tab/session matches, stop and report the ambiguity rather than guessing. Report the PR number and head SHA to the live shepherd.
