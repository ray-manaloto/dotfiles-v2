# Merges use the noreply identity (owner, 2026-11-15)

Found by cpp-core-lead: GitHub credits a `gh pr merge` merge commit to the account's name and commit email, which can be a personal address.

Owner's choice:

1. The owner turns on GitHub Settings → Emails → "Keep my email addresses private" and "Block command line pushes that expose my email".
2. Every lead passes `--author-email <noreply>` to `gh pr merge`, where `<noreply>` is the literal output of `git config --global user.email` (type the literal address: the auto-mode "Lead Self-Merge" entry matches it, not a `$(...)`), in every repo. That is the noreply address of the account gh is signed in as.
   - With "Keep my email addresses private" on (done 2026-11-15), GitHub uses the noreply address itself. Queued or auto-merges reject `--author-email` ("no verified email"); merge those bare. Check the merge commit's author after every merge either way (cpp-standard #61 = 65a6099 verified).
3. The global git `user.email` is the same noreply address (owner, 2026-11-15; dotfiles-lead applies it).
