---
name: stacked-prs
description: >-
  Use when a change exceeds about 400 changed lines or splits into independently reviewable layers: split it into a
  stack of PRs with `gh stack` (github/gh-stack) instead of one large PR. Also use when a stacked PR needs a
  rebase, sync or merge.
---

# Stacked PRs with `gh stack`

A **stack** is an ordered chain of branches; each PR targets the branch below it, so a reviewer sees one layer's diff.
`gh stack` is mise-managed (`github:github/gh-stack`, pinned in the user-global mise `config.toml`); doctor check
`gh-extensions` proves it is linked at the pinned version. Requires `gh` >= 2.0 and git >= 2.36.

## 1. Decide to stack

Stack when the diff would pass about 400 changed lines, or when layers (schema, then logic, then wiring) can each be
reviewed and merged alone. Review rounds grow with PR size, so cut before the first review.
Done when each planned layer is under about 400 lines and builds on the layer below it.

## 2. Build the stack

```sh
gh stack init <layer-1-branch>      # trunk defaults to the repo default branch (main)
# commit layer 1
gh stack add <layer-2-branch>       # creates an empty branch on top; commit after it
                                    # (or: gh stack add -Am "message" stages, commits and derives the name)
# commit layer 2 (skip when -Am did it)
gh stack view --short               # one line per branch
```

Done when `gh stack view` lists every layer in order, bottom to top.

## 3. Submit, update, sync

- `gh stack submit --auto` pushes all layers atomically and opens one PR per layer, linked as a Stack on GitHub
  (new PRs are drafts; add `--open` for ready-for-review).
- After a review fix on a lower layer: `gh stack bottom` (or `down`), commit, `gh stack rebase`, `gh stack push`.
- After a layer merges: `gh stack sync --prune` fetches, fast-forwards trunk, rebases the rest, pushes, and deletes merged
  local branches.
- `gh stack rebase` stops on conflict (exit 3): resolve, `git add`, `gh stack rebase --continue`; `--abort` restores
  every branch.

Done when `gh stack view` shows each PR open with its base set to the layer below.

## 4. Merge

`gh stack merge` merges all layers up to the chosen PR in one all-or-nothing call (`--yes` skips the picker; a merge queue
on the base branch takes over the method). GitHub checks branch protection when it runs. Pass a PR number to merge only up
to that layer.

## 5. Repo workflow fit

| Step                  | Stacked-PR behaviour                                                                                                              |
| --------------------- | --------------------------------------------------------------------------------------------------------------------------------- |
| `worktree:new <slug>` | One worktree per stack is enough; `--base <ref>` branches a layer off another layer. Keep one writer per worktree.              |
| `pr:ship`             | Targets `main` only (see Gaps). Ship a layer whose base is `main` (the bottom one) as usual.                                      |
| `pr:finish` / `pr:land` | Both require base `main`. Merge the bottom layer, run `gh stack sync --prune`, then ship the next layer, one layer at a time. |

Merge bottom-up: a layer's PR is mergeable only after the layer below it landed or in the same `gh stack merge` call.

## Gaps (follow-up, not built here)

- `tasks/pr/ship` does not forward `--base` to `shipkit pr ship` (shipkit 0.1.2 accepts it), and
  `tasks/py/pr_ship_receipts.py` plus the Stage 1 diff (`origin/main...HEAD`) assume `main`, so an upper layer's receipts
  would cover every layer below it.
- `tasks/py/pr_finish.py` refuses any PR whose base is not `main` (`wrong --pr for this worktree`).
- The pre-push guard refuses a `wt/*` push that does not come from `pr:ship`, so `gh stack push` and `gh stack submit`
  cannot push `wt/*` layer branches. Name layer branches without the `wt/` prefix only with owner approval; the pre-push
  receipts then do not apply to them.

Until those land, ship the bottom layer through the full protocol and stack only the review split; ask the owner before
bypassing receipts for upper layers.

## Pitfalls

- Mutation locks cover `gh stack` processes only, not git, editors or agents. Keep every worktree that owns a stack branch
  idle while `rebase`, `sync` or `modify` rewrites history; a second lock holder exits 8.
- Stack metadata lives in `<git-common-dir>/gh-stack`, shared by all linked worktrees. A dirty or busy owner worktree stops
  the operation.
- `rebase` rewrites shas, so any receipt bound to a layer's sha needs a fresh review round afterwards.
- Never force-push by hand; `gh stack push` uses `--force-with-lease` after a rebase.
- Exit codes: 2 not in a stack, 3 rebase conflict, 7 rebase in progress, 8 locked by another process.
