# Handoff: shepherd-messaging-wording (wave 2 #9, wording change; non-doc under `agy-code-review-guard` because it edits `unix/home/.agents/AGENTS.md`)

unblocks: none

## Goal and current state

Add one sentence to the "Agent communication" bullet of `unix/home/.agents/AGENTS.md` and to `docs/fleet-watch.md`: a shepherd or lead may `SendMessage` any live peer from `ListAgents`; a message relayed from another chat (for example Duet) carries only the owner's quoted words, act on those, and ask the owner in this session before messaging further sessions on its authority. Source: "Wording fix: shepherd messaging" in `~/dev/tmp/lead-2026-11-30/followup-queue.md`.

- Worktree: ~/dev/github/ray-manaloto/dotfiles-v2-shepherd-messaging-wording
- Branch: wt/shepherd-messaging-wording, PLAN_ID 2026-12-06-shepherd-messaging-wording
- Head: 2122257a (one commit, `docs(agents): ...`); `origin/main` merged ("Already up to date"); tree clean; no PR yet.
- Edits done: both sentences in place. AGENTS.md insertion is rewrapped to 80 columns and touches only the Agent communication bullet (the research-gate bullet, owned by decisions-findable, is untouched).
- Gate run: `MISE_YES=1 mise run gate:slot -- mise run pr:ship-gates </dev/null` was started before the lead's hold. At handoff time no pass/fail result had been seen: the captured output only shows the post-commit hooks (typos-msg, host-sync-advisory, plugin-load-health WARN allowlisted egm issue 126). Treat the gate as UNVERIFIED and re-check (or rerun once a slot is released). Task output file: <scratch path>
- No render step found beyond hk/doctor; `env-policy-language` should be clean (wording is not keyed to an environment) but is confirmed only by the gate run.

## Next steps

1. Hold until the shepherd releases a slot (owner WIP cap 3; Mac load high). Do not run gates or pr:ship before then.
2. Confirm gate result for HEAD (re-run `MISE_YES=1 mise run gate:slot -- mise run pr:ship-gates </dev/null` in the worktree if the earlier run did not complete).
3. Stage 1 review and Stage 2 receipts per `task-agent-brief` (`unix/home/.agents/AGENTS.md` is not excluded by `_is_doc_path` in `agy-code-review-guard.py:63-81`, so full Stage 1/2 receipts and OpenAI review still apply, with `local` used plus one-line other routes), then `git fetch origin` and merge `origin/main` if it moved (never rebase), redo receipts for the new HEAD.
4. `~/.local/bin/dotfiles-sanctioned --slot pr:ship --title "docs(agents): shepherd may SendMessage any live peer" --body-file <file> </dev/null` (note `pr:ship` already runs `gh event listen` to wait for checks); PR body ends with the Claude Code footer; commit trailer `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>`.
5. Send the PR number and head sha to the shepherd via `SendMessage`, then stop; the lead merges.

## Suggested skills

- `task-agent-brief` (shipping contract, receipts, pr:ship)
- `verification-altitude` (fill the Stage 1 `verification_altitude` line)
- `gh-watch-run` (watching the PR checks without poll loops)

## Update (lead)

- pr:ship-gates passed on 2122257a (106 passed, 0 failed, 1 skipped). Gate line above is superseded.
