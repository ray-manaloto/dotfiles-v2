---
name: stacked-prs
description: >-
  Use when a change exceeds about 400 changed lines or splits into independently reviewable layers: split it into a
  stack of PRs with `gh stack` (github/gh-stack) instead of one large PR. Also use when a stacked PR needs a
  rebase, sync or merge.
metadata:
  upstream-kind: original
---

# Stacked PRs with `gh stack`

A **stack** is an ordered chain of branches; each PR targets the branch below it, so a reviewer sees one layer's diff.
`gh stack` is mise-managed (`github:github/gh-stack`, pinned in the user-global mise `config.toml`); on macOS doctor check
`gh-extensions` proves it is linked at the pinned version (that check is `os = "macos"` only). Requires `gh` >= 2.0 and git >= 2.36.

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
- On dotfiles-v2, ship a lower-layer fix, fetch origin, then merge its published branch into each affected upper
  branch in order. Review, verify and ship each resulting head against its parent. This preserves fast-forward pushes.
- For unpublished layers, `gh stack rebase` can update a local stack. After a layer merges in dotfiles-v2,
  fast-forward its parent and repeat the parent's review and shipping gates.
- `gh stack rebase` stops on conflict (exit 3): resolve, `git add`, `gh stack rebase --continue`; `--abort` restores
  every branch.

Done when `gh stack view` shows each PR open with its base set to the layer below.

## 4. Merge

On dotfiles-v2, do **not** use `gh stack merge` (lead or task agent): upstream it merges all layers up to the chosen PR
in one all-or-nothing call (a merge queue on the base branch takes over the method), but here it would bypass
`pr:finish`'s expected-head/base, CI-job, learn-receipt and per-layer receipt checks, so it is not a sanctioned merge
path. The lead merges each layer with `pr:finish` under the owner identity instead (see §5); a task agent ships every
layer to READY with `pr:ship` and stops there, never running `pr:finish`. For a native linked stack, coordinate `gh stack unstack` with
the owner, re-ship standalone PRs, then finish per layer. (`gh stack merge` remains the upstream mechanism on other
repos with no equivalent finish gate.)

## 5. Repo workflow fit

| Step                  | Stacked-PR behaviour                                                                                                              |
| --------------------- | --------------------------------------------------------------------------------------------------------------------------------- |
| `worktree:new <slug>` | One worktree per stack is enough; `--base <ref>` branches a layer off another layer. Keep one writer per worktree.              |
| `review:stage1`       | Review the exact SHA of each layer. For an upper layer pass `--base refs/remotes/origin/wt/<parent>`. Preserve a separate report file for each layer. |
| `pr:ship`             | Ship the bottom layer normally. Ship each upper layer with `--base wt/<parent>` after fetching its published parent. Wait for READY on each PR. |
| `pr:finish` / `pr:land` | For an upper PR, supply the same `--base wt/<parent>`. Finish verifies the expected head and parent and defers main-checkout cleanup. Main-targeting PRs use the regular land path. |

On dotfiles-v2, publish ordinary parent-targeting PRs through `pr:ship`, then merge each through `pr:finish`.
`gh stack submit` creates a native linked stack. GitHub merges a linked upper together with its lower PRs.
Finishing a linked upper requires coordinating `gh stack unstack` with the owner and re-shipping the standalone PRs.
When an upper PR merges into its parent, the parent head changes.
Fetch it, fast-forward the parent worktree and repeat its review, verification and shipping gates before merging it.
The installed `gh stack push` and `gh stack submit` commands can create or fast-forward matching `wt/*`
refs. The pre-push hook checks every outgoing code head's receipts and report and refuses rewrites through those stack commands.

## Pitfalls

- Mutation locks cover `gh stack` processes only, not git, editors or agents. Keep every worktree that owns a stack branch
  idle while `rebase`, `sync` or `modify` rewrites history; a second lock holder exits 8.
- Stack metadata lives in `<git-common-dir>/gh-stack`, shared by all linked worktrees. A dirty or busy owner worktree stops
  the operation.
- `rebase` rewrites shas, so any receipt bound to a layer's sha needs a fresh review round afterwards.
- Never force-push by hand; `gh stack push` uses `--force-with-lease` after a rebase.
- Exit codes: 2 not in a stack, 3 rebase conflict, 7 rebase in progress, 8 locked by another process.
