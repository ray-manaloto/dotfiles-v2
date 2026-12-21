# Handoff: decisions-findable (current spec, rewritten 2026-12-06; scope add folded in)

unblocks: none (owner priority)

Queue position 1, right after agents-secrets-fd-leak (owner label: "Right after the fd-lock P0 (Recommended)", owner-decisions-2026-12-06-guest-firstrun.md line 80; lifted from HOLD). Two PRs, in order: PR 1 = fixes 1-5 below (already built, uncommitted in the worktree); PR 2 = fix 6 (cross-repo scope), stacked after PR 1 merges (shepherd proposal, to keep each review small).

## Goal

Make recorded owner decisions findable and enforced (owner: "the bigger issue is why i keep having to repeat this information").
Approved fixes 1-5: cited-id gate, cpp-standard import (`cs:D<n>`), rulings import (65 files), Stage 1 `governing_decisions` with a
path-to-scope map enforced by `pr:ship`, research-sweep route 0. Fix 6 (lead, from retro-2026-12-06-decision-scope.md, folded in): decisions get a scope, because D67 widened to all repos and nothing recorded it.
Git is the source of truth; the Vercel board is not involved.
Ship to READY with `~/.local/bin/dotfiles-sanctioned --slot pr:ship`, then stop; the lead merges. Reply format owed to the lead:
PR number, head sha, ids back-filled versus unsourced. Stop rule: 2 review rounds, then only critical, high or medium findings get commits (a medium is fixed or rejected with a reason; see the review amendments).

Background reading (do not copy): `~/dev/tmp/lead-2026-11-30/diag-lost-decisions-2026-12-06.md`,
`~/dev/tmp/lead-2026-11-30/research-llvm-endstate-and-decision-store.md` (section B), ROADMAP G44 / D100.

## Current state

- Worktree: `~/dev/github/ray-manaloto/dotfiles-v2-decisions-findable`; branch `wt/decisions-findable`; PLAN_ID `2026-12-06-decisions-findable`
  (plan attested; re-run `attest-plan.sh --target <PLAN_ID>` after any `task_plan.md` edit).
- HEAD `6525ac2018cca137688b7ae9255e17ff44c21ffa` (one commit on top of main `b114a421`). No PR yet.
- 18 uncommitted files (review fixes and lead rulings), all in the worktree; leave them in place:
  `_typos.toml`, `docs/decisions/cpp-standard-decisions.md`, `docs/decisions/decisions-log.md`,
  six files under `docs/decisions/rulings/` (drive-worker-decisions, hc-send-check-foreground, herdr-app-do-always-pass-id,
  hft-repo-route-replaces-pane-approval, no-wait-free-review-bots, questions-interactive-recommendation-first),
  `docs/decisions/scope-map.json`, `schemas/stage1_findings.schema.json`, `tasks/py/decisions_for_paths.py`,
  `tasks/py/decisions_log_check.py`, `tasks/py/pr_ship_receipts.py`, `tests/test_agy_history_fallback.py`,
  `tests/test_pr_ship_receipts.py`, `unix/home/.agents/skills/task-agent-brief/SKILL.md`,
  `unix/home/.gemini/config/hooks/agy-code-review-guard.py`.
- Scratch (not in repo): `~/dev/tmp/decisions-findable/` (red proof `red-cited.txt`, branch row extracts, `gatepc1.txt`).

## Verified / not verified

Verified:

- `python3 -I -B tasks/py/decisions_log_check.py` exits 0 on the worktree (with the uncommitted edits).
- Red proof: the new checker on an `origin/main` tree flags D32, D34, D43, D88, D99-D102, D105, D106, D155, D165, D173, D174
  (`~/dev/tmp/decisions-findable/red-cited.txt`).
- `privacy:scan`, betterleaks, typos, rumdl passed on the committed content; hk pre-commit passed for `6525ac20`.
- `decisions_for_paths.py --json docker/ubuntu/Dockerfile` lists D126 and the `cs:` LLVM ids.
- cs import equals the scratch copy `~/dev/tmp/lead-2026-11-30/_cppstd-decisions-log.txt` (blob 2cd92789...) apart from the `cs:` prefix,
  stripped trailing whitespace and one lint marker on the `cs:D155` row (the header names these).

Not verified:

- Full pytest after the fixes. The standalone Linux run on `6525ac20` was red: `uniqueItems` rejected by the guard's mini validator, lowercase
  `d155` needles in `tests/test_agy_history_fallback.py`, a missing `mkdir` in the new receipt tests. All three are fixed in the
  uncommitted edits but unrerun.
- The rename-bypass fix (`--no-renames`) and its new test; the regenerated embedded schema in the guard; hk on the uncommitted edits.
- Stage 1 round 2 has not been run; round 1 (read-only subagent, 10 findings) is described below. Stage 2 and `pr:ship` not run.
- The installed `~/.gemini/config/hooks/agy-code-review-guard.py` has no `governing_decisions` (its schema forbids extra keys): leave the
  field out of this PR's own Stage 1 report until the installed guard syncs, or check with the lead.
- `.claude/workflows/research-sweep.js` was not changed (shared validator-synced ROUTES block); route 0 is by-hand in the skill.

Round 1 findings, all addressed in the uncommitted edits except where noted: F1 high rename bypass (fixed, `--no-renames`); F2 cs import
header/`already` typo (fixed); F3/F4 option labels and a relay as owner quotes (D99 fixed; D32 now an unsourced collision row);
F5 dead scope globs (removed); F6 regex false positives (hardened); F7 global typos ignore (scoped to the file); F8 D4 partial
supersession (lead ruling 4 below); F9, F10 left as nits.

## Next steps, in order

1. First `git -C <worktree> merge origin/main` (never rebase; the worktree sits on b114a421, main has moved on, so expect conflicts in docs/decisions/decisions-log.md; resolve by keeping both sides, and keep the 18 uncommitted files). Do not start hk, pytest, `pr:ship-gates` or `pr:ship` until the shepherd releases a slot (gate:slot lanes; max 3).
2. When released: stage the named files (`git -C <worktree> add <files by name>`, never `-A`), then commit with `git -C <worktree> commit -F <file>` ending in
   `Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>` **only** if `! git -C <worktree> diff --cached --quiet` or `git -C <worktree> rev-parse --verify -q MERGE_HEAD >/dev/null` succeeds (check `rev-parse --verify -q MERGE_HEAD` rather than `.git/MERGE_HEAD`, because `.git` is a file in linked worktrees, and skip committing when nothing is staged and no merge is open even if unrelated untracked files exist). Fix hk complaints if any (hk is slow: agnix output is long).
3. Follow task-agent-brief step 4 on the clean commit, starting with `pr:verification-budget` and requiring `pr:ship-gates` to pass. Repeat on any review fix before recording receipts.
4. Stage 1 round 2: independent read-only reviewer on `git diff origin/main...HEAD` (never `code-review` branch target). Fix only
   critical, high or medium findings after that round (a medium is fixed or rejected with a reason). Fill `research` (8 routes), `verification_altitude` (`both`: hk/doctor check for repo-file facts,
   unit tests for gate logic), then `agy-code-review-guard.py --print-template --head <sha> --review-report <path>`, `--record`,
   `--verify --run ... --proof ...` (Stage 2 must be able to fail; use `--red-run` with the origin/main-tree red proof).
5. Confirm the gates and review receipts match HEAD. If `origin/main` moved, merge it (never rebase) and redo steps 3–5 on the new head.
6. `~/.local/bin/dotfiles-sanctioned --slot pr:ship --title "feat(decisions): make recorded decisions findable and enforced" --body-file <file> </dev/null`;
   body ends with `🤖 Generated with [Claude Code](https://claude.com/claude-code)`. Wait on the PR with `gh event listen`, never poll.
7. PR 2 (fix 6) after PR 1 merges: new worktree, same steps 2-7, red first on `decisions-cross-repo`.
8. Report to the lead: PR number, head sha, back-filled versus unsourced ids (below), and a `Research checked:` line.

Back-filled from verbatim sources: D35, D36, D38, D40-D44, D88, D97, D98, D99, D100, D102, D105, D106 (D99/D100 ruling text derived
from briefs, labelled so). Unsourced: D29-D34 (collision rows), D101. New lead-ruling row: D126.

## Lead rulings already given (record as lead rulings, not owner words)

The owner delegated technical decisions to agents ("you and the other agents own the projects... stop asking me these questions").

1. D29-D34: keep the `unsourced` collision rows citing commits `b6dcf542` and `5e95b933`; whichever branch merges first takes the ids,
   the other renumbers in its own PR; the gate accepts `unsourced`.
2. dotfiles-v2 D38 is MCP-versus-CLI; the LLVM per-environment ruling is `cs:D38`. Scope map and text must not conflate them (checked, none found).
3. D126 (status `active`, text from the lead): containers use the sha256-pinned LLVM release tarball (#418), amending `cs:D27`/`cs:D38`'s
   Linux apt clause; lead ruling under owner delegation, no owner quote. The scope map's LLVM scope includes D126.
4. D4 stays `superseded`, note "connector clause retained via D38"; no partial status.
5. Rows from unmerged commits are fine as they are (Source says so).

## Suggested skills

`task-agent-brief` (the contract), `verification-altitude`, `agentsview-finding-history`, `research-sweep` (route 0 text lives in this PR),
`post-task-learn` after merge, `stacked-prs` not needed. Habits: dcg blocks inline heredocs and `$(...)`; write scripts with the Write tool
then run `python3 <file>`; no secrets were handled; nothing in this file is sensitive.

## Fix 6: decision scope across repos (PR 2)

- Add an `Applies to` column to docs/decisions/decisions-log.md (`dotfiles-v2` | `all repos` | repo list) and rename the topic column `Topic`. Back-fill all 102 rows. D67 = all repos (owner label "Apply D67 to all repos (Recommended)").
- Add an `Enforced by` value for every `all repos` row (a check id, or `manual` with a reason).
- Doctor row `decisions-cross-repo` fails on: a missing Applies-to; an all-repos row with no enforcer; an enforcer missing from mise doctor/hk; an enforcer that does not cover every registered project repo. Red first: today every row lacks Applies-to.
- decisions_for_paths and research-sweep route 0 also return dotfiles-v2 `all repos` rows when run in any repo.
- Back-fill classification: the agent classifies every row it can from the row text and its source. Only true unknowns go to the owner, batched in one AskUserQuestion, and every option names the D-ids it affects (shepherd rule); check the option set for conflicts first.

## Merge rule for decisions-log.md (lead, 2026-12-06)

When resolving conflicts after merging origin/main, keep every row from main verbatim: owner quotes must survive byte for byte. As part of Stage 2, compare the owner-quote column of docs/decisions/decisions-log.md by decision ID: every row present in origin/main must exist in the merged result with a byte-identical quote (fail on any missing or changed row), and report newly added IDs separately. Attach that comparison as evidence.

## Scope add (lead, 2026-12-06 18:50)

Add an upstream-fix-sha field to decision records plus a pinned-tag-contains row: the row fails when a pinned tag does not contain the recorded fix sha (example: shipkit v0.1.5 lacks 630d8ab).

## Review amendments (queue PR review, 2026-12-06)

1. Before merging origin/main, preserve the uncommitted edits: stash the named files and restore them after the merge (no hook runs). Commit them instead only after the shepherd has released a slot, because the commit starts hk's pre-commit steps — after staging the named files in Step 2, commit only if `! git -C <worktree> diff --cached --quiet` or `git -C <worktree> rev-parse --verify -q MERGE_HEAD >/dev/null` succeeds, skipping any no-op commit when nothing is staged and no merge is open (even when unrelated untracked files exist). Git refuses a merge that would change a path with local edits, and `docs/decisions/decisions-log.md` is one of them. Ignore the earlier instruction to keep all files in place during the merge.
2. Stage 1 round two: a valid medium finding is fixed (a fix commit is allowed). Reject a finding only with a valid reason. A deferred medium blocks `--record`, so every medium is fixed or rejected.
3. `Enforced by: manual` with a reason satisfies the `decisions-cross-repo` rule: a manual row is exempt from the checks that need an enforcer in `mise doctor` or `hk` and coverage of every registered repo. State that exemption in the rule and in its red-first test.
4. PR 2 starts after PR 1 merges. The lead resumes this stream (SendMessage to the shepherd) once PR 1 merges, and the agent then builds PR 2 in the same worktree.
