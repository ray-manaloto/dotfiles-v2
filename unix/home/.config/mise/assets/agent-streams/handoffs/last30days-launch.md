# Handoff: last30days-launch

unblocks: none

## State

- No PR exists. pr:ship did NOT reach READY: the sanctioned run exited 144 mid-pytest (68%, no pytest summary,
  no FAILED lines, so killed, probably by the hold or Mac load ~350), after the agnix output. Log: ~/dev/tmp/last30days-launch/ship.out
- Worktree: ~/dev/github/ray-manaloto/dotfiles-v2-last30days-launch, branch wt/last30days-launch, PLAN_ID 2026-12-06-last30days-launch
- Head: d280858dbf6aad01cff81d9bf9bb149825f9d4e2 (contains origin/main merge; tree clean; commits e761c5dd, 1060ad10)
- Stage 1 (round 1, 0 critical/high/medium; 3 low, 3 nit dispositioned) and Stage 2 (hk check --step dcg-launch-cases with a red-run) are recorded at d280858d.
- Bot comments: none yet (no PR).
- Not run on purpose after the LEAD HOLD: any new gate or ship.

## Delivered

Fixes 1, 2, 3, 6 from diag-dcg-last30days-2026-12-06.md: last30days:run/diagnose tasks (+ lib/last30days/launch.sh), hk step dcg-launch-cases
(tasks/py/dcg_config_cases.py + tests/fixtures/dcg-config-cases/last30days-launch.tsv), doc pointers, hint regex fix, dcg log_file.
Heredoc `--plan -` stdin passes through `mise run`; end-to-end run exit 0.
Red/green: task file removed -> "sanctioned task file missing" rc=1; sanctioned row on old form -> "want allow, dcg says deny" rc=1; restored -> rc=0.
Evidence: ~/dev/tmp/last30days-launch/red-green.txt, e2e-run.out

## Remaining

1. When a slot frees: `~/.local/bin/dotfiles-sanctioned --slot pr:ship --title "feat(last30days): launch the research engine through mise tasks dcg allows" --body-file ~/dev/tmp/last30days-launch/pr-body.md </dev/null` from the worktree (merge origin/main first if it moved, then redo Stage 1/2 for the new head).
2. Read any bot comments pr:ship lists and triage.
3. Lead/shepherd merges (pr:finish), then post-task-learn review, then pr:land.

## Notes

- dcg log_file records blocked command text (low finding, accepted).
- Do not add a dcg allowlist entry or file the upstream issue (owner order).

## Suggested skills

task-agent-brief, verification-altitude, post-task-learn, gh-watch-run

## Lead notes before re-ship

- The run was killed by the lead (shim-loop hang), not a test failure; re-ship only after sanctioned-shim-shrink lands.
- Research line still says openwiki/exa/firecrawl "not applicable": the owner requires every route; run them (or mark degraded with fallback) and update Stage 1 before re-ship.
- dcg log_file captures blocked command text: make sure ~/.local/state/dcg/blocked.log is created mode 0600 in its dir 0700, and note retention; add that to this PR.
