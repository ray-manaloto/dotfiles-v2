# Re-shipping a finished head

A worktree is finished when its head has a recorded review and verification and has passed the local gates. All
that is left is to push it and wait for CI. That step needs no agent session, no gate lane and no roster entry:

```sh
~/.local/bin/dotfiles-sanctioned pr:reship <worktree>            # check, then push and wait for READY
~/.local/bin/dotfiles-sanctioned pr:reship <worktree> --dry-run  # check every precondition, print the pr:ship command
```

The shepherd runs it on its tick for every `finished-unshipped` worktree ([stream state](../agent-streams.md#stream-state)).
The managed Claude settings allow exactly the sanctioned form (`Bash(~/.local/bin/dotfiles-sanctioned pr:reship *)`,
D129 form). `mise run pr:reship` (sanctioned-legacy-ok) would run the caller's own copy of the task, so it is never allowed.

## Preconditions

`pr:reship` exits 2 and prints one `pr:reship: refused: <reason>` line for every failing precondition below. The
exception is a read it cannot make: a missing worktree, origin, `origin/main` ref, or open and merged PR list.
That read is reported alone, because the other checks depend on it. For a missing, unreadable or unsupported
origin, check `remote.origin.url` in the worktree. The refusal omits the address because it can contain credentials.

- the path is a linked worktree of the caller's repository (not the main checkout), on a `wt/*` branch that has an open
  PR or pins a PLAN_ID in its `mise.local.toml`;
- the tree is clean;
- the Stage 1 and local-gate receipts cover HEAD, either directly or through a
  [proven merge of main](review-and-receipts.md#receipt-reuse-after-a-main-merge) with unchanged gate inputs.
  Stage 2 must cover the actual tree. When the merge changed it, run `--verify` there before reshipping.
- for an open PR, reship reads its target branch and forwards it to shipping. Only a target of `main`
  permits receipt reuse across a merge. Upper layers require exact-head receipts. An unknown target
  stops reship. A new PR defaults to `main`.
- HEAD is not on origin/main already and is not the head of a PR from this branch that was merged into main;
- HEAD contains the open PR's head, so the push is a fast-forward (it never force-pushes);
- with no open PR, `--title` and `--body-file` are given.

When a precondition fails, the head is not finished. It goes back to a normal stream: record the missing receipt or run
the gates, then ship through `pr:ship`.

## What it runs

With every precondition met, it runs `mise -C <trusted export> run pr:ship --skip-local-gates` in the worktree (with
`PLAN_ID` set to the worktree's pin). This is the same push and READY path as `pr:ship`:

- the receipt gates (`pr_ship_receipts.py`) and the pre-push receipt checks still run;
- a head that the pre-push review stopped (exit 3) goes through `pr:ship`, which has `--blocker-answer`;
- `--without <ai> "<reason>"` is passed on ([when it's allowed](review-and-receipts.md#leaving-one-ai-out-of-the-review---without));
- the pre-push hook rechecks the clean worktree and effective hk inputs before reusing the local-gate receipt;
- no gate:slot lane is taken (`pr:reship` is not a `--slot` task).

`pr:ship` prints the READY line. The lead merges with `pr:finish` as usual.

## Known limits

- The shared store protects the receipt of each unmerged `wt/*` tip (local or on origin). For a tip without
  its own receipt it also protects the first receipt back through consecutive two-parent merges. The reader
  still has to prove equivalence. Other receipts are dropped oldest first past 32 (`MAX_STORED_RECEIPTS`),
  and none when the branch state cannot be read (#1217). Doctor row `ready-pr-receipts` warns when a READY PR
  on a local `wt/*` branch has neither its own Stage 1 receipt nor a proven original in its worktree.
  A finished worktree whose receipts have been dropped from the store
  (an earlier commit, or a store written before #1217) is no longer `finished-unshipped`, and
  `pr:reship` names the missing Stage 1 and Stage 2. Re-record Stage 1 from the worktree's existing
  `reviews/stage1.md` (`--record --review-report`), then Stage 2 with a fresh `--verify --run ... --proof ...`.
- A finished head is told apart from merged work by the local `refs/remotes/origin/main`. A missing ref refuses (fetch
  it). A stale ref is backed by asking GitHub for the branch's PRs merged into main.
- `pr:reship` passes the sha it validated to `pr:ship` (`DOTFILES_RESHIP_HEAD`). `pr:ship` refuses, exit 2,
  when HEAD is any other commit just before shipkit starts. A commit made after that point fails the pre-push receipt
  checks. The caller's `PLAN_ID` is never passed on; only the target's own pin is.
- `pr:reship` runs `pr:ship` in the target worktree and adds that worktree to `MISE_IGNORED_CONFIG_PATHS`, so its own
  mise config cannot shadow the trusted export.
