# Handoff: github-app-permissions-as-code (P2, standalone small stream)

unblocks: none

Source: the lead's 2026-12-06 retro (`~/dev/tmp/lead-2026-11-30/retro-2026-12-06-app-permission-scope.md`). Read it first; the numbers below follow it.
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

Merge origin/main (never rebase). Gates through `mise run gate:slot -- mise run pr:ship-gates`, then pr:ship to READY and stop. Resolve the live shepherd session before reporting (never hard-code a session name): in Claude call `ListAgents` and match the live session whose name contains `shepherd` (cross-check via `hc ls --json` if ambiguous — main-checkout cwd, tab name containing `shepherd`) before `SendMessage`; in Antigravity (`agy`) discover the live shepherd tab via `hc ls --json` / `hc get <id> --json` and send via native `send_message` (plus a 1-line `hc send` wake doorbell only if `status.state` is `idle` or `done`); otherwise use `agent-send <tab-id> --file <path>`. If no live shepherd session matches, stop and report the ambiguity rather than guessing. Report the PR number and head SHA to the live shepherd.
