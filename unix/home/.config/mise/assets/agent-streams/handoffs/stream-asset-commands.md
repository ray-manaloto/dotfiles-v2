# Handoff: stream-asset-commands

`<scratch>` below means the lead scratch directory `~/dev/tmp` on the Mac host.

Source: `<scratch>/lead-2026-11-30/retro-2026-12-06-queue-pr-prompts.md` (candidates 1-4).
unblocks: none directly. It prevents a launched stream from running a broken command (#617 class).

Do:

1. **Doctor row `stream-asset-commands`** (`tasks/py/doctor_checks.py`).
   - Scan `unix/home/.config/mise/assets/agent-streams/{prompts,handoffs}/*.md` for `mise run <task> ...`.
   - Fail when the task is unknown (`mise tasks ls --json --all`, aliases included).
   - Fail when the task's `usage_spec` has an arg with `double_dash: required` and the cited invocation has neither `-- <cmd>` nor a command-less flag from an explicit table (gate:slot: `--status`, `--grant`, `--revoke`).
   - Print `path:line` and the corrected form.
   - Prototype: a throwaway scanner (rebuild it as the check). On the #617 tree it reports exactly one hit, `prompts/guest-firstrun-zero-touch.md:3`.
   - Unit-test the parser in `tests/test_gates.py` (red first, with that line as the fixture).
2. **hk step** running that row on pre-commit for those paths.
3. **hk grep step `stream-asset-no-lock-delete`.** Fail when a prompt or handoff tells an agent to `trash`, `rm` or `unlink` a `*.lock` file.
4. **One rule in `unix/home/.agents/review-standards.md`.** A ruling quoted in a handoff or prompt is reviewed like code: when it claims to match a commit, read the commit.
5. **One line in `docs/agent-streams.md`.** Stream assets get no Graphify AI review, so these checks are their only mechanical cover. CodeRabbit stays best effort (D3): never write that it must finish before merge.

Serialise after #617 merges, since it touches the same assets. Ship to READY with pr:ship and stop. The lead merges.
