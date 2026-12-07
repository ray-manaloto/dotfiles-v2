# Handoff: github-app-permissions-as-code (P2, standalone small stream)

unblocks: none

Source: the lead's 2026-12-06 retro on the App permission scope. Read it first; the numbers below follow it.
Sequence: after guest-resource-provisioning merges (#611, merged); it shares that stream's declared permission set. It stays small and does not grow guest:probe.

## Why

The lead widened the GitHub App's permissions beyond the owner's stated scope, and nothing in the repo recorded the grant. A live grant leaves no trace, so drift or an unapproved grant is invisible. Order of operations to enforce: the decision row and the file change (a PR) come first, and the live grant second.

## Scope

1. `unix/home/.config/mise/assets/github-app-permissions.json`, `$schema`'d (public Draft 2020-12 header), one entry per permission: `{name, level, decision_id}`. Each `decision_id` must resolve in `docs/decisions/decisions-log.md`; reuse the cited-id gate from decisions-findable.
2. A decisions-log row for the App permission set, quoting the owner's verbatim answers:
   - "Approve, fold into current PR (Recommended)" for checks and commit statuses;
   - "Yes, add actions=read too (Recommended)" for actions;
   - issues read from the earlier secret and permissions request.
3. Doctor online row `github-app-permissions`: the live App permissions and the installation's permissions must equal the file.
   - An extra live permission is red ("granted without a recorded decision").
   - A missing one is red, with the review-request URL.
4. Offline doctor-project half: every `[leases.gh-*.permissions]` key is a subset of the file. This is the same declared set as guest-lease-permissions, one source.
5. Docs: a short section in the harness or lease docs saying the file is the only place a permission is added, and the order (decision row, PR, then live grant).

## Red first

On today's main there is no file and the live set has 8 permissions with no decision ids. The online row must be red on main's state and green only after the file, the decision row and the live set agree. A unit test with a fake live listing covers extra, missing and equal.

## Boundaries

Do not change the live App permissions. Do not edit permission rules. The live grant is the lead's, after this merges. A permission whose decision the owner has not answered is listed as a question to the lead, never given a made-up decision id.

Merge origin/main (never rebase). Gates through `mise run gate:slot -- mise run pr:ship-gates`, then pr:ship to READY and stop. Report the PR number and head SHA to dotfiles-v2-4f.
