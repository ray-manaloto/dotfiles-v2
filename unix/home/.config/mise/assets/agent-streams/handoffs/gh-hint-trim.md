# Handoff: gh-hint-trim

`<scratch>` below means the lead scratch directory `~/dev/tmp` on the Mac host.

Source: `<scratch>/lead-2026-11-30/retro-2026-12-06-617-merge-gates.md` (candidate 7).
Owner approval 2026-12-06 (verbatim): "yes, hand candidates 1 (print-only), 2, 3, 4, 5 and 7 to the shepherd as handoffs queued after queue PR 2".
unblocks: none. Tool economy: every agent `gh` call pays for the hint.

Observed: `gh` resolves to `~/.local/share/mise/command-wrappers/bin/gh` (a mise command wrapper). Every call, `--json` ones included, gets a 7-line `gh event listen` hint appended; once it dumped the whole `gh pr view --help` page. The lead filtered it with `grep -v` on every call. The emitter is not yet located: start there (`git grep` the hint text in this repo, then the mise command-wrapper config and any Claude Code hook).

Do:

1. Locate the emitter and record it in the PR body.
2. Print the hint only where it can help: `gh pr view|pr checks|run view` without `--json`/`--jq`, and only when stdout is a TTY. Keep the steering intent of the `use-gh-event-streams` rule (no sleep-poll loops).
3. Never append to `--help` output.
4. Test at the right altitude (`verification-altitude` skill): a unit test if the emitter is our code, a doctor/hk check if it is config.

Ship to READY with pr:ship and stop. The lead merges.
