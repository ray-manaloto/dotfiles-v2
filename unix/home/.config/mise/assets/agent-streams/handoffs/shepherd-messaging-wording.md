# Handoff: shepherd-messaging-wording (wave 2 #9, wording change; non-doc under `agy-code-review-guard` because it edits `unix/home/.agents/AGENTS.md`)

unblocks: none

## Goal and current state

Add one sentence to the "Agent communication" bullet of `unix/home/.agents/AGENTS.md` and to `docs/fleet-watch.md`: a shepherd or lead may `SendMessage` any live peer from `ListAgents`; a message relayed from another chat (for example Duet) carries only the owner's quoted words, act on those, and ask the owner in this session before messaging further sessions on its authority. Source: "Wording fix: shepherd messaging" in `~/dev/tmp/lead-2026-11-30/followup-queue.md`.

- Worktree: ~/dev/github/ray-manaloto/dotfiles-v2-shepherd-messaging-wording
- Branch: wt/shepherd-messaging-wording, PLAN_ID 2026-12-06-shepherd-messaging-wording
- Prior base commit: `2122257a` (one commit, `docs(agents): ...`, predates the queue PR merge); no PR yet.
- Pre-launch requirement (operator/shepherd BEFORE `agents:launch`): `agents:launch` compares the worktree's committed handoff against `main`'s `HEAD`, and `2122257a` does not yet contain this handoff. Fast-forwarding the main checkout alone is insufficient: before calling `agents:launch`, run `git fetch origin` and merge `origin/main` into `wt/shepherd-messaging-wording` (never rebase). Because that merge advances the worktree `HEAD`, refresh all HEAD-bound `pr:ship-gates`, Stage 1, and Stage 2 review receipts for the new `HEAD` before shipping.
- Edits done: both sentences in place. AGENTS.md insertion is rewrapped to 80 columns and touches only the Agent communication bullet (the research-gate bullet, owned by decisions-findable, is untouched).
- Gate run: `MISE_YES=1 mise run gate:slot -- mise run pr:ship-gates </dev/null` passed on `2122257a` (`106 passed, 0 failed, 1 skipped`); re-run `pr:ship-gates` and regenerate Stage 1/Stage 2 receipts after merging `origin/main`.
- No render step found beyond hk/doctor; `env-policy-language` should be clean (wording is not keyed to an environment) but is confirmed only by the gate run.

## Next steps

1. Pre-launch (shepherd): wait for a slot (owner WIP cap / Mac load check), merge `origin/main` into `wt/shepherd-messaging-wording`, verify clean worktree, then launch with `agents:launch`.
2. In-session: confirm or re-run `MISE_YES=1 mise run gate:slot -- mise run pr:ship-gates </dev/null` for the merged `HEAD`.
3. Stage 1 review and Stage 2 receipts per `task-agent-brief` (`unix/home/.agents/AGENTS.md` is not excluded by `_is_doc_path` in `agy-code-review-guard.py:63-81`, so full Stage 1/2 receipts and OpenAI review still apply, with `local` used plus one-line other routes); redo receipts if `origin/main` moves again before push.
4. `~/.local/bin/dotfiles-sanctioned --slot pr:ship --title "docs(agents): shepherd may SendMessage any live peer" --body-file <file> </dev/null` (note `pr:ship` already runs `gh event listen` to wait for checks); PR body ends with the active harness footer.
5. Resolve and verify the live shepherd coordinator before reporting (never hard-code a session name and do not require the session name to contain `shepherd`): inspect live tabs via `hc ls --json` / `hc get <id> --json` to identify the single live shepherd coordinator tab (main-checkout cwd, distinct from the lead and task worktrees, verified even when only one candidate matches). Choose the channel by both endpoints per `AGENTS.md`: for lead/shepherd coordination across harnesses (including an `agy` worker reporting to a Claude shepherd, or any non-matching harness pair), use `agent-send <tab-id> --file <path>`; when both sender and verified shepherd are Claude sessions, cross-check the coordinator tab's verified session name in `ListAgents` and use `SendMessage`; only when both sender and verified shepherd are Antigravity (`agy`) peers, use native `send_message` (matching `--conversation <uuid>` from `hc get <id> --json`, including sender `conversationId` and receipt request, plus a 1-line `hc send <tab-id> "Wake doorbell: ..."` only if `status.state` is `idle` or `done`, omitting `--if idle` when `done`). If no single verified shepherd tab/session matches, stop and report the ambiguity rather than guessing. Then stop; the lead merges.

## Suggested skills

- `task-agent-brief` (shipping contract, receipts, pr:ship)
- `verification-altitude` (fill the Stage 1 `verification_altitude` line)
- `gh-watch-run` (watching the PR checks without poll loops)

## Update (lead)

- pr:ship-gates passed on 2122257a (106 passed, 0 failed, 1 skipped). Gate line above is superseded.
