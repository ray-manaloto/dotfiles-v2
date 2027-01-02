# PR finish

Start with [review and receipts](review-and-receipts.md#steps). The [lock-step sync](lockstep-sync.md#lock-step-sync), [stacked pull requests](stacked-prs.md#stacked-pull-requests), and [shared gate slots](gate-slots.md#shared-gate-slots) have their own pages.

3. **Ship**: `~/.local/bin/dotfiles-sanctioned --slot pr:ship [--title T --body-file F]`. The task is re-runnable and reads state before every step:
   preflight (`wt/*` branch, clean tree, no auto-merge request on the PR yet — repository `allow_auto_merge` stays
   `false` until the post-merge re-enable step in step 6 below, because shipkit 0.1.6 still pinned on `main`
   refuses `pr:ship` while it is `true`; the pinned shipkit 0.1.7 (`v0.1.7`) warns on the repo-level setting
   instead of refusing once it lands and hosts sync, while still refusing a PR that already carries an
   auto-merge request)
   → local gates → push →
   find or open a draft PR → verify the local Stage 1 receipt for its head → mark ready → wait → bot sweep → verdict.
   Plain docs can pass the push hook without receipts. Promoting a draft still requires a valid Stage 1
   receipt, including for docs. Other harnesses keep their independent Stage 1 review.
   Drafts run the normal CI path classification and required checks on open and update.
   No AI review of ours runs on GitHub (D259). Batch review fixes into one push per reviewed head.
   Managed Claude settings deny direct git pushes with rules anchored on the command (`git push`, `git -* push`,
   `HK=0 git push`, `bash -c`, `mise exec --`; D93), so the word `push` in a `pr:ship --title`, `gh run list --event push`
   or `git log --grep push` is not blocked. Agents publish refs only through `pr:ship`,
   `proof:publish --worktree <dir> --branch <name>-proof` (throwaway branch, hooks on) and
   `release:tag --repo <key> --tag <vX.Y.Z>` (allowlisted repository), each started as
   `~/.local/bin/dotfiles-sanctioned [--slot] <task> <flags>` (see "Pinned sanctioned tasks" below). The `mcp-policy` check
   (claude-permission-corpus) and `claude-permission-drift` keep this true.
   **Receipt gates** run through `tasks/py/pr_ship_receipts.py` before `shipkit pr ship`. These apply to `wt/*` branches even with `--skip-local-gates`. The plan check runs even without a receipt. The pre-push `review-receipts` step still requires one.
   - For the standing agy reviewer, write `<slug>-<sha8>.json` in `$HOME/dev/tmp/agy-review-queue/`.
     Include `worktree`, full `sha`, `base`, `plan_id`, `requester_tab` and `brief`. All Codex pre-push
     reviews go to the two standing agy tabs. Each handles up to three requests concurrently. Discover
     the live tabs and ring an available reviewer's one-line doorbell. Before starting, the reviewer
     atomically renames the request to `<slug>-<sha8>.claimed-<tab>.json`, checks HEAD, writes
     `.planning/<plan_id>/reviews/agy-stage1-<full-sha>.md` and returns a sibling `<slug>-<sha8>.result.json`
     with the verdict, full 40-character `sha`, report path and severity counts. Promotion and merge both
     check the full SHA, the recorded report digest and its full-SHA path. A legacy PASS requires a fresh review.
     Record the passing pool report with its original filename. Only a proven unchanged PR diff after a
     main merge can retain the original review. If a request remains unclaimed for **over 30 minutes**, the shepherd may
     route it to `mise run review:stage1`. Record that report with
     `--summary 'review:stage1 fallback: agy request unclaimed for N seconds'`, replacing N with the
     observed elapsed seconds. A claimed review continues in the pool unless its engine is depleted.
     Under the D24 amendment, quota or subscription depletion has its own route. The lead or shepherd records
     `verdict: REROUTED`, `reason: quota-depleted`, the full `sha` and a `depleted` object in the sibling result
     file. Each depleted engine maps to its known reset time (ISO 8601 with a time zone), or JSON `null` if unknown.
     For example, `{"agy":null}` selects Codex, `{"codex":null}` selects agy, and both keys select Claude.
     The independent fallback reviewer sets the findings block's `reviewer` to exactly `codex`, `agy`, or
     `claude`. Recording the passing report stores that engine in the receipt. Promotion checks the selected
     engine and full SHA against the reroute. At merge, the gate rechecks the receipt commit, tree and
     report digest, then verifies the recorded timeout or the depleted engines and selected reviewer.
     Promotion binds the accepted quota result's SHA-256 digest to the Stage 1 receipt. The same result
     must still be present at merge, including when a different harness finishes the PR.
   - *Main moved*: ship a mergeable branch as it stands. A `BEHIND` status alone requires no merge or local gate run. The merge queue tests the result on current main. For a conflict or a required change from main, merge only what is necessary and follow [Receipt reuse after a main merge](review-and-receipts.md#receipt-reuse-after-a-main-merge). Leave the original reports, queue results and receipt SHAs intact.
   - *Plan files* (#126). In a repository with `.mode`, shipping checks the active plan even after a Stop reminder. It checks whether entries exist. People still judge their quality.
     Record results or file pointers in `findings.md` and checkpoints in `progress.md`. Add a row to `## Errors Encountered` in `task_plan.md` when the progress error table or a worker ledger records a failure.
     Keep the plan within the plugin's prompt preview. Update the current phase with `- **Status:** in_progress`. A plan last edited over a day before the latest commit counts as stale.
     After verifying intentional edits run `sh ~/.local/share/agy-pwf/current/.agents/skills/planning-with-files/scripts/attest-plan.sh --target "$PLAN_ID"` at the checkout root.
     In plan folders with `requests.md`, name a decision list from the checkout or `DOTFILES_SCRATCH_ROOT` in the plan or request file. Include each ID in the first column of a request row. Several IDs or a range can share a row, and a part such as `D402-5` counts for D402. Rows moved to `requests-done.md` in the same folder still count.
     Claude, Codex and Antigravity ask once after changed files, a new commit or five new progress lines. Set `PLANNING_DISABLED=1` for one-shot jobs.
     Claude and Codex show gaps before compaction. Codex restores them afterwards. Antigravity has no compaction event, so it shows changed gaps before a model call.
     Hook errors log a warning and let the session continue. Shipping requires a successful check.
   - *Empty Errors table*: also refuses when `.planning/<PLAN_ID>/task_plan.md` has no data row under `## Errors Encountered` and either the recorded `stage1-findings` JSON lists a critical/high/medium finding in any round, or the branch has more than 3 non-merge commits after its first. Only the JSON block is read, never the prose.
   - *PR head lag after a push* (fixed; learn proposal `prop-1ee41ada06cc`): GitHub can still report the old PR head right after a push, which used to refuse with `#N head is X, expected Y`. `shipkit` 0.1.2 converges the head event-driven (`--head-wait`, accepts 1-600 s, default 60 s) and logs the wait; `tasks/pr/ship` passes `--head-wait 300` (override with `--head-wait <seconds>`) and refuses a `shipkit` that lacks the flag. A genuinely moved head (someone else pushed) still exits 3 after the wait. `pr:finish` and `pr:land` do not call `shipkit pr ship` and need no wait.

4. **Wait** (inside `pr:ship`): a directly gated `~/.local/bin/dotfiles-sanctioned --slot pr:ship` releases its lane when the push
   succeeds, including when the remote branch is already up to date. Shipping reads the required checks for the head commit, runs
   `gh event listen --resource <PR> --event ...check_suite.status.changed.v1,...head.changed.v1,...state.changed.v1 --timeout 10m`,
   then reads state again. Events are not replayed, so state is always re-read after a wait or timeout. The task stops on a
   red required check (exit 1), on a moved head (exit 3), after `--max-waits` (exit 2; re-run to resume), or when the GitHub
   API fails three times in a row (exit 4). It refuses up front (exit 3) when a workflow that produces a required check is
   `disabled_manually` or `disabled_inactivity` (such a check can never start), and a required check with no check run on the head
   after the waits is reported as `NOT STARTED`, distinct from a failed one. No sleep loops; if event streams are unavailable it falls back to a 60 s re-read.

5. **Bot sweep**: read every bot line comment once and handle them in
   [one batched fix round](review-and-receipts.md#one-batched-fix-round-per-push) (back to step 2 for that commit).
   At most three pushes for one cause; after that, report to the owner.
   At READY the task agent reports the exact head, the earlier review ID and proposal dispositions to the lead,
   then stops. Only the lead proceeds to merge.

6. **Merge** (the lead's step in every environment, D103). The task agent stops at READY. The lead checks the clean READY head, its shipping evidence, bot comments and required checks through `pr:finish`. Do not repeat `hk check --all` on a qualified head, even if the shipkit hint suggests it. The queue runs CI against current main. To enqueue, `pr:finish` runs
   <!-- merge-form: queue -->
   `gh pr merge N --merge --match-head-commit <sha>` (the form the owner's auto-mode policy allows). `main` has had a merge
   queue since 2026-12-11 (ruleset `main: required CI`, `merge_queue` rule), so on `main` the call only enqueues the PR
   and carries **no** `--author-email`: on a queue branch `gh` always sends `enablePullRequestAutoMerge`, and GitHub
   rejects a no-reply `authorEmail` there with the misleading "does not have a verified email" (issue #812); with the
   owner's "keep my email private" setting the queue writes the no-reply address on the merge commit anyway (the authors of
   recent `Merge pull request` commits on `main` show it). A branch
   without a queue (a stack parent `wt/*`, or a repository with no queue rule) keeps
   `--author-email <owner noreply>`. The merge hint `pr:ship` prints still carries `--author-email`: it is wrong on `main`, so use `pr:finish` or drop the flag. A moved head makes the merge fail closed.
   **Auto-merge (capability after the 0.1.7 pin lands, request lead-only, land still mandatory):** the repository
   flag stays `false` until this pin bump is on `main` — shipkit 0.1.6, still pinned on `main`, refuses `pr:ship`
   while it is `true`. After the merge lands and `pr:land` (steps 7-8) has synced hosts to shipkit 0.1.7, the lead
   re-enables it as a post-merge step: `gh api -X PATCH repos/ray-manaloto/dotfiles-v2 -F allow_auto_merge=true`,
   then verifies `gh api repos/ray-manaloto/dotfiles-v2 --jq .allow_auto_merge` prints `true` (if an external
   flip-back is observed, re-apply once and report it). The capability only permits a per-PR request; nothing
   merges until a request exists and the active ruleset's three required checks pass (`Lint, Gates, and Tests`,
   `Bootstrap Convergence`, `Image Build`; non-strict, RepositoryRole bypass `always` — see
   [review and receipts](review-and-receipts.md#decision)).
   The lead requests it only after READY, validation of the receipts and the bot
   sweep pass:
   `gh pr merge N --auto --merge --match-head-commit <full sha>` (plus `--author-email <owner noreply>` only on a
   branch without a merge queue); cancel with
   `gh pr merge N --disable-auto`. Order matters: at READY the required checks are already green, so requesting
   `--auto` merges or enqueues immediately. Requesting it early would bypass the lead's remaining checks.
   That form is lead/owner-terminal only, not a Claude-lead form: managed Claude policy allows a Claude lead only
   the `--merge` form above (never `--auto`), and `pr:finish` does not request auto-merge.
   On a queue branch the `--merge` form is itself the enrollment; `pr:finish` then waits for the real merge (below).
   This is option (b) — request only after receipts — over fire-and-forget (a): `pr:finish` already enqueues
   the PR (or merges directly on a non-queue branch) once checks are green, and the `--auto` form exists so a non-Claude lead can record the merge
   intent on the PR itself; requesting it earlier would let required CI alone bypass the local gates and review
   receipts. When an auto-merge fires,
   steps 7-8 (`pr:land`: learn review, plan close, main fast-forward, lock-step sync) are still mandatory —
   `pr:finish` skips the merge for an already-MERGED PR at the same sha, checks the review and runs `pr:land`.
   The lead handles landing while [automatic watcher landing](#landing-merged-worktrees) is off.
   The merge queue is enabled on `main` (2026-12-11; see the decision note in review-and-receipts). The doctor check
   `merge-form-docs` reads the live ruleset and fails when the `merge-form` marker above disagrees with it.
   **`pr:finish` reference** (the lead's single command for steps 6-8 instead of running them by hand):
   `~/.local/bin/dotfiles-sanctioned --slot pr:finish --pr N --sha <full sha> (--proposals <file.json> | --no-new-proposals --reason <text>) [--ack-comments <ids>] [--dry-run]` runs steps 6-8
   from the task worktree under mise's `python3` and waits for the merge itself, so a lead needs no wrapper or watcher around it.
   [The result](#the-result-of-prfinish) says what happened. Before it merges it checks, in order: local `HEAD == --sha` with a clean tree; PLAN_ID (from the
   worktree's `mise.local.toml`, ahead of the environment); every learn input — pure-local, so a bad one refuses before any network gate (a plan that
   logged errors with no proposals needs `--plan-error-ref`; the `task_plan.md` path, `--plan-error-ref` shape, `--reason` substance for an
   error-logging no-proposals review, and `--closes-proposal` ids present in the learn ledger); PR head, required checks and `MERGEABLE` (a short
   bounded re-read while GitHub says `UNKNOWN`); and unaddressed bot comments on both `/issues/N/comments` and `/pulls/N/comments` (refuses unless each
   id is in `--ack-comments`; see [a bot's own confirmation](#a-bots-own-confirmation)). A reply counts as an answer only with readable timestamps. Comments left by the retired OpenAI review (D259) need no ack. Dry runs are read-only.
   The selected repository must match `origin` and both PR branches must belong to it. Each comment page must be an array with a known author and ID per comment.
   Only `Lint, Gates, and Tests` and `Bootstrap Convergence` on a dotfiles-v2 PR to `main` may skip. The skipped job IDs and the successful
   `Changes` classifier must share a CI run attempt at the READY head with one `docs_only=true` result. When `.shipkit.toml` supplies the required checks, each must pass.
   Agents cannot run raw `gh workflow run`; use `~/.local/bin/dotfiles-sanctioned gh:dispatch --workflow <file> -f <input>=<value>`;
   it dispatches only workflows and inputs in `gh-dispatch-allowlist.json` (repository and `main` ref pinned) and refuses anything else with exit 2.
   To answer a bot comment that `--ack-comments` would otherwise just acknowledge, reply with `~/.local/bin/dotfiles-sanctioned gh:reply --pr N --comment-id ID --body-file F`
   (a review-thread reply) or `... gh:reply --issue N --body-file F` (an issue or PR comment). It posts only to those two endpoints, in the caller
   checkout's `origin` or `--repo ray-manaloto/<name>` (any other owner is refused), so guest project leads use it for their own repositories too. It
   reads the body from a UTF-8 file of at most 32 KiB, calls `gh` by its resolved absolute path (the App-lease `gh` in a guest) and refuses everything
   else with exit 2. Its end state is `shipkit pr reply`.
   **A commit shipped with `pr:ship --no-ai`** needs no learn input: `pr:finish --pr N --sha <sha>` alone records no learn review and
   calls `pr:land --skip-learn-check`. It refuses while the PR has no "Not reviewed" comment for
   that commit. Required checks, the main sync proof and `--ack-comments` for bot comments still apply. See
   [review and receipts](review-and-receipts.md#shipping-without-any-ai---no-ai).
   **Main sync proof (#939, #963).** For `ray-manaloto/dotfiles-v2` PRs into `main`, the gate reads the remote head before the bot
   sweep and again before requesting a merge. `mise run sync:red` shows the same proof. A running sync blocks a merge
   without the override: wait for it to finish and retry. With the lead override (D155), a running sync does not block when the
   last finished verdict is the red run `--red-sync-run` names: the gate prints the `RED-SYNC OVERRIDE` line plus that a sync is
   running, and the land coalesces into one more sync at the latest `main`. A green last verdict
   or no finished verdict still blocks while a sync runs. A missing, unreadable, stale, `partial` or `synced-unverified` result blocks.
   Only a full `ok` sync at that exact commit covers the fixed targets and the project guests discovered on that run.
   The verdict lists held targets. A `skipped` run synced nothing and a successful explicit `--targets` run leaves the prior verdict in force.
   A newer failure blocks until a full run goes green. Run `mise run sync:all` from the up-to-date main checkout.

   Only the lead may merge the fix or revert for the named failure with
   `--red-sync-run <run id> --red-sync-reason "<20+ chars>"`. Before requesting the merge, finish saves the PR, head, plan, run and reason in
   `~/.local/state/dotfiles-v2/lockstep/overrides/<pr>-<digest>.json`. This records an attempt even if the merge fails. Identical retries share
   a record. A recovery review includes the override. The existing review stays intact.
   To revert, run `mise run worktree:new revert-<slug>`, then `git revert -m 1 <merge sha>` there and ship it like any change.
   The launcher drops `XDG_STATE_HOME` so it cannot redirect the receipt lookup. A dry run warns on refusal. Queue admission
   can precede landing by minutes, so multiple requests can still observe the same head before either lands.
   Before any merge or ledger write it refuses when the PR has no usable commit timestamp (`pr:land`'s review window cannot be computed; `--dry-run` warns).
   It then merges with exactly the sanctioned command (skipped when the PR is already MERGED at the same sha or already in the queue). It reads `isMergeQueueEnabled` for the PR
   (a GraphQL read; `gh pr view --json` has no such field): when true the command omits `--author-email`, and after the call
   `pr:finish` waits for the actual merge with `gh event listen --event com.github.pull_request.state.changed.v1` (a 60-second first slice, then 10-minute slices that re-read the
   queue entry and auto-merge request, 90 minutes in total; no sleep loop) before checking the recorded review. A PR that leaves the queue unmerged is refused with the URL of the `merge_group`
   run that failed. After every merge it reads the PR from GitHub again: only `MERGED` at the shipped head, into the expected base, with a merge commit counts. If `gh pr merge` still fails with "does not have a verified email", the output adds the real cause (issue #812).
   It reuses the review from [step 1](review-and-receipts.md#steps). During recovery it can record missing proposals and a review
   with the plan digest, absolute plan path and repo root. It verifies the review in step 7, runs `learn:mark --status shipped`
   with the merge sha for each `--closes-proposal <id>`, runs `pr:land`
   and prints the merge sha and the main checkout's branch and head. The repository comes from `gh repo view` (or `--repo`). `--dry-run` runs the read-only checks, turns a learn-input or bot-comment refusal into a warning and carries on past it, so one dry run can surface both kinds of blocker together (some other refusals — a head-sha mismatch, failing required checks, not `MERGEABLE`, stack membership — still stop a dry run, and within the learn inputs the first problem found is the one reported), and prints the rest.
   A re-run after a late failure skips the merge and the gates, and does not record the review twice.

7. **Verify the existing review**. The lead checks that `pr:land` can find a finished review for the pinned
   `plan_id` at or after the first PR commit. Later commits do not invalidate it. The task agent records it
   before final review and tests. Only recovery needs a missing review recorded here. D7 and the owner-only skip policy still apply.

8. **Land** (no owner prompt): `mise run pr:land` from the merged worktree. It refuses unless the PR is MERGED at the
   worktree's exact head, the tree is clean and the review from step 1 passes step 7; then it fast-forwards the main
   checkout, checks the merge commit is on `main`, runs `mise deps uv` there when `mise deps uv --explain` reports the
   `.venv` stale after a `uv.lock`, `pyproject.toml` or Python version change (bounded, warn-only, so `py-deps-fresh` passes on the next
   hk run), runs bounded warn-only `mise deps bun` there for the `research-workflows` doctor check, removes the worktree and its `wt/*` branch with `worktree:rm`, runs `learn:heal --check`, and runs the full live
   `mise doctor project` (host scope) on the merged `main`, printing the full output. A red check returns nonzero from land, and 13 from finish.
   The merge has already happened and recovery sync still starts. It also prints the warn-only `roadmap-drift` lines (a `ROADMAP.md` "Remaining:" entry naming a path now
   on `main`); fix those on `main`. After the roadmap check, it re-applies rendered dotfiles through `tasks/pr/land-dotfiles --apply`: when
   `mise -C ~ dot status --json` reports an entry `differs` or `missing` after the fast-forward (for example
   `~/.codex/AGENTS.md` after a change to `unix/home/.agents/AGENTS.md`), it runs `mise -C ~ dot apply`, re-checks and prints
   what it applied; a `source_missing` entry only warns, because apply cannot fix it. It acts only when the main checkout is on
   `main` and `~/.config/mise` resolves into it (the `pre-dotfiles` guard refuses worktree dotfiles).
   Before any of those steps, `land-post` runs `tasks/py/plan_close.py`, which marks the landed `PLAN_ID`'s open phases `complete` through the
   planning-with-files `phase-status.sh` (re-attesting) and appends a `Landed: PR #N merged <sha>` line to `progress.md`; shipkit copies the plan into
   main only after the hook, so it closes the worktree's plan. A phase with a `Carried forward:` line stays open and is reported; a missing or invalid `PLAN_ID` closes nothing and warns. shipkit 0.1.1 reports a
   failing `land-post` hook as a warning and exits 0 (verified against `shipkit pr land` in `tests/test_pr_land.py`), so
   `tasks/pr/land` re-runs the same helper read-only (`--check`) after shipkit returns and exits 1 with an ERROR while entries
   still differ. It then closes the finished Herdr agent tabs that worked in the removed worktree
   (`shipkit herdr tidy --apply --cwd`). Shipkit refuses removal when another live agent occupies the worktree.
   Shipkit 0.1.10's `--force-live-tabs` tries to record resume IDs via the retired `roll:session` task and can stop working agents.
   Guest finishes never use it. Self-land hands off to an independent terminal
   in the main checkout before closing the caller. Its result and log live under `~/.local/state/dotfiles-v2/land/`.
   Use `mise run pr:land --resume <pr>` from main to finish an interrupted handoff. Verify the
   change is live afterwards. For tabs left by worktrees landed some other way, `mise run herdr:tidy` lists finished agent
   tabs whose folder is gone, and `--apply` closes them (`--keep a,b` protects named tabs).
   If the host mise binary is below the landed `min_version`, `land-after` skips its mise steps, still starts the lock-step sync, and exits 1 with the
   `mise self-update <version> --yes` command as its last line; run it in a terminal (mise refuses `mise run pr:land --resume` before the task starts, so the
   guard inside it cannot repair that state), then resume a handoff land or run `mise run sync:all`.
   Plans that landed before `plan_close.py` existed stay open: `mise run pwf:landed-audit` (read-only, one `gh pr list`) buckets every
   main-checkout `.planning/<PLAN_ID>` as `closed`, `merged-open`, `unmerged`, `unknown` or `carried-forward`. `merged-open` needs a MERGED PR
   from `wt/<slug>` or `agent/<slug>` (slug = PLAN_ID minus its date prefix) merged on or after the plan date, newest for that branch, whose merge
   commit is on `main` and whose branch has no newer unmerged commits; a name alone, a shared slug (archived plans count) or an unverifiable merge is `unknown`, and a blocked or deferred phase is `carried-forward`. `--apply` (main checkout, branch `main`) runs
   `plan_close.py` and `set-active-plan.sh --archive <id> --yes` for `merged-open` plans, and only the archive for a `closed-unarchived` plan (closed, a `Landed: PR #N merged <sha>` line in `progress.md`, verified merged PR), so a failed archive is retried by the next run; it skips a plan whose worktree still exists.
   The warn-only doctor check `landed-plan-open-phases` prints a WARN for each `merged-open` or `closed-unarchived` plan and skips when `gh` is offline.
   Before the blocking doctor, `pr:land` triggers the background lock-step sync of the new `main` to every target (see [Lock-step sync](lockstep-sync.md#lock-step-sync)); it never blocks the land.

## The result of `pr:finish`

The last line a run writes to standard output is `PR-FINISH-RESULT {json}`, also when it is refused or stopped by a signal. mise and `gate:slot`
print their own `ERROR task failed` to standard error, so in a log that holds both, look for the prefix and not for the last line. The launcher, `gate:slot` and
mise pass the exit code on unchanged.

| Exit | `result` | Meaning | Next |
|---|---|---|---|
| 0 | `merged` | GitHub confirms the merge and every step ended well (`dry-run` for a dry run without a hard refusal) | nothing |
| 1 | `refused`, `left-queue` | not merged (after bad input, which is refused before GitHub is read: this run merged nothing); `run` names the failed `merge_group` run of a PR that left the queue | fix the `reason`, then run it again |
| 10 | `merged-incomplete` | merged, but not landed: the learning record or the landing failed; `merge_commit` names the merge and `reason` the failure | never merge again; fix the `reason`, then the same command skips the merge and finishes the rest. Stopping a run can cut the landing off halfway: when `pr:land` has ended, run the same command again; if this machine's worktree is already gone, run `mise run sync:all` from the main checkout. After a hand-over to the Herdr worker, run `mise run pr:land --resume <pr>` from the main checkout instead |
| 11 | `queued` | the wait ended or was stopped while the PR was in the merge queue | the same command waits again |
| 12 | `unknown`, `merged-elsewhere` | GitHub could not be read, or the run was stopped before it had read the queue, or another finisher or a landing worker holds this PR, so nothing is claimed; or GitHub merged the PR at another commit or into another base | read the PR on GitHub before anything else |
| 13 | `merged-checks-red` | merged and landed; only live doctor checks are red | fix the checks in `live_checks`; the merge is done |
| 14 | `merged-held` | GitHub merged the PR. The guest kept its worktree and branch because safe deletion must wait for the hold. | After release, repeat the same `pr:finish --guest` command. It skips the merge. |

Any other code comes from the launcher (2) or [`gate:slot`](gate-slots.md) (64, 70, 73, 75, 126, 127): `pr:finish` did not run and there is no result line.
Without a result line nothing is known about the merge. One case keeps its exit code: when nobody reads the output of a stopped run for two seconds,
the run ends with the code from the table, and its result line is cut off or missing.

`merge_commit` is set only from a read of GitHub. `live_checks` lists each red check, where it ran, and its state `before_merge`: `red`, `flaky`
(green on a second run), `not red`, or `unknown`. That state comes from this host's last lock-step sync record, read before the merge request. A check that timed out counts as red. A doctor
that ran out of time is listed as `mise doctor project did not finish`: its other checks are not known. The state is
`unknown` when there is no complete record, for the doctor of a guest, and when the PR was already merged at the start. `unknown` never means that the check was red before.

**Never hide the exit code.** The refused merge of #1830 looked finished because another command followed it on the line (#1847). `gh-flag-guard.py`
refuses `gh pr merge` and `pr:finish` followed by `;`, a new line, `|`, `||` or `&`, or placed inside `$(...)`, `tmux` or `screen`, or behind `!` or `if`. Use `&&` with single commands, or `> file 2>&1`
and read the file in the next call. The guard runs for Claude and Antigravity. Codex has no such hook, and no hook can see into a script file, so a script that calls `pr:finish` must
end with its exit code and must read the result line of this run only (a log that is appended to can hold an older one).

### A bot's own confirmation

Graphify answers its own finding with `Addressed in [<sha>](<commit link>): <one sentence>` when a commit fixed it. That reply is a bot comment like any
other: it is not settled by our answer above it, and it needs its own ID in `--ack-comments`. No rule can tell whether the sentence only confirms the fix or
names a new fault, so somebody has to read it. The dry run and a refusal print the sentence of each open reply of this kind and the finished
`--ack-comments` argument, with the IDs that were already named. Read the sentences, then copy the argument. Other open comments are not in it.

## Landing merged worktrees

**Automatic watcher landing is off.** The task agent records the review before final review and tests. The lead merges and
lands with `pr:finish`. The project setting `DOTFILES_SYNC_WATCH_LAND` in `mise.toml` defaults to `0`. The
scheduled `--land-merged` flag cannot override it. Only the exact value `1` enables landing. Keep it off until
[#1270](https://github.com/ray-manaloto/dotfiles-v2/issues/1270) resolves the process detection problems.
With the setting off, the watcher skips worktree discovery and removal. Lease cleanup checks its own process
group without a host-wide session scan. The regular sync checks continue.

When enabled, the scheduled Mac `sync:watch --scheduled --land-merged` check can land one linked `wt/*` worktree per tick, even on
unchanged `main`. It only considers a matching, same-repository PR merged into `main` at the local branch head. It never
merges a PR. Manual syncs, retries with `--fallback`, forced syncs and dry runs do not land anything.

The watcher and `pr:finish` share a nonblocking per-PR lock in Git's common directory. The lead takes it before
merging, including when finishing a dotfiles guest PR that updates this checkout. A retry that finds a Herdr
handoff journal leaves recovery to `pr:land --resume`, even if the worker failed to start. A second lock keeps the
watcher out while the lead or a surviving Herdr worker finishes any PR on this checkout. A resuming worker waits
for the watcher before marking the handoff as running. The watcher skips an active lock-step runner and holds the
runner lock during a land. It defers a scheduler stop until the doctor returns and the normal runner has received
any queued sync. This prevents a Pitchfork refresh interrupting its own cron job.
If the watcher is killed, the timeout process holds its locks until the command exits. The next idle tick hands
pending sync work to the runner first. A worktree the lead already removed needs no action.

The watcher skips a pending Herdr handoff and checks local live tabs by name, launch and foreground directories
(including subdirectories and idle tabs). It also inspects the user's process working directories and executables
before checking the review. A shared lock on the linked Git file protects agent launches and stays with a leased
process and its watchdog even if the command changes directory. The watcher needs the exclusive lock. A matching
lease record protects the tree before launch. As soon as the child starts, the launcher records its session
ID (SID) before looking up metadata. A process in that session still protects the worktree after changing
process group, closing its inherited lock and leaving the directory. The current opt-in path checks the
entire session even after failed startup. Unrelated process exits can block this check and delay lease cleanup
(#1270). Signals target only the verified original process group. If a child creates a new session
with `setsid()`, its new SID no longer connects it to this lease. The directory, executable and lock checks
still apply. An unresolved PID 0 reservation blocks cleanup and needs manual inspection. An older live lease
without worktree identity defers cleanup until it exits. An unreadable process table or SID defers the land.
Shipkit checks again before removal. The watcher passes
neither a terminal identity nor a force or learn override to `pr:land`.

Under [D181](../decisions/decisions-log.md), a missing or stale review leaves the worktree in place. The watcher logs the reason and writes it to
`$XDG_STATE_HOME/dotfiles-v2/land/<pr>.watch.md`. The review must
match the pinned plan and have a finished outcome dated at or after the PR's first commit. Check the notice and
record the missing review before retrying. If the post-land doctor fails, check main and the sync result before
recovering. The worktree may already be gone.

## Finishing a PR shipped from a guest

The task agent records the review in step 1, ships to READY and stops. In the task worktree the lead runs the step 6
`pr:finish` command directly. The sanctioned launcher selects the mounted `gh` wrapper.
It reads the repository's rotating GitHub App lease on each call, so GitHub authenticates
the request as `ray-manaloto-agents[bot]` (D147, D167). The [lease checks](../secrets.md)
include `gh-pr-finish-auth` in the ready table. This check proves authenticated PR reads.
The App merged through the scratch queue. [Acceptance of the non-queue author email](../project-containers.md#shipping-and-landing-from-a-container-or-vm-g32-0)
remains unverified (#1141). Preserve any refusal and the required merge flags.

For a worktree on another machine, add `--guest` to read the plan, receipts, learn ledger
and branch through the guest transport. The caller's `gh` still makes the merge request.

```text
~/.local/bin/dotfiles-sanctioned --slot pr:finish --pr N --sha <READY sha> --guest <vm|ctr-pc|ctr-mac> (--proposals <file.json> | --no-new-proposals --reason <text>) [--dry-run]
```

`shipkit` prints the READY line, so it does not name the guest: the guest is the environment the task agent ran in, and the task worktree is found from the
PR itself, never guessed (there is no slug flag). `--guest` changes only where the task worktree is read and where the learn and land steps run. The merge,
the bot-comment gate, the merge queue wait and every refusal are those of step 6; there is no second merge path.

**Reads** (read-only, through `vm:shell` or `container:shell`; one `sh -s` script per read, bracketed by nonce markers, and a missing end marker is a refusal):

| Fact | Source in the guest | Check |
|---|---|---|
| The worktree | `git worktree list --porcelain` in the project checkout: the one entry on the PR's head branch | the checkout's `origin` is the PR's repository; exactly one entry; none refuses (or resumes, below) |
| HEAD, branch, top level | `git -C <wt> rev-parse`, in every read | HEAD equals `--sha` (a hard refusal, also in `--dry-run`: a stale or foreign worktree); branch equals the PR head |
| Clean tree | `git -C <wt> status --porcelain` | as local: a refusal, and a warning in `--dry-run` |
| PLAN_ID | `<wt>/mise.local.toml` only | no environment fallback: the lead's own `PLAN_ID` is not the task's |
| Plan and its errors table | `<wt>/.planning/<PLAN_ID>/task_plan.md` bytes (sha256 and error count computed on the Mac) | the file exists |
| Merge receipt | the trusted `pr_ship_receipts.py --merge-receipt <sha>` streamed to the guest, judging the guest's git common dir and review queue | the local refusal |
| Review ledger | `$XDG_STATE_HOME/agy-learn/{reviews,proposals}.jsonl` of the guest | the "already recorded" predicate, `--closes-proposal` ids, writable |
| Tooling | `mise tasks ls`, `mise which shipkit` in the guest's main checkout | The guest has `shipkit`, `learn:record-review`, any needed `learn:propose` and `learn:mark`, and either `worktree:rm` on hold or `pr:land` when free. |
| Main checkouts | the guest's and the Mac's: branch, tracked changes, and the Mac's `origin` | `main` and clean, so the guest land and the fast-forward below can run; the Mac checkout is of the PR's repository |

**After a remote merge** the lead reuses the task agent's review. If it is missing, the lead records it before landing.
The required `learn:propose`, `learn:record-review` and `learn:mark` steps run in the guest with the task directory set to the verified
worktree and the task definitions taken from the guest's main checkout (`mise -C <guest main> run`, `DOTFILES_CALLER_DIR=<worktree>`), as the sanctioned
launcher pins them on the Mac, so a PR cannot change the steps that finish it. `shipkit pr land` reads the guest's own ledger, so the review is recorded there. <!-- env-policy: ok the guest transport is a mechanism, not a rule -->

**Herdr sessions.** Before a merge into `main`, the lead sees each local Herdr address, AI and state for the worktree and its subdirectories.
After the merge, `pr:finish` checks again. It ends a single idle or done agent only when its launch and foreground directories
both equal the worktree and the terminal, process IDs and status still match. Explicit `hc kill` clears resume data.
`hc rm` then removes the finished terminal. With multiple occupants, a subdirectory, a changed process, a working agent or an
unreadable session, it ends none and stops before landing. Inspect the named inner address with `hc get <address> --json` in
the guest. Let the work finish, resolve the occupancy and retry. An unreadable inventory stops the run before the merge.

**Holds.** The caller reads the same hold file as lock-step sync and checks again after the merge queue.
An unreadable file holds all targets. A `pc` hold also covers `ctr-pc` and project containers.
`--dry-run` shows the reason and skipped steps. A held guest still goes through the merge and learn checks.
It fetches `origin/main` without moving its main checkout (`/workspace` for dotfiles containers), closes the pinned plan
and saves it. It skips guest `pr:land`, dependency updates, dotfiles re-application and hook approvals.
Shipkit 0.1.10 can remove the tree before `git branch -d` refuses the branch. The lead runs unforced `worktree:rm`
only if the task commit is on fetched `origin/main` and the branch's upstream, or local HEAD when no upstream is set.
Otherwise both tree and branch stay in place and the result is `merged-held` (exit 14).
The standard `worktree:rm` task refreshes project and folder trust through `host:trust`. Hook approvals belong to
`codex:hook-trust` in the skipped `land-after` step.

**Plan copies.** Before either removal, the guest checks for uncommitted changes, including present files marked
assume-unchanged or skip-worktree. It refuses a plan name collision in main or the shared Git directory.
It copies the whole `.planning/` tree, including other plans, loose files and links as links, into a new private
`.planning/saved-<worktree>-…` directory under guest main. `SAVED` gives the path after size and SHA-256 comparison.
Keep the copy. On a free target, `pr:land --pr N` fast-forwards guest main, runs its hooks and removes the worktree and branch.
The lead compares the landed plan with the copy, allowing phase edits, re-attestation and the exact landing entry in
`progress.md`. The output names the entries preserved only in the private copy.

For dotfiles guests the Mac still fetches `origin/main`, requires the merge commit on it, fast-forwards its own main checkout
and runs `tasks/pr/land-dotfiles --apply` and `tasks/pr/land-after` to trigger lock-step sync. Sync observes the same holds.

**Project guests.** Run `pr:finish` in the PR's linked worktree of `/project` without `--guest`.
The lease registration, checkout origin, PR repository, branch and READY head must agree.
For remote access, `--guest proj-<repo>` selects `ray-manaloto/<repo>` through `container:shell`.
Both routes reject a conflicting `--repo` and use the project's own checks and land task.

| dotfiles-v2 step | Project guest |
|---|---|
| Mac main checkout (preflight, fast-forward, `land-dotfiles`, `land-after`, lock-step sync) | not run: the project's own `pr:land` in the container fast-forwards its main and runs its hooks; the Mac checkout of that repository is never touched |
| Stage 1/2 merge receipt | not required: those receipts are the dotfiles-v2 protocol; the project's own `pr:ship` gates apply |
| Required checks | the repository's required checks; when it reports none (a free-plan private repository cannot hold rulesets), the checks its `.shipkit.toml [ship] required_checks` names must each exist and pass; none declared refuses |
| Landing and `learn:*` tasks | The required tasks above must exist. When a project uses `pr:land`, the verified worktree must also provide it. |
| Red lock-step sync gate | dotfiles-v2 merges only, as before |
`--dry-run` performs every read above (the guest login shell starts as it does for any `vm:shell` or `container:shell`; the scripts themselves write nothing) and prints each write as `would run in guest <name>`.

**Resume:** a re-run after a late failure skips the merge when the PR is MERGED at `--sha`. When the guest has no worktree on the branch, the run goes on only <!-- env-policy: ok the guest transport is a mechanism, not a rule -->
with positive evidence that the branch ref is gone and the merge commit is on guest `main`. A held guest can instead show
the merge on fetched `origin/main` and a saved copy for that merge. The lead then finishes the Mac main checkout.
The guest ledger prevents duplicate reviews.

Guest ledgers are not aggregated on the Mac, as before; a guest `pr:land` runs the guest's own post-land hooks, as for any agent landing there.

## Known limits

- `gh event listen` is a preview feature; if it fails, `pr:ship` falls back to re-reading state every 60 s.
- Bots review only when a PR opens; their silence after a follow-up push is expected, not a failure. Graphify does review a follow-up
  push, once 30 minutes pass without another; `pr:ship` ends that wait with one `@graphify review` comment per head (D274). Graphify
  refuses the agents App, so with that login `pr:ship` only says that Graphify starts by itself after its wait.
- `gh run rerun` of a `pull_request_target` workflow replays the original workflow definition, not the fixed one on `main`.
  After fixing such a workflow, retrigger it by closing and reopening the PR (or pushing), so the run loads the current `main`.
- A crashed lead resumes by re-running `pr:ship`; it rebuilds its state from the PR.

## Pinned sanctioned tasks

`pr:ship`, `pr:finish`, `proof:publish`, `release:tag`, `gh:dispatch` and `gh:reply` publish refs, dispatch workflows or post comments without a
prompt, so the code and allowlists they run must not come from the caller's worktree (under plain `mise run` an agent
could edit `tasks/py/gh_dispatch.py` or `gh-dispatch-allowlist.json` first and widen what runs unprompted; issue 568).
The only prompt-free allow rule is `Bash(~/.local/bin/dotfiles-sanctioned *)`:

```text
~/.local/bin/dotfiles-sanctioned [--slot] <pr:ship|pr:finish|proof:publish|release:tag|gh:dispatch|gh:reply> <task flags>
```

`--slot` wraps `pr:ship` or `pr:finish` in `gate:slot` (the replacement for the old gate:slot wrapper form).

How it works:

- The launcher fetches `main` from the pinned GitHub URL into a fresh private bare repository on every run (system and
  global git config disabled, no templates or hooks, so no `insteadOf`, hook or persisted ref can redirect it), exports that
  commit to a content-addressed read-only directory under `~/.local/share/dotfiles-v2/trusted/`, and recomputes every git
  blob id before use. A dirty, extra, missing or edited file, a failed fetch or a moved ref refuses (exit 2); it never reuses a
  stale or repaired copy. A newer `main` simply produces a new export (the fast-forward), and exports are pruned only when older than a day and not among the three newest.
- It runs `mise -C <export> run <task>` with a rebuilt environment (no `PYTHONPATH`, `BASH_ENV`, `GIT_*`, `MISE_*` other than
  `MISE_YES`, no `DOTFILES_*` overrides) and `MISE_IGNORED_CONFIG_PATHS=<caller worktree>`, so no mise the task starts loads the
  worktree's `mise.toml`. Nested `mise run` calls in the code the export runs (for example `pr:finish` calling `pr:land`,
  and the `--slot` payload `<mise> -C <export> run pr:ship`) name the trusted root in their own argv, so they resolve from
  the export by construction. The hk step `sanctioned-pinned-mise` fails on an unpinned one. The launcher invokes
  standalone `mise` by absolute path and uses no custom `git` or `mise` forwarding wrappers. Its fixed `PATH` puts
  guest lease wrappers first, then mise tool shims ahead of local and system tools. Land and lock-step sync inherit
  that order. The live `mise-doctor-clean` check covers both the current shell and the launcher's environment.
- Trusted lookups inside `tasks/pr/ship` (`shipkit`, receipts, and any mise-shim `gh` for draft promotion) run while the
  caller config is hidden (`MISE_IGNORED_CONFIG_PATHS=<caller>` and `MISE_TRUSTED_CONFIG_PATHS=<export>`). Immediately
  before `exec "${shipkit_bin}" pr ship`, `tasks/pr/ship` drops both variables so shipkit's local gates (`hk check --all`)
  can resolve project-pinned shims under `[settings].trusted_config_paths` (including `/workspace` and `/project` in
  `config.container.toml`); `local_gate_receipt.py` and the `hk.pkl` pre-push hook likewise clear
  `MISE_IGNORED_CONFIG_PATHS` when judging the worktree.
- `[task_config] dir` in `mise.toml` makes tasks run in `DOTFILES_CALLER_DIR` while their scripts and assets resolve from the export.
- Managed Claude settings deny the Edit tool on the trusted directory and the launcher, and the `container-sync-allow` doctor
  check fails if a `mise run <sanctioned task>` allow rule returns or the launcher rule changes.

Design choice: (a) a trampoline into a pinned clean copy of `origin/main`, over (b) a signed or hashed manifest. A manifest
must itself live somewhere the agent cannot edit and be checked by code the agent cannot edit, which is the same trusted
copy, plus a signing key to protect and a release step on every change. (a) needs no key and no extra step: merging to `main`
is already the review gate.

Boundary: trusted is the launcher, the pinned `main` export and the `mise` binary. The caller worktree contributes its
arguments, its directory, and the git state the task operates on.

Residual risks (tracked in issue 568, not closed by this design):

- Same-uid writers: an agent can write the launcher, `~/.local/bin/mise` or an export through a Bash command (the deny rules
  cover only the Edit tool). The launcher verifies every export on every run and refuses an edited one, but a write between
  that check and the task reading a file is not excluded, and a replaced launcher or `mise` binary is outside the check.
  Closing it needs a separate uid or immutable flags.
- The task still runs `git` in the caller worktree, so the worktree's `.git/config` and hooks apply to those git calls.
- The task `PATH` includes `~/.local/bin`, and proxy and CA variables (`HTTPS_PROXY`, `SSL_CERT_FILE`) are forwarded to the task (the fetch itself gets proxies only, never CA variables) because
  Env 2-4 guests need them.
- Each run needs network access to github.com for the fetch (a failed fetch refuses, it never falls back).
- Scripts that shipkit launches from the repository (`tasks/pr/ship-gates`, `land-post`, `land-after`) are caller (or
  main checkout) code, exactly like the push hooks; the hk step `sanctioned-pinned-mise` does not cover them. Local gates are fast feedback; CI from the base branch is the authority (D67).
- An older launcher paired with a newer export (between a merge and the dotfiles sync of that machine) still prefixes the
  removed shim directory to `PATH`, which is harmless, and its `--slot` payload is the bare `mise run <task>`: with the caller
  config hidden that finds no task and fails closed until the machine syncs.
- The launcher reaches a machine through the dotfiles sync, and `[task_config] dir` exists only once this change is on
  `main`; the PR that introduced the launcher shipped through the legacy `mise run gate:slot -- mise run pr:ship` form once. sanctioned-legacy-ok
