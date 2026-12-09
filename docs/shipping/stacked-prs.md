# Stacked pull requests

## Tooling facts (verified 2026-12-09, #713)

- `gh stack` is the GitHub CLI extension `github/gh-stack`, **mise-managed** at
  `0.3.0` in the user-global layer (`unix/home/.config/mise/config.toml`,
  `github:github/gh-stack` with a postinstall that links it into `gh`).
  `command -v gh-stack` resolves to the mise install, `gh extension list`
  shows `gh stack github/gh-stack v0.3.0`, and on macOS doctor check
  `gh-extensions` proves the link stays pinned at the mise version (that
  check is `os = "macos"` only, so Linux containers are not doctor-verified).
  No project-local install is needed; a machine following this repo's mise
  config gets it.
- The agent-facing procedure is the `stacked-prs` skill
  (`unix/home/.agents/skills/stacked-prs/SKILL.md`). This page is the
  canonical workflow; keep the two in step when either changes.
- Requires `gh` >= 2.0 and `git` >= 2.36.

## When to stack

Stack when a change would pass about 400 changed lines, or when it splits
into layers (schema, then logic, then wiring) that can each be reviewed,
shipped and merged alone. Cut the layers before the first review round:
review cost grows with PR size, and each layer should land small enough to
review in one pass. One `wt/*` branch per layer; one worktree per stack is
enough (`mise run worktree:new <slug>`, with `--base <ref>` to branch a
layer off another layer). Keep one writer per worktree.

## Create a stack

```sh
gh stack init <layer-1-branch>      # trunk defaults to the repo default branch (main)
# commit layer 1
gh stack add <layer-2-branch>       # empty branch on top; commit after it
                                    # (or: gh stack add -Am "message" <branch>)
gh stack view --short               # one line per branch, bottom to top
```

Done when `gh stack view` lists every layer in order. Local-only proof
(2026-12-09, scratch clone, no remote): `init` + `add` + `view --short` /
`--json` produced the expected two-layer chain over `main`; `gh stack
rebase` refuses without a remote, so rebase/sync/submit are exercised only
against a real GitHub remote, never faked locally.

## Submit: two modes, pick deliberately

- **Ordinary parent-targeting PRs (the dotfiles-v2 default).** Ship the
  bottom layer to `main` first with the normal flow. After its branch is
  available on origin, fetch it and review the next layer with
  `mise run review:stage1 --head <sha> --base refs/remotes/origin/wt/<parent>`.
  Record Stage 1 and Stage 2 on that exact head; give each layer a distinct
  report path when working in one checkout. Run
  `~/.local/bin/dotfiles-sanctioned pr:ship --base wt/<parent>` from the
  upper branch; its receipt preflight counts only commits beyond that
  parent. Regular pull-request CI runs on both `main` and stack bases with
  read-only permissions. A real example as of 2026-12-09: PR #639 bases on
  `wt/freshness-gate` (point-in-time state; re-check before citing it).
- **Native linked stacks (`gh stack submit`).** `gh stack submit --auto`
  pushes all layers atomically and opens one PR per layer, linked as a
  Stack on GitHub (new PRs are drafts; add `--open` for ready-for-review).
  GitHub merges a native linked upper **together with all its lower
  layers**, which bypasses the per-layer `pr:finish` sequence below. Use
  this only when the stack owner and the lead coordinate it in advance, and
  finish a linked upper only after coordinating `gh stack unstack` with
  the owner and re-shipping the standalone PRs; the upper finish gate
  checks for native membership immediately before merging and will refuse.

## Sync and update

- On dotfiles-v2, ship a lower-layer fix, fetch origin, then merge its
  published branch into each affected upper branch in order. Review,
  verify and ship each resulting head against its parent. This preserves
  fast-forward pushes; never force-push by hand (`gh stack push` uses
  `--force-with-lease` after a rebase).
- For unpublished layers, `gh stack rebase` can update a local stack. It
  stops on conflict (exit 3): resolve, `git add`, `gh stack rebase
  --continue`; `--abort` restores every branch.
- `gh stack sync` fetches, reconciles and re-pushes a published stack
  (it never opens PRs; `submit` does that). Caveat: the pre-push
  `review-receipts` guard refuses any `gh stack push`/`submit` that does
  not create or fast-forward a matching `wt/*` ref, and requires a Stage 1
  receipt for every pushed head — so rewriting a published stack through
  `sync`/`push` is refused here; use the merge-the-published-parent flow
  above instead.
- Rebase rewrites shas, so any receipt bound to a layer's sha needs a fresh
  review round afterwards. Mutation locks cover `gh stack` processes only,
  not git, editors or agents: keep every worktree that owns a stack branch
  idle while `rebase`, `sync` or `modify` rewrites history (a second lock
  holder exits 8). Stack metadata lives in `<git-common-dir>/gh-stack`,
  shared by all linked worktrees. Exit codes: 2 not in a stack, 3 rebase
  conflict, 7 rebase in progress, 8 locked by another process.

## Merge: guardrails

- **Stack merges stay with the lead.** A task agent ships every layer to
  READY with `pr:ship` (bottom layer normally, each upper layer with
  `--base wt/<parent>`) and stops; it never merges, never runs
  `gh stack merge`, and never requests auto-merge. The lead merges with
  `pr:finish --base wt/<parent>` and the usual head, learn and comment
  arguments, under the owner identity. Finish checks the expected base and
  the configured CI jobs; the privileged OpenAI review workflow runs only
  on main-targeting PRs.
- Finishing into a parent retains the worktree and defers land. After the
  upper merge, fast-forward the parent, review and verify its new head,
  then ship it before finishing into main. Main-targeting PRs use the
  regular `pr:land` path.
- `gh stack merge` exists upstream (native stacks only; one all-or-nothing
  call), but it is **not a sanctioned merge path in this repo**: it would
  bypass `pr:finish`'s expected-head/base, CI-job, learn-receipt and
  per-layer receipt checks. Do not use it here, by lead or task agent
  alike; for a native stack, unstack with the owner first (above), re-ship
  standalone PRs, then finish each layer with `pr:finish`.
- Serialize PR retargeting with finish. GitHub's single-PR merge checks the
  expected head atomically. Finish also re-reads the base immediately
  before the request, but GitHub offers no atomic expected-base condition.
