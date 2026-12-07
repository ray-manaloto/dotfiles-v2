# Handoff: worktree-audit-classify (no slot, read-only) (shepherd, 2026-12-06; lead rulings b, c)

unblocks: none
The shepherd launches it with agents:launch; FIRST no-slot launch (lead ruling: 38 local-only branches hold commits on no remote, a data-loss risk). No gate slot; no repo edits; no deletions.
STEP 0 (before any classification): for each local-only branch and worktree commit set in the audit, create a verified `git bundle` under ~/dev/tmp/branch-bundles/ (outside Spotlight; `git bundle create`, then `git bundle verify`; record the path, ref and tip SHA). Backup only; the repo is not modified.
Input: ~/dev/tmp/lead-2026-11-30/worktree-audit-2026-12-06.txt (`mise run worktree:audit`, 78 entries: local-only 38, no-commits 25, pushed 6, merged 5, behind 1, squash-merged 1, upstream-gone 1). Never run --prune-merged.
Do: for every entry not merged-and-clean, run a line-level uniqueness check against origin/main (branch-delete due diligence: is any content unique, and is a verified `git bundle` needed before anything is deleted). Classify each as merged-and-clean / unique-commits / stale-with-PR / unknown. Priority list: PRs #431 (harness-native-manifest), #430 (mcp-cli-rule-scrub, D29 MCP-versus-CLI, may carry decisions), #315 (session-retro-skill); then every local-only worktree whose commits are on no remote (data-loss risk, e.g. last30days-launch, guest-tool-state, pc-unattended-boot, deps-bulk-*, g17-scan-before-publish, harness-parity).
Output: one table file in lead-2026-11-30/ with entry, class, evidence (command + output line), and a proposed action; every drop proposal names its PR or worktree. The lead takes the drop questions to the owner as one batch. Nothing is deleted or closed by this stream.

Scope add (lead, 2026-12-06 evening): worktree-audit-classify gets a finished-unshipped row: Stage receipts at HEAD and no PR older than 2 h, or Stage receipts at HEAD with HEAD different from the PR head (stale PR).
