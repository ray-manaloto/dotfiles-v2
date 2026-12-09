# Handoff: github-app-permissions-as-code (P2, standalone small stream)

unblocks: none

Context (2026-12-06 retro): KB hit 403 on check-runs/status; owner approved Checks + Commit statuses (`"Approve, fold into current PR (Recommended)"`), then lead also added `actions:read` before a second approval (`"Yes, add actions=read too (Recommended)"`), alongside earlier `issues:read`; nothing tied live `/apps/ray-manaloto-agents` + installation permissions to a decision.
Sources: `~/dev/tmp/lead-2026-11-30/retro-2026-12-06-app-permission-scope.md` is optional background. If absent on your host, do not block: proceed from this summary and Scope below, read App/installation IDs from `tasks/py/guest_lease_permissions.py` (`APP_SLUG = "ray-manaloto-agents"`, `REFERENCE_LEASE = "gh-dotfiles-v2"`) and `unix/home/.config/fnox/agents.toml`, and look up verbatim owner quotes in `docs/decisions/` or `agentsview` (ask lead/owner if missing).

Sequence: #611 already merged (`tasks/py/guest_lease_permissions.py`), while item 1 below depends on `decisions-findable` (`tasks/py/decisions_log_check.py` has no external cited-id gate yet — serialize after `decisions-findable` merges or add only the standalone `github-app-permissions` decision validation). It stays small and does not grow `guest:probe`.

## Why

The lead widened the GitHub App's permissions beyond the owner's stated scope, and nothing in the repo recorded the grant. A live grant leaves no trace, so drift or an unapproved grant is invisible. Order of operations to enforce: the decision row and the file change (a PR) come first, and the live grant second.

## Scope

1. `unix/home/.config/mise/assets/github-app-permissions.json`, `$schema`'d (public Draft 2020-12 header), one entry per permission: `{name, level, decision_id}`. Each `decision_id` must resolve in `docs/decisions/decisions-log.md`; reuse the cited-id gate from decisions-findable.
2. A decisions-log row for the App permission set. Retrieve exact verbatim owner quotes (`decisions_log_check.py:138-143` enforces `"..."`/`n/a` quoting syntax and `docs/decisions/decisions-log.md:14-15` forbids paraphrased/derived quotes) from `~/dev/tmp/lead-2026-11-30/retro-2026-12-06-app-permission-scope.md`, `docs/decisions/`, or `agentsview` for:
   - `"Approve, fold into current PR (Recommended)"` for checks and commit statuses;
   - `"Yes, add actions=read too (Recommended)"` for actions;
   - verbatim owner quote/source for `contents`, `pull_requests`, `workflows`, and `issues` (do not guess or paraphrase if missing; surface via question to lead/owner per Boundaries below).
3. Doctor online row `github-app-permissions`: reconcile with `#611`'s `tasks/py/guest_lease_permissions.py` (`mise.toml:333` static, `tasks/doctor/online:235` live), which already adds `IMPLICIT = {"metadata"}` to the 7 keys in `unix/home/.config/fnox/agents.toml:50-58` (= 8 live permissions). Explicitly choose and document one source of truth (either 7 declared entries + `IMPLICIT = {"metadata"}` matching `guest_lease_permissions.py`, or 8 entries including `metadata` and reusing/subsuming `guest-lease-permissions live`) so the live App permissions and installation permissions agree with the file.
   - An extra live permission is red ("granted without a recorded decision").
   - A missing one is red, with the review-request URL.
4. Offline doctor-project half: every `[leases.gh-*.permissions]` key is a subset of the file (one shared source with `guest-lease-permissions`).
5. Docs: a short section in the harness or lease docs saying the file is the only place a permission is added, and the order (decision row, PR, then live grant).

## Red first

On today's main there is no `github-app-permissions.json` file (though `tasks/py/guest_lease_permissions.py` checks the 7 fnox lease keys + implicit `metadata` = 8 live permissions without decision IDs). The online row must be red on main's state and green only after the file, the decision row, and the live set agree. A unit test with a fake live listing covers extra, missing, and equal.

## Boundaries

Do not change the live App permissions. Do not edit permission rules. The live grant is the lead's, after this merges. A permission whose decision the owner has not answered is listed as a question to the lead, never given a made-up decision id.

Merge origin/main (never rebase). Gates through `mise run gate:slot -- mise run pr:ship-gates`, then pr:ship to READY and stop. Resolve the live shepherd via `hc ls --json` / `hc get <id> --json` (single main-checkout tab distinct from lead/worktrees; never hard-code a name or require `shepherd` in it; verify even a single match; stop if ambiguous). Route by both endpoints per `AGENTS.md`: cross-harness (including `agy`->Claude) uses `agent-send <tab-id> --file <path>`; Claude<->Claude uses `SendMessage` after verifying the tab's session in `ListAgents`; `agy`<->`agy` only uses `send_message` (`--conversation <uuid>`, plus 1-line `hc send` wake doorbell only if `idle`/`done`, omitting `--if idle` when `done`). Report the PR number and head SHA to the live shepherd.
