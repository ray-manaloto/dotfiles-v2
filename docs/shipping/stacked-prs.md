# Stacked pull requests

Use a `wt/*` branch for each layer. Ship the bottom layer to main first. After its branch is available on origin,
fetch it and review the next layer with `mise run review:stage1 --head <sha> --base refs/remotes/origin/wt/<parent>`.
Record Stage 1 and Stage 2 on that exact head. Give each layer a distinct report path when working in one checkout.
Run `~/.local/bin/dotfiles-sanctioned pr:ship --base wt/<parent>` from the upper branch. Its receipt preflight counts only commits beyond
that parent. Regular pull-request CI runs on both main and stack bases with read-only permissions.

The lead can finish the upper PR with `pr:finish --base wt/<parent>` and the usual head, learn and comment arguments.
Finish checks the expected base and the configured CI jobs. The privileged OpenAI review workflow runs only on
main-targeting PRs. Finishing into a parent retains the worktree and defers land. After the upper merge, fast-forward
the parent, review and verify its new head, then ship it before finishing into main.

Use ordinary parent-targeting PRs for this sequence. GitHub merges a native linked upper together with all lower
layers. The finish gate refuses native stack membership (REST pulls `stack` non-null; `gh pr view --json` has no
`stack` field in gh 2.106.1) for every base up front, and re-checks immediately before merging. A REST payload
with no `stack` field at all also refuses fail-closed (`[U]`): absent is not the explicit null of a standalone PR.
Coordinate unstacking with the stack owner, verify each parent and re-ship the standalone PRs if the gate reports native membership.
Serialize PR retargeting with finish. GitHub's single-PR merge checks the expected head atomically. Finish also
re-reads the base immediately before the request, but GitHub offers no atomic expected-base condition.
