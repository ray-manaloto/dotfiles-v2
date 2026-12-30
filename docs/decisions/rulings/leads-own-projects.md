# Leads own their projects and self-merge (owner, 2026-11-15)

> **Replaced in dotfiles-v2:** point 2's merge steps, by D103 and D167 (task agents stop at READY, the lead merges with `pr:finish`).

Owner, to chief-of-staff: "relay this to all the team leads, that they are the project owners and they need to perform all the work unless a human physically is needed". Asked whether that includes merges, the owner chose "Yes, leads self-merge".

1. **Each lead owns its project end to end** and does all the work itself, or through its own workers. It asks the owner only when a human is physically needed (a password, a dialog only the owner can answer, a hardware step, a web setting no tool reaches) or for the reserved items below.
2. **Leads merge their own PRs** when all of these hold:
   - local `hk check --all` passes on the exact head;
   - the Codex reviewer pane approved the exact head (PANE-APPROVE fingerprint), and the PR text;
   - CI, where it runs, has been looked at (advisory, per [no-paid-ci.md](no-paid-ci.md));
   - `gh pr merge --merge --match-head-commit <sha>`, with the noreply author per [merge-author-noreply.md](merge-author-noreply.md) (a queued merge goes bare).
   The lead reports each merge to chief-of-staff (PR, merge commit, author check); chief-of-staff spot-checks.
3. **Still the owner's word, never self-granted:** deleting a repo; force-pushing or rewriting a default branch; changing repo visibility; posting publicly outside the owner's repos (issues on other projects, social); anything paid; removing a protection (rulesets, required checks; the classifier blocks agents anyway); plugin uninstalls without `--keep-data`; Doppler secret deletes; killing another lead's processes.
4. A permission-classifier block is never routed around or handed to another session; the lead gives the owner the exact command.

Replaces "merges need the owner's 'merge #N'" in [no-paid-ci.md](no-paid-ci.md) point 3 and the lead briefs. Git and GitHub *settings* stay with dotfiles-lead ([git-github-settings.md](git-github-settings.md)).

**Auto mode (owner-approved text, 2026-11-15):** dotfiles #718 adds a "Lead Self-Merge" entry to `autoMode.allow` in ~/.claude/settings.json (from dotfiles `unix/home/.claude/settings.automode.json`). It covers only `gh pr merge N --merge --match-head-commit <sha> --author-email <noreply> [-R ray-manaloto/<repo>]`; never `--admin`, `--auto`, `--squash`, `--rebase`, or another owner's repo. The owner approved the exact text in dotfiles-lead's tab. Undo: remove the mise.toml entry, then `claude auto-mode reset`. (`<noreply>`: the literal output of `git config --global user.email`.)
