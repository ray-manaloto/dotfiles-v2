# Handoff: guest-ship-route (G32), one sanctioned ship and land route for guests

unblocks: [ctr-pc/ship, proj-*/ship, proj-shipkit/cpp]

Do not run alongside stream-slot-accounting: both touch the launcher.

Goal (D103 parity): a guest runs the same sanctioned `pr:ship` and `pr:land` through the launcher as the host, with no per-guest hand fixes.

Design point: the launcher's guest PATH and tool resolution must be derived from the guest's login env or a declared guest PATH list, never hand-fixed per guest.

Gaps, each with red-first evidence in a pc guest (inferred from shipkit-claude's report; get its evidence when the stream runs):

1. Missing PATH entry: the launcher's fixed PATH (build_env, export 2bd2e1a...) lacks ~/.config/agent-secrets/bin, so the gh wrapper isn't found and gh says "please run gh auth login".
2. clang-format exists only at /usr/lib/llvm-23/bin, and the guest's mise enable_backends cannot install clang-format@23.1.6, so hk's clang-format, cpp-lint and gersemi fail under the launcher (they pass in the agent's own shell).
3. pipx:cpplint is outside enable_backends.
4. Ship identity: tasks/pr/ship does not forward --author-email ("unexpected word"). It must forward it, from the guest git identity under an App lease, to shipkit (shipkit-side asks: ray-manaloto/shipkit#23; KB learn proposal prop-2a47b1e9b754).
5. Land: unix/home/.local/bin/shipkit-land-gh fails in guests. shipkit runs it with an env allowlist (HOME LOGNAME MISE_ENV PATH PLAN_ID PWD XDG_* container) that drops MISE_DATA_DIR=/opt/mise, so `mise -C ~ which --tool github-cli gh` reports "not installed", exit 1, and pr:land gives "GitHub API unavailable". The fix must not depend on inherited MISE_DATA_DIR (e.g. read /etc/profile.d/dotfiles-v2-env.sh in containers, or resolve gh another way).

Acceptance (red first):

- A shipkit-guest `pr:ship` through the launcher reaches READY with the hk steps green (gaps 1-4).
- Unit contract test: shipkit-land-gh under shipkit's minimal helper env, MISE_DATA_DIR unset, fake /opt/mise layout resolves gh.
- KB guest runs pr:land for #194 (merged 604250e9; worktree /build/knowledge-base-v2-qmd-index-both left in place for this).
- guest:probe `pr-land-preflight` (guest-capability-parity PR 1) shows green in every container.
No interim ship route: direct `shipkit pr ship` runs the ship_gates hook from the worker's own tree, which D67 forbids (lead withdrew the interim, retro-2026-12-06-interim-ship-ruling.md). Guest ships wait for this stream. shipkit-claude's PRs (ci-sc2337, then A, then C) wait on it.
Boundaries: no permission-rule edits outside the lead's perms PR; never hand-edit live config.

## Before building (lead 2026-12-06, from worktree:audit)

wt/guest-ship-route shows `upstream-gone`: its upstream origin/wt/agent-permissions-end-state was deleted. Before building: merge origin/main into the branch (merge only, never rebase: a standing rule), and do a line-level check that nothing unique was lost (compare the branch's own commits against origin/main). If anything unique exists, report it to the shepherd before building.

## Acceptance addition (queue PR review, 2026-12-06)

The ready-table marks guest ship cells unverified until origin/main has a `guest-ship-route` doctor entry in `mise/doctor/mise.toml`, and, unless `--no-deep` is passed, a passing `guest-ship-route` row (`tasks/py/ready_table.py`, guest ship cells). Acceptance therefore also requires: the `guest-ship-route` check (added by this PR) passes in the deep doctor run on the PR head before READY. After the merge, verify that origin/main carries the entry and that the ready table shows the guest ship cells verified; that post-merge check belongs to the lead, not to the PR.
